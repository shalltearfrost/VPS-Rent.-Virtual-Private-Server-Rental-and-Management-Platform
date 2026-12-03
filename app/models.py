from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def reference(table: str, *, index: bool = True):
    # index=False when a composite index already starts with this column.
    return mapped_column(
        ForeignKey(f"{table}.id", ondelete="RESTRICT"), index=index
    )


class Record:
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)


class Timestamped:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class User(Record, Timestamped, Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('customer', 'operator', 'support', 'manager')",
            name="user_role",
        ),
        CheckConstraint("email = lower(email)", name="email_lowercase"),
        # Every account must have at least one way to sign in.
        CheckConstraint(
            "password_hash IS NOT NULL OR google_sub IS NOT NULL",
            name="user_has_credential",
        ),
    )

    email: Mapped[str] = mapped_column(String(254), unique=True)
    # NULL for accounts created through Google sign-in.
    password_hash: Mapped[str | None] = mapped_column(Text)
    # Google's stable account id ("sub" claim); NULL until linked.
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    role: Mapped[str] = mapped_column(String(16), default="customer")


class LoginSession(Record, Base):
    __tablename__ = "sessions"

    authenticated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True
    )


class Plan(Record, Timestamped, Base):
    __tablename__ = "plans"
    __table_args__ = (
        CheckConstraint(
            "cpu > 0 AND ram_gb > 0 AND disk_gb > 0",
            name="plan_resources_positive",
        ),
        CheckConstraint(
            "monthly_cents > 0 AND annual_cents > 0",
            name="plan_prices_positive",
        ),
    )

    name: Mapped[str] = mapped_column(String(40), unique=True)
    description: Mapped[str] = mapped_column(String(160))
    cpu: Mapped[int] = mapped_column(Integer)
    ram_gb: Mapped[int] = mapped_column(Integer)
    disk_gb: Mapped[int] = mapped_column(Integer)
    monthly_cents: Mapped[int] = mapped_column(Integer)
    annual_cents: Mapped[int] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class Order(Record, Timestamped, Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("term IN ('monthly', 'annual')", name="order_term"),
        CheckConstraint(
            "status IN ('awaiting_payment', 'awaiting_allocation', "
            "'active', 'expired')",
            name="order_status",
        ),
        CheckConstraint(
            "cpu > 0 AND ram_gb > 0 AND disk_gb > 0 "
            "AND price_cents > 0 AND renewal_cents > 0",
            name="order_snapshot_positive",
        ),
        Index("ix_orders_customer_created", "customer_id", "created_at"),
        Index("ix_orders_queue", "status", "created_at"),
    )

    customer_id: Mapped[int] = reference("users", index=False)
    plan_id: Mapped[int] = reference("plans")
    plan_name: Mapped[str] = mapped_column(String(40))
    cpu: Mapped[int] = mapped_column(Integer)
    ram_gb: Mapped[int] = mapped_column(Integer)
    disk_gb: Mapped[int] = mapped_column(Integer)
    price_cents: Mapped[int] = mapped_column(Integer)
    renewal_cents: Mapped[int] = mapped_column(Integer)
    term: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24), default="awaiting_payment")


class Server(Record, Timestamped, Base):
    __tablename__ = "servers"
    __table_args__ = (
        CheckConstraint(
            "cpu > 0 AND ram_gb > 0 AND disk_gb > 0",
            name="server_resources_positive",
        ),
        CheckConstraint(
            "state IN ('available', 'assigned', 'suspended', 'preparing', "
            "'retired')",
            name="server_state",
        ),
        CheckConstraint(
            "ssh_port BETWEEN 1 AND 65535", name="server_ssh_port"
        ),
        UniqueConstraint("address", "ssh_port", name="uq_server_ssh_endpoint"),
        Index("ix_servers_available", "state", "cpu", "ram_gb", "disk_gb"),
    )

    name: Mapped[str] = mapped_column(String(40), unique=True)
    address: Mapped[str] = mapped_column(INET)
    cpu: Mapped[int] = mapped_column(Integer)
    ram_gb: Mapped[int] = mapped_column(Integer)
    disk_gb: Mapped[int] = mapped_column(Integer)
    ssh_user: Mapped[str] = mapped_column(String(32))
    password_ciphertext: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(16), default="available")
    ssh_port: Mapped[int] = mapped_column(
        Integer, default=22, server_default="22"
    )
    # Remembered on the first connection; NULL while it is unknown.
    host_key: Mapped[str | None] = mapped_column(Text)
    detected_os: Mapped[str | None] = mapped_column(String(32))


