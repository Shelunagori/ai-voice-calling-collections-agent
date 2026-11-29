"""Small audio helpers (PCM16 mono).

`audioop` is deprecated/removed in modern Python, so G.711 mu-law and the simple
8k<->16k resampling needed for Twilio Media Streams are implemented here.

The per-frame functions run for every 20 ms of every live call, so they are vectorised
with numpy (a pure-Python per-sample loop cost ~0.3 % of a core per call and capped one
process at ~250 concurrent calls in the load test). The maths is unchanged: same tables,
same floor division and truncation, so the output is byte-identical to the old loops
(tests/test_audio_vectorised.py).
"""

from __future__ import annotations

import math
from array import array

import numpy as np

_BIAS = 0x84
_CLIP = 32635


def _linear_to_ulaw(sample: int) -> int:
    sign = 0x80 if sample < 0 else 0
    if sample < 0:
        sample = -sample
    sample = min(sample, _CLIP) + _BIAS
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not (sample & mask):
        exponent -= 1
        mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def _ulaw_to_linear(u: int) -> int:
    u = ~u & 0xFF
    sign = u & 0x80
    exponent = (u >> 4) & 0x07
    mantissa = u & 0x0F
    sample = ((mantissa << 3) + _BIAS) << exponent
    sample -= _BIAS
    return -sample if sign else sample


_ULAW_DECODE = [_ulaw_to_linear(i) for i in range(256)]
_ULAW_ENCODE = bytes(_linear_to_ulaw(i - 32768) for i in range(65536))


_DEC = np.array(_ULAW_DECODE, dtype=np.int16)
_ENC = np.frombuffer(_ULAW_ENCODE, dtype=np.uint8)


def _pcm(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2")


def scale_pcm16(pcm: bytes, gain: float) -> bytes:
    """Multiply PCM16 samples by `gain` (0..1): used to duck agent audio while noise is heard."""
    a = _pcm(pcm)
    return np.trunc(a * float(gain)).astype("<i2").tobytes()


def pcm16_to_ulaw(pcm: bytes) -> bytes:
    a = _pcm(pcm)
    return _ENC[a.astype(np.int32) + 32768].tobytes()


def ulaw_to_pcm16(data: bytes) -> bytes:
    return _DEC[np.frombuffer(data, dtype=np.uint8)].astype("<i2").tobytes()


def upsample_8k_to_16k(pcm: bytes) -> bytes:
    """Linear interpolation: each sample, then the floor-average with the next one."""
    a = _pcm(pcm).astype(np.int32)
    if not len(a):
        return b""
    nxt = np.empty_like(a)
    nxt[:-1] = a[1:]
    nxt[-1] = a[-1]
    out = np.empty(2 * len(a), dtype="<i2")
    out[0::2] = a
    out[1::2] = (a + nxt) // 2
    return out.tobytes()


def downsample_16k_to_8k(pcm: bytes) -> bytes:
    a = _pcm(pcm).astype(np.int32)
    n = len(a) // 2
    return ((a[0 : 2 * n : 2] + a[1 : 2 * n : 2]) // 2).astype("<i2").tobytes()


def rms_dbfs(pcm: bytes) -> float:
    a = _pcm(pcm).astype(np.int64)
    if not len(a):
        return -120.0
    ms = int(np.dot(a, a)) / len(a)  # exact integer sum of squares, as before
    if ms <= 0:
        return -120.0
    return 10 * math.log10(ms / (32768.0**2))


def duration_s(pcm: bytes, sample_rate: int) -> float:
    return len(pcm) / 2 / sample_rate


# ---------------------------------------------------------------- synthetic signals
def synth_tone(seconds: float, sample_rate: int, freq: float = 220.0, amp: float = 0.25) -> bytes:
    n = int(seconds * sample_rate)
    return array("h", (int(amp * 32767 * math.sin(2 * math.pi * freq * i / sample_rate)) for i in range(n))).tobytes()


def synth_speechlike(seconds: float, sample_rate: int, seed: int = 1, amp: float = 0.3) -> bytes:
    """Amplitude-modulated harmonic signal with syllable-rate envelope (~4 Hz).
    Deterministic; used to exercise VAD/turn detection without recorded speech."""
    n = int(seconds * sample_rate)
    f0 = 140 + (seed % 5) * 20
    out = array("h")
    for i in range(n):
        t = i / sample_rate
        env = 0.55 + 0.45 * math.sin(2 * math.pi * 4.0 * t + seed)
        v = sum(math.sin(2 * math.pi * f0 * k * t) / k for k in (1, 2, 3))
        out.append(int(max(-1.0, min(1.0, amp * env * v / 1.8)) * 32767))
    return out.tobytes()


def synth_noise(seconds: float, sample_rate: int, amp: float = 0.02, seed: int = 7) -> bytes:
    """Deterministic pseudo-random background noise (LCG)."""
    n = int(seconds * sample_rate)
    x = seed
    out = array("h")
    for _ in range(n):
        x = (1103515245 * x + 12345) & 0x7FFFFFFF
        out.append(int(((x / 0x7FFFFFFF) * 2 - 1) * amp * 32767))
    return out.tobytes()


def silence(seconds: float, sample_rate: int) -> bytes:
    return bytes(int(seconds * sample_rate) * 2)


def mix(a: bytes, b: bytes) -> bytes:
    x = array("h")
    x.frombytes(a)
    y = array("h")
    y.frombytes(b)
    n = max(len(x), len(y))
    return array(
        "h",
        (max(-32768, min(32767, (x[i] if i < len(x) else 0) + (y[i] if i < len(y) else 0))) for i in range(n)),
    ).tobytes()


def frames(pcm: bytes, sample_rate: int, frame_ms: int = 20) -> list[bytes]:
    size = int(sample_rate * frame_ms / 1000) * 2
    return [pcm[i : i + size] for i in range(0, len(pcm) - size + 1, size)]
