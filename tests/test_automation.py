"""Automatic allocation and SSH operations against the imitated VPS."""

from datetime import timedelta
from uuid import uuid4

import paramiko
import pytest

from app import automation
from app.config import get_settings
from app.models import OperationRequest, Order, Payment, Rental, Server
from app.provisioning import remote, service, ssh
from app.security import encrypt_password, now
from tests.conftest import PASSWORD, pay

# ruff: noqa: F811 - pytest fixtures are imported by name.
from tests.test_provisioning import (  # noqa: F401
    ask,
    key_file,
    operator,
    probe,
    server,
    vps,
)


@pytest.fixture
def run(test_database, db):
    automation.next_contact.clear()

    def cycle():
        automation.run_automation_cycle(test_database)
        service.run_reinstall_cycle(test_database)
        db.expire_all()

    return cycle


def request(clients, rental, kind):
    response = clients["customer"].post(
        f"/api/rentals/{rental['id']}/operations", json={"kind": kind}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


# --- allocation


def test_paid_order_is_allocated(paid_order, run, db, clients):
    order, free = paid_order
    run()
    rental = db.query(Rental).one()
    assert (rental.order_id, rental.server_id) == (order["id"], free.id)
    assert db.get(Server, free.id).state == "assigned"
    assert db.get(Order, order["id"]).status == "active"
    run()
    assert db.query(Rental).count() == 1
    log = clients["operator"].get("/api/activity?filter=rental").json()
    assert any(item["action"] == "allocated" for item in log["items"])


def test_allocation_waits_for_a_matching_server(paid_order, run, db):
    _, free = paid_order
    db.get(Server, free.id).cpu = 8
    db.commit()
    run()
    assert db.query(Rental).count() == 0
    db.get(Server, free.id).cpu = 1
    db.commit()
    run()
    assert db.query(Rental).count() == 1


def test_oldest_order_gets_the_only_server(
    paid_order, clients, inventory, monobank, run, db
):
    first, _ = paid_order
    second = clients["customer"].post(
        "/api/orders", json={"plan_id": inventory[0].id, "term": "monthly"}
    )
    invoice = second.json()["invoices"][0]["id"]
    paid = pay(clients["customer"], monobank, invoice, key=str(uuid4()))
    assert paid.json()["status"] == "paid"
    run()
    assert db.query(Rental).one().order_id == first["id"]
    waiting = db.get(Order, second.json()["id"])
    assert waiting.status == "awaiting_allocation"


def test_unpaid_and_reviewed_orders_are_not_allocated(
    paid_order, clients, inventory, run, db
):
    unpaid = clients["customer"].post(
        "/api/orders", json={"plan_id": inventory[0].id, "term": "monthly"}
    )
    assert unpaid.status_code == 201
    db.query(Payment).one().review_required = True
    db.commit()
    run()
    assert db.query(Rental).count() == 0


def test_checked_servers_come_first(paid_order, run, db):
    checked = Server(
        name="VPS-002",
        address="192.0.2.2",
        cpu=1,
        ram_gb=2,
        disk_gb=25,
        ssh_user="root",
        host_key="ssh-ed25519 AAAA",
        password_ciphertext=encrypt_password(PASSWORD),
    )
    db.add(checked)
    db.commit()
    run()
    assert db.query(Rental).one().server_id == checked.id


def test_automation_can_be_disabled(paid_order, run, db, monkeypatch):
    monkeypatch.setattr(get_settings(), "automation", False)
    run()
    assert db.query(Rental).count() == 0


# --- first contact


def test_key_is_installed_with_the_stored_password(
    server, vps, run, db, key_file
):
    vps.allow_key = False
    vps.password = PASSWORD
    run()
    assert db.get(Server, server.id).host_key == ssh.public_line(vps.host_key)
    assert db.get(Server, server.id).detected_os == "ubuntu-22.04"
    installed = [s for s in vps.scripts if "authorized_keys" in s]
    assert len(installed) == 1
    assert ssh.public_line(key_file) in installed[0]
    # The stored password is never written to the server.
    assert not any(PASSWORD in text for text in vps.scripts + vps.commands)
    run()
    assert len([s for s in vps.scripts if "authorized_keys" in s]) == 1


def test_wrong_password_is_not_hammered(server, vps, run, db):
    vps.allow_key = False
    vps.password = "another-password"
    run()
    connections = len(vps.transports)
    run()
    run()
    assert len(vps.transports) == connections
    assert db.get(Server, server.id).host_key is None


def test_host_must_not_change_between_the_two_sign_ins(
    server, vps, run, db, monkeypatch
):
    vps.allow_key = False
    vps.password = PASSWORD
    install = service.install_key

    def swap(*args):
        seen = install(*args)
        vps.host_key = paramiko.ECDSAKey.generate()
        return seen

    monkeypatch.setattr(service, "install_key", swap)
    run()
    assert db.get(Server, server.id).host_key is None


def test_request_on_a_new_server_needs_no_operator(
    clients, server, active_rental, vps, run, db
):
    vps.allow_key = False
    vps.password = PASSWORD
    operation = ask(clients["customer"], active_rental).json()["id"]
    run()
    assert any("--ssh-key" in script for script in vps.scripts)
    vps.install(("debian", "13"))
    run()
    assert db.get(OperationRequest, operation).status == "completed"


# --- power operations


def test_restart(clients, operator, server, active_rental, vps, run, db):
    assert probe(operator, server).status_code == 200
    vps.scripts.clear()
    operation = request(clients, active_rental, "restart")
    run()
    assert vps.scripts.count(remote.REBOOT_SCRIPT) == 1
    item = db.get(OperationRequest, operation)
    assert (item.status, item.automation) == ("pending", "running")
    # An operator cannot interfere, and the command is not repeated.
    resolve = f"/api/operator/operations/{operation}/resolve"
    data = {"status": "rejected", "result": "no"}
    assert operator.post(resolve, json=data).status_code == 409
    run()
    assert vps.scripts.count(remote.REBOOT_SCRIPT) == 1
    vps.boot_id = "boot-2"
    run()
    assert item.status == "completed"
    assert item.resolved_by is None
    assert db.get(Rental, active_rental["id"]).power == "running"
    rows = operator.get("/api/operator/operations?status=resolved").json()
    assert rows["items"][0]["resolved_by"] is None


def test_stop_then_start(
    clients,
    operator,
    server,
    active_rental,
    vps,
    run,
    db,
    monkeypatch,
):
    assert probe(operator, server).status_code == 200
    stop = request(clients, active_rental, "stop")
    run()
    assert remote.POWEROFF_SCRIPT in vps.scripts
    item = db.get(OperationRequest, stop)
    run()
    assert item.status == "pending"  # still answers
    vps.close()
    run()
    assert item.status == "pending"  # too early to be sure
    item.started_at = now() - timedelta(minutes=2)
    db.commit()
    run()
    assert item.status == "completed"
    rental = db.get(Rental, active_rental["id"])
    assert rental.power == "stopped"

    start = request(clients, active_rental, "start")
    run()
    assert db.get(OperationRequest, start).status == "pending"
    # The operator switches the machine on at the provider.
    again = type(vps)(vps.client_key)
    again.host_key = vps.host_key
    db.get(Server, server.id).ssh_port = again.port
    db.commit()
    run()
    again.close()
    assert db.get(OperationRequest, start).status == "completed"
    assert rental.power == "running"


def test_stop_that_comes_back_goes_to_operator(
    clients,
    operator,
    server,
    active_rental,
    vps,
    run,
    db,
):
    assert probe(operator, server).status_code == 200
    operation = request(clients, active_rental, "stop")
    run()
    vps.boot_id = "boot-2"
    run()
    item = db.get(OperationRequest, operation)
    assert (item.status, item.automation) == ("pending", "failed")
    assert db.get(Rental, active_rental["id"]).power == "running"


def test_failed_login_goes_to_operator(
    clients,
    operator,
    server,
    active_rental,
    vps,
    run,
    db,
):
    assert probe(operator, server).status_code == 200
    # The customer removed the platform key.
    vps.client_key = paramiko.ECDSAKey.generate()
    operation = request(clients, active_rental, "restart")
    run()
    item = db.get(OperationRequest, operation)
    assert item.automation == "failed"
    listed = operator.get("/api/operator/operations").json()["items"][0]
    assert listed["automation_note"]
    path = f"/api/rentals/{active_rental['id']}"
    assert "note" not in str(clients["customer"].get(path).json())
    done = operator.post(
        f"/api/operator/operations/{operation}/resolve",
        json={"status": "completed", "result": "Restarted"},
    )
    assert done.status_code == 200


def test_changed_host_key_sends_nothing(
    clients,
    operator,
    server,
    active_rental,
    vps,
    run,
    db,
):
    assert probe(operator, server).status_code == 200
    vps.scripts.clear()
    vps.host_key = paramiko.ECDSAKey.generate()
    operation = request(clients, active_rental, "restart")
    run()
    assert vps.scripts == []
    assert db.get(OperationRequest, operation).automation == "failed"


def test_restart_times_out(
    clients,
    operator,
    server,
    active_rental,
    vps,
    run,
    db,
):
    assert probe(operator, server).status_code == 200
    operation = request(clients, active_rental, "restart")
    run()
    item = db.get(OperationRequest, operation)
    item.started_at = now() - timedelta(minutes=11)
    db.commit()
    run()
    assert item.automation == "failed"
    assert "did not restart" in item.automation_note


def test_unchecked_server_stays_manual(
    clients, server, active_rental, vps, run, db
):
    # Neither the platform key nor the stored password is accepted.
    vps.allow_key = False
    operation = request(clients, active_rental, "restart")
    run()
    item = db.get(OperationRequest, operation)
    assert (item.status, item.automation) == ("pending", None)
    assert vps.scripts == []


def test_expired_rental_is_not_touched(
    clients,
    operator,
    server,
    active_rental,
    vps,
    run,
    db,
):
    assert probe(operator, server).status_code == 200
    vps.scripts.clear()
    request(clients, active_rental, "restart")
    rental = db.get(Rental, active_rental["id"])
    rental.started_at = now() - timedelta(days=31)
    rental.expires_at = now() - timedelta(days=1)
    db.commit()
    run()
    assert vps.scripts == []


# --- system change


def test_system_change_needs_no_operator(
    clients,
    operator,
    server,
    active_rental,
    vps,
    run,
    db,
):
    assert probe(operator, server).status_code == 200
    path = f"/api/rentals/{active_rental['id']}"
    assert clients["customer"].get(path).json()["automated"] is True
    operation = ask(clients["customer"], active_rental).json()["id"]
    run()
    assert clients["customer"].get(path).json()["reinstall"] == "installing"
    vps.install(("debian", "13"))
    run()
    item = db.get(OperationRequest, operation)
    assert (item.status, item.resolved_by) == ("completed", None)
    assert db.get(Server, server.id).state == "assigned"


def test_failed_system_change_is_not_repeated(
    clients,
    operator,
    server,
    active_rental,
    vps,
    run,
    db,
):
    assert probe(operator, server).status_code == 200
    vps.fail_prepare = True
    ask(clients["customer"], active_rental)
    run()
    run()
    assert sum("--ssh-key" in script for script in vps.scripts) == 1
    assert db.get(Server, server.id).state == "assigned"
    listed = operator.get("/api/operator/operations").json()["items"][0]
    assert listed["reinstall"]["status"] == "failed"
