"""Tables owned by the service (merchants, API keys, webhooks, idempotency). Separate from the
engine's own ``Base`` so library users never get these tables."""
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ..clock import utcnow


class ServiceBase(DeclarativeBase):
    pass


class Merchant(ServiceBase):
    __tablename__ = "service_merchants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(128), unique=True)    # YOUR id for this merchant
    payout_type: Mapped[str | None] = mapped_column(String(16))                  # till | paybill | None
    payout_number: Mapped[str | None] = mapped_column(String(32))
    fee_fraction: Mapped[float | None] = mapped_column(Float)                     # 0.02 = 2 %; None = engine default
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class ApiKey(ServiceBase):
    """Only a SHA-256 of the key is stored. ``merchant_id`` NULL = admin key."""
    __tablename__ = "service_api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    prefix: Mapped[str] = mapped_column(String(16), unique=True, nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    merchant_id: Mapped[int | None] = mapped_column(ForeignKey("service_merchants.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)


class WebhookEndpoint(ServiceBase):
    __tablename__ = "service_webhook_endpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    merchant_id: Mapped[int | None] = mapped_column(ForeignKey("service_merchants.id"))   # NULL = receives all merchants
    url: Mapped[str] = mapped_column(String(2000), nullable=False)
    secret: Mapped[str] = mapped_column(String(128), nullable=False)
    events: Mapped[str] = mapped_column(Text, nullable=False, default="*")                # "*" or comma-separated types
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WebhookEvent(ServiceBase):
    """Transactional outbox: one row per (endpoint, event type, object). The UNIQUE constraint is what
    makes emitting idempotent, so the worker can safely re-emit anything a crash may have skipped."""
    __tablename__ = "service_webhook_events"
    __table_args__ = (UniqueConstraint("endpoint_id", "event_type", "object_id", name="uq_webhook_event"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    endpoint_id: Mapped[int] = mapped_column(ForeignKey("service_webhook_endpoints.id"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    object_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")   # pending | delivered | dead
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime)


class IdempotencyRecord(ServiceBase):
    __tablename__ = "service_idempotency"
    __table_args__ = (UniqueConstraint("api_key_id", "key", name="uq_idempotency"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    api_key_id: Mapped[int] = mapped_column(Integer, nullable=False)
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status_code: Mapped[int | None] = mapped_column(Integer)      # NULL while the first request is still running
    response: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
