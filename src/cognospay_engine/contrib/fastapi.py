"""Optional FastAPI adapter (``pip install cognospay-engine[fastapi]``).

    from cognospay_engine.contrib.fastapi import create_callback_router, register_error_handlers
    app.include_router(create_callback_router(engine, get_db))
    register_error_handlers(app)

The router paths are ``{prefix}/stk/{secret}``, ``{prefix}/b2b/{secret}`` and
``{prefix}/b2b-timeout/{secret}``; ``prefix`` must equal ``DarajaConfig.callback_path_prefix``.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from ..constants import ACCEPTED
from ..errors import EngineError
from ..redaction import install_callback_redaction

logger = logging.getLogger("cognospay_engine.fastapi")


def _client_ip(request: Request, trust_forwarded_for: bool) -> str:
    if trust_forwarded_for:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else ""


def create_callback_router(engine, get_session, *, prefix: str = "/callback", allowed_ips=None,
                           trust_forwarded_for: bool = False, kinds=None) -> APIRouter:
    """``get_session`` is your FastAPI dependency yielding a SQLAlchemy Session.

    ``allowed_ips`` (optional set of strings) restricts every callback route to those source IPs, answering
    404 to anyone else: recommended for C2B, which can't be verified with Safaricom. Behind a proxy set
    ``trust_forwarded_for=True`` ONLY if your proxy overwrites X-Forwarded-For (otherwise it is spoofable).
    ``kinds`` (optional set of kind names) enables only those routes; the rest answer 404.
    Routes: stk, b2b, b2b-timeout, b2c, b2c-timeout, reversal, reversal-timeout, c2b-validation, c2b-confirmation."""
    install_callback_redaction()
    router = APIRouter(prefix=prefix, tags=["M-Pesa Callback"])
    allowed = set(allowed_ips) if allowed_ips else None

    # kind -> blocking handler(session, body)
    handlers = {
        "stk": engine.handle_stk_callback,
        "b2b": lambda s, b: engine.handle_b2b_callback(s, b, "b2b"),
        "b2b_timeout": lambda s, b: engine.handle_b2b_callback(s, b, "b2b_timeout"),
        "b2c": lambda s, b: engine.handle_b2c_callback(s, b, "b2c"),
        "b2c_timeout": lambda s, b: engine.handle_b2c_callback(s, b, "b2c_timeout"),
        "reversal": lambda s, b: engine.handle_reversal_callback(s, b, "reversal"),
        "reversal_timeout": lambda s, b: engine.handle_reversal_callback(s, b, "reversal_timeout"),
        "c2b_confirmation": engine.handle_c2b_confirmation,
    }

    async def _handle(kind: str, secret: str, request: Request, session):
        if not engine.verify_callback_secret(secret):
            logger.warning("callback rejected: bad secret")
            raise HTTPException(status_code=404)
        if kinds is not None and kind not in kinds:
            raise HTTPException(status_code=404)
        if allowed is not None and _client_ip(request, trust_forwarded_for) not in allowed:
            logger.warning("callback rejected: source IP not allowed")
            raise HTTPException(status_code=404)
        try:
            body = await request.json()
        except Exception:
            logger.warning("%s callback rejected: body was not JSON", kind)
            return ACCEPTED
        # Verification and payout use blocking HTTP: keep them off the event loop or one slow
        # Daraja answer stalls every request on this worker.
        if kind == "c2b_validation":
            return await run_in_threadpool(engine.handle_c2b_validation, session, body)
        await run_in_threadpool(handlers[kind], session, body)
        return ACCEPTED

    @router.post("/stk/{secret}")
    async def stk_callback(secret: str, request: Request, session=Depends(get_session)):
        return await _handle("stk", secret, request, session)

    @router.post("/b2b/{secret}")
    async def b2b_callback(secret: str, request: Request, session=Depends(get_session)):
        return await _handle("b2b", secret, request, session)

    @router.post("/b2b-timeout/{secret}")
    async def b2b_timeout_callback(secret: str, request: Request, session=Depends(get_session)):
        return await _handle("b2b_timeout", secret, request, session)

    def _route(path: str, kind: str):
        @router.post(path)
        async def _endpoint(secret: str, request: Request, session=Depends(get_session)):
            return await _handle(kind, secret, request, session)
        _endpoint.__name__ = f"callback_{kind}"
        return _endpoint

    for path, kind in (("/b2c/{secret}", "b2c"), ("/b2c-timeout/{secret}", "b2c_timeout"),
                       ("/reversal/{secret}", "reversal"), ("/reversal-timeout/{secret}", "reversal_timeout"),
                       ("/c2b-validation/{secret}", "c2b_validation"),
                       ("/c2b-confirmation/{secret}", "c2b_confirmation")):
        _route(path, kind)

    return router


def register_error_handlers(app) -> None:
    """Map :class:`EngineError` to ``{"detail": message}`` with the error's HTTP status."""
    @app.exception_handler(EngineError)
    async def _engine_error(_request, exc: EngineError):
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})
