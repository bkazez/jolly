"""The output each simq job leaves behind: a bounded log, written while the caller still sees it live."""
import contextlib
import os
import threading
import time
from pathlib import Path

LOG_MAX_BYTES = max(8192, int(os.environ.get("SIMQ_LOG_MAX_BYTES", str(2 * 1024 * 1024))))
LOG_KEEP_BYTES = LOG_MAX_BYTES // 2
LOG_MAX_FILES = 200
LOG_MAX_AGE_SEC = 7 * 86400


def log_dir():
    """In the queue's own folder when a test gives it one."""
    if os.environ.get("SIMQ_LOG_DIR") or os.environ.get("SIMQ_DIR"):
        return Path(os.environ.get("SIMQ_LOG_DIR") or Path(os.environ["SIMQ_DIR"]) / "logs").expanduser()
    return Path.home() / ".local/state/simq/logs"


def job_log_path(job_id):
    return log_dir() / f"{job_id}.log"


def prune_logs(active_ids=()):
    """Delete stale/excess log files so old job logs never fill disk; active jobs are untouched."""
    ldir = log_dir()
    if not ldir.is_dir():
        return
    keep = {str(i) for i in active_ids}
    now = time.time()
    inactive = []
    with contextlib.suppress(OSError):
        for p in ldir.glob("*.log"):
            if p.stem in keep:
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if now - mtime > LOG_MAX_AGE_SEC:
                p.unlink(missing_ok=True)
            else:
                inactive.append((mtime, p))
        if len(inactive) > LOG_MAX_FILES:
            inactive.sort(key=lambda item: item[0])
            for _, p in inactive[: len(inactive) - LOG_MAX_FILES]:
                p.unlink(missing_ok=True)


class RollingLogWriter:
    """Thread-safe bounded append log for a single simq job."""

    def __init__(self, path, max_bytes=LOG_MAX_BYTES, keep_bytes=LOG_KEEP_BYTES):
        self.path = Path(path)
        self.max_bytes = max(4096, int(max_bytes))
        self.keep_bytes = max(2048, min(int(keep_bytes), self.max_bytes // 2))
        self._lock = threading.Lock()
        self._fh = None
        self._size = 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            mode = "r+b" if self.path.exists() else "w+b"
            self._fh = self.path.open(mode)
            self._fh.seek(0, os.SEEK_END)
            self._size = self._fh.tell()
        except OSError:
            self._fh = None

    def write(self, data):
        if not data or self._fh is None:
            return
        with self._lock:
            if self._fh is None:
                return
            try:
                self._fh.write(data)
                self._fh.flush()
                self._size += len(data)
                if self._size > self.max_bytes:
                    self._trim_locked()
            except OSError:
                pass

    def _trim_locked(self):
        self._fh.flush()
        start = max(0, self._size - self.keep_bytes)
        self._fh.seek(start)
        tail = self._fh.read()
        nl = tail.find(b"\n")
        if 0 <= nl < min(4096, len(tail) - 1):
            tail = tail[nl + 1:]
        self._fh.seek(0)
        self._fh.truncate(0)
        self._fh.write(tail)
        self._fh.flush()
        self._size = len(tail)

    def close(self):
        with self._lock:
            if self._fh is not None:
                with contextlib.suppress(OSError):
                    self._fh.flush()
                    self._fh.close()
                self._fh = None


def _write_stream_bytes(stream, fd, data):
    if fd is not None:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                break
            written += n
        return
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        buf.write(data)
        buf.flush()
    else:
        stream.write(data.decode("utf-8", errors="replace"))
        stream.flush()


def tee_pipe(pipe, stream, log_writer):
    """Forward raw bytes from child pipe to caller stream AND log_writer without blocking."""
    caller_ok = True
    try:
        out_fd = stream.fileno()
    except (OSError, ValueError, AttributeError):
        out_fd = None
    try:
        in_fd = pipe.fileno()
        while True:
            try:
                chunk = os.read(in_fd, 8192)
            except InterruptedError:
                continue
            except OSError:
                break
            if not chunk:
                break
            if caller_ok:
                try:
                    _write_stream_bytes(stream, out_fd, chunk)
                except OSError:
                    caller_ok = False
            if log_writer is not None:
                log_writer.write(chunk)
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def _collapse_cr(line):
    if "\r" not in line:
        return line
    parts = [p for p in line.split("\r") if p != ""]
    return parts[-1] if parts else ""


def read_log_tail(path, tail_lines=120, max_bytes=256 * 1024):
    """Read the last TAIL_LINES lines of PATH safely with bounded memory."""
    p = Path(path)
    try:
        size = p.stat().st_size
        if size <= 0:
            return ""
        with p.open("rb") as fh:
            clipped = size > max_bytes
            if clipped:
                fh.seek(size - max_bytes)
            raw = fh.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    if clipped:
        nl = text.find("\n")
        if nl != -1:
            text = text[nl + 1:]
    text = text.replace("\r\n", "\n")
    lines = [_collapse_cr(ln) for ln in text.splitlines()]
    if tail_lines and tail_lines > 0 and len(lines) > tail_lines:
        lines = lines[-tail_lines:]
    return "\n".join(lines)
