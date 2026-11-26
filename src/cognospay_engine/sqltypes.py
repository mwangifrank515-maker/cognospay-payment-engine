"""Shared column types.

``Money`` is stored as exact fixed-point NUMERIC in the database (no binary-float drift in
SUM()/comparisons) while Python keeps seeing plain floats, on Postgres AND SQLite.

``MerchantKey`` is the type of every ``merchant_id`` column. It is an integer by default (what
CognosPay uses) and can be a string (UUIDs, slugs, external ids) via
``configure_merchant_id("str")`` or the ``COGNOSPAY_MERCHANT_ID_TYPE=str`` environment variable.
Choose once, BEFORE the first database use or migration: the column type is fixed when the
schema is created.
"""
import os

from sqlalchemy import Integer, Numeric, String
from sqlalchemy.types import TypeDecorator

_KINDS = ("int", "str")
_state = {"kind": os.environ.get("COGNOSPAY_MERCHANT_ID_TYPE", "int").strip().lower() or "int", "locked": False}
if _state["kind"] not in _KINDS:
    raise RuntimeError(f"COGNOSPAY_MERCHANT_ID_TYPE must be one of {_KINDS}, got {_state['kind']!r}")


def configure_merchant_id(kind: str) -> None:
    """Set the merchant id type: ``"int"`` (default) or ``"str"``.

    Must run before the first query or ``create_all``. Changing it afterwards would silently
    disagree with the schema already in use, so that raises instead."""
    kind = (kind or "").strip().lower()
    if kind not in _KINDS:
        raise ValueError(f"merchant id type must be one of {_KINDS}")
    if _state["locked"] and kind != _state["kind"]:
        raise RuntimeError("configure_merchant_id() must be called before the database is first used")
    _state["kind"] = kind


def merchant_id_kind() -> str:
    return _state["kind"]


class _FloatNumeric(TypeDecorator):
    impl = Numeric
    cache_ok = True

    def __init__(self, precision: int, scale: int):
        super().__init__(precision, scale, asdecimal=False)
        self._p, self._s = precision, scale

    def process_result_value(self, value, dialect):
        return None if value is None else float(value)

    def copy(self, **kw):
        return _FloatNumeric(self._p, self._s)


# KES amounts: up to 9,999,999,999.99
Money = _FloatNumeric(12, 2)


class MerchantKey(TypeDecorator):
    impl = Integer
    cache_ok = True

    def load_dialect_impl(self, dialect):
        _state["locked"] = True                   # the schema type is now in use
        return dialect.type_descriptor(String(64) if _state["kind"] == "str" else Integer())

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return str(value) if _state["kind"] == "str" else int(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return str(value) if _state["kind"] == "str" else int(value)
