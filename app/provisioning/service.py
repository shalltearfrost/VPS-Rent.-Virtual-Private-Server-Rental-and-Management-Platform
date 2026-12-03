"""Reinstall jobs: request, background execution and final state."""

import logging
import secrets
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import (
    OperationRequest,
    Order,
    Reinstall,
    Rental,
    Server,
    User,
)
from app.provisioning import remote
from app.provisioning.ssh import (
    SSHError,
    connect,
    fingerprint,
    install_key,
    platform_key,
    public_line,
)
from app.provisioning.systems import SYSTEMS
from app.security import decrypt_password, encrypt_password, now
from app.services import (
    owned_rental,
    record,
    request_operation,
    require_active,
)

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "preparing", "installing")
# Never a server in use by a customer.
REINSTALLABLE = {"available", "suspended", "preparing"}
WORKER_LOCK = 0x76707372
PREPARE_TIMEOUT = 900


def active_job(db: Session, server_id: int) -> Reinstall | None:
    return db.scalar(
        select(Reinstall).where(
            Reinstall.server_id == server_id, Reinstall.status.in_(ACTIVE)
        )
    )


def latest_jobs(db: Session, server_ids: list[int]) -> dict:
    """The newest job of each server, in one query."""
    jobs = db.scalars(
        select(Reinstall)
        .distinct(Reinstall.server_id)
        .where(Reinstall.server_id.in_(server_ids))
        .order_by(Reinstall.server_id, Reinstall.id.desc())
    )
    return {job.server_id: job for job in jobs}


