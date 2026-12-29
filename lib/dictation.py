"""Speech to words with whisper.cpp on this machine: nothing leaves it, and nothing is billed."""
from __future__ import annotations

import array
import atexit
import http.client
import math
import mimetypes
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import wave
from pathlib import Path

INSTEAD = shlex.split(os.environ.get("TRANSCRIBE_CMD", ""))  # tests put their own transcriber here
WHISPER = Path("~/.local/share/whisper").expanduser()
WHISPER_MODEL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin"
VAD_MODEL = "https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin"
PAGE_SCRIPT = Path(__file__).with_name("dictation.js")

SILENT_PEAK_DBFS = -65.0
BOOST_BELOW_DBFS = -18.0
BOOST_TARGET_DBFS = -3.0
BOOST_MAX_DB = 36.0
SHORT_CLIP_NO_VAD_MAX_S = 30.0
SERVER_IDLE_SECONDS = 900.0

_MIME_SUFFIX = {
    "audio/mp4": ".mp4",
    "video/mp4": ".mp4",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/webm": ".webm",
    "video/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mpeg": ".mp3",
    "audio/flac": ".flac",
}
_PUNCT_ONLY = re.compile(r"[\s\-–—._…,!?]+")
_MARKER_ONLY = re.compile(r"(?:\[[^\]]+\]|\([^)]+\)|\s)+")


class NoWords(RuntimeError):
    pass


class SilentMic(NoWords):
    pass


class EmptyAudio(NoWords):
    pass


def _instead() -> list[str]:
    if INSTEAD:
        return list(INSTEAD)
    raw = os.environ.get("TRANSCRIBE_CMD", "").strip()
    return shlex.split(raw) if raw else []


def _clean_words(raw: str) -> str:
    words = " ".join((raw or "").split())
    if not words:
        return ""
    if _PUNCT_ONLY.fullmatch(words) or _MARKER_ONLY.fullmatch(words):
        return ""
    return words


