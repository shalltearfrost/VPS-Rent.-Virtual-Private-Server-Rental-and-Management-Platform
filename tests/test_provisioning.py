"""Reinstall jobs against a real SSH server that imitates a VPS.

The disk is never erased here: installing a system is simulated by changing
what the imitation reports after its reboot.
"""

import hashlib
import shutil
import socket
import subprocess
import threading
from datetime import timedelta

import httpx
import paramiko
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import Reinstall, Rental, Server
from app.provisioning import remote, service, ssh
from app.provisioning.systems import SYSTEMS, detect
from app.security import decrypt_password, now
from tests.conftest import PASSWORD


class FakeVPS(paramiko.ServerInterface):
    """Accepts one key and answers the scripts the service sends."""

    def __init__(self, client_key):
        self.client_key = client_key
        self.password = None
        self.allow_key = True
        self.host_key = paramiko.ECDSAKey.generate()
        self.os = ("ubuntu", "22.04")
        self.arch = "x86_64"
        self.boot_id = "boot-1"
        self.root_fs = "ext4"
        self.marker = False
        self.fail_prepare = False
        self.scripts = []
        self.commands = []
        self.transports = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            transport = paramiko.Transport(client)
            transport.add_server_key(self.host_key)
            self.transports.append(transport)
            try:
                transport.start_server(event=threading.Event(), server=self)
            except (EOFError, OSError, paramiko.SSHException):
                transport.close()

    def close(self):
        self.listener.close()
        for transport in self.transports:
            transport.close()

    def get_allowed_auths(self, username):
        return "publickey,password"

    def check_auth_password(self, username, password):
        if self.password and password == self.password:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        if self.allow_key and key == self.client_key:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        self.commands.append(command.decode())
        threading.Thread(
            target=self.execute, args=(channel,), daemon=True
        ).start()
        return True

    def execute(self, channel):
        data = bytearray()
        while chunk := channel.recv(65536):
            data += chunk
        output, status = self.answer(data.decode())
        channel.sendall(output.encode())
        channel.send_exit_status(status)
        channel.close()

    def answer(self, script):
        self.scripts.append(script)
        if script == remote.FACTS_SCRIPT:
            return (
                f"uid=0\nrelease_id={self.os[0]}\nversion_id={self.os[1]}\n"
                f"arch={self.arch}\nboot_id={self.boot_id}\n"
                f"root_fs={self.root_fs}\nmarker={int(self.marker)}\nssh_port=22\n"
            ), 0
        if "authorized_keys" in script:
            self.allow_key = True
        if script == remote.RESET_SCRIPT:
            self.marker = False
        elif "--ssh-key" in script:
            self.marker = True
            if self.fail_prepare:
                return "Please disable secure boot first.", 1
        return "", 0

    def install(self, os, root_fs="ext4"):
        self.os, self.root_fs, self.marker = os, root_fs, False
        self.boot_id += "+"
        self.host_key = paramiko.ECDSAKey.generate()


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    path = tmp_path / "key"
    key = paramiko.RSAKey.generate(2048)
    key.write_private_key_file(str(path))
    monkeypatch.setattr(get_settings(), "provision_ssh_key_file", str(path))
    ssh.load_key.cache_clear()
    monkeypatch.setattr(remote, "installer", lambda: b"echo installer")
    yield key
    ssh.load_key.cache_clear()


@pytest.fixture
def vps(key_file):
    fake = FakeVPS(key_file)
    yield fake
    fake.close()


@pytest.fixture
def server(db, inventory, vps):
    _, server = inventory
    server.address = "127.0.0.1"
    server.ssh_port = vps.port
    db.commit()
    return server


@pytest.fixture
def operator(clients):
    return clients["operator"]


def probe(operator, server, **data):
    return operator.post(f"/api/operator/servers/{server.id}/probe", json=data)


def reinstall(operator, server, os="debian-13", name=None):
    return operator.post(
        f"/api/operator/servers/{server.id}/reinstall",
        json={"os": os, "confirm_name": name or server.name},
    )


def cycle(engine, db):
    service.run_reinstall_cycle(engine)
    db.expire_all()


