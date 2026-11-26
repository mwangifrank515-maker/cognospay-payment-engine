"""merchant_id can be an int (default) or a string (UUIDs, slugs). The type is fixed per process,
so string mode is exercised in a fresh interpreter."""
import os
import subprocess
import sys
import textwrap

import pytest


def run(code, **env):
    e = {**os.environ, **env}
    r = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True, env=e, timeout=60)
    return r


STR_FLOW = """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from cognospay_engine import Base, Disbursement, PaymentEngine, PayoutRoute, Payment
    from cognospay_engine.testing import FakeGateway, stk_callback_body
    db = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(db); s = sessionmaker(bind=db)()
    seen = []
    eng = PaymentEngine(FakeGateway(), callback_secret="x" * 24,
                        payout_resolver=lambda sess, mid: seen.append(mid) or PayoutRoute("till", "1", 0.02))
    mid = "3f2b9c1e-uuid-merchant"
    link = eng.create_link(s, mid, amount=100)
    pid = eng.pay_link(s, link["link_id"], "0712345678").payment_id
    eng.handle_stk_callback(s, stk_callback_body("ws_CO_mock", 100))
    p = s.get(Payment, pid); d = s.query(Disbursement).one()
    assert p.merchant_id == mid and d.merchant_id == mid and seen == [mid], (p.merchant_id, seen)
    assert isinstance(p.merchant_id, str)
    try:
        from cognospay_engine import configure_merchant_id
        configure_merchant_id("int")
    except RuntimeError as e:
        print("locked:", e)
    print("OK")
"""


def test_string_merchant_ids_round_trip_end_to_end():
    r = run(STR_FLOW, COGNOSPAY_MERCHANT_ID_TYPE="str")
    assert r.returncode == 0, r.stderr
    assert "OK" in r.stdout and "locked:" in r.stdout        # and switching after use is refused


def test_programmatic_configuration_before_first_use():
    r = run("""
        from cognospay_engine import configure_merchant_id, merchant_id_kind
        configure_merchant_id("str"); assert merchant_id_kind() == "str"
        configure_merchant_id("int"); assert merchant_id_kind() == "int"
        print("OK")
    """)
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr


def test_int_is_the_default_and_coerces(eng, db):
    from cognospay_engine import merchant_id_kind
    assert merchant_id_kind() == "int"
    link = eng.create_link(db, "7", amount=100)         # a numeric string is accepted and stored as an int
    from cognospay_engine import PaymentLink
    assert db.query(PaymentLink).filter_by(link_id=link["link_id"]).one().merchant_id == 7


def test_invalid_kind_is_rejected():
    from cognospay_engine import configure_merchant_id
    with pytest.raises(ValueError):
        configure_merchant_id("uuid")
    r = run("import cognospay_engine", COGNOSPAY_MERCHANT_ID_TYPE="bogus")
    assert r.returncode != 0 and "COGNOSPAY_MERCHANT_ID_TYPE" in r.stderr
