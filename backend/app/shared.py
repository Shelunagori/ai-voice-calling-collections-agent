"""State shared between backend replicas.

What has to outlive one process or be visible to every replica:

* **pending calls**: the outbound-call context written by `start_call` / `/voice` and
  read by the media-stream WebSocket, which may land on another replica;
* **rate-limit windows**: otherwise every replica has its own budget;
* **call checkpoints**: the conversation state of a live phone call, so the call can be
  resumed by any replica after a dropped media stream, a crash or a redeploy;
* **session owners**: which replica currently runs a live session, so a request that
  reaches another replica (a Twilio status callback) is forwarded to the owner.

"Sticky routing" here is application-level. A media stream is one long-lived WebSocket,
so it is pinned to one replica for its whole life without load-balancer help. The only
cross-replica traffic is control messages (end this session / it moved), routed through
the owner registry and a per-replica pub/sub channel.

`MemoryStore` keeps today's single-replica behaviour (and is what tests use by default);
`RedisStore` is selected by setting REDIS_URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

log = logging.getLogger(__name__)

PENDING_TTL_S = 600
PENDING_MAX = 100  # memory store only; Redis entries expire by TTL
CHECKPOINT_TTL_S = 900
OWNER_TTL_S = 60

ControlHandler = Callable[[dict[str, Any]], Awaitable[None]]


class SharedStore(Protocol):
    kind: str
    shared: bool  # visible to other replicas and survives this process

    async def put_pending(self, sid: str, ctx: dict[str, Any]) -> None: ...
    async def has_pending(self, sid: str) -> bool: ...
    async def pop_pending(self, sid: str) -> dict[str, Any] | None: ...

    async def allow(self, bucket: str, key: str, limit: int, window_s: float) -> bool: ...

    async def save_checkpoint(self, sid: str, data: dict[str, Any]) -> None: ...
    async def load_checkpoint(self, sid: str) -> dict[str, Any] | None: ...
    async def delete_checkpoint(self, sid: str) -> None: ...

    async def claim_owner(self, sid: str, instance: str) -> str | None:
        """Make `instance` the owner; return the previous owner if it was another one."""
        ...

    async def refresh_owner(self, sid: str, instance: str) -> None: ...
    async def release_owner(self, sid: str, instance: str) -> None: ...
    async def owner_of(self, sid: str) -> str | None: ...

    async def send_control(self, instance: str, msg: dict[str, Any]) -> None: ...
    async def start_control(self, instance: str, handler: ControlHandler) -> None: ...

    async def ping(self) -> bool: ...
    async def close(self) -> None: ...


# ---------------------------------------------------------------------------- memory
class MemoryStore:
    """Single-process store. Same semantics as the Redis store, nothing shared."""

    kind = "memory"
    shared = False

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self.pending: dict[str, dict[str, Any]] = {}
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._checkpoints: dict[str, tuple[float, dict[str, Any]]] = {}
        self._owners: dict[str, str] = {}
        self._handlers: dict[str, ControlHandler] = {}

    async def put_pending(self, sid: str, ctx: dict[str, Any]) -> None:
        now = self._now()
        for k in [k for k, v in self.pending.items() if now - v.get("created", now) > PENDING_TTL_S]:
            self.pending.pop(k, None)
        while len(self.pending) >= PENDING_MAX:
            self.pending.pop(next(iter(self.pending)))
        self.pending[sid] = {**ctx, "created": now}

    async def has_pending(self, sid: str) -> bool:
        return sid in self.pending

    async def pop_pending(self, sid: str) -> dict[str, Any] | None:
        return self.pending.pop(sid, None)

    async def allow(self, bucket: str, key: str, limit: int, window_s: float) -> bool:
        now = self._now()
        q = self._hits[(bucket, key)]
        while q and now - q[0] > window_s:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True

    async def save_checkpoint(self, sid: str, data: dict[str, Any]) -> None:
        self._checkpoints[sid] = (self._now(), json.loads(json.dumps(data)))  # same copy semantics as Redis

    async def load_checkpoint(self, sid: str) -> dict[str, Any] | None:
        hit = self._checkpoints.get(sid)
        if hit is None or self._now() - hit[0] > CHECKPOINT_TTL_S:
            self._checkpoints.pop(sid, None)
            return None
        return json.loads(json.dumps(hit[1]))

    async def delete_checkpoint(self, sid: str) -> None:
        self._checkpoints.pop(sid, None)

    async def claim_owner(self, sid: str, instance: str) -> str | None:
        prev = self._owners.get(sid)
        self._owners[sid] = instance
        return prev if prev and prev != instance else None

    async def refresh_owner(self, sid: str, instance: str) -> None:
        return None

    async def release_owner(self, sid: str, instance: str) -> None:
        if self._owners.get(sid) == instance:
            self._owners.pop(sid, None)

    async def owner_of(self, sid: str) -> str | None:
        return self._owners.get(sid)

    async def send_control(self, instance: str, msg: dict[str, Any]) -> None:
        h = self._handlers.get(instance)
        if h is not None:
            await h(msg)

    async def start_control(self, instance: str, handler: ControlHandler) -> None:
        self._handlers[instance] = handler

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        self._handlers.clear()


# ---------------------------------------------------------------------------- redis
class RedisStore:
    """Redis-backed store. Keys are namespaced by `prefix` and all carry a TTL."""

    kind = "redis"
    shared = True

    def __init__(self, client: Any, prefix: str = "vca") -> None:
        self.r = client
        self.p = prefix
        self._listener: asyncio.Task[None] | None = None
        self._pubsub: Any = None

    @classmethod
    def from_url(cls, url: str, prefix: str = "vca") -> RedisStore:
        import redis.asyncio as redis

        return cls(redis.from_url(url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2), prefix)

    def _k(self, *parts: str) -> str:
        return ":".join((self.p, *parts))

    async def put_pending(self, sid: str, ctx: dict[str, Any]) -> None:
        await self.r.set(self._k("pending", sid), json.dumps({**ctx, "created": time.time()}), ex=PENDING_TTL_S)

    async def has_pending(self, sid: str) -> bool:
        return bool(await self.r.exists(self._k("pending", sid)))

    async def pop_pending(self, sid: str) -> dict[str, Any] | None:
        raw = await self.r.getdel(self._k("pending", sid))  # atomic: only one replica gets it
        return json.loads(raw) if raw else None

    async def allow(self, bucket: str, key: str, limit: int, window_s: float) -> bool:
        """Sliding window on a sorted set. Add first, then count: two replicas racing for
        the last slot both see the other's entry, so at worst both are refused."""
        k = self._k("rl", bucket, key)
        now = time.time()
        member = f"{now}:{uuid.uuid4().hex[:8]}"
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(k, 0, now - window_s)
            pipe.zadd(k, {member: now})
            pipe.zcard(k)
            pipe.expire(k, int(window_s) + 1)
            _, _, count, _ = await pipe.execute()
        if count > limit:
            await self.r.zrem(k, member)
            return False
        return True

    async def save_checkpoint(self, sid: str, data: dict[str, Any]) -> None:
        await self.r.set(self._k("cp", sid), json.dumps(data), ex=CHECKPOINT_TTL_S)

    async def load_checkpoint(self, sid: str) -> dict[str, Any] | None:
        raw = await self.r.get(self._k("cp", sid))
        return json.loads(raw) if raw else None

    async def delete_checkpoint(self, sid: str) -> None:
        await self.r.delete(self._k("cp", sid))

    async def claim_owner(self, sid: str, instance: str) -> str | None:
        prev = await self.r.set(self._k("owner", sid), instance, ex=OWNER_TTL_S, get=True)
        return prev if prev and prev != instance else None

    async def refresh_owner(self, sid: str, instance: str) -> None:
        k = self._k("owner", sid)
        if await self.r.get(k) == instance:
            await self.r.expire(k, OWNER_TTL_S)

    async def release_owner(self, sid: str, instance: str) -> None:
        k = self._k("owner", sid)
        if await self.r.get(k) == instance:
            await self.r.delete(k)

    async def owner_of(self, sid: str) -> str | None:
        return await self.r.get(self._k("owner", sid))

    async def send_control(self, instance: str, msg: dict[str, Any]) -> None:
        await self.r.publish(self._k("ctl", instance), json.dumps(msg))

    async def start_control(self, instance: str, handler: ControlHandler) -> None:
        self._pubsub = self.r.pubsub()
        await self._pubsub.subscribe(self._k("ctl", instance))

        async def run() -> None:
            while True:
                try:
                    m = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("redis_control_receive_failed")
                    await asyncio.sleep(1.0)
                    continue
                if not m or m.get("type") != "message":
                    continue
                try:
                    await handler(json.loads(m["data"]))
                except Exception:
                    log.exception("control_message_failed")

        self._listener = asyncio.create_task(run())

    async def ping(self) -> bool:
        try:
            return bool(await self.r.ping())
        except Exception:
            return False

    async def close(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._listener
        if self._pubsub is not None:
            with contextlib.suppress(Exception):
                await self._pubsub.aclose()
        with contextlib.suppress(Exception):
            await self.r.aclose()


def build_store(redis_url: str) -> SharedStore:
    return RedisStore.from_url(redis_url) if redis_url else MemoryStore()
