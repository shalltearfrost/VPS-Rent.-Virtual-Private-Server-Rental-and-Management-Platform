"""Shell scripts executed on the VPS.

The installer is https://github.com/bin456789/reinstall. It is downloaded by
this application, checked against a SHA-256 and sent over SSH; the files it
fetches itself come from the same pinned commit.
"""

import base64
import hashlib
import shlex
from dataclasses import dataclass
from functools import lru_cache

import httpx

from app.provisioning.ssh import Host
from app.provisioning.systems import SYSTEMS, detect

COMMIT = "d9ede3db41ddbf0a026a7109f2d1a469375eaaad"
SHA256 = "9c3b3af61445647222d44b7980c3754ba25fdb5f1d814df28a040ecbd0ee34ed"
BASE_URL = "https://raw.githubusercontent.com/bin456789/reinstall"
SCRIPT = "/root/vpsrent-reinstall.sh"
# Written to the old disk: if it is still there after the reboot, the disk
# was not replaced, whatever the operating system reports.
MARKER = "/etc/vpsrent-reinstall"
# Root file systems of installers and containers, never of an installed OS.
MEMORY_FILESYSTEMS = {"", "tmpfs", "ramfs", "rootfs", "overlay", "squashfs"}


class InstallerError(Exception):
    pass


@dataclass(frozen=True)
class Facts:
    uid: str
    release_id: str
    version_id: str
    arch: str
    boot_id: str
    root_fs: str
    marker: bool
    ssh_port: int = 0

    @property
    def system(self) -> str | None:
        return detect(self.release_id, self.version_id)

    @property
    def on_disk(self) -> bool:
        return self.root_fs not in MEMORY_FILESYSTEMS

    @property
    def problem(self) -> str | None:
        """Why this server cannot be reinstalled over SSH."""
        if self.uid != "0":
            return "Root access (or passwordless sudo) is required"
        if self.arch not in {"x86_64", "aarch64"}:
            return f"Unsupported architecture: {self.arch}"
        if not self.on_disk:
            return f"Containers and live systems ({self.root_fs}) unsupported"
        if not 1 <= self.ssh_port <= 65535:
            return "Cannot determine the SSH listener port"
        return None


FACTS_SCRIPT = f"""
if [ -r /etc/os-release ]; then . /etc/os-release; fi
echo "uid=$(id -u)"
echo "release_id=${{ID:-}}"
echo "version_id=${{VERSION_ID:-}}"
echo "arch=$(uname -m)"
echo "boot_id=$(cat /proc/sys/kernel/random/boot_id)"
echo "ssh_port=${{1:-${{SSH_CONNECTION##* }}}}"
echo "root_fs=$(awk '$2 == "/" {{ t = $3 }} END {{ print t }}' /proc/mounts)"
if [ -e {MARKER} ]; then echo marker=1; else echo marker=0; fi
"""


def gather(host: Host) -> Facts:
    values = dict(
        line.split("=", 1)
        for line in host.run(FACTS_SCRIPT).splitlines()
        if "=" in line
    )
    port = values.get("ssh_port", "")
    return Facts(
        uid=values.get("uid", ""),
        release_id=values.get("release_id", ""),
        version_id=values.get("version_id", ""),
        arch=values.get("arch", ""),
        boot_id=values.get("boot_id", ""),
        root_fs=values.get("root_fs", ""),
        marker=values.get("marker") == "1",
        ssh_port=int(port) if port.isdecimal() and len(port) <= 5 else 0,
    )


@lru_cache
def installer() -> bytes:
    """The verified installer, pointed at its own commit."""
    try:
        response = httpx.get(f"{BASE_URL}/{COMMIT}/reinstall.sh", timeout=30)
        response.raise_for_status()
    except httpx.HTTPError as error:
        raise InstallerError(
            f"Cannot download the installer: {error}"
        ) from error
    if hashlib.sha256(response.content).hexdigest() != SHA256:
        raise InstallerError("The installer does not match its SHA-256")
    pinned = []
    for line in response.content.split(b"\n"):
        if line.startswith(b"confhome="):
            line = f"confhome={BASE_URL}/{COMMIT}".encode()
        elif line.startswith(b"confhome_cn="):
            line = b"confhome_cn="
        pinned.append(line)
    return b"\n".join(pinned)


def upload_script(content: bytes) -> str:
    encoded = base64.encodebytes(content).decode()
    return (
        "set -e\numask 077\n"
        f"base64 -d > {SCRIPT} <<'VPSRENT_EOF'\n{encoded}VPSRENT_EOF\n"
    )


def prepare_script(
    system: str, public_key: str, port: int, arch: str = "x86_64"
) -> str:
    """Arm the installer; nothing is erased until the reboot."""
    name, version = SYSTEMS[system][0]
    # The minimal Ubuntu image is about half the size. ARM has it from 24.04.
    minimal = name == "ubuntu" and (
        arch == "x86_64" or int(version.split(".")[0]) >= 24
    )
    arguments = [
        name,
        version,
        *(["--minimal"] if minimal else []),
        "--username",
        "root",
        "--ssh-key",
        public_key,
        "--ssh-port",
        str(port),
    ]
    # The marker goes first: without it a reboot could not be judged.
    return (
        "command -v bash >/dev/null || apk add bash </dev/null || exit 1\n"
        f"echo armed > {MARKER} || exit 1\n"
        f"bash {SCRIPT} {shlex.join(arguments)} </dev/null 2>&1 || exit 1\n"
        "sync\n"
    )


RESET_SCRIPT = f"""
if [ -s {SCRIPT} ] && command -v bash >/dev/null; then
  bash {SCRIPT} reset </dev/null || exit 1
fi
rm -f {MARKER} {SCRIPT}
"""
POWEROFF_SCRIPT = """
nohup sh -c 'sleep 2; poweroff' >/dev/null 2>&1 </dev/null &
"""
REBOOT_SCRIPT = """
nohup sh -c 'sleep 2; reboot' >/dev/null 2>&1 </dev/null &
"""


def finish_script(password: str) -> str:
    """Set the root password and allow the customer to sign in with it.

    sshd uses the first value it reads, so our lines go to the very top.
    """
    return f"""
set -e
chpasswd <<'VPSRENT_EOF'
root:{password}
VPSRENT_EOF
config=/etc/ssh/sshd_config
if ! grep -q '^# vpsrent$' $config; then
  copy=$(mktemp)
  {{ printf '# vpsrent\\nPermitRootLogin yes\\nPasswordAuthentication yes\\n'
    cat $config; }} > $copy
  cat $copy > $config
  rm -f $copy
fi
"$(command -v sshd || echo /usr/sbin/sshd)" -t
if command -v systemctl >/dev/null; then
  systemctl reload-or-restart ssh 2>/dev/null ||
    systemctl reload-or-restart sshd
else
  rc-service sshd reload
fi
"""
