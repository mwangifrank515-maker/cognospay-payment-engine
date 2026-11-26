import os
from dataclasses import dataclass, field


def _flag(env, name: str, default: bool) -> bool:
    v = env.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class ServiceSettings:
    database_url: str = "sqlite:///./cognospay_service.db"
    payouts: bool = True                    # merchant B2B payouts after each payment (needs initiator credentials)
    c2b: bool = False                       # accept customer-initiated paybill/till payments
    merchant_b2c: bool = False              # let MERCHANT keys send B2C. Default: admin keys only (see docs)
    allow_insecure_webhooks: bool = False   # permit http:// webhook URLs (development only)
    allow_private_webhooks: bool = False    # permit webhook URLs that resolve to private IPs (development only)
    callback_allowed_ips: set = field(default_factory=set)    # restrict Safaricom callbacks to these source IPs
    trust_forwarded_for: bool = False
    webhook_timeout: float = 10.0
    worker_interval: int = 30

    @classmethod
    def from_env(cls, environ=None) -> "ServiceSettings":
        env = os.environ if environ is None else environ
        return cls(
            database_url=env.get("DATABASE_URL", cls.database_url),
            payouts=_flag(env, "SERVICE_PAYOUTS", True), c2b=_flag(env, "SERVICE_C2B", False),
            merchant_b2c=_flag(env, "SERVICE_MERCHANT_B2C", False),
            allow_insecure_webhooks=_flag(env, "SERVICE_ALLOW_INSECURE_WEBHOOKS", False),
            allow_private_webhooks=_flag(env, "SERVICE_ALLOW_PRIVATE_WEBHOOKS", False),
            callback_allowed_ips={i.strip() for i in env.get("SERVICE_CALLBACK_ALLOWED_IPS", "").split(",") if i.strip()},
            trust_forwarded_for=_flag(env, "SERVICE_TRUST_FORWARDED_FOR", False),
            webhook_timeout=float(env.get("SERVICE_WEBHOOK_TIMEOUT", 10)),
            worker_interval=int(env.get("SERVICE_WORKER_INTERVAL", 30)))
