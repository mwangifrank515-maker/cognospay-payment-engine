"""The HTTP API. Run with ``cognospay-engine service serve``; interactive docs at ``/docs``.

Auth: ``Authorization: Bearer cpk_...`` (or ``X-API-Key``). A MERCHANT key can only see and act on
its own merchant. An ADMIN key manages merchants, keys and payouts and can act for any merchant (it
must then pass ``merchant_id``).
"""
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from ..clock import utcnow
from ..contrib.fastapi import create_callback_router, register_error_handlers
from ..errors import EngineError, PaymentNotFound, StkUnconfirmed
from ..models import B2CPayout, Base, Payment, Reversal
from .core import build_engine
from .models import ApiKey, IdempotencyRecord, Merchant, ServiceBase, WebhookEndpoint, WebhookEvent
from .security import generate_api_key, generate_webhook_secret, key_matches, key_prefix, validate_webhook_url
from .serializers import b2c_json, endpoint_json, event_json, merchant_json, payment_json, reversal_json
from .settings import ServiceSettings
from .webhooks import EVENT_TYPES

logger = logging.getLogger("cognospay_engine.service")
KES_MAX = 250_000        # M-Pesa's per-transaction ceiling


# ── request bodies ───────────────────────────────────────────────────────────
class MerchantIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    external_id: str | None = Field(None, max_length=128, description="Your own id for this merchant")
    payout_type: Literal["till", "paybill"] | None = None
    payout_number: str | None = Field(None, pattern=r"^\d{4,12}$")
    fee_fraction: float | None = Field(None, ge=0, le=0.5, description="0.02 = keep 2 % of each payment")


class MerchantPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    payout_type: Literal["till", "paybill"] | None = None
    payout_number: str | None = Field(None, pattern=r"^\d{4,12}$")
    fee_fraction: float | None = Field(None, ge=0, le=0.5)
    active: bool | None = None


class ApiKeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    merchant_id: int | None = Field(None, description="Omit for an ADMIN key")


class WebhookIn(BaseModel):
    url: str = Field(max_length=2000)
    events: list[str] = Field(default_factory=lambda: ["*"], description=f"'*' or any of {', '.join(EVENT_TYPES)}")
    merchant_id: int | None = Field(None, description="Admin keys only: NULL receives events for every merchant")


class PaymentIn(BaseModel):
    merchant_id: int | None = Field(None, description="Required for admin keys; ignored/checked for merchant keys")
    phone: str = Field(max_length=20, description="Kenyan mobile: 0712345678, 254712345678, +254712345678")
    amount: int = Field(gt=0, le=KES_MAX, description="Whole shillings")
    reference: str | None = Field(None, max_length=64, description="Your order/invoice id, returned in webhooks")


class LinkIn(BaseModel):
    merchant_id: int | None = None
    amount: int | None = Field(None, gt=0, le=KES_MAX, description="Omit to let the payer enter the amount")
    phone: str | None = Field(None, description="Pin the link to one phone (enables auto-charge)")
    description: str | None = Field(None, max_length=200)
    max_uses: int = Field(1, ge=1, le=1000)
    expires_in_hours: int = Field(24, ge=1, le=24 * 90)


class PayLinkIn(BaseModel):
    phone: str
    amount: int | None = Field(None, gt=0, le=KES_MAX)


class PayoutIn(BaseModel):
    merchant_id: int | None = None
    phone: str
    amount: int = Field(gt=0, le=KES_MAX)
    idempotency_key: str | None = Field(None, max_length=128, description="Or send the Idempotency-Key header")
    remarks: str = Field("Payout", max_length=100)
    command_id: Literal["BusinessPayment", "SalaryPayment", "PromotionPayment"] = "BusinessPayment"


class ReverseIn(BaseModel):
    reason: str | None = Field(None, max_length=100)


class RetryPayoutIn(BaseModel):
    allow_ambiguous: bool = Field(False, description="ONLY after confirming in the Safaricom portal that no money moved")


# ── auth ─────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Principal:
    api_key_id: int
    name: str
    merchant_id: int | None

    @property
    def is_admin(self) -> bool:
        return self.merchant_id is None


