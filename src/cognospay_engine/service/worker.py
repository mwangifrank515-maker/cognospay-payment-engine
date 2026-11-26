"""The background worker: reconciliation + webhook delivery. Run one (or more) next to the API."""
import logging
import time

from .webhooks import deliver_due

logger = logging.getLogger("cognospay_engine.service.worker")


def run_once(engine, session_factory, settings, *, http=None) -> dict:
    with session_factory() as s:
        summary = engine.reconcile(s)                 # also backfills missing webhook events (maintenance hook)
    with session_factory() as s:
        webhooks = deliver_due(s, settings=settings, http=http)
    return {"reconcile": summary, "webhooks": webhooks}


def run_loop(engine, session_factory, settings, *, http=None) -> None:
    while True:
        try:
            out = run_once(engine, session_factory, settings, http=http)
            logger.info("worker: webhooks=%s", out["webhooks"])
        except Exception:
            logger.exception("worker run failed; will retry")
        time.sleep(settings.worker_interval)