class Reinstall(Record, Timestamped, Base):
    __tablename__ = "reinstalls"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'preparing', 'installing', "
            "'succeeded', 'failed')",
            name="reinstall_status",
        ),
        CheckConstraint(
            "(status IN ('succeeded', 'failed')) = (finished_at IS NOT NULL)",
            name="reinstall_finished",
        ),
        Index(
            "uq_active_reinstall",
            "server_id",
            unique=True,
            postgresql_where=text(
                "status IN ('queued', 'preparing', 'installing')"
            ),
        ),
    )

    server_id: Mapped[int] = reference("servers")
    requested_by: Mapped[int] = reference("users")
    # Set when a customer's request was approved.
    operation_id: Mapped[int | None] = reference("operation_requests")
    target_os: Mapped[str] = mapped_column(String(32))
    previous_state: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="queued")
    # Kernel boot id of the old system, to notice the reboot.
    boot_id: Mapped[str | None] = mapped_column(String(64))
    installing_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    error: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class Rental(Record, Base):
    __tablename__ = "rentals"
    __table_args__ = (
        CheckConstraint("expires_at > started_at", name="rental_period"),
        CheckConstraint(
            "status IN ('active', 'suspension_pending', 'suspended', 'ended')",
            name="rental_status",
        ),
        CheckConstraint(
            "power IN ('running', 'stopped')", name="rental_power"
        ),
        Index(
            "uq_rental_held_server",
            "server_id",
            unique=True,
            postgresql_where=text("status <> 'ended'"),
        ),
        Index("ix_rentals_expiry", "status", "expires_at"),
    )

    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), unique=True
    )
    server_id: Mapped[int] = reference("servers")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24), default="active")
    power: Mapped[str] = mapped_column(String(16), default="running")
    # Saved card charged automatically before expiry; NULL disables it.
    auto_renew_card_id: Mapped[int | None] = reference("payment_cards")


