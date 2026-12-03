"""Operator API for reinstalling servers over SSH."""

from typing import Annotated

import paramiko
from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy import select

from app.models import Reinstall
from app.presenters import operation_view, reinstall_view
from app.provisioning.service import (
    approve_system_change,
    probe,
    request_reinstall,
    request_system_change,
)
from app.provisioning.ssh import SSHError, platform_key, public_line
from app.provisioning.systems import SYSTEMS
from app.schemas import Input
from app.security import CurrentUser, Customer, Db, Operator

router = APIRouter(prefix="/api/operator", tags=["provisioning"])
customer_router = APIRouter(prefix="/api", tags=["provisioning"])


def configured_key() -> paramiko.PKey:
    try:
        key = platform_key()
    except SSHError as error:
        raise HTTPException(503, str(error)) from error
    if key is None:
        raise HTTPException(503, "The platform SSH key is not configured")
    return key


Key = Annotated[paramiko.PKey, Depends(configured_key)]


class ProbeInput(Input):
    # Accept a changed host key, e.g. after a manual reinstall.
    trust_new_host_key: bool = False


class ReinstallInput(Input):
    # A system id, or "current" for the one already installed.
    os: str = Field(default="current", min_length=1, max_length=32)
    confirm_name: str = Field(min_length=1, max_length=40)


class ApprovalInput(Input):
    confirm_name: str = Field(min_length=1, max_length=40)


def system_list() -> list[dict]:
    return [{"id": name, "label": entry[3]} for name, entry in SYSTEMS.items()]


@customer_router.get("/systems")
def available_systems(user: CurrentUser):
    """Systems to choose from, and whether SSH reinstalls are configured."""
    try:
        enabled = platform_key() is not None
    except SSHError:
        enabled = False
    return {"configured": enabled, "systems": system_list()}


@customer_router.post("/rentals/{rental_id}/system-change", status_code=201)
def system_change(
    rental_id: int, data: ReinstallInput, user: Customer, db: Db
):
    """Ask to erase the server and install a system.

    Without SSH access an operator does it at the provider.
    """
    return operation_view(
        request_system_change(db, user, rental_id, data.os, data.confirm_name)
    )


@router.post("/operations/{operation_id}/approve", status_code=202)
def approve(
    operation_id: int, data: ApprovalInput, user: Operator, db: Db, key: Key
):
    """Approve a customer's system change. This erases the disk."""
    return reinstall_view(
        approve_system_change(db, user, operation_id, data.confirm_name)
    )


@router.get("/reinstall/systems")
def systems(user: Operator, key: Key):
    """Installable systems and the public key every VPS must accept."""
    return {
        "public_key": public_line(key),
        "systems": system_list(),
    }


@router.post("/servers/{server_id}/probe")
def probe_server(
    server_id: int, data: ProbeInput, user: Operator, db: Db, key: Key
):
    """Check SSH access and detect the installed OS. Changes nothing there."""
    return probe(db, user, server_id, data.trust_new_host_key)


@router.post("/servers/{server_id}/reinstall", status_code=202)
def reinstall(
    server_id: int, data: ReinstallInput, user: Operator, db: Db, key: Key
):
    """Queue a reinstall. This erases the server's disk."""
    return reinstall_view(
        request_reinstall(db, user, server_id, data.os, data.confirm_name)
    )


@router.get("/servers/{server_id}/reinstalls")
def reinstalls(server_id: int, user: Operator, db: Db):
    jobs = db.scalars(
        select(Reinstall)
        .where(Reinstall.server_id == server_id)
        .order_by(Reinstall.id.desc())
        .limit(50)
    )
    return [reinstall_view(job) for job in jobs]


@router.get("/reinstalls/{job_id}")
def reinstall_details(job_id: int, user: Operator, db: Db):
    job = db.get(Reinstall, job_id)
    if not job:
        raise HTTPException(404, "Reinstall not found")
    return reinstall_view(job)
