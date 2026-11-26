"""JSON shapes returned by the API and sent in webhooks. Phone numbers are always masked."""
from ..phone import mask_phone


def iso(dt):
    return dt.isoformat() + "Z" if dt else None


def payment_json(p) -> dict:
    return {"id": p.id, "merchant_id": p.merchant_id, "amount": p.amount, "currency": "KES",
            "phone": mask_phone(p.phone), "status": p.status, "reference": p.reference,
            "receipt": p.mpesa_receipt, "channel": p.channel, "result_desc": p.result_desc,
            "created_at": iso(p.created_at)}


def b2c_json(b) -> dict:
    return {"id": b.id, "merchant_id": b.merchant_id, "idempotency_key": b.idempotency_key,
            "phone": mask_phone(b.phone), "amount": b.amount, "currency": "KES", "command_id": b.command_id,
            "status": b.status, "result_desc": b.result_desc, "receipt": b.mpesa_receipt,
            "attempts": b.attempts, "created_at": iso(b.created_at)}


def reversal_json(r) -> dict:
    return {"id": r.id, "payment_id": r.payment_id, "amount": r.amount, "status": r.status,
            "result_desc": r.result_desc, "created_at": iso(r.created_at)}


def merchant_json(m) -> dict:
    return {"id": m.id, "name": m.name, "external_id": m.external_id, "payout_type": m.payout_type,
            "payout_number": m.payout_number, "fee_fraction": m.fee_fraction, "active": m.active,
            "created_at": iso(m.created_at)}


def endpoint_json(e) -> dict:
    return {"id": e.id, "merchant_id": e.merchant_id, "url": e.url, "events": e.events.split(","),
            "active": e.active, "created_at": iso(e.created_at)}


def event_json(e) -> dict:
    return {"id": e.public_id, "type": e.event_type, "object_id": e.object_id, "endpoint_id": e.endpoint_id,
            "status": e.status, "attempts": e.attempts, "last_error": e.last_error,
            "created_at": iso(e.created_at), "delivered_at": iso(e.delivered_at)}
