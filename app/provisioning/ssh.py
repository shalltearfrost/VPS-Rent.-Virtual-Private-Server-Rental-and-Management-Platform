"""SSH access to a VPS with the platform's private key."""

import base64
import hashlib
import time
from functools import lru_cache

import paramiko

from app.config import get_settings


class SSHError(Exception):
    """The VPS could not be reached or refused the command."""


class HostKeyChanged(SSHError):
    pass


@lru_cache
def load_key(path: str) -> paramiko.PKey:
    try:
        return paramiko.PKey.from_path(path)
    except (OSError, TypeError, ValueError, paramiko.SSHException) as error:
        raise SSHError(f"Cannot load the SSH key: {error}") from error


def platform_key() -> paramiko.PKey | None:
    path = get_settings().provision_ssh_key_file
    return load_key(path) if path else None


def public_line(key: paramiko.PKey) -> str:
    return f"{key.get_name()} {key.get_base64()}"


def fingerprint(line: str | None) -> str | None:
    """The SHA256 form printed by ssh-keygen -l."""
    if not line:
        return None
    digest = hashlib.sha256(base64.b64decode(line.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


class PinnedHostKey(paramiko.MissingHostKeyPolicy):
    """Accept only the remembered key; remember it when there is none."""

    def __init__(self, expected: str | None):
        self.expected = expected
        self.seen: str | None = None

    def missing_host_key(self, client, hostname, key):
        self.seen = public_line(key)
        if self.expected is not None and self.seen != self.expected:
            raise HostKeyChanged("The server's SSH host key has changed")


class Host:
    """One authenticated connection."""

    def __init__(
        self,
        address: str,
        port: int,
        user: str,
        key: paramiko.PKey | None,
        expected_host_key: str | None,
        password: str | None = None,
    ):
        self.user = user
        policy = PinnedHostKey(expected_host_key)
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(policy)
        try:
            self.client.connect(
                address,
                port=port,
                username=user,
                pkey=key,
                password=password,
                allow_agent=False,
                look_for_keys=False,
                timeout=15,
                banner_timeout=15,
                auth_timeout=15,
            )
        except SSHError:
            self.client.close()
            raise
        except (OSError, EOFError, paramiko.SSHException) as error:
            self.client.close()
            raise SSHError(f"SSH connection failed: {error}") from error
        self.host_key = policy.seen

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    def run(self, script: str, timeout: int = 60, as_root: bool = True) -> str:
        """Run a shell script and return its combined output.

        The script travels through stdin, so nothing in it (a password, for
        example) appears in the remote process list.
        """
        command = (
            "sh -s"
            if self.user == "root" or not as_root
            else 'sudo -n sh -s -- "${SSH_CONNECTION##* }"'
        )
        deadline = time.monotonic() + timeout
        output = bytearray()
        try:
            channel = self.client.get_transport().open_session(timeout=15)
            channel.set_combine_stderr(True)
            channel.settimeout(15)
            channel.exec_command(command)
            channel.sendall(script.encode())
            channel.shutdown_write()
            while True:
                try:
                    chunk = channel.recv(65536)
                except TimeoutError:
                    chunk = None
                if chunk == b"":
                    break
                if chunk:
                    output += chunk
                if time.monotonic() > deadline:
                    raise SSHError(f"Command timed out after {timeout} s")
            # EOF may precede the exit status, so wait for it, bounded.
            if not channel.status_event.wait(15):
                raise SSHError("The server closed the connection")
            status = channel.recv_exit_status()
        except (
            OSError,
            EOFError,
            AttributeError,  # the transport is already gone
            paramiko.SSHException,
        ) as error:
            raise SSHError(f"SSH command failed: {error}") from error
        text = output.decode("utf-8", "replace").replace("\x00", "")
        if status != 0:
            raise SSHError(f"Command exited with {status}: {text[-1500:]}")
        return text


def connect(
    address: str, port: int, user: str, expected_host_key: str | None
) -> Host:
    key = platform_key()
    if key is None:
        raise SSHError("PROVISION_SSH_KEY_FILE is not configured")
    return Host(address, port, user, key, expected_host_key)


def install_key(address: str, port: int, user: str, password: str) -> str:
    """Add the platform key using the stored password; return the host key.

    The host key is trusted on this first contact. The key sign-in that
    follows must reach a host with the same one.
    """
    key = platform_key()
    if key is None:
        raise SSHError("PROVISION_SSH_KEY_FILE is not configured")
    line = f"{public_line(key)} vpsrent-platform"
    with Host(address, port, user, None, None, password) as host:
        host.run(
            f"""
set -e
umask 077
mkdir -p "$HOME/.ssh"
file="$HOME/.ssh/authorized_keys"
touch "$file"
if ! grep -qF '{public_line(key)}' "$file"; then
  if [ -s "$file" ] && [ -n "$(tail -c 1 "$file")" ]; then
    echo >> "$file"
  fi
  echo '{line}' >> "$file"
fi
""",
            as_root=False,
        )
        return host.host_key
