import os
import sys


def is_debug_enabled() -> bool:
    return os.environ.get("SILIS_DEBUG") == "1"


def ui_trace(msg: str) -> None:
    if is_debug_enabled():
        print(f"[UI-TRACE] {msg}", file=sys.stderr, flush=True)
