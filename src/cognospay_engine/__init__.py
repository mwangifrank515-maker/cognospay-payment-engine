"""cognospay-engine: a safety-first M-Pesa (Safaricom Daraja) payment engine.

STK push and C2B collection, payment links, verified callbacks, claim-first B2B/B2C payouts,
refunds (reversals) and a reconciliation job. Framework-agnostic; SQLAlchemy for storage.
"""
from .b2c import B2CSent
from .callbacks import finalize_successful_payment
from .config import DarajaConfig, EngineSettings, production_problems
from .daraja import DarajaClient, MpesaGateway
from .engine import Hooks, PaymentEngine, PayoutRoute
from .errors import (
    EngineError,
    IdempotencyConflict,
    InvalidAmount,
    InvalidPhone,
    InvalidRequest,
    LinkExhausted,
    LinkExpired,
    LinkNotAutoChargeable,
    LinkNotFound,
    PaymentNotFound,
    PaymentStartFailed,
    PhoneThrottled,
    RetryNotAllowed,
    ReversalNotAllowed,
    StkRejected,
    StkUnconfirmed,
)
from .fees import compute_fee_and_net, require_whole_shillings
from .models import (
    B2CPayout,
    Base,
    C2BTransaction,
    Disbursement,
    DisbursementStatus,
    MpesaCallback,
    Payment,
    PaymentLink,
    PaymentStatus,
    Reversal,
)
from .payments import PaymentStarted
from .phone import mask_phone, normalize_msisdn
from .redaction import install_callback_redaction
from .reversals import ReversalStarted
from .sqltypes import configure_merchant_id, merchant_id_kind

__version__ = "0.2.0"

__all__ = [
    "PaymentEngine", "Hooks", "PayoutRoute", "DarajaClient", "MpesaGateway", "DarajaConfig",
    "EngineSettings", "production_problems", "Base", "Payment", "PaymentLink", "Disbursement",
    "MpesaCallback", "B2CPayout", "Reversal", "C2BTransaction", "PaymentStatus", "DisbursementStatus",
    "PaymentStarted", "B2CSent", "ReversalStarted", "finalize_successful_payment", "compute_fee_and_net",
    "require_whole_shillings", "normalize_msisdn", "mask_phone", "configure_merchant_id", "merchant_id_kind",
    "install_callback_redaction", "EngineError", "InvalidAmount", "InvalidPhone", "InvalidRequest",
    "LinkNotFound", "LinkExpired", "LinkExhausted", "LinkNotAutoChargeable", "PhoneThrottled", "StkRejected",
    "StkUnconfirmed", "PaymentStartFailed", "PaymentNotFound", "ReversalNotAllowed", "RetryNotAllowed",
    "IdempotencyConflict", "__version__",
]
