"""Sentinel audio signatures for Mix CI approval carry-forward (order #309).

When Ben approves a sentinel we keep its SHA-256 plus a copy of the approved WAV. A later
re-render with a different hash is compared against that copy; if nothing moved by more than
`THRESHOLD_DB` the approval is carried forward, otherwise Ben is asked again.

Pure standard library (WAV parsing, RMS, a small FFT); numpy is used only as an accelerator
when it happens to be importable.
"""
from __future__ import annotations

import cmath
import hashlib
import math
import struct
import sys
from array import array
from operator import mul
from pathlib import Path
from typing import Any

try:  # optional accelerator
    import numpy as _np  # type: ignore
except Exception:  # pragma: no cover - environment dependent
    _np = None

THRESHOLD_DB = 0.1
WINDOW_MS = 50.0
GATE_DBFS = -75.0       # windows where both clips sit below this are ignored (noise-floor dither)
BAND_RANGE_DB = 60.0    # bands more than this far under the loudest band are ignored
LENGTH_MISMATCH_DB = 99.0
_FFT_N = 8192
_MAX_FRAMES = 24
_THIRD_OCT_CENTERS = [
    50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800, 1000, 1250, 1600, 2000,
    2500, 3150, 4000, 5000, 6300, 8000, 10000, 12500, 16000,
]


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class WavError(ValueError):
    pass