class PaymentCard(Record, Timestamped, Base):
    __tablename__ = "payment_cards"
    __table_args__ = (
        Index(
            "uq_active_card_token",
            "token_hash",
            unique=True,
            postgresql_where=text("removed_at IS NULL"),
        ),
    )

    customer_id: Mapped[int] = reference("users")
    # Monobank card token: encrypted at rest, hashed for lookups.
    token_ciphertext: Mapped[str] = mapped_column(Text)
    token_hash: Mapped[str] = mapped_column(String(64))
    masked_pan: Mapped[str] = mapped_column(String(32))
    removed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class Invoice(Record, Timestamped, Base):
    __tablename__ = "invoices"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="invoice_amount"),
        CheckConstraint("currency = 'EUR'", name="invoice_currency"),
        CheckConstraint("status IN ('unpaid', 'paid')", name="invoice_status"),
        CheckConstraint(
            "(kind = 'initial' AND rental_id IS NULL) OR "
            "(kind = 'renewal' AND rental_id IS NOT NULL)",
            name="invoice_kind",
        ),
        CheckConstraint(
            "(status = 'paid') = (paid_at IS NOT NULL)",
            name="invoice_paid_at",
        ),
        Index(
            "uq_initial_invoice",
            "order_id",
            unique=True,
            postgresql_where=text("kind = 'initial'"),
        ),
        Index(
            "uq_open_renewal",
            "rental_id",
            unique=True,
            postgresql_where=text("kind = 'renewal' AND status = 'unpaid'"),
        ),
    )

    order_id: Mapped[int] = reference("orders")
    rental_id: Mapped[int | None] = reference("rentals")
    kind: Mapped[str] = mapped_column(String(16))
    amount_cents: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="EUR")
    status: Mapped[str] = mapped_column(String(16), default="unpaid")
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Payment(Record, Timestamped, Base):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint(
            "status IN ('reserved', 'uncertain', 'pending', "
            "'refund_pending', 'succeeded', 'failed', 'refunded')",
            name="payment_status",
        ),
        CheckConstraint(
            "provider IN ('test', 'monobank')", name="payment_provider"
        ),
        CheckConstraint(
            "initiated_by IN ('customer', 'auto')", name="payment_initiator"
        ),
        CheckConstraint(
            "provider = 'test' OR provider_invoice_id IS NOT NULL "
            "OR status IN ('reserved', 'uncertain', 'failed')",
            name="payment_provider_details",
        ),
        CheckConstraint(
            "(charge_amount IS NULL AND charge_currency IS NULL) OR "
            "(charge_amount > 0 AND charge_amount IS NOT NULL AND "
            "charge_currency IN ('EUR', 'USD', 'UAH') "
            "AND charge_currency IS NOT NULL)",
            name="payment_charge_quote",
        ),
        Index(
            "uq_successful_payment",
            "invoice_id",
            unique=True,
            postgresql_where=text("status = 'succeeded'"),
        ),
        Index(
            "uq_pending_payment",
            "invoice_id",
            unique=True,
            postgresql_where=text(
                "status IN ('reserved', 'uncertain', 'pending', "
                "'refund_pending')"
            ),
        ),
        Index("ix_payments_status", "status", "updated_at"),
    )

    invoice_id: Mapped[int] = reference("invoices")
    customer_id: Mapped[int] = reference("users")
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    provider: Mapped[str] = mapped_column(String(16), default="monobank")
    initiated_by: Mapped[str] = mapped_column(String(16), default="customer")
    provider_invoice_id: Mapped[str | None] = mapped_column(
        String(64), unique=True
    )
    page_url: Mapped[str | None] = mapped_column(Text)
    save_card: Mapped[bool] = mapped_column(Boolean, default=False)
    card_id: Mapped[int | None] = reference("payment_cards")
    failure_reason: Mapped[str | None] = mapped_column(Text)
    reference: Mapped[str | None] = mapped_column(String(64), unique=True)
    charge_amount: Mapped[int | None] = mapped_column(BigInteger)
    charge_currency: Mapped[str | None] = mapped_column(String(3))
    review_required: Mapped[bool] = mapped_column(Boolean, default=False)
    refund_reference: Mapped[str | None] = mapped_column(
        String(64), unique=True
    )
    refund_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    provider_modified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class OperationRequest(Record, Timestamped, Base):
    __tablename__ = "operation_requests"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('start', 'stop', 'restart', 'reinstall')",
            name="operation_kind",
        ),
        CheckConstraint(
            "(kind = 'reinstall') = (target_os IS NOT NULL)",
            name="operation_target_os",
        ),
        CheckConstraint(
            "automation IN ('running', 'failed')",
            name="operation_automation",
        ),
        CheckConstraint(
            "status IN ('pending', 'completed', 'rejected')",
            name="operation_status",
        ),
        CheckConstraint(
            "(status = 'pending' AND resolved_by IS NULL "
            "AND resolved_at IS NULL AND result IS NULL) OR "
            # A request completed by the system has no resolver.
            "(status <> 'pending' "
            "AND resolved_at IS NOT NULL AND length(trim(result)) > 0 "
            "AND result IS NOT NULL)",
            name="operation_resolution",
        ),
        Index(
            "uq_pending_operation",
            "rental_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_operations_pending",
            "created_at",
            "id",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_operations_resolved",
            "resolved_at",
            "id",
            postgresql_where=text("status <> 'pending'"),
        ),
    )

    rental_id: Mapped[int] = reference("rentals")
    requested_by: Mapped[int] = reference("users")
    kind: Mapped[str] = mapped_column(String(16))
    # The system a customer asked for; only for kind "reinstall".
    target_os: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    result: Mapped[str | None] = mapped_column(Text)
    resolved_by: Mapped[int | None] = reference("users")
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # NULL: not tried. "failed" leaves the request to an operator.
    automation: Mapped[str | None] = mapped_column(String(16))
    automation_note: Mapped[str | None] = mapped_column(Text)
    boot_id: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class Ticket(Record, Timestamped, Base):
    __tablename__ = "tickets"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'in_progress', 'closed')",
            name="ticket_status",
        ),
        # Lists are sorted by latest message; B-trees also scan backwards.
        Index(
            "ix_tickets_customer_recent",
            "customer_id",
            "last_message_at",
            "id",
        ),
        Index("ix_tickets_status_recent", "status", "last_message_at", "id"),
        Index("ix_tickets_recent", "last_message_at", "id"),
        Index(
            "ix_tickets_awaiting",
            "last_message_at",
            "id",
            postgresql_where=text("awaiting_support AND status <> 'closed'"),
        ),
    )

    customer_id: Mapped[int] = reference("users", index=False)
    rental_id: Mapped[int | None] = reference("rentals")
    subject: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(16), default="open")
    # Denormalized from the newest message so lists sort through an index.
    last_message_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # The customer wrote last; unless closed, the ticket waits for support.
    awaiting_support: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true")
    )


