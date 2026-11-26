"""``cognospay-engine service ...`` commands."""
import argparse
import logging
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cognospay-engine service")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="create the engine + service tables (development; use Alembic in production)")
    m = sub.add_parser("create-merchant", help="create a merchant")
    m.add_argument("--name", required=True)
    m.add_argument("--external-id")
    m.add_argument("--till")
    m.add_argument("--paybill")
    m.add_argument("--fee", type=float, help="fee fraction, e.g. 0.02 for 2%%")
    k = sub.add_parser("create-key", help="create an API key (printed once)")
    k.add_argument("--name", required=True)
    g = k.add_mutually_exclusive_group(required=True)
    g.add_argument("--admin", action="store_true")
    g.add_argument("--merchant-id", type=int)
    s = sub.add_parser("serve", help="run the HTTP API")
    s.add_argument("--host", default="0.0.0.0")  # nosec B104 - containers must bind all interfaces
    s.add_argument("--port", type=int, default=8000)
    w = sub.add_parser("worker", help="run reconciliation + webhook delivery")
    w.add_argument("--once", action="store_true", help="run a single pass and exit")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from .app import init_db
    from .models import ApiKey, Merchant
    from .security import generate_api_key
    from .settings import ServiceSettings

    settings = ServiceSettings.from_env()
    if a.cmd == "init-db":
        init_db(settings.database_url)
        print("tables created")
        return 0
    if a.cmd == "serve":
        import uvicorn
        uvicorn.run("cognospay_engine.service.app:app_factory", factory=True, host=a.host, port=a.port)
        return 0

    factory = sessionmaker(bind=create_engine(settings.database_url))
    if a.cmd == "create-merchant":
        if a.till and a.paybill:
            raise SystemExit("choose --till OR --paybill")
        with factory() as sess:
            mer = Merchant(name=a.name, external_id=a.external_id, fee_fraction=a.fee,
                           payout_type="till" if a.till else "paybill" if a.paybill else None,
                           payout_number=a.till or a.paybill)
            sess.add(mer)
            sess.commit()
            print(f"merchant id: {mer.id}")
        return 0
    if a.cmd == "create-key":
        full, prefix, digest = generate_api_key()
        with factory() as sess:
            if a.merchant_id is not None and sess.get(Merchant, a.merchant_id) is None:
                raise SystemExit(f"no merchant with id {a.merchant_id}")
            sess.add(ApiKey(name=a.name, prefix=prefix, key_hash=digest, merchant_id=a.merchant_id))
            sess.commit()
        print(f"API key (shown once, store it now):\n{full}")
        return 0
    if a.cmd == "worker":
        from .core import build_engine
        from .worker import run_loop, run_once
        eng = build_engine(settings, factory)
        if a.once:
            print(run_once(eng, factory, settings))
        else:
            run_loop(eng, factory, settings)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
