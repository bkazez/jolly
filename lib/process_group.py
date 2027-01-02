"""Runs a command that starts others (gcloud starts ssh), and leaves none of them behind."""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading


@contextlib.contextmanager
def _stop_signals_unwind():
    """A SIGTERM or SIGHUP to this process ends the block like an exception. By default it would skip every `finally`,
    and the group, which has a session of its own, does not get the signal itself."""
    if threading.current_thread() is not threading.main_thread():   # only the main thread may set handlers
        yield
        return

    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    before = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGHUP) if signal.getsignal(s) is signal.SIG_DFL}
    try:
        yield
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)


def run(cmd: list[str], *, timeout: float, input=None, text: bool = False) -> subprocess.CompletedProcess:
    """subprocess.run with its output captured, but CMD's whole process group is gone when this returns or raises."""
    with _stop_signals_unwind():
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=text, start_new_session=True)
        try:
            out, err = proc.communicate(input, timeout=timeout)
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):   # macOS: EPERM when only a zombie is left
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                with contextlib.suppress(OSError, ValueError):
                    if pipe:
                        pipe.close()
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