def start(operator, server, engine, db, os="debian-13"):
    assert probe(operator, server).status_code == 200
    response = reinstall(operator, server, os)
    assert response.status_code == 202, response.text
    cycle(engine, db)
    return db.get(Reinstall, response.json()["id"])


def test_probe_detects_system_and_pins_host_key(operator, server, vps):
    result = probe(operator, server).json()
    assert result["detected_os"] == "ubuntu-22.04"
    assert result["reinstallable"] is True
    assert vps.commands == ['sudo -n sh -s -- "${SSH_CONNECTION##* }"']

    vps.host_key = paramiko.ECDSAKey.generate()
    refused = probe(operator, server)
    assert refused.status_code == 502
    assert "host key" in refused.json()["detail"]
    assert probe(operator, server, trust_new_host_key=True).status_code == 200
    assert probe(operator, server).status_code == 200


def test_probe_reports_containers_and_rejected_keys(operator, server, vps):
    vps.root_fs = "overlay"
    assert probe(operator, server).json()["reinstallable"] is False
    vps.client_key = paramiko.ECDSAKey.generate()
    assert probe(operator, server).status_code == 502


def test_full_reinstall(operator, server, vps, db, test_database, key_file):
    job = start(operator, server, test_database, db)
    assert job.status == "installing"
    assert server.state == "preparing"
    arming = next(s for s in vps.scripts if "--ssh-key" in s)
    assert "debian 13" in arming
    assert ssh.public_line(key_file) in arming
    assert vps.scripts[-1] == remote.REBOOT_SCRIPT

    # Not rebooted yet, then the in-memory installer: still not finished.
    cycle(test_database, db)
    assert job.status == "installing"
    vps.install(("alpine", "3.24.1"), "tmpfs")
    cycle(test_database, db)
    assert job.status == "installing"

    vps.install(("debian", "13"))
    cycle(test_database, db)
    assert job.status == "succeeded"
    assert server.state == "available"
    assert (server.ssh_user, server.detected_os) == ("root", "debian-13")
    password = decrypt_password(server.password_ciphertext)
    assert password != PASSWORD
    assert f"root:{password}\n" in vps.scripts[-1]
    assert not any(password in command for command in vps.commands)
    assert server.host_key == ssh.public_line(vps.host_key)
    assert probe(operator, server).status_code == 200
    body = operator.get(f"/api/operator/reinstalls/{job.id}").json()
    assert body["status"] == "succeeded"
    assert password not in str(body)


def test_current_system(operator, server, vps, db, test_database):
    job = start(operator, server, test_database, db, "current")
    assert job.target_os == "ubuntu-22.04"
    # The same system answering before the reboot is not a success.
    cycle(test_database, db)
    assert job.status == "installing"
    vps.install(("ubuntu", "22.04"))
    cycle(test_database, db)
    assert job.status == "succeeded"


def test_reboot_into_old_disk_is_a_failure(
    operator, server, vps, db, test_database
):
    job = start(operator, server, test_database, db, "current")
    vps.boot_id = "boot-2"
    cycle(test_database, db)
    assert job.status == "failed"
    assert "did not start" in job.error
    assert server.state == "preparing"
    # It can be tried again after checking the server.
    assert probe(operator, server).status_code == 200
    assert reinstall(operator, server).status_code == 202


def test_failure_before_reboot_restores_server(
    operator, server, vps, db, test_database
):
    vps.fail_prepare = True
    job = start(operator, server, test_database, db)
    assert job.status == "failed"
    assert "secure boot" in job.error
    assert server.state == "available"
    assert vps.marker is False
    assert remote.REBOOT_SCRIPT not in vps.scripts


def test_changed_host_key_stops_before_anything_is_sent(
    operator, server, vps, db, test_database
):
    assert probe(operator, server).status_code == 200
    assert reinstall(operator, server).status_code == 202
    vps.scripts.clear()
    vps.host_key = paramiko.ECDSAKey.generate()
    cycle(test_database, db)
    assert db.scalar(select(Reinstall)).status == "failed"
    assert server.state == "available"
    assert vps.scripts == []


