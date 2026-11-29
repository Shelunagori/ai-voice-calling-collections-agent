"""Text-to-speech audio cache (providers/tts_cache.py)."""

from __future__ import annotations

import contextlib
import json
import re

import pytest
from fastapi.testclient import TestClient

from app.domain.controller import ConversationController
from app.domain.models import Language
from app.domain.responses import Act, ResponsePlan
from app.domain.scenarios import get_scenario
from app.providers.mock import MockTTS
from app.providers.tts_cache import CachingTTS, static_templates
from app.voice.usage import CallUsage, MeteredTTS
from tests.conftest import drain, make_session

ASK_DOB_EN = ResponsePlan(acts=[Act.ASK_DOB], language=Language.EN).render()
COMBO_EN = ResponsePlan(acts=[Act.REPROMPT_SILENCE, Act.ASK_DOB], language=Language.EN).render()
COMBO_JA = ResponsePlan(acts=[Act.REPROMPT_SILENCE, Act.ASK_DOB], language=Language.JA).render()


class FastTTS(MockTTS):
    """Mock TTS without real-time pacing, with a voice id like Cartesia's."""

    def __init__(self, voice_id: str = "v1", model: str = "m1") -> None:
        super().__init__(16000, chars_per_s_en=1e9, chars_per_s_ja=1e9)
        self.voice_id = voice_id
        self.model = model

    async def synthesize(self, text, language, *, context_id):
        self.requests.append({"text": text, "language": language, "context_id": context_id})
        n = max(1, len(text)) * 64  # deterministic, text-dependent audio
        audio = bytes((i * 7 + len(text)) % 251 for i in range(n))
        for i in range(0, len(audio), 640):
            yield audio[i : i + 640]


async def collect(tts, text, lang="en", ctx="c"):
    return b"".join([c async for c in tts.synthesize(text, lang, context_id=ctx)])


def greeting(lang=Language.EN):
    return ConversationController.greeting_text(get_scenario("A").debtor, lang)


# ---------------------------------------------------------------- privacy policy
def test_static_templates_have_no_placeholders():
    st = static_templates()
    assert ASK_DOB_EN in st["en"]
    assert all("{" not in t for lang in st.values() for t in lang)


def test_only_placeholder_free_text_is_shareable():
    c = CachingTTS(FastTTS())
    assert c.is_static(ASK_DOB_EN, "en")
    assert c.is_static(COMBO_EN, "en") and c.is_static(COMBO_JA, "ja")  # joined like render()
    assert not c.is_static(greeting(), "en")  # contains the person's name
    assert not c.is_static("Your outstanding balance is ¥80,000.", "en")
    assert not c.is_static(ASK_DOB_EN + "x", "en")
    assert not c.is_static(ASK_DOB_EN.replace(" ", "", 1), "en")
    assert not c.is_static(ASK_DOB_EN, "ja")  # language matters


def test_greeting_text_matches_controller_start():
    from tests.conftest import make_controller

    for lang in (Language.EN, Language.JA):
        c, _ = make_controller("A", lang=lang)
        assert c.start().plan.render() == greeting(lang)


# ---------------------------------------------------------------- hit / miss
async def test_miss_then_hit_serves_identical_audio_without_provider():
    inner = FastTTS()
    c = CachingTTS(inner)
    first = await collect(c, ASK_DOB_EN)
    second = await collect(c, ASK_DOB_EN)
    assert first == second and len(inner.requests) == 1
    assert (c.hits, c.misses) == (1, 1)
    chunks = [x async for x in c.synthesize(ASK_DOB_EN, "en", context_id="c")]
    assert all(len(x) % 2 == 0 for x in chunks) and max(len(x) for x in chunks) == 3200  # 100 ms PCM16


async def test_personal_text_is_never_stored():
    inner = FastTTS()
    c = CachingTTS(inner)
    await collect(c, greeting())
    await collect(c, greeting())
    assert len(inner.requests) == 2 and not c.is_cached(greeting(), "en")


async def test_cancelled_synthesis_is_not_cached():
    inner = FastTTS()
    c = CachingTTS(inner)
    async with contextlib.aclosing(c.synthesize(ASK_DOB_EN, "en", context_id="c")) as s:
        async for _ in s:
            break  # barge-in after the first chunk
    assert not c.is_cached(ASK_DOB_EN, "en")


async def test_key_depends_on_voice_model_and_language():
    a, b, m = CachingTTS(FastTTS("v1")), CachingTTS(FastTTS("v2")), CachingTTS(FastTTS("v1", "m2"))
    assert (
        len({a.key(ASK_DOB_EN, "en"), b.key(ASK_DOB_EN, "en"), m.key(ASK_DOB_EN, "en"), a.key(ASK_DOB_EN, "ja")}) == 4
    )


async def test_lru_respects_byte_limit():
    c = CachingTTS(FastTTS(), max_bytes=len(ASK_DOB_EN) * 64 + 10)
    await collect(c, ASK_DOB_EN)
    assert c.is_cached(ASK_DOB_EN, "en")
    other = ResponsePlan(acts=[Act.CLOSING], language=Language.EN).render()
    await collect(c, other)
    assert c.stats()["shared_bytes"] <= c.max_bytes and not c.is_cached(ASK_DOB_EN, "en")


