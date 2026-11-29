"""DbRecorder writes events in batches (one transaction each) without losing any."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.domain.scenarios import get_scenario
from app.persistence.db import init_schema, make_engine
from app.persistence.repository import DbRecorder, Repository, _coalesce
from tests.conftest import make_controller


def test_coalesce_keeps_inserts_and_last_status():
    b = [
        ("state", {"n": 1}),
        ("audit", {"a": 1}),
        ("lifecycle", {"to": "X"}),
        ("state", {"n": 2}),
        ("lifecycle", {"to": "Y"}),
    ]
    assert _coalesce(b) == [("audit", {"a": 1}), ("state", {"n": 2}), ("lifecycle", {"to": "Y"})]
    assert _coalesce([("turn.caller", {}), ("turn.agent", {})]) == [("turn.caller", {}), ("turn.agent", {})]


async def _repo(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path}/b.db"
    engine = make_engine(url)
    await init_schema(engine, url, True)
    repo = Repository(engine)
    await repo.seed_demo_data()
    return repo, engine


async def _session(repo):
    sc = get_scenario("A")
    sid = uuid.uuid4()
    now = datetime.now(UTC)
    await repo.create_session(
        session_id=sid, account=sc.account, scenario_key="A", channel="browser", language="en", input_mode="text",
        providers={}, state=make_controller("A")[0].state.snapshot(), started_at=now, retention_days=1,
    )  # fmt: skip
    return sid, sc


def _audit(sid, i, type_="call.status"):
    return {"event_id": str(uuid.uuid4()), "session_id": str(sid), "type": type_, "at": datetime.now(UTC).isoformat(),
            "turn_index": i, "data": {"i": i}}  # fmt: skip


async def test_many_events_few_transactions(tmp_path):
    repo, engine = await _repo(tmp_path)
    sid, sc = await _session(repo)
    rec = DbRecorder(repo, sid, sc.account.account_id, lambda: datetime.now(UTC))
    for i in range(300):  # queued before the writer runs: drained in batches
        await rec.record("audit", _audit(sid, i))
    rec.start()
    await rec.close()
    d = await repo.get_session_detail(sid)
    assert len(d["audit"]) == 300 and rec.failures == 0 and rec.batches <= 3
    await engine.dispose()


async def test_bad_event_does_not_lose_the_batch(tmp_path):
    repo, engine = await _repo(tmp_path)
    sid, sc = await _session(repo)
    rec = DbRecorder(repo, sid, sc.account.account_id, lambda: datetime.now(UTC))
    await rec.record("audit", _audit(sid, 1))
    await rec.record("audit", {"broken": True})  # KeyError inside the batch
    await rec.record("audit", _audit(sid, 2))
    promise = {
        "promise_id": str(uuid.uuid4()), "amount": 30000, "currency": "JPY", "due_date": "2026-12-01",
        "policy_decision_ids": [],
    }  # fmt: skip
    for _ in range(2):  # duplicate promise: savepoint, never aborts the batch
        ev = _audit(sid, 3, "promise.confirmed")
        ev["data"] = promise
        await rec.record("audit", ev)
    rec.start()
    await rec.close()
    d = await repo.get_session_detail(sid)
    assert {e["data"].get("i") for e in d["audit"]} >= {1, 2}
    assert d["promise"] is not None and rec.failures == 1
    await engine.dispose()
