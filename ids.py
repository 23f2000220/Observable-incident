import hashlib
import json
import secrets
import uuid


def new_hex(nbytes: int) -> str:
    """Lowercase nonzero hex id. nbytes=16 -> trace id (32 hex chars),
    nbytes=8 -> span id (16 hex chars)."""
    while True:
        val = secrets.token_hex(nbytes)
        if val != "0" * (nbytes * 2):
            return val


def new_trace_id() -> str:
    return new_hex(16)


def new_span_id() -> str:
    return new_hex(8)


def new_opaque_id(prefix: str = "id") -> str:
    """>=8 char opaque id for actionId/callId/approvalId/receiptId."""
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def make_traceparent(trace_id: str, span_id: str) -> str:
    return f"00-{trace_id}-{span_id}-01"


def parse_traceparent(tp: str) -> tuple[str, str]:
    """Returns (trace_id, span_id) from an incoming valid traceparent."""
    parts = tp.split("-")
    if len(parts) != 4 or parts[0] != "00":
        raise ValueError("invalid traceparent")
    trace_id, span_id = parts[1], parts[2]
    if len(trace_id) != 32 or trace_id == "0" * 32:
        raise ValueError("invalid trace id")
    if len(span_id) != 16 or span_id == "0" * 16:
        raise ValueError("invalid span id")
    return trace_id, span_id


def sha256_digest(arguments: dict) -> str:
    """SHA-256 hex over recursively key-sorted, compact JSON."""
    compact = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(compact.encode("utf-8")).hexdigest()


def request_body_hash(body: dict) -> str:
    compact = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(compact.encode("utf-8")).hexdigest()
