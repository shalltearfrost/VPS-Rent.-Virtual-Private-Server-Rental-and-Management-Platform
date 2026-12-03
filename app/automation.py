"""Background work that replaces routine operator actions.

Orders are allocated from the database alone. Requests of a customer are
executed over SSH, and only on a server whose host key was already checked.
Whatever cannot be done automatically stays pending for an operator.
"""

import logging
import socket
import time
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import OperationRequest, Order, Reinstall, Rental, Server, User
from app.provisioning import remote
from app.provisioning.service import first_contact, request_reinstall
from app.provisioning.ssh import SSHError, connect
from app.security import decrypt_password, now
from app.services import allocate, record

logger = logging.getLogger(__name__)
WORKER_LOCK = 0x76706F70
TIMEOUT = timedelta(minutes=10)
# sshd may close its port some seconds before the machine is really off.
STOP_CHECK_DELAY = timedelta(seconds=45)
# Unsuccessful sign-ins are repeated rarely, not to be banned by the server.
CONTACT_INTERVAL = 600
next_contact: dict[tuple, float] = {}
RESULTS = {
    "start": "The server is running and answers over SSH.",
    "stop": "Stopped automatically over SSH.",
    "restart": "Restarted automatically over SSH.",
}


def allocate_waiting(engine: Engine) -> int:
    """Give paid orders a matching available server, oldest first."""
    with Session(engine) as db:
        waiting = db.scalars(
            select(Order.id)
            .where(Order.status == "awaiting_allocation")
            .order_by(Order.id)
        ).all()
    count = 0
    for order_id in waiting:
        try:
            with Session(engine) as db, db.begin():
                order = db.scalar(
                    select(Order)
                    .where(Order.id == order_id)
                    .with_for_update(skip_locked=True)
                )
                if not order:
                    continue
                server_id = db.scalar(
                    select(Server.id)
                    .where(
                        Server.state == "available",
                        Server.cpu == order.cpu,
                        Server.ram_gb == order.ram_gb,
                        Server.disk_gb == order.disk_gb,
                    )
                    # Servers with a checked SSH connection come first.
                    .order_by(Server.host_key.is_(None), Server.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                if server_id:
                    allocate(db, None, order_id, server_id)
                    count += 1
        except HTTPException as error:
            # For example, the payment needs review.
            logger.info("Order %s stays queued: %s", order_id, error.detail)
    return count


def contact_new_servers(engine: Engine) -> None:
    """Check SSH on servers nobody has checked yet."""
    with Session(engine) as db:
        unknown = db.scalars(
            select(Server)
            .where(
                Server.host_key.is_(None),
                Server.state.in_(("available", "assigned")),
            )
            .order_by(Server.id)
        ).all()
    for server in unknown:
        # A changed endpoint or password is tried at once.
        attempt = (server.id, server.password_ciphertext)
        if time.monotonic() < next_contact.get(attempt, 0):
            continue
        next_contact[attempt] = time.monotonic() + CONTACT_INTERVAL
        target = (str(server.address), server.ssh_port, server.ssh_user)
        if not reachable(*target[:2]):
            continue
        try:
            facts, host_key = first_contact(
                target, decrypt_password(server.password_ciphertext)
            )
        except SSHError as error:
            logger.info("Server %s: %s", server.id, error)
            continue
        with Session(engine) as db, db.begin():
            current = db.get(Server, server.id, with_for_update=True)
            if (
                not current
                or current.host_key
                or current.state not in ("available", "assigned")
                or current.password_ciphertext != server.password_ciphertext
            ):
                continue
            current.host_key = host_key
            current.detected_os = facts.system
            record(
                db,
                None,
                "server_probed",
                "server",
                current.id,
                f"{facts.release_id} {facts.version_id}".strip(),
            )


def reachable(address: str, port: int) -> bool:
    try:
        socket.create_connection((address, port), timeout=3).close()
    except OSError:
        return False
    return True


def actionable(db: Session, operation_id: int):
    """Lock order -> rental -> operation; None when there is nothing to do."""
    operation = db.get(OperationRequest, operation_id)
    rental = db.get(Rental, operation.rental_id)
    order = db.get(Order, rental.order_id, with_for_update=True)
    rental = db.get(
        Rental, rental.id, with_for_update=True, populate_existing=True
    )
    operation = db.get(
        OperationRequest,
        operation_id,
        with_for_update=True,
        populate_existing=True,
    )
    if (
        operation.status != "pending"
        or operation.automation == "failed"
        or rental.status != "active"
        or rental.expires_at <= now()
    ):
        return None
    return operation, rental, db.get(Server, rental.server_id), order


def complete(engine: Engine, operation_id: int) -> None:
    with Session(engine) as db, db.begin():
        found = actionable(db, operation_id)
        if not found:
            return
        operation, rental, _, _ = found
        rental.power = "stopped" if operation.kind == "stop" else "running"
        operation.status = "completed"
        operation.automation = None
        operation.result = RESULTS[operation.kind]
        operation.resolved_at = now()
        record(
            db,
            None,
            "operation_resolved",
            "operation",
            operation.id,
            "completed",
        )


def hand_over(engine: Engine, operation_id: int, reason: str) -> None:
    """Leave the request to an operator."""
    with Session(engine) as db, db.begin():
        found = actionable(db, operation_id)
        if not found:
            return
        operation = found[0]
        operation.automation = "failed"
        operation.automation_note = reason
        record(
            db,
            None,
            "operation_automation_failed",
            "operation",
            operation.id,
            reason[:500],
        )


def change_system(engine: Engine, operation_id: int) -> None:
    try:
        with Session(engine) as db, db.begin():
            found = actionable(db, operation_id)
            if not found:
                return
            operation, rental, server, order = found
            # A failed reinstall is never repeated without an operator.
            if db.scalar(
                select(Reinstall.id).where(
                    Reinstall.operation_id == operation.id
                )
            ):
                return
            request_reinstall(
                db,
                db.get(User, order.customer_id),
                server.id,
                operation.target_os,
                server.name,
                operation,
            )
    except HTTPException as error:
        hand_over(engine, operation_id, str(error.detail))


def send_power_command(
    engine: Engine, operation_id: int, kind: str, target: tuple
) -> None:
    try:
        with connect(*target) as host:
            facts = remote.gather(host)
            if facts.uid != "0":
                raise SSHError("Root access is required")
            # Saved before the command, so a crash never repeats it.
            with Session(engine) as db, db.begin():
                found = actionable(db, operation_id)
                if not found:
                    return
                operation = found[0]
                operation.automation = "running"
                operation.boot_id = facts.boot_id
                operation.started_at = now()
            try:
                host.run(
                    remote.POWEROFF_SCRIPT
                    if kind == "stop"
                    else remote.REBOOT_SCRIPT,
                    15,
                )
            except SSHError:
                # The connection may die first; the next check decides.
                logger.info("Operation %s: connection closed", operation_id)
    except SSHError as error:
        hand_over(engine, operation_id, str(error))


def check_power_command(
    engine: Engine,
    operation_id: int,
    kind: str,
    target: tuple,
    boot_id: str,
    started_at,
) -> None:
    elapsed = now() - started_at
    reason = "The server did not answer in time"
    if kind == "stop":
        reason = "The server is still running"
        if not reachable(target[0], target[1]):
            if elapsed > STOP_CHECK_DELAY:
                complete(engine, operation_id)
            return
    try:
        with connect(*target) as host:
            rebooted = remote.gather(host).boot_id != boot_id
        if rebooted and kind == "restart":
            complete(engine, operation_id)
            return
        if rebooted:
            hand_over(engine, operation_id, "The server started again")
            return
        if kind == "restart":
            reason = "The server did not restart"
    except SSHError as error:
        logger.info("Operation %s: %s", operation_id, error)
    if elapsed > TIMEOUT:
        hand_over(engine, operation_id, reason)


def run_operation(engine: Engine, operation_id: int) -> None:
    with Session(engine) as db, db.begin():
        found = actionable(db, operation_id)
        if not found:
            return
        operation, _, server, _ = found
        # An unknown host key needs an operator to check it first.
        if not server.host_key or server.state != "assigned":
            return
        kind, state = operation.kind, operation.automation
        boot_id, started_at = operation.boot_id, operation.started_at
        target = (
            str(server.address),
            server.ssh_port,
            server.ssh_user,
            server.host_key,
        )
    if kind == "reinstall":
        change_system(engine, operation_id)
    elif kind == "start":
        # A powered-off machine cannot be started over SSH. An operator
        # starts it at the provider; the request completes by itself.
        if reachable(target[0], target[1]):
            try:
                with connect(*target) as host:
                    remote.gather(host)
            except SSHError:
                return
            complete(engine, operation_id)
    elif state == "running":
        check_power_command(
            engine, operation_id, kind, target, boot_id, started_at
        )
    else:
        send_power_command(engine, operation_id, kind, target)


def run_automation_cycle(engine: Engine) -> None:
    settings = get_settings()
    if not settings.automation:
        return
    allocate_waiting(engine)
    if not settings.provision_ssh_key_file:
        return
    with engine.connect().execution_options(
        isolation_level="AUTOCOMMIT"
    ) as lock:
        key = {"key": WORKER_LOCK}
        if not lock.scalar(text("SELECT pg_try_advisory_lock(:key)"), key):
            return
        try:
            contact_new_servers(engine)
            with Session(engine) as db:
                pending = db.scalars(
                    select(OperationRequest.id)
                    .where(OperationRequest.status == "pending")
                    .order_by(OperationRequest.id)
                ).all()
            for operation_id in pending:
                try:
                    run_operation(engine, operation_id)
                except Exception:
                    # One broken request must not block the others.
                    logger.exception("Operation %s failed", operation_id)
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(:key)"), key)