def read_wav(path: str | Path) -> tuple[int, int, Any]:
    """Return (sample_rate, channels, interleaved float samples in [-1, 1])."""
    data = Path(path).read_bytes()
    if len(data) < 12 or data[:4] not in (b"RIFF", b"RF64") or data[8:12] != b"WAVE":
        raise WavError("not a RIFF/WAVE file")
    pos = 12
    fmt = None
    pcm = None
    while pos + 8 <= len(data):
        cid = data[pos:pos + 4]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        body = pos + 8
        if cid == b"fmt ":
            tag, ch, sr, _br, _ba, bits = struct.unpack("<HHIIHH", data[body:body + 16])
            if tag == 0xFFFE and size >= 26:
                tag = struct.unpack("<H", data[body + 24:body + 26])[0]
            fmt = (tag, ch, sr, bits)
        elif cid == b"data":
            end = len(data) if size in (0, 0xFFFFFFFF) or body + size > len(data) else body + size
            pcm = data[body:end]
            break
        pos = body + size + (size & 1)
    if fmt is None or pcm is None:
        raise WavError("missing fmt/data chunk")
    tag, ch, sr, bits = fmt
    if ch < 1 or sr < 1:
        raise WavError("bad fmt chunk")
    if tag == 1 and bits == 16:
        arr = array("h"); scale = 32768.0
    elif tag == 1 and bits == 32:
        arr = array("i"); scale = 2147483648.0
    elif tag == 1 and bits == 24:
        n = len(pcm) // 3
        buf = bytearray(n * 4)
        buf[1::4] = pcm[0:n * 3:3]
        buf[2::4] = pcm[1:n * 3:3]
        buf[3::4] = pcm[2:n * 3:3]
        arr = array("i"); arr.frombytes(bytes(buf)); scale = 2147483648.0
        if sys.byteorder == "big":  # pragma: no cover
            arr.byteswap()
        return sr, ch, _finish(arr, scale, ch)
    elif tag == 3 and bits == 32:
        arr = array("f"); scale = 1.0
    elif tag == 3 and bits == 64:
        arr = array("d"); scale = 1.0
    else:
        raise WavError(f"unsupported WAV format tag={tag} bits={bits}")
    width = arr.itemsize
    arr.frombytes(pcm[: (len(pcm) // width) * width])
    if sys.byteorder == "big":  # pragma: no cover
        arr.byteswap()
    return sr, ch, _finish(arr, scale, ch)


def _finish(arr: array, scale: float, ch: int):
    n = (len(arr) // ch) * ch
    if n != len(arr):
        del arr[n:]
    if _np is not None:
        return _np.asarray(arr, dtype=_np.float64) / scale
    if scale != 1.0:
        inv = 1.0 / scale
        return array("d", (x * inv for x in arr))
    return array("d", arr)


def _sumsq(seg) -> float:
    if _np is not None:
        return float(_np.dot(seg, seg))
    return math.fsum(map(mul, seg, seg)) if len(seg) < 64 else sum(map(mul, seg, seg))


def _db(ratio_pow: float) -> float:
    return 10.0 * math.log10(max(ratio_pow, 1e-30))


def _fft(x: list[complex]) -> list[complex]:
    n = len(x)
    if n == 1:
        return x
    # iterative radix-2
    j = 0
    a = list(x)
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    length = 2
    while length <= n:
        w_len = cmath.exp(-2j * math.pi / length)
        half = length >> 1
        ws = [1 + 0j] * half
        for k in range(1, half):
            ws[k] = ws[k - 1] * w_len
        for start in range(0, n, length):
            for k in range(half):
                u = a[start + k]
                v = a[start + k + half] * ws[k]
                a[start + k] = u + v
                a[start + k + half] = u - v
        length <<= 1
    return a


def _band_levels_db(mono, sr: int) -> list[float | None]:
    """Averaged (Welch) 1/3-octave band power in dB for evenly spaced frames across the clip."""
    n = len(mono)
    if n < _FFT_N:
        return [None] * len(_THIRD_OCT_CENTERS)
    nframes = min(_MAX_FRAMES, max(1, n // _FFT_N))
    starts = [int(i * (n - _FFT_N) / max(1, nframes - 1)) for i in range(nframes)] if nframes > 1 else [0]
    window = [0.5 - 0.5 * math.cos(2 * math.pi * i / _FFT_N) for i in range(_FFT_N)]
    half = _FFT_N // 2
    psd = [0.0] * half
    for s in starts:
        if _np is not None:
            seg = _np.asarray(mono[s:s + _FFT_N]) * _np.asarray(window)
            sp = _np.abs(_np.fft.rfft(seg)) ** 2
            for k in range(half):
                psd[k] += float(sp[k])
        else:
            seg = [mono[s + i] * window[i] for i in range(_FFT_N)]
            sp = _fft([complex(v, 0.0) for v in seg])
            for k in range(half):
                z = sp[k]
                psd[k] += z.real * z.real + z.imag * z.imag
    bin_hz = sr / _FFT_N
    out: list[float | None] = []
    for fc in _THIRD_OCT_CENTERS:
        lo, hi = fc / 2 ** (1 / 6), fc * 2 ** (1 / 6)
        if hi >= sr / 2:
            out.append(None)
            continue
        i0, i1 = max(1, int(math.ceil(lo / bin_hz))), min(half, int(math.floor(hi / bin_hz)) + 1)
        if i1 <= i0:
            out.append(None)
            continue
        out.append(_db(sum(psd[i0:i1])))
    return out


def compare_wavs(approved: str | Path, candidate: str | Path, *, threshold_db: float = THRESHOLD_DB) -> dict[str, Any]:
    """Sample-aligned comparison: broadband RMS, 50 ms window RMS and 1/3-octave band levels.

    Returns {"max_db", "rms_db", "window_db", "band_db", "within": bool, "reason"}; every *_db is an
    absolute dB difference. Different sample rate / channel count / duration => max_db=99 (changed).
    """
    sr_a, ch_a, a = read_wav(approved)
    sr_b, ch_b, b = read_wav(candidate)
    res: dict[str, Any] = {"rms_db": None, "window_db": None, "band_db": None, "reason": ""}
    if sr_a != sr_b or ch_a != ch_b:
        res.update(max_db=LENGTH_MISMATCH_DB, within=False, reason=f"format differs ({sr_a}Hz/{ch_a}ch vs {sr_b}Hz/{ch_b}ch)")
        return res
    fa, fb = len(a) // ch_a, len(b) // ch_b
    win = max(1, int(sr_a * WINDOW_MS / 1000.0))
    if abs(fa - fb) > win:
        res.update(max_db=LENGTH_MISMATCH_DB, within=False, reason=f"length differs ({fa} vs {fb} frames)")
        return res
    nf = min(fa, fb)
    if nf == 0:
        res.update(max_db=LENGTH_MISMATCH_DB, within=False, reason="empty audio")
        return res
    a, b = a[: nf * ch_a], b[: nf * ch_a]
    gate_pow = 10 ** (GATE_DBFS / 10.0)

    pa, pb = _sumsq(a) / len(a), _sumsq(b) / len(b)
    if max(pa, pb) < gate_pow:
        rms_db = 0.0 if (pa < gate_pow and pb < gate_pow) else abs(_db(pa) - _db(pb))
    else:
        rms_db = abs(_db(pa) - _db(pb))
    res["rms_db"] = rms_db

    wlen = win * ch_a
    worst_w = 0.0
    for off in range(0, len(a) - wlen + 1, wlen):
        wa = _sumsq(a[off:off + wlen]) / wlen
        wb = _sumsq(b[off:off + wlen]) / wlen
        if wa < gate_pow and wb < gate_pow:
            continue
        worst_w = max(worst_w, abs(_db(wa) - _db(wb)))
    res["window_db"] = worst_w

    def _mono(x):
        if ch_a == 1:
            return x
        if _np is not None:
            return x.reshape(-1, ch_a).mean(axis=1)
        return array("d", (sum(x[i:i + ch_a]) / ch_a for i in range(0, len(x), ch_a)))

    la, lb = _band_levels_db(_mono(a), sr_a), _band_levels_db(_mono(b), sr_a)
    peak = max([v for v in la + lb if v is not None] or [0.0])
    worst_b = 0.0
    for va, vb in zip(la, lb):
        if va is None or vb is None:
            continue
        if max(va, vb) < peak - BAND_RANGE_DB:
            continue
        worst_b = max(worst_b, abs(va - vb))
    res["band_db"] = worst_b

    res["max_db"] = max(rms_db, worst_w, worst_b)
    res["within"] = bool(res["max_db"] <= threshold_db)
    return res