def test_unreachable_server_times_out(
    operator, server, vps, db, test_database
):
    job = start(operator, server, test_database, db)
    vps.close()
    cycle(test_database, db)
    assert job.status == "installing"
    job.installing_at = now() - timedelta(hours=5)
    db.commit()
    cycle(test_database, db)
    assert job.status == "failed"
    assert "timed out" in job.error
    assert server.state == "preparing"


def test_interrupted_preparation(operator, server, db, test_database):
    assert probe(operator, server).status_code == 200
    assert reinstall(operator, server).status_code == 202
    job = db.scalar(select(Reinstall))
    job.status = "preparing"
    db.commit()
    cycle(test_database, db)
    assert job.status == "failed"
    assert server.state == "preparing"


def test_request_is_validated(operator, server, vps):
    assert reinstall(operator, server).status_code == 409  # not probed
    vps.os = ("gentoo", "2.17")
    assert probe(operator, server).json()["detected_os"] is None
    assert reinstall(operator, server, "current").status_code == 409
    assert reinstall(operator, server, "x; reboot").status_code == 422
    assert reinstall(operator, server, name="other").status_code == 422
    assert reinstall(operator, server).status_code == 202
    assert reinstall(operator, server).status_code == 409
    assert probe(operator, server).status_code == 409


def test_rented_server_is_protected(operator, server, active_rental):
    assert probe(operator, server).status_code == 200
    response = reinstall(operator, server)
    assert response.status_code == 409
    assert "customer" in response.json()["detail"]


def test_suspended_rental_ends_after_reinstall(
    operator, server, active_rental, vps, db, test_database
):
    rental = db.get(Rental, active_rental["id"])
    rental.started_at = now() - timedelta(days=31)
    rental.expires_at = now() - timedelta(days=1)
    db.commit()
    path = f"/api/operator/rentals/{rental.id}"
    assert operator.post(f"{path}/suspend").status_code == 200
    start(operator, server, test_database, db)
    manual = operator.post(f"{path}/prepare", json={"password": "x" * 20})
    assert manual.status_code == 409
    vps.install(("debian", "13"))
    cycle(test_database, db)
    assert rental.status == "ended"
    assert db.get(Server, server.id).state == "available"


@pytest.mark.parametrize("role", ["customer", "support", "manager"])
def test_only_operators(clients, server, role):
    client = clients[role]
    assert probe(client, server).status_code == 403
    assert reinstall(client, server).status_code == 403
    assert client.get("/api/operator/reinstall/systems").status_code == 403


def test_systems_show_only_the_public_key(operator, key_file):
    body = operator.get("/api/operator/reinstall/systems").json()
    assert body["public_key"] == ssh.public_line(key_file)
    assert {"id": "debian-13", "label": "Debian 13"} in body["systems"]


def test_disabled_without_a_key(operator, monkeypatch, inventory):
    monkeypatch.setattr(get_settings(), "provision_ssh_key_file", "")
    assert probe(operator, inventory[1]).status_code == 503


def test_detect():
    assert detect("rocky", "9.5") == "rocky-9"
    assert detect("debian", "1") is None
    assert detect("ubuntu", "22.04") == "ubuntu-22.04"