def locked_server(db: Session, server_id: int) -> Server:
    server = db.scalar(
        select(Server)
        .where(Server.id == server_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not server or server.state == "retired":
        raise HTTPException(404, "Server not found")
    return server


def first_contact(target: tuple, password: str):
    """Sign in to a server whose host key is not known yet.

    The platform key is tried first. A server that does not accept it gets
    it through the password stored for that server.
    """
    try:
        host = connect(*target, None)
    except SSHError:
        host = connect(*target, install_key(*target, password))
    with host:
        return remote.gather(host), host.host_key


def probe(db: Session, user: User, server_id: int, trust: bool) -> dict:
    """Sign in with the SSH key, remember the host key and current OS."""
    server = db.get(Server, server_id)
    if not server:
        raise HTTPException(404, "Server not found")
    if active_job(db, server_id):
        raise HTTPException(409, "The server is being reinstalled")
    expected = None if trust else server.host_key
    try:
        target = (str(server.address), server.ssh_port, server.ssh_user)
        if expected is None:
            facts, host_key = first_contact(
                target, decrypt_password(server.password_ciphertext)
            )
        else:
            with connect(*target, expected) as host:
                facts = remote.gather(host)
                host_key = host.host_key
    except SSHError as error:
        raise HTTPException(502, str(error)) from error
    server = locked_server(db, server_id)
    if active_job(db, server_id):
        raise HTTPException(409, "The server is being reinstalled")
    server.host_key = host_key
    server.detected_os = facts.system
    release = f"{facts.release_id} {facts.version_id}".strip()
    record(db, user, "server_probed", "server", server.id, release)
    return {
        "host_key": fingerprint(host_key),
        "os": release,
        "detected_os": facts.system,
        "arch": facts.arch,
        "reinstallable": facts.problem is None,
        "problem": facts.problem,
    }


def confirmed(server: Server, name: str) -> None:
    if name != server.name:
        raise HTTPException(
            422, "Type the server name to confirm erasing its disk"
        )


def resolve_system(server: Server, system: str) -> str:
    if system == "current":
        system = server.detected_os
        if not system:
            raise HTTPException(
                409, "The current OS cannot be reinstalled; choose another"
            )
    if system not in SYSTEMS:
        raise HTTPException(422, "Unknown operating system")
    return system


def request_system_change(
    db: Session, user: User, rental_id: int, system: str, confirm_name: str
) -> OperationRequest:
    """A customer's request; nothing happens until an operator approves."""
    rental, _ = owned_rental(db, rental_id, user, lock=True)
    server = db.get(Server, rental.server_id)
    confirmed(server, confirm_name)
    return request_operation(
        db, user, rental_id, "reinstall", resolve_system(server, system)
    )


def approve_system_change(
    db: Session, user: User, operation_id: int, confirm_name: str
) -> Reinstall:
    operation = db.get(OperationRequest, operation_id)
    if not operation:
        raise HTTPException(404, "Operation not found")
    rental, _ = owned_rental(db, operation.rental_id, user, lock=True)
    operation = db.scalar(
        select(OperationRequest)
        .where(OperationRequest.id == operation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if operation.kind != "reinstall" or operation.status != "pending":
        raise HTTPException(409, "This is not a pending system change")
    require_active(rental)
    return request_reinstall(
        db,
        user,
        rental.server_id,
        operation.target_os,
        confirm_name,
        operation,
    )


def request_reinstall(
    db: Session,
    user: User,
    server_id: int,
    system: str,
    confirm_name: str,
    operation: OperationRequest | None = None,
) -> Reinstall:
    server = locked_server(db, server_id)
    if active_job(db, server_id):
        raise HTTPException(409, "The server is already being reinstalled")
    # A rented server is erased only at its customer's request.
    if operation is None and (
        server.state not in REINSTALLABLE
        or db.scalar(
            select(Rental.id).where(
                Rental.server_id == server.id,
                Rental.status.in_(("active", "suspension_pending")),
            )
        )
    ):
        raise HTTPException(409, "The server is in use by a customer")
    confirmed(server, confirm_name)
    if not server.host_key:
        raise HTTPException(409, "Check the SSH connection first")
    system = resolve_system(server, system)
    job = Reinstall(
        operation_id=operation.id if operation else None,
        server_id=server.id,
        requested_by=user.id,
        target_os=system,
        previous_state=server.state,
    )
    server.state = "preparing"
    db.add(job)
    db.flush()
    record(
        db,
        user,
        "reinstall_requested",
        "server",
        server.id,
        SYSTEMS[system][3],
    )
    return job


def finish(
    db: Session, job_id: int, error: str | None, restore: bool = False
) -> None:
    """Close a job. `restore` means the old system was left untouched."""
    job = db.get(Reinstall, job_id, with_for_update=True)
    server = locked_server(db, job.server_id)
    job.status = "failed" if error else "succeeded"
    job.error = error
    job.finished_at = now()
    if restore:
        server.state = job.previous_state
    record(
        db,
        db.get(User, job.requested_by),
        "reinstall_failed" if error else "reinstalled",
        "server",
        server.id,
        error or SYSTEMS[job.target_os][3],
    )


def complete(
    db: Session, job_id: int, host_key: str, system: str, password: str
) -> None:
    job = db.get(Reinstall, job_id)
    # Lock order is order -> rental -> server, as everywhere else.
    held = db.execute(
        select(Rental.id, Rental.order_id).where(
            Rental.server_id == job.server_id, Rental.status != "ended"
        )
    ).first()
    state = "available"
    if held:
        db.get(Order, held.order_id, with_for_update=True)
        rental = db.get(Rental, held.id, with_for_update=True)
        if rental.status == "suspended":
            rental.status = "ended"
        else:
            state = "assigned"
            rental.power = "running"
    if job.operation_id:
        operation = db.get(
            OperationRequest, job.operation_id, with_for_update=True
        )
        requester = db.get(User, job.requested_by)
        if operation.status == "pending":
            operation.status = "completed"
            operation.result = f"{SYSTEMS[system][3]} installed."
            # Requested by the customer: the system did it.
            if requester.role != "customer":
                operation.resolved_by = requester.id
            operation.resolved_at = now()
    server = locked_server(db, job.server_id)
    server.password_ciphertext = encrypt_password(password)
    server.host_key = host_key
    server.detected_os = system
    server.state = state
    # locked_server() re-reads the row, so it must be written first.
    db.flush()
    finish(db, job_id, None)


def prepare_job(engine: Engine, job_id: int) -> None:
    """Upload and arm the installer, then reboot into it."""
    with Session(engine) as db, db.begin():
        job = db.get(Reinstall, job_id, with_for_update=True)
        job.status = "preparing"
        server = db.get(Server, job.server_id)
        target = (
            str(server.address),
            server.ssh_port,
            server.ssh_user,
            server.host_key,
        )
        server_id, system = server.id, job.target_os
    try:
        key = public_line(platform_key())
        content = remote.installer()
        with connect(*target) as host:
            facts = remote.gather(host)
            if facts.problem:
                raise SSHError(facts.problem)
            try:
                host.run(remote.upload_script(content), 120)
                host.run(
                    remote.prepare_script(
                        system, key, facts.ssh_port, facts.arch
                    ),
                    PREPARE_TIMEOUT,
                )
            except SSHError as error:
                undo(engine, job_id, target, str(error))
                return
            # From here the disk may be erased: save that before rebooting,
            # so a crash of this process cannot lose the job.
            with Session(engine) as db, db.begin():
                job = db.get(Reinstall, job_id, with_for_update=True)
                server = locked_server(db, server_id)
                job.status = "installing"
                job.boot_id = facts.boot_id
                job.installing_at = now()
                server.ssh_user = "root"
                server.host_key = None
                server.detected_os = None
            try:
                host.run(remote.REBOOT_SCRIPT, 15)
            except SSHError:
                # The connection may die first; poll_job finds the outcome.
                logger.info("Reinstall %s: rebooting", job_id)
    except (SSHError, remote.InstallerError) as error:
        with Session(engine) as db, db.begin():
            finish(db, job_id, str(error), restore=True)


def undo(engine: Engine, job_id: int, target: tuple, error: str) -> None:
    """Disarm the installer after a failure that came before the reboot."""
    restored = True
    try:
        # The old connection may be the thing that broke.
        with connect(*target) as host:
            host.run(remote.RESET_SCRIPT, 120)
    except SSHError:
        restored = False
        error += (
            "\nThe installer could not be removed: "
            "do not reboot the server before checking it."
        )
    with Session(engine) as db, db.begin():
        finish(db, job_id, error, restore=restored)


def poll_job(engine: Engine, job_id: int) -> None:
    """Look whether the new system is up and hand it over when it is."""
    with Session(engine) as db:
        job = db.get(Reinstall, job_id)
        server = db.get(Server, job.server_id)
        # The new system has a new host key, which nobody knows yet.
        target = (str(server.address), server.ssh_port, "root", None)
        system, boot_id = job.target_os, job.boot_id
        limit = timedelta(minutes=get_settings().reinstall_timeout_minutes)
        expired = now() > job.installing_at + limit
    try:
        with connect(*target) as host:
            facts = remote.gather(host)
            rebooted = facts.boot_id != boot_id
            if rebooted and facts.marker:
                with Session(engine) as db, db.begin():
                    finish(
                        db,
                        job_id,
                        "The server rebooted into its old system: "
                        "the installer did not start",
                    )
                return
            if rebooted and facts.on_disk and facts.system == system:
                password = secrets.token_urlsafe(18)
                host.run(remote.finish_script(password))
                with Session(engine) as db, db.begin():
                    complete(db, job_id, host.host_key, system, password)
                return
            reason = (
                f"Still running {facts.release_id} {facts.version_id} "
                f"on {facts.root_fs}"
            )
    except SSHError as error:
        reason = str(error)
    logger.info("Reinstall %s: %s", job_id, reason)
    if expired:
        with Session(engine) as db, db.begin():
            finish(db, job_id, f"Installation timed out. {reason}")


def run_job(engine: Engine, job_id: int, status: str) -> None:
    if status == "queued":
        prepare_job(engine, job_id)
    elif status == "installing":
        poll_job(engine, job_id)
    else:
        # The caller holds the worker lock, so whoever prepared it is gone.
        with Session(engine) as db, db.begin():
            finish(
                db,
                job_id,
                "Interrupted while preparing. Do not reboot the server; "
                "start the reinstall again.",
            )


def run_reinstall_cycle(engine: Engine) -> None:
    # One worker at a time, even with several application processes.
    with engine.connect().execution_options(
        isolation_level="AUTOCOMMIT"
    ) as lock:
        key = {"key": WORKER_LOCK}
        if not lock.scalar(text("SELECT pg_try_advisory_lock(:key)"), key):
            return
        try:
            with Session(engine) as db:
                jobs = db.execute(
                    select(Reinstall.id, Reinstall.status)
                    .where(Reinstall.status.in_(ACTIVE))
                    .order_by(Reinstall.id)
                ).all()
            for job_id, status in jobs:
                try:
                    run_job(engine, job_id, status)
                except Exception:
                    # One broken job must not block the others.
                    logger.exception("Reinstall %s failed", job_id)
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(:key)"), key)
