from collections import deque
import os
import sys
import threading

_LOCK = threading.RLock()
_PAUSE_DEPTH = 0
_RING_BUFFER = deque(maxlen=512)


def is_debug_enabled() -> bool:
    return os.environ.get("SILIS_DEBUG") == "1"


def pause_terminal_output() -> None:
    global _PAUSE_DEPTH
    with _LOCK:
        _PAUSE_DEPTH += 1


def resume_terminal_output() -> None:
    global _PAUSE_DEPTH
    with _LOCK:
        if _PAUSE_DEPTH > 0:
            _PAUSE_DEPTH -= 1
        if _PAUSE_DEPTH == 0 and _RING_BUFFER:
            while _RING_BUFFER:
                line = _RING_BUFFER.popleft()
                sys.stderr.write(line if line.endswith("\n") else line + "\n")
            sys.stderr.flush()


def emit_terminal_line(msg: str) -> None:
    line = str(msg)
    with _LOCK:
        if _PAUSE_DEPTH > 0:
            _RING_BUFFER.append(line)
            return
        sys.stderr.write(line if line.endswith("\n") else line + "\n")
        sys.stderr.flush()


def ui_trace(msg: str) -> None:
    if not is_debug_enabled():
        return
    emit_terminal_line(f"[UI-TRACE] {msg}")