class TicketMessage(Record, Timestamped, Base):
    __tablename__ = "ticket_messages"
    __table_args__ = (
        CheckConstraint("length(trim(body)) > 0", name="message_body"),
        Index("ix_messages_thread", "ticket_id", "created_at", "id"),
    )

    # ix_messages_thread already starts with ticket_id.
    ticket_id: Mapped[int] = reference("tickets", index=False)
    author_id: Mapped[int] = reference("users")
    body: Mapped[str] = mapped_column(Text)


class Activity(Record, Timestamped, Base):
    __tablename__ = "activity"
    __table_args__ = (
        # Wide filters (several entity types) walk back in time and stop
        # after one page; narrow ones use the entity-first indexes.
        Index("ix_activity_time", "created_at", "id"),
        Index("ix_activity_scope", "entity_type", "created_at", "id"),
        Index(
            "ix_activity_action", "entity_type", "action", "created_at", "id"
        ),
    )

    actor_id: Mapped[int | None] = reference("users")
    action: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(32))
    entity_id: Mapped[int] = mapped_column(BigInteger)
    result: Mapped[str] = mapped_column(Text)


class MonobankCheckout(Record, Timestamped, Base):
    __tablename__ = "monobank_checkouts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('created', 'processing', 'hold', 'success', "
            "'failure', 'expired', 'reversed')",
            name="monobank_checkout_status",
        ),
        CheckConstraint(
            "(amount_kopecks IS NULL AND eur_uah_rate IS NULL) OR "
            "(amount_kopecks IS NOT NULL AND amount_kopecks > 0 "
            "AND eur_uah_rate IS NOT NULL AND eur_uah_rate > 0)",
            name="monobank_checkout_quote",
        ),
        Index(
            "uq_monobank_pending_invoice",
            "invoice_id",
            unique=True,
            postgresql_where=text(
                "status IN ('created', 'processing', 'hold')"
            ),
        ),
    )

    invoice_id: Mapped[int] = reference("invoices")
    payment_id: Mapped[int | None] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), unique=True
    )
    reference: Mapped[str] = mapped_column(String(64), unique=True)
    provider_invoice_id: Mapped[str] = mapped_column(String(64), unique=True)
    payment_url: Mapped[str] = mapped_column(Text)
    amount_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    eur_uah_rate: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    status: Mapped[str] = mapped_column(String(16), default="created")
    modified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    review_required: Mapped[bool] = mapped_column(Boolean, default=False)
