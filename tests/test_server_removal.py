from datetime import timedelta

from app.models import Reinstall, Rental, Server
from app.security import now
from tests.conftest import PASSWORD


def remove(client, server_id):
    return client.delete(f"/api/operator/servers/{server_id}")


def names(operator):
    return [
        item["name"]
        for item in operator.get("/api/operator/servers").json()["items"]
    ]


def test_never_rented_server_is_deleted(clients, inventory, accounts, db):
    server_id = inventory[1].id
    db.add(
        Reinstall(
            server_id=server_id,
            requested_by=accounts["operator"].id,
            target_os="debian-13",
            previous_state="available",
            status="failed",
            finished_at=now(),
        )
    )
    db.commit()
    assert remove(clients["operator"], server_id).status_code == 204
    db.expire_all()
    assert db.query(Server).count() == 0
    assert remove(clients["operator"], server_id).status_code == 404


def test_rented_server_cannot_be_deleted(clients, active_rental, db):
    server = db.query(Server).one()
    assert remove(clients["operator"], server.id).status_code == 409
    db.get(Rental, active_rental["id"]).status = "suspended"
    db.commit()
    assert remove(clients["operator"], server.id).status_code == 409


def test_server_being_reinstalled_cannot_be_deleted(
    clients, inventory, accounts, db
):
    server = inventory[1]
    db.add(
        Reinstall(
            server_id=server.id,
            requested_by=accounts["operator"].id,
            target_os="debian-13",
            previous_state="available",
        )
    )
    db.commit()
    assert remove(clients["operator"], server.id).status_code == 409


def test_past_rentals_are_kept(clients, active_rental, db):
    operator, customer = clients["operator"], clients["customer"]
    rental = db.get(Rental, active_rental["id"])
    server = db.query(Server).one()
    rental.started_at = now() - timedelta(days=31)
    rental.expires_at = now() - timedelta(days=1)
    rental.status = "ended"
    server.state = "available"
    db.commit()
    assert remove(operator, server.id).status_code == 204
    assert names(operator) == []
    assert operator.get("/api/counts").json()["pool"]["all"] == 0
    path = f"/api/operator/servers/{server.id}"
    assert operator.get(path).status_code == 404
    assert remove(operator, server.id).status_code == 404
    rentals = customer.get("/api/rentals")
    assert rentals.status_code == 200
    assert len(rentals.json()) == 1

    # The same address can be added again, with the same name.
    added = operator.post(
        "/api/operator/servers",
        json={
            "name": "VPS-001",
            "address": "192.0.2.1",
            "cpu": 2,
            "ram_gb": 4,
            "disk_gb": 50,
            "ssh_user": "root",
            "password": PASSWORD,
        },
    )
    assert added.status_code == 201, added.text
    assert added.json()["id"] == server.id
    assert names(operator) == ["VPS-001"]


def test_only_operators_delete_servers(clients, inventory):
    for role in ("customer", "support", "manager"):
        assert remove(clients[role], inventory[1].id).status_code == 403


def test_other_port_does_not_restore_a_removed_server(
    clients, active_rental, db
):
    operator = clients["operator"]
    rental = db.get(Rental, active_rental["id"])
    rental.status = "ended"
    server = db.query(Server).one()
    server.state = "available"
    db.commit()
    assert remove(operator, server.id).status_code == 204
    added = operator.post(
        "/api/operator/servers",
        json={
            "name": "Second",
            "address": "192.0.2.1",
            "ssh_port": 2222,
            "cpu": 1,
            "ram_gb": 2,
            "disk_gb": 25,
            "ssh_user": "root",
            "password": PASSWORD,
        },
    )
    assert added.status_code == 201, added.text
    assert added.json()["id"] != server.id