def create_app(settings: ServiceSettings | None = None, *, engine=None, session_factory=None, http=None) -> FastAPI:
    """``engine``/``session_factory``/``http`` are injectable for tests; production builds them from env."""
    settings = settings or ServiceSettings.from_env()
    if session_factory is None:
        kw = {"connect_args": {"check_same_thread": False}, "poolclass": StaticPool} if settings.database_url.endswith(":memory:") else \
             ({"connect_args": {"check_same_thread": False}} if settings.database_url.startswith("sqlite") else {"pool_pre_ping": True})
        db_engine = create_engine(settings.database_url, **kw)
        session_factory = sessionmaker(bind=db_engine)
    if engine is None:
        engine = build_engine(settings, session_factory)

    app = FastAPI(title="CognosPay Engine API", version="0.2.0",
                  description="M-Pesa collection, payouts, refunds and webhooks as an HTTP service.")
    app.state.engine, app.state.settings, app.state.session_factory = engine, settings, session_factory

    def get_db():
        with session_factory() as s:
            yield s

    def principal(request: Request, session=Depends(get_db)) -> Principal:
        raw = request.headers.get("x-api-key") or ""
        auth = request.headers.get("authorization") or ""
        if not raw and auth.lower().startswith("bearer "):
            raw = auth[7:].strip()
        prefix = key_prefix(raw)
        row = session.execute(select(ApiKey).where(ApiKey.prefix == prefix)).scalar_one_or_none() if prefix else None
        if row is None or row.revoked_at is not None or not key_matches(raw, row.key_hash):
            raise HTTPException(status_code=401, detail="Invalid or missing API key", headers={"WWW-Authenticate": "Bearer"})
        if row.merchant_id is not None:
            m = session.get(Merchant, row.merchant_id)
            if m is None or not m.active:
                raise HTTPException(status_code=403, detail="This merchant is disabled")
        now = utcnow()
        if row.last_used_at is None or now - row.last_used_at > timedelta(seconds=60):
            row.last_used_at = now
            session.commit()
        return Principal(row.id, row.name, row.merchant_id)

    def admin(p: Principal = Depends(principal)) -> Principal:
        if not p.is_admin:
            raise HTTPException(status_code=403, detail="This needs an admin API key")
        return p

    def scope(p: Principal, requested, session) -> int:
        """Which merchant a request acts for."""
        if p.merchant_id is not None:
            if requested is not None and requested != p.merchant_id:
                raise HTTPException(status_code=403, detail="This key cannot act for another merchant")
            return p.merchant_id
        if requested is None:
            raise HTTPException(status_code=400, detail="merchant_id is required for admin keys")
        m = session.get(Merchant, requested)
        if m is None or not m.active:
            raise HTTPException(status_code=404, detail="Merchant not found")
        return requested

    def owned(p: Principal, merchant_id) -> bool:
        return p.is_admin or merchant_id == p.merchant_id

    # ── idempotency ──────────────────────────────────────────────────────
    def idempotent(session, p: Principal, key: str | None, params: dict, fn):
        """Run ``fn() -> (status_code, body)`` at most once per (API key, Idempotency-Key)."""
        if not key:
            code, body = fn()
            return JSONResponse(body, status_code=code)
        if len(key) > 128:
            raise HTTPException(status_code=400, detail="Idempotency-Key is too long")
        h = hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()
        try:
            rec = IdempotencyRecord(api_key_id=p.api_key_id, key=key, request_hash=h, created_at=utcnow())
            session.add(rec)
            session.commit()
            rec_id = rec.id
        except IntegrityError:
            session.rollback()
            rec = session.execute(select(IdempotencyRecord).where(
                IdempotencyRecord.api_key_id == p.api_key_id, IdempotencyRecord.key == key)).scalar_one()
            if rec.request_hash != h:
                raise HTTPException(status_code=422, detail="This Idempotency-Key was used with different parameters") from None
            if rec.status_code is None:
                raise HTTPException(status_code=409, detail="A request with this Idempotency-Key is still in progress") from None
            return JSONResponse(json.loads(rec.response), status_code=rec.status_code, headers={"Idempotent-Replayed": "true"})

        def store(code, body):
            session.execute(IdempotencyRecord.__table__.update().where(IdempotencyRecord.id == rec_id)
                            .values(status_code=code, response=json.dumps(body, default=str)))
            session.commit()

        try:
            code, body = fn()
        except StkUnconfirmed as e:        # the push MAY have gone out: a retry must NOT push again
            body = {"detail": e.message, "payment_id": e.payment_id}
            store(e.http_status, body)
            return JSONResponse(body, status_code=e.http_status)
        except BaseException:
            session.rollback()             # a failure we can safely retry: free the key
            session.execute(IdempotencyRecord.__table__.delete().where(IdempotencyRecord.id == rec_id))
            session.commit()
            raise
        store(code, body)
        return JSONResponse(body, status_code=code)

    # ── system ───────────────────────────────────────────────────────────
    @app.get("/healthz", tags=["System"], summary="Liveness")
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz", tags=["System"], summary="Readiness (checks the database)")
    def readyz(session=Depends(get_db)):
        session.execute(text("SELECT 1"))
        return {"status": "ready"}

    @app.get("/v1/me", tags=["System"], summary="Who am I")
    def me(p: Principal = Depends(principal)):
        return {"api_key_id": p.api_key_id, "name": p.name, "merchant_id": p.merchant_id, "admin": p.is_admin}

    # ── merchants & keys (admin) ─────────────────────────────────────────
    @app.post("/v1/merchants", status_code=201, tags=["Admin"], summary="Create a merchant")
    def create_merchant(body: MerchantIn, session=Depends(get_db), _=Depends(admin)):
        if bool(body.payout_type) != bool(body.payout_number):
            raise HTTPException(status_code=422, detail="payout_type and payout_number go together")
        m = Merchant(**body.model_dump())
        session.add(m)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            raise HTTPException(status_code=409, detail="external_id already exists") from None
        return merchant_json(m)

    @app.get("/v1/merchants/{merchant_id}", tags=["Admin"], summary="Get a merchant (admin, or the merchant itself)")
    def get_merchant(merchant_id: int, session=Depends(get_db), p: Principal = Depends(principal)):
        m = session.get(Merchant, merchant_id)
        if m is None or not owned(p, m.id):
            raise HTTPException(status_code=404, detail="Merchant not found")
        return merchant_json(m)

    @app.patch("/v1/merchants/{merchant_id}", tags=["Admin"], summary="Update a merchant (payout destination, fee, active)")
    def patch_merchant(merchant_id: int, body: MerchantPatch, session=Depends(get_db), _=Depends(admin)):
        m = session.get(Merchant, merchant_id)
        if m is None:
            raise HTTPException(status_code=404, detail="Merchant not found")
        for k, v in body.model_dump(exclude_unset=True).items():
            setattr(m, k, v)
        if bool(m.payout_type) != bool(m.payout_number):
            session.rollback()
            raise HTTPException(status_code=422, detail="payout_type and payout_number go together")
        session.commit()
        return merchant_json(m)

    @app.post("/v1/api-keys", status_code=201, tags=["Admin"], summary="Create an API key (shown once)")
    def create_key(body: ApiKeyIn, session=Depends(get_db), _=Depends(admin)):
        if body.merchant_id is not None and session.get(Merchant, body.merchant_id) is None:
            raise HTTPException(status_code=404, detail="Merchant not found")
        full, prefix, digest = generate_api_key()
        k = ApiKey(name=body.name, prefix=prefix, key_hash=digest, merchant_id=body.merchant_id)
        session.add(k)
        session.commit()
        return {"id": k.id, "name": k.name, "merchant_id": k.merchant_id, "key": full,
                "note": "Store this key now. It cannot be shown again."}

    @app.delete("/v1/api-keys/{key_id}", tags=["Admin"], summary="Revoke an API key")
    def revoke_key(key_id: int, session=Depends(get_db), p: Principal = Depends(admin)):
        k = session.get(ApiKey, key_id)
        if k is None:
            raise HTTPException(status_code=404, detail="API key not found")
        if k.id == p.api_key_id:
            raise HTTPException(status_code=409, detail="You cannot revoke the key you are using")
        k.revoked_at = utcnow()
        session.commit()
        return {"id": k.id, "revoked": True}

    # ── payments ─────────────────────────────────────────────────────────
    @app.post("/v1/payments", status_code=201, tags=["Payments"],
              summary="Send an M-Pesa STK push to a customer's phone")
    def create_payment(body: PaymentIn, session=Depends(get_db), p: Principal = Depends(principal),
                       idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
        mid = scope(p, body.merchant_id, session)

        def run():
            r = engine.initiate_stk(session, mid, body.phone, body.amount, reference=body.reference)
            return 201, payment_json(session.get(Payment, r.payment_id, populate_existing=True))
        return idempotent(session, p, idempotency_key, {"m": mid, **body.model_dump(exclude={"merchant_id"})}, run)

    def _payment_or_404(session, p, payment_id) -> Payment:
        pay = session.get(Payment, payment_id, populate_existing=True)
        if pay is None or not owned(p, pay.merchant_id):
            raise PaymentNotFound()
        return pay

    @app.get("/v1/payments/{payment_id}", tags=["Payments"], summary="Get a payment")
    def get_payment(payment_id: int, session=Depends(get_db), p: Principal = Depends(principal)):
        return payment_json(_payment_or_404(session, p, payment_id))

    @app.get("/v1/payments", tags=["Payments"], summary="List payments (newest first)")
    def list_payments(session=Depends(get_db), p: Principal = Depends(principal), reference: str | None = None,
                      status: str | None = None, merchant_id: int | None = None,
                      before_id: int | None = None, limit: int = Query(25, ge=1, le=100)):
        q = select(Payment).order_by(Payment.id.desc()).limit(limit)
        if p.merchant_id is not None:
            q = q.where(Payment.merchant_id == p.merchant_id)
        elif merchant_id is not None:
            q = q.where(Payment.merchant_id == merchant_id)
        if reference:
            q = q.where(Payment.reference == reference)
        if status:
            q = q.where(Payment.status == status)
        if before_id:
            q = q.where(Payment.id < before_id)
        rows = session.execute(q.execution_options(populate_existing=True)).scalars().all()
        return {"data": [payment_json(r) for r in rows], "next_before_id": rows[-1].id if len(rows) == limit else None}

    @app.post("/v1/payments/{payment_id}/reverse", status_code=202, tags=["Payments"],
              summary="Refund a collected payment (Daraja reversal)")
    def reverse(payment_id: int, body: ReverseIn | None = None, session=Depends(get_db),
                p: Principal = Depends(principal)):
        _payment_or_404(session, p, payment_id)
        r = engine.reverse_payment(session, payment_id, remarks=(body.reason if body and body.reason else "Refund"))
        rev = session.get(Reversal, r.reversal_id, populate_existing=True)
        return {"reversal": reversal_json(rev), "payment": payment_json(session.get(Payment, payment_id, populate_existing=True))}

    # ── links ────────────────────────────────────────────────────────────
    @app.post("/v1/links", status_code=201, tags=["Links"], summary="Create a shareable payment link")
    def create_link(body: LinkIn, session=Depends(get_db), p: Principal = Depends(principal)):
        mid = scope(p, body.merchant_id, session)
        return engine.create_link(session, mid, amount=body.amount, phone=body.phone, description=body.description,
                                  max_uses=body.max_uses, expires_in_hours=body.expires_in_hours)

    @app.get("/v1/public/links/{link_id}", tags=["Public checkout"], summary="What a payer sees for a link")
    def public_link(link_id: str, session=Depends(get_db)):
        link = engine.get_valid_link(session, link_id=link_id)
        return {"link_id": link.link_id, "amount": link.amount, "description": link.description,
                "expires_at": link.expires_at.isoformat() + "Z" if link.expires_at else None}

    @app.post("/v1/public/links/{link_id}/pay", status_code=202, tags=["Public checkout"],
              summary="Payer starts an STK push for a link (no API key; throttled per phone)")
    def public_pay(link_id: str, body: PayLinkIn, session=Depends(get_db)):
        r = engine.pay_link(session, link_id, body.phone, body.amount)
        return {"payment_id": r.payment_id, "status": "pending"}

    # ── B2C payouts ──────────────────────────────────────────────────────
    def _b2c_allowed(p: Principal = Depends(principal)) -> Principal:
        if not p.is_admin and not settings.merchant_b2c:
            raise HTTPException(status_code=403, detail="B2C payouts need an admin API key")
        return p

    @app.post("/v1/payouts", status_code=201, tags=["Payouts"],
              summary="Send money to a customer's phone (B2C). Idempotent on idempotency_key")
    def create_payout(body: PayoutIn, session=Depends(get_db), p: Principal = Depends(_b2c_allowed),
                      idempotency_header: str | None = Header(None, alias="Idempotency-Key")):
        key = body.idempotency_key or idempotency_header
        if not key:
            raise HTTPException(status_code=400, detail="idempotency_key (or an Idempotency-Key header) is required")
        mid = scope(p, body.merchant_id, session)
        r = engine.send_b2c(session, merchant_id=mid, phone=body.phone, amount=body.amount, idempotency_key=key,
                            command_id=body.command_id, remarks=body.remarks)
        row = session.get(B2CPayout, r.payout_id, populate_existing=True)
        return JSONResponse(b2c_json(row), status_code=201 if r.created else 200,
                            headers={} if r.created else {"Idempotent-Replayed": "true"})

    def _payout_or_404(session, p, payout_id) -> B2CPayout:
        row = session.get(B2CPayout, payout_id, populate_existing=True)
        if row is None or not owned(p, row.merchant_id):
            raise HTTPException(status_code=404, detail="Payout not found")
        return row

    @app.get("/v1/payouts/{payout_id}", tags=["Payouts"], summary="Get a B2C payout")
    def get_payout(payout_id: int, session=Depends(get_db), p: Principal = Depends(principal)):
        return b2c_json(_payout_or_404(session, p, payout_id))

    @app.post("/v1/payouts/{payout_id}/retry", tags=["Payouts"], summary="Retry a FAILED payout (admin)")
    def retry_payout(payout_id: int, body: RetryPayoutIn | None = None, session=Depends(get_db), _=Depends(admin)):
        _payout_or_404(session, Principal(0, "", None), payout_id)
        engine.retry_b2c(session, payout_id, allow_ambiguous=bool(body and body.allow_ambiguous))
        return b2c_json(session.get(B2CPayout, payout_id, populate_existing=True))

    # ── webhooks ─────────────────────────────────────────────────────────
    def _check_url(url: str):
        try:
            validate_webhook_url(url, allow_insecure=settings.allow_insecure_webhooks,
                                 allow_private=settings.allow_private_webhooks)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=f"Invalid webhook URL: {e}") from None

    @app.post("/v1/webhook-endpoints", status_code=201, tags=["Webhooks"],
              summary="Register a URL to receive signed events (secret shown once)")
    def create_endpoint(body: WebhookIn, session=Depends(get_db), p: Principal = Depends(principal)):
        bad = [e for e in body.events if e != "*" and e not in EVENT_TYPES]
        if bad or not body.events:
            raise HTTPException(status_code=422, detail=f"events must be '*' or among: {', '.join(EVENT_TYPES)}")
        _check_url(body.url)
        if p.merchant_id is not None:
            if body.merchant_id not in (None, p.merchant_id):
                raise HTTPException(status_code=403, detail="This key cannot act for another merchant")
            mid = p.merchant_id
        else:
            mid = body.merchant_id          # None = every merchant's events (and alert.raised)
            if mid is not None and session.get(Merchant, mid) is None:
                raise HTTPException(status_code=404, detail="Merchant not found")
        secret = generate_webhook_secret()
        ep = WebhookEndpoint(merchant_id=mid, url=body.url, secret=secret, events=",".join(body.events))
        session.add(ep)
        session.commit()
        return {**endpoint_json(ep), "secret": secret, "note": "Store this signing secret now. It cannot be shown again."}

    @app.get("/v1/webhook-endpoints", tags=["Webhooks"], summary="List webhook endpoints")
    def list_endpoints(session=Depends(get_db), p: Principal = Depends(principal)):
        q = select(WebhookEndpoint).order_by(WebhookEndpoint.id)
        if p.merchant_id is not None:
            q = q.where(WebhookEndpoint.merchant_id == p.merchant_id)
        return {"data": [endpoint_json(e) for e in session.execute(q).scalars().all()]}

    @app.delete("/v1/webhook-endpoints/{endpoint_id}", tags=["Webhooks"], summary="Disable a webhook endpoint")
    def delete_endpoint(endpoint_id: int, session=Depends(get_db), p: Principal = Depends(principal)):
        ep = session.get(WebhookEndpoint, endpoint_id)
        if ep is None or not (p.is_admin or ep.merchant_id == p.merchant_id):
            raise HTTPException(status_code=404, detail="Webhook endpoint not found")
        ep.active = False
        session.commit()
        return {"id": ep.id, "active": False}

    @app.get("/v1/webhook-events", tags=["Webhooks"], summary="Delivery log: see what was sent and what failed")
    def list_events(session=Depends(get_db), p: Principal = Depends(principal), status: str | None = None,
                    limit: int = Query(25, ge=1, le=100)):
        q = select(WebhookEvent).join(WebhookEndpoint, WebhookEndpoint.id == WebhookEvent.endpoint_id)
        if p.merchant_id is not None:
            q = q.where(WebhookEndpoint.merchant_id == p.merchant_id)
        if status:
            q = q.where(WebhookEvent.status == status)
        rows = session.execute(q.order_by(WebhookEvent.id.desc()).limit(limit)).scalars().all()
        return {"data": [event_json(e) for e in rows]}

    @app.post("/v1/webhook-events/{public_id}/retry", tags=["Webhooks"], summary="Re-queue a delivered/dead event")
    def retry_event(public_id: str, session=Depends(get_db), p: Principal = Depends(principal)):
        ev = session.execute(select(WebhookEvent).where(WebhookEvent.public_id == public_id)).scalar_one_or_none()
        ep = session.get(WebhookEndpoint, ev.endpoint_id) if ev else None
        if ev is None or not (p.is_admin or ep.merchant_id == p.merchant_id):
            raise HTTPException(status_code=404, detail="Event not found")
        ev.status, ev.attempts, ev.next_attempt_at, ev.last_error = "pending", 0, utcnow(), None
        session.commit()
        return event_json(ev)

    # ── C2B ──────────────────────────────────────────────────────────────
    @app.post("/v1/admin/c2b/register-urls", tags=["Admin"], summary="Register C2B validation/confirmation URLs with Safaricom")
    def register_c2b(_=Depends(admin)):
        if not settings.c2b:
            raise HTTPException(status_code=409, detail="C2B is disabled (set SERVICE_C2B=1)")
        out = engine.register_c2b_urls()
        if out is None:
            raise HTTPException(status_code=502, detail="Safaricom did not answer the registration request")
        return out

    # ── Safaricom callbacks (secret in the URL; no API key) ──────────────
    kinds = {"stk", "b2b", "b2b_timeout", "b2c", "b2c_timeout", "reversal", "reversal_timeout"}
    if settings.c2b:
        kinds |= {"c2b_validation", "c2b_confirmation"}
    app.include_router(create_callback_router(engine, get_db, allowed_ips=settings.callback_allowed_ips or None,
                                              trust_forwarded_for=settings.trust_forwarded_for, kinds=kinds))
    register_error_handlers(app)

    @app.exception_handler(HTTPException)
    async def _http(_r, exc: HTTPException):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)

    return app


def app_factory() -> FastAPI:
    """``uvicorn cognospay_engine.service.app:app_factory --factory``"""
    return create_app()


def init_db(database_url: str) -> None:
    eng = create_engine(database_url)
    Base.metadata.create_all(eng)
    ServiceBase.metadata.create_all(eng)


__all__ = ["create_app", "app_factory", "init_db", "EngineError"]
