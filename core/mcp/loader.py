"""
silis/core/mcp/loader.py
Reusable ASCII spinner/loader reusing the exact frames & 100ms cadence from silis/silis.py.
"""

import sys
import threading
import time
from typing import Any, Optional


# Exact frames & timing from SilisIDE (silis/silis.py lines 1115 & 1435)
SILIS_SPINNER_FRAMES = ("-", "\\", "|", "/")
SILIS_SPINNER_INTERVAL_S = 0.1


class SilisAsciiLoader:
    """Thread-safe ASCII spinner context manager for CLI tunnel bring-up and live MCP jobs."""

    FRAMES = SILIS_SPINNER_FRAMES
    INTERVAL_S = SILIS_SPINNER_INTERVAL_S

    def __init__(
        self,
        message: str = "Working...",
        stream: Any = None,
        show_elapsed: bool = True,
        enabled: bool = True,
    ):
        self._message = str(message or "Working...")
        self._stream = stream if stream is not None else sys.stderr
        self._show_elapsed = bool(show_elapsed)
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_at = 0.0
        self._idx = 0
        self._last_len = 0
        self._stopped = False

    def _is_tty(self) -> bool:
        try:
            return bool(self._stream.isatty())
        except Exception:
            return False

    def _write_safe(self, text: str) -> None:
        try:
            self._stream.write(text)
            self._stream.flush()
        except Exception:
            pass

    def set_message(self, message: str) -> None:
        with self._lock:
            self._message = str(message or "")

    def _render_frame_locked(self) -> str:
        frame = self.FRAMES[self._idx % len(self.FRAMES)]
        self._idx += 1
        elapsed = time.time() - self._started_at
        if self._show_elapsed:
            return f"[{frame}] {self._message} ({elapsed:.1f}s)"
        return f"[{frame}] {self._message}"

    def _run(self) -> None:
        while not self._stop_ev.wait(self.INTERVAL_S):
            with self._lock:
                if self._stopped:
                    break
                line = self._render_frame_locked()
                pad = max(0, self._last_len - len(line))
                self._last_len = len(line)
                self._write_safe(f"\r{line}{' ' * pad}")

    def start(self) -> "SilisAsciiLoader":
        if not self._enabled:
            return self
        with self._lock:
            self._started_at = time.time()
            self._idx = 0
            self._last_len = 0
            self._stopped = False
            self._stop_ev.clear()
            if self._is_tty():
                line = self._render_frame_locked()
                self._last_len = len(line)
                self._write_safe(f"\r{line}")
                self._thread = threading.Thread(target=self._run, name="silis_ascii_loader", daemon=True)
                self._thread.start()
            else:
                self._write_safe(f"[-] {self._message}\n")
        return self

    def stop(self, final_msg: Optional[str] = None, ok: bool = True) -> None:
        if not self._enabled:
            return
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._stop_ev.set()
            th = self._thread
            self._thread = None
        if th is not None and th.is_alive():
            th.join(timeout=1.0)
        elapsed = max(0.0, time.time() - (self._started_at or time.time()))
        tag = "[OK]" if ok else "[FAIL]"
        msg = final_msg if final_msg is not None else self._message
        suffix = f" ({elapsed:.1f}s)" if self._show_elapsed else ""
        out = f"{tag} {msg}{suffix}"
        if self._is_tty():
            pad = max(0, self._last_len - len(out))
            self._write_safe(f"\r{out}{' ' * pad}\n")
        else:
            self._write_safe(f"{out}\n")

    def __enter__(self) -> "SilisAsciiLoader":
        return self.start()

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.stop(ok=(exc_type is None))
        return False
