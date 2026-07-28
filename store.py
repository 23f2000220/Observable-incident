"""
Storage abstraction.

IMPORTANT: Vercel Python functions are stateless between invocations and
the filesystem is ephemeral/read-only outside /tmp. InMemoryStore below
is only useful for local testing (uvicorn, single long-lived process).
For an actual Vercel deployment, implement RedisStore or PostgresStore
(e.g. Vercel KV, or Neon/Supabase Postgres with asyncpg) against this
same interface and swap it in `main.py`.
"""
from __future__ import annotations
import asyncio
import json
import os
from typing import Optional


class RunStore:
    async def get_run(self, run_id: str) -> Optional[dict]:
        raise NotImplementedError

    async def save_run(self, run_id: str, state: dict) -> None:
        raise NotImplementedError

    async def receipt_seen(self, run_id: str, receipt_id: str) -> Optional[dict]:
        """Returns the stored receipt body if this receiptId was already
        processed for this run, else None."""
        raise NotImplementedError

    async def save_receipt(self, run_id: str, receipt_id: str, body: dict) -> None:
        raise NotImplementedError


class InMemoryStore(RunStore):
    def __init__(self):
        self._runs: dict[str, dict] = {}
        self._receipts: dict[str, dict] = {}  # key: f"{run_id}:{receipt_id}"
        self._lock = asyncio.Lock()

    async def get_run(self, run_id: str) -> Optional[dict]:
        return self._runs.get(run_id)

    async def save_run(self, run_id: str, state: dict) -> None:
        async with self._lock:
            self._runs[run_id] = state

    async def receipt_seen(self, run_id: str, receipt_id: str) -> Optional[dict]:
        return self._receipts.get(f"{run_id}:{receipt_id}")

    async def save_receipt(self, run_id: str, receipt_id: str, body: dict) -> None:
        async with self._lock:
            self._receipts[f"{run_id}:{receipt_id}"] = body


class RedisUrlStore(RunStore):
    """Persistent store using a standard Redis connection string.
    Set REDIS_URL in your Vercel project env vars, e.g.:
        rediss://default:<password>@<host>:<port>
    Uses the redis-py asyncio client (TCP/TLS, not the Upstash REST API) —
    fine to open per-invocation on Vercel; each cold start just opens a new
    connection to your managed Redis instance.
    """
    def __init__(self):
        import redis.asyncio as redis
        self._redis = redis.from_url(
            os.environ["REDIS_URL"],
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,

        )
    async def _get(self, key: str) -> Optional[dict]:
        raw = await self._redis.get(key)
        return json.loads(raw) if raw is not None else None

    async def _set(self, key: str, value: dict) -> None:
        await self._redis.set(key, json.dumps(value))

    async def get_run(self, run_id: str) -> Optional[dict]:
        return await self._get(f"run:{run_id}")

    async def save_run(self, run_id: str, state: dict) -> None:
        await self._set(f"run:{run_id}", state)

    async def receipt_seen(self, run_id: str, receipt_id: str) -> Optional[dict]:
        return await self._get(f"receipt:{run_id}:{receipt_id}")

    async def save_receipt(self, run_id: str, receipt_id: str, body: dict) -> None:
        await self._set(f"receipt:{run_id}:{receipt_id}", body)


class VercelKVStore(RunStore):
    """Persistent store using the Upstash Redis REST API (Vercel KV /
    Vercel Marketplace "KV" style integration). Set these env vars:
        KV_REST_API_URL
        KV_REST_API_TOKEN
    No redis binary client needed — the REST API works over plain HTTPS,
    which is what makes it usable from a stateless serverless function.
    """
    def __init__(self):
        import httpx
        base_url = os.environ["KV_REST_API_URL"]
        token = os.environ["KV_REST_API_TOKEN"]
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=8.0,
        )

    async def _get(self, key: str) -> Optional[dict]:
        resp = await self._client.get(f"/get/{key}")
        resp.raise_for_status()
        result = resp.json().get("result")
        return json.loads(result) if result is not None else None

    async def _set(self, key: str, value: dict) -> None:
        resp = await self._client.post(f"/set/{key}", content=json.dumps(value))
        resp.raise_for_status()

    async def get_run(self, run_id: str) -> Optional[dict]:
        return await self._get(f"run:{run_id}")

    async def save_run(self, run_id: str, state: dict) -> None:
        await self._set(f"run:{run_id}", state)

    async def receipt_seen(self, run_id: str, receipt_id: str) -> Optional[dict]:
        return await self._get(f"receipt:{run_id}:{receipt_id}")

    async def save_receipt(self, run_id: str, receipt_id: str, body: dict) -> None:
        await self._set(f"receipt:{run_id}:{receipt_id}", body)


def _build_store() -> RunStore:
    if os.environ.get("REDIS_URL"):
        return RedisUrlStore()
    if os.environ.get("KV_REST_API_URL") and os.environ.get("KV_REST_API_TOKEN"):
        return VercelKVStore()
    return InMemoryStore()  # local dev / testing only — does not survive across Vercel invocations


# Singleton used by main.py
store: RunStore = _build_store()
