from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from cognospay_engine import Base
from cognospay_engine.service.app import create_app
from cognospay_engine.service.core import build_engine
from cognospay_engine.service.models import ApiKey, Merchant, ServiceBase
from cognospay_engine.service.security import generate_api_key
from cognospay_engine.service.settings import ServiceSettings
from cognospay_engine.testing import FakeGateway

SECRET = "service-secret-service-secret-12"


def make_env(**settings_kw):
    kw = dict(allow_private_webhooks=True, allow_insecure_webhooks=True)
    kw.update(settings_kw)
    settings = ServiceSettings(database_url="sqlite://", **kw)
    db = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(db)
    ServiceBase.metadata.create_all(db)
    sf = sessionmaker(bind=db)
    gw = FakeGateway()
    gw.config = SimpleNamespace(shortcode="600638", callback_secret=SECRET)
    eng = build_engine(settings, sf, gateway=gw)
    eng.callback_secret = SECRET
    app = create_app(settings, engine=eng, session_factory=sf)
    return SimpleNamespace(settings=settings, sf=sf, gw=gw, eng=eng, app=app)


def add_merchant(env, name="Acme", till="555111", fee=None, active=True):
    with env.sf() as s:
        m = Merchant(name=name, payout_type="till" if till else None, payout_number=till, fee_fraction=fee, active=active)
        s.add(m)
        s.commit()
        return m.id


def add_key(env, merchant_id=None, name="k"):
    full, prefix, digest = generate_api_key()
    with env.sf() as s:
        s.add(ApiKey(name=name, prefix=prefix, key_hash=digest, merchant_id=merchant_id))
        s.commit()
    return full


def auth(key):
    return {"Authorization": f"Bearer {key}"}