def test_installer_is_verified(monkeypatch):
    content = b"set -e\nconfhome=https://x/main\nconfhome_cn=https://y\n"

    def get(url, timeout):
        return httpx.Response(
            200, content=content, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(remote.httpx, "get", get)
    remote.installer.cache_clear()
    with pytest.raises(remote.InstallerError):
        remote.installer()
    monkeypatch.setattr(remote, "SHA256", hashlib.sha256(content).hexdigest())
    pinned = remote.installer().decode()
    assert f"confhome={remote.BASE_URL}/{remote.COMMIT}\n" in pinned
    assert "confhome_cn=\n" in pinned
    remote.installer.cache_clear()


@pytest.mark.skipif(not shutil.which("sh"), reason="no POSIX shell")
def test_scripts_are_valid_shell():
    scripts = [
        remote.FACTS_SCRIPT,
        remote.RESET_SCRIPT,
        remote.REBOOT_SCRIPT,
        remote.upload_script(b"x" * 500),
        remote.finish_script("secret"),
        *(remote.prepare_script(s, "ssh-rsa AAAA", 22) for s in SYSTEMS),
    ]
    for script in scripts:
        result = subprocess.run(
            ["sh", "-n"], input=script.encode(), capture_output=True
        )
        assert result.returncode == 0, result.stderr


def ask(client, rental, os="debian-13", name="VPS-001"):
    return client.post(
        f"/api/rentals/{rental['id']}/system-change",
        json={"os": os, "confirm_name": name},
    )


def approve(operator, operation_id, name="VPS-001"):
    return operator.post(
        f"/api/operator/operations/{operation_id}/approve",
        json={"confirm_name": name},
    )


def test_pool_allows_shared_address_on_different_ports(operator, server):
    endpoint = {
        "name": "Shared IP",
        "address": str(server.address),
        "ssh_port": 2223 if server.ssh_port != 2223 else 2222,
        "cpu": server.cpu,
        "ram_gb": server.ram_gb,
        "disk_gb": server.disk_gb,
        "ssh_user": "root",
        "password": "test-password-123",
    }
    response = operator.post("/api/operator/servers", json=endpoint)
    assert response.status_code == 201
    assert response.json()["ssh_port"] == endpoint["ssh_port"]
    duplicate = operator.post(
        "/api/operator/servers", json={**endpoint, "name": "Same endpoint"}
    )
    assert duplicate.status_code == 409


def test_customer_system_change(
    clients, operator, server, active_rental, vps, db, test_database
):
    customer = clients["customer"]
    assert ask(customer, active_rental, name="wrong").status_code == 422
    assert ask(customer, active_rental, "x").status_code == 422
    created = ask(customer, active_rental)
    assert created.status_code == 201, created.text
    assert created.json()["target"] == "Debian 13"
    operation = created.json()["id"]
    assert ask(customer, active_rental).status_code == 409
    # Asking erases nothing, and only an operator can approve.
    cycle(test_database, db)
    assert vps.scripts == []
    assert approve(customer, operation).status_code == 403
    assert approve(operator, operation).status_code == 409  # not probed
    assert probe(operator, server).status_code == 200
    resolve = f"/api/operator/operations/{operation}/resolve"
    completed = {"status": "completed", "result": "done"}
    assert operator.post(resolve, json=completed).status_code == 422
    assert approve(operator, operation, "wrong").status_code == 422
    assert approve(operator, operation).status_code == 202

    cycle(test_database, db)
    path = f"/api/rentals/{active_rental['id']}"
    assert any("--ssh-port 22" in script for script in vps.scripts)
    busy = customer.get(path).json()
    assert (busy["reinstall"], busy["unavailable"]) == ("installing", True)
    assert customer.post(f"{path}/reveal-password").status_code == 409
    rejected = {"status": "rejected", "result": "no"}
    assert operator.post(resolve, json=rejected).status_code == 409
    completed["password"] = "A-new-password-1"
    assert operator.post(resolve, json=completed).status_code == 409
    items = operator.get("/api/operator/operations").json()["items"]
    assert items[0]["reinstall"]["status"] == "installing"

    vps.install(("debian", "13"))
    cycle(test_database, db)
    view = customer.get(path).json()
    assert view["status"] == "active"
    assert view["system"] == "Debian 13"
    assert view["reinstall"] is None
    assert view["unavailable"] is False
    assert view["operations"][0]["status"] == "completed"
    assert server.state == "assigned"
    shown = customer.post(f"{path}/reveal-password").json()["password"]
    assert f"root:{shown}\n" in vps.scripts[-1]


def test_rejected_system_change(clients, operator, server, active_rental, vps):
    operation = ask(clients["customer"], active_rental).json()["id"]
    response = operator.post(
        f"/api/operator/operations/{operation}/resolve",
        json={"status": "rejected", "result": "Not now"},
    )
    assert response.status_code == 200
    assert approve(operator, operation).status_code == 409
    assert vps.scripts == []


def test_failed_system_change_can_be_retried(
    clients, operator, server, active_rental, vps, db, test_database
):
    operation = ask(clients["customer"], active_rental).json()["id"]
    assert probe(operator, server).status_code == 200
    assert approve(operator, operation).status_code == 202
    cycle(test_database, db)
    vps.boot_id = "boot-2"
    cycle(test_database, db)
    path = f"/api/rentals/{active_rental['id']}"
    body = clients["customer"].get(path).json()
    assert body["reinstall"] == "failed"
    assert "installer" not in str(body)
    # Still the customer's server: no reinstall outside their request.
    assert probe(operator, server).status_code == 200
    assert reinstall(operator, server).status_code == 409
    assert approve(operator, operation).status_code == 202
    cycle(test_database, db)
    vps.install(("debian", "13"))
    cycle(test_database, db)
    assert clients["customer"].get(path).json()["reinstall"] is None
    assert server.state == "assigned"


def test_failure_before_reboot_keeps_the_rental(
    clients, operator, server, active_rental, vps, db, test_database
):
    operation = ask(clients["customer"], active_rental).json()["id"]
    assert probe(operator, server).status_code == 200
    assert approve(operator, operation).status_code == 202
    vps.fail_prepare = True
    cycle(test_database, db)
    assert server.state == "assigned"
    path = f"/api/rentals/{active_rental['id']}/reveal-password"
    assert clients["customer"].post(path).status_code == 200


def test_other_customers_cannot_change_system(clients, active_rental, server):
    assert ask(clients["manager"], active_rental).status_code == 403
    other = clients["customer"]
    other.cookies.clear()
    assert ask(other, active_rental).status_code == 401
    registered = other.post(
        "/api/auth/register",
        json={"email": "other@example.com", "password": PASSWORD},
    )
    other.headers["X-CSRF-Token"] = registered.json()["csrf_token"]
    assert ask(other, active_rental).status_code == 404


def test_system_list(clients, key_file, monkeypatch):
    customer = clients["customer"]
    body = customer.get("/api/systems").json()
    assert body["configured"] is True
    assert len(body["systems"]) == len(SYSTEMS)
    monkeypatch.setattr(get_settings(), "provision_ssh_key_file", "")
    body = customer.get("/api/systems").json()
    assert body["configured"] is False
    assert len(body["systems"]) == len(SYSTEMS)


def test_system_change_without_ssh(
    clients, active_rental, db, monkeypatch, inventory
):
    monkeypatch.setattr(get_settings(), "provision_ssh_key_file", "")
    customer, operator = clients["customer"], clients["operator"]
    created = ask(customer, active_rental)
    assert created.status_code == 201, created.text
    operation = created.json()["id"]
    assert approve(operator, operation).status_code == 503
    path = f"/api/operator/operations/{operation}/resolve"
    done = {"status": "completed", "result": "Installed"}
    assert operator.post(path, json=done).status_code == 422
    done["password"] = PASSWORD
    assert operator.post(path, json=done).status_code == 409
    done["password"] = "A-new-password-1"
    assert operator.post(path, json=done).status_code == 200
    rental = f"/api/rentals/{active_rental['id']}"
    view = customer.get(rental).json()
    assert (view["system"], view["ssh_user"]) == ("Debian 13", "root")
    shown = customer.post(f"{rental}/reveal-password").json()
    assert shown["password"] == "A-new-password-1"


def test_fingerprint_matches_paramiko():
    key = paramiko.ECDSAKey.generate()
    assert ssh.fingerprint(ssh.public_line(key)) == key.fingerprint


@pytest.mark.parametrize(
    ("system", "arch", "minimal"),
    [
        ("ubuntu-26.04", "x86_64", True),
        ("ubuntu-20.04", "x86_64", True),
        ("ubuntu-24.04", "aarch64", True),
        ("ubuntu-22.04", "aarch64", False),
        ("debian-13", "x86_64", False),
        ("alpine-3.24", "aarch64", False),
    ],
)
def test_ubuntu_uses_the_minimal_image(system, arch, minimal):
    script = remote.prepare_script(system, "ssh-ed25519 AAAA", 22, arch)
    assert ("--minimal" in script) is minimal
