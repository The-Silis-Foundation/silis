"""
silis/core/mcp/tunnel.py
Zero-setup Cloudflare Quick Tunnel (cloudflared) manager for `silis -mcp --tunnel`.
"""

import atexit
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from typing import Optional


_TRYCLOUDFLARE_RX = re.compile(r"(https://[A-Za-z0-9-]+\.trycloudflare\.com)")


def parse_trycloudflare_url(text: str) -> Optional[str]:
    m = _TRYCLOUDFLARE_RX.search(text or "")
    return m.group(1) if m else None


def _cloudflared_release_url() -> str:
    arch = (platform.machine() or "").lower()
    if arch in ("aarch64", "arm64"):
        asset = "cloudflared-linux-arm64"
    elif arch in ("x86_64", "amd64"):
        asset = "cloudflared-linux-amd64"
    else:
        raise RuntimeError(f"Unsupported architecture '{arch}' for automatic cloudflared download.")
    return f"https://github.com/cloudflare/cloudflared/releases/latest/download/{asset}"


def ensure_cloudflared_bin() -> str:
    existing = shutil.which("cloudflared")
    if existing:
        return existing
    local_bin = os.path.expanduser("~/.silis/bin/cloudflared")
    if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
        return local_bin

    url = _cloudflared_release_url()
    os.makedirs(os.path.dirname(local_bin), exist_ok=True)
    tmp = local_bin + ".download.tmp"
    urllib.request.urlretrieve(url, tmp)
    with open(tmp, "rb") as f:
        magic = f.read(4)
    if magic != b"\x7fELF":
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError(f"Downloaded cloudflared from {url} failed ELF verification.")
    os.replace(tmp, local_bin)
    os.chmod(local_bin, 0o755)
    return local_bin


class CloudflareQuickTunnel:
    def __init__(self, local_port: int, timeout_s: float = 25.0):
        self.local_port = int(local_port)
        self.timeout_s = float(timeout_s)
        self.proc: Optional[subprocess.Popen] = None
        self.public_url: Optional[str] = None
        self._stop_ev = threading.Event()

    def start(self) -> str:
        bin_path = ensure_cloudflared_bin()
        cmd = [
            bin_path,
            "tunnel",
            "--url",
            f"http://127.0.0.1:{self.local_port}",
            "--no-autoupdate",
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        atexit.register(self.stop)

        found_ev = threading.Event()
        err_lines = []

        def _reader():
            assert self.proc is not None and self.proc.stdout is not None
            for line in self.proc.stdout:
                if self._stop_ev.is_set():
                    break
                url = parse_trycloudflare_url(line)
                if url and not self.public_url:
                    self.public_url = url
                    found_ev.set()
                err_lines.append(line.rstrip())
                if len(err_lines) > 40:
                    del err_lines[0]

        th = threading.Thread(target=_reader, name="silis_cloudflared_reader", daemon=True)
        th.start()

        if not found_ev.wait(timeout=self.timeout_s):
            self.stop()
            tail = "\n".join(err_lines[-10:])
            raise RuntimeError(f"Timed out waiting for trycloudflare.com URL after {self.timeout_s}s.\n{tail}")
        return self.public_url  # type: ignore[return-value]

    def stop(self) -> None:
        self._stop_ev.set()
        if self.proc is not None:
            try:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