# ---------------------------------------------------------------- prepare / prewarm / disk
async def test_prepared_greeting_is_private_and_expires():
    t = [0.0]
    inner = FastTTS()
    c = CachingTTS(inner, private_ttl_s=60, now=lambda: t[0])
    assert await c.prepare(greeting(), "en", context_id="s1")
    n = len(inner.requests)
    await collect(c, greeting())
    assert len(inner.requests) == n  # served from the prepared entry
    t[0] = 61
    assert not c.is_cached(greeting(), "en")


async def test_disk_keeps_shared_entries_but_never_personal_ones(tmp_path):
    c = CachingTTS(FastTTS(), cache_dir=str(tmp_path))
    assert await c.prewarm(["en"]) == len(static_templates()["en"])
    await c.prepare(greeting(), "en", context_id="s1")
    files = list(tmp_path.glob("*.pcm"))
    assert len(files) == len(static_templates()["en"])
    assert all(f.read_bytes() for f in files)
    inner2 = FastTTS()
    c2 = CachingTTS(inner2, cache_dir=str(tmp_path))  # e.g. after a redeploy
    assert await c2.prewarm(["en"]) == 0 and not inner2.requests
    await collect(c2, ASK_DOB_EN)
    assert not inner2.requests and not c2.is_cached(greeting(), "en")


# ---------------------------------------------------------------- metering
async def test_metering_counts_cached_chars_as_not_billed():
    c = CachingTTS(FastTTS())
    u = CallUsage()
    m = MeteredTTS(c, u)
    await collect(m, ASK_DOB_EN)
    await collect(m, ASK_DOB_EN)
    assert u.tts_chars == len(ASK_DOB_EN) and u.tts_chars_cached == len(ASK_DOB_EN) and u.tts_requests == 1


# ---------------------------------------------------------------- in a session
async def test_barge_in_works_on_cached_audio():
    sess, tr, clk, _ = make_session("A", tts_cps=10.0)
    cache = CachingTTS(MockTTS(16000, chars_per_s_en=1e9, chars_per_s_ja=1e9))
    await cache.prewarm(["en"])
    sess.d.tts.inner = cache  # MeteredTTS -> CachingTTS
    await sess.start(run_background=False)
    await drain(sess, clk)
    await sess.on_text("yes this is me")  # reply is ASK_DOB: static, served from cache
    for _ in range(4):
        await clk.advance_async(0.05)
    assert sess.state.value == "AGENT_SPEAKING" and cache.hits >= 1
    await sess.interrupt()
    assert sess.barge_ins and tr.clears
    assert sess.d.usage.tts_chars_cached >= len(ASK_DOB_EN)


# ---------------------------------------------------------------- API: greeting prepared at dial time
def test_start_call_prepares_greeting(tmp_path):
    from datetime import UTC, datetime

    from app.config import settings_for_tests
    from app.domain.clock import FakeClock
    from app.main import create_app
    from app.providers.mock import FakeTelephony
    from tests.test_api import TW_BASE, db_url, fast_providers

    tel = FakeTelephony(auth_token="tw-test-token")
    tel.live = True
    provs = fast_providers(tel)
    inner = FastTTS()
    provs.tts = CachingTTS(inner)
    s = settings_for_tests(
        operator_token="op-secret", telephony_enabled=True, twilio_account_sid="ACtest",
        twilio_auth_token="tw-test-token", twilio_phone_number="+15550001111",
        twilio_webhook_base_url=TW_BASE, demo_call_allowed_numbers="+819012345678", database_url=db_url(tmp_path),
    )  # fmt: skip
    app = create_app(s, providers=provs, policy_clock=FakeClock(datetime(2026, 10, 1, 1, 0, tzinfo=UTC)))
    with TestClient(app) as c:
        r = c.post(
            "/api/operator/calls",
            json={"to": "+819012345678", "scenario": "A", "language": "en"},
            headers={"Authorization": "Bearer op-secret"},
        )
        assert r.json()["status"] == "dialing"
        for _ in range(100):
            if provs.tts.is_cached(greeting(), "en"):
                break
            __import__("time").sleep(0.02)
        assert provs.tts.is_cached(greeting(), "en")
        assert [q["context_id"] for q in inner.requests][-1].startswith("prep:")
        cap = c.get("/api/capabilities").json()["scaling"]["tts_cache"]
        assert cap["private_entries"] == 1


@pytest.mark.parametrize("lang", ["en", "ja"])
def test_every_static_template_is_a_real_rendering(lang):
    plan_texts = {
        ResponsePlan(acts=[a], language=Language(lang)).render()
        for a in Act
        if "{" not in __import__("app.domain.responses", fromlist=["T"]).T[a][Language(lang)]
    }
    assert static_templates()[lang] == {t for t in plan_texts if t}
    json.dumps(sorted(plan_texts))  # serialisable, no surprises
    assert re.compile(r"\{").search("".join(plan_texts)) is None
