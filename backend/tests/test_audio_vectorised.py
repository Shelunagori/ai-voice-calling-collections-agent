"""The numpy audio path must be byte-identical to the original per-sample loops."""

from __future__ import annotations

import math
import random
from array import array

import pytest

from app.voice import audio
from app.voice.audio import _ULAW_DECODE, _ULAW_ENCODE


# Reference implementations: the pre-numpy code, verbatim.
def ref_pcm16_to_ulaw(pcm):
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    return bytes(_ULAW_ENCODE[s + 32768] for s in a)


def ref_ulaw_to_pcm16(data):
    return array("h", (_ULAW_DECODE[b] for b in data)).tobytes()


def ref_upsample(pcm):
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    out = array("h")
    for i, s in enumerate(a):
        nxt = a[i + 1] if i + 1 < len(a) else s
        out.append(s)
        out.append((s + nxt) // 2)
    return out.tobytes()


def ref_downsample(pcm):
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    return array("h", ((a[i] + a[i + 1]) // 2 for i in range(0, len(a) - 1, 2))).tobytes()


def ref_scale(pcm, gain):
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    return array("h", (int(x * gain) for x in a)).tobytes()


def ref_rms(pcm):
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if not a:
        return -120.0
    ms = sum(s * s for s in a) / len(a)
    return -120.0 if ms <= 0 else 10 * math.log10(ms / (32768.0**2))


rnd = random.Random(11)
CASES = [b"", b"\x01", bytes([0x00, 0x80, 0xFF, 0x7F]) * 80] + [
    bytes(rnd.randrange(256) for _ in range(n)) for n in (2, 3, 159, 160, 320, 641, 3200)
]


@pytest.mark.parametrize("data", CASES)
def test_byte_identical(data):
    assert audio.pcm16_to_ulaw(data) == ref_pcm16_to_ulaw(data)
    assert audio.ulaw_to_pcm16(data) == ref_ulaw_to_pcm16(data)
    assert audio.upsample_8k_to_16k(data) == ref_upsample(data)
    assert audio.downsample_16k_to_8k(data) == ref_downsample(data)
    for g in (0.0, 0.25, 0.5, 1.0):
        assert audio.scale_pcm16(data, g) == ref_scale(data, g)
    assert audio.rms_dbfs(data) == pytest.approx(ref_rms(data), abs=1e-9)