def _guess_suffix(audio: bytes, kind: str) -> str:
    """Detect container from magic bytes first so missing/empty iOS Safari Content-Type never mislabels MP4 as .webm."""
    if len(audio) >= 12 and audio[4:8] in (b"ftyp", b"moof", b"moov", b"mdat", b"styp", b"free"):
        return ".mp4"
    if audio.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    if audio.startswith(b"OggS"):
        return ".ogg"
    if len(audio) >= 12 and audio[:4] == b"RIFF" and audio[8:12] == b"WAVE":
        return ".wav"
    if audio.startswith(b"fLaC"):
        return ".flac"
    if audio.startswith(b"ID3") or (len(audio) >= 2 and audio[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        return ".mp3"
    base = (kind or "").split(";")[0].strip().lower()
    if base in _MIME_SUFFIX:
        return _MIME_SUFFIX[base]
    return mimetypes.guess_extension(base) or ".webm"


def _wav_levels_and_boost(wav: Path, boosted: Path) -> tuple[float, float, float, Path]:
    """Measure decoded 16k mono PCM WAV duration/peak/RMS and peak-boost quiet audible clips before Silero VAD."""
    with wave.open(str(wav), "rb") as w:
        nframes = w.getnframes()
        rate = w.getframerate() or 16000
        duration_s = nframes / float(rate)
        if nframes <= 0 or duration_s < 0.05:
            return duration_s, -96.0, -96.0, wav
        raw = w.readframes(nframes)
        params = w.getparams()
    samples = array.array("h")
    samples.frombytes(raw[: (len(raw) // 2) * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0.0, -96.0, -96.0, wav
    peak = max(abs(min(samples)), abs(max(samples)))
    peak_dbfs = 20.0 * math.log10(max(peak / 32768.0, 1e-9))
    step = max(1, len(samples) // 16000)
    sub = samples[::step]
    rms = math.sqrt(sum(s * s for s in sub) / max(1, len(sub))) / 32768.0
    rms_dbfs = 20.0 * math.log10(max(rms, 1e-9))
    if SILENT_PEAK_DBFS <= peak_dbfs < BOOST_BELOW_DBFS:
        gain_db = min(BOOST_MAX_DB, BOOST_TARGET_DBFS - peak_dbfs)
        scale = 10.0 ** (gain_db / 20.0)
        scaled = array.array("h", (max(-32767, min(32767, int(round(s * scale)))) for s in samples))
        if sys.byteorder == "big":
            scaled.byteswap()
        with wave.open(str(boosted), "wb") as out:
            out.setparams(params)
            out.writeframes(scaled.tobytes())
        return duration_s, peak_dbfs, rms_dbfs, boosted
    return duration_s, peak_dbfs, rms_dbfs, wav


def _sanitize_error_text(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt:
        return ""
    if txt.lstrip().lower().startswith(("<!doctype", "<html", "<head", "<body")):
        return ""
    return txt[-200:]


class _WhisperServer:
    """Lazy persistent whisper-server keeping the Metal GPU model warm in memory across 1s dictation passes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._port: int = 0
        self._last_used: float = 0.0
        self._reaper: threading.Timer | None = None

    def _stop_locked(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            self._reaper = None
        proc = self._proc
        self._proc = None
        self._port = 0
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass

    def shutdown(self) -> None:
        with self._lock:
            self._stop_locked()

    def _schedule_reap_locked(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()

        def _reap() -> None:
            with self._lock:
                if self._proc is not None and time.monotonic() - self._last_used >= SERVER_IDLE_SECONDS:
                    self._stop_locked()

        timer = threading.Timer(SERVER_IDLE_SECONDS + 5.0, _reap)
        timer.daemon = True
        timer.start()
        self._reaper = timer

    def _ensure_locked(self) -> int:
        if self._proc is not None and self._proc.poll() is None:
            return self._port
        self._stop_locked()
        binary = shutil.which("whisper-server")
        if not binary:
            raise FileNotFoundError("whisper-server not installed")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        cmd = [
            binary,
            "-m", str(model(WHISPER_MODEL)),
            "-l", "en",
            "--host", "127.0.0.1",
            "--port", str(port),
            "--vad", "-vm", str(model(VAD_MODEL)),
            "-vt", "0.35",
            "-sns",
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 30.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                    if r.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.05)
        if not ready:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass
            raise RuntimeError("whisper-server failed to start")
        self._proc = proc
        self._port = port
        return port

    def infer(self, wav: Path, prompt: str, *, use_vad: bool = True) -> str:
        wav_bytes = wav.read_bytes()
        fields = {"response_format": "text", "temperature": "0.0", "prompt": prompt}
        if not use_vad:
            fields["vad"] = "false"
        boundary = uuid.uuid4().hex
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
            for k, v in fields.items()
        ]
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="16k.wav"\r\n'
            f"Content-Type: audio/wav\r\n\r\n".encode("utf-8") + wav_bytes + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        with self._lock:
            port = self._ensure_locked()
            self._last_used = time.monotonic()
            self._schedule_reap_locked()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=45)
                try:
                    conn.request(
                        "POST",
                        "/inference",
                        body,
                        {"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))},
                    )
                    resp = conn.getresponse()
                    out = resp.read().decode("utf-8", "replace")
                finally:
                    conn.close()
                if resp.status != 200:
                    detail = _sanitize_error_text(out)
                    raise RuntimeError(f"whisper-server HTTP {resp.status}: {detail}" if detail else f"whisper-server HTTP {resp.status}")
                return _clean_words(out)
            except Exception:
                self._stop_locked()
                raise


_SERVER = _WhisperServer()
atexit.register(_SERVER.shutdown)


def shutdown_server() -> None:
    _SERVER.shutdown()


def _run_cli(wav: Path, prompt: str, *, use_vad: bool = True, vad_threshold: float = 0.35) -> str:
    command = [
        "whisper-cli", "-m", str(model(WHISPER_MODEL)), "-f", str(wav),
        "-l", "en", "-nt", "-np", "-sns", "--prompt", prompt,
    ]
    if use_vad:
        command += ["--vad", "-vm", str(model(VAD_MODEL)), "-vt", f"{vad_threshold:.2f}"]
    run = subprocess.run(command, capture_output=True, text=True, timeout=45)
    if run.returncode != 0:
        detail = _sanitize_error_text(run.stderr)
        raise RuntimeError(detail or f"{command[0]} failed")
    return _clean_words(run.stdout)


def _transcribe_wav(wav: Path, prompt: str, duration_s: float) -> str:
    use_server = os.environ.get("WHISPER_NO_SERVER") != "1" and bool(shutil.which("whisper-server"))
    if use_server:
        try:
            words = _SERVER.infer(wav, prompt, use_vad=True)
            if not words and duration_s <= SHORT_CLIP_NO_VAD_MAX_S:
                words = _SERVER.infer(wav, prompt, use_vad=False)
            elif not words and shutil.which("whisper-cli"):
                words = _run_cli(wav, prompt, use_vad=True, vad_threshold=0.15)
            return words
        except Exception as exc:
            print(f"dictation: whisper-server fallback to cli: {exc}", file=sys.stderr, flush=True)
    # Without VAD, a pause in a long recording sends whisper into a loop ("I'm approving." 22 times)
    # that swallows the rest of the memo: a 7-minute memo about seven projects reached two.
    words = _run_cli(wav, prompt, use_vad=True, vad_threshold=0.35)
    if not words:
        words = _run_cli(wav, prompt, use_vad=True, vad_threshold=0.15)
    if not words and duration_s <= SHORT_CLIP_NO_VAD_MAX_S:
        words = _run_cli(wav, prompt, use_vad=False)
    return words


def words_in(audio, prompt):
    """What is said in a recording. `prompt` holds the names whisper would otherwise misspell."""
    instead = _instead()
    if instead:
        try:
            run = subprocess.run(instead + [str(audio)], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Whisper timed out.") from exc
        if run.returncode != 0:
            raise RuntimeError(run.stderr.strip()[-300:] or f"{instead[0]} failed")
        words = _clean_words(run.stdout)
        if not words:
            raise NoWords("no words")
        return words

    with tempfile.TemporaryDirectory() as folder:
        wav = Path(folder) / "16k.wav"
        boosted = Path(folder) / "16k_norm.wav"
        try:
            converted = subprocess.run(
                ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-fflags", "+genpts",
                 "-i", str(audio), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
                capture_output=True, text=True, timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Audio conversion timed out.") from exc
        if converted.returncode != 0:
            raise RuntimeError(converted.stderr.strip()[-300:] or "ffmpeg decode failed")
        duration_s, peak_dbfs, _rms_dbfs, target_wav = _wav_levels_and_boost(wav, boosted)
        if duration_s < 0.05:
            raise EmptyAudio("too-short")
        if peak_dbfs < SILENT_PEAK_DBFS:
            if duration_s >= 0.8:
                raise SilentMic("silent-mic")
            raise NoWords("silence")
        try:
            words = _transcribe_wav(target_wav, prompt, duration_s)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Whisper timed out.") from exc
    if not words:
        raise NoWords("no words")
    return words


def dictated_detail(audio: bytes, kind: str, prompt: str) -> tuple[str, str]:
    """Transcribe browser audio bytes and return (words, status) where status is ok/empty/silent-mic/too-short."""
    if not audio:
        return "", "too-short"
    suffix = _guess_suffix(audio, kind)
    with tempfile.NamedTemporaryFile(suffix=suffix) as recording:
        recording.write(audio)
        recording.flush()
        try:
            return words_in(recording.name, prompt), "ok"
        except SilentMic:
            return "", "silent-mic"
        except EmptyAudio:
            return "", "too-short"
        except NoWords:
            return "", "empty"


def dictated(audio, kind, prompt):
    """The words in what a page's microphone recorded, "" for silence."""
    return dictated_detail(audio, kind, prompt)[0]


def model(url):
    path = WHISPER / url.rsplit("/", 1)[1]
    if not path.exists():
        WHISPER.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        subprocess.run(["curl", "-sSfL", "-o", str(part), url], check=True)
        part.rename(path)
    return path
