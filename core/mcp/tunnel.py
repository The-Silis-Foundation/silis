"""
silis/core/mcp/tunnel.py
Automated first-run Tailscale Funnel manager and CLI remote risk acknowledgement for `silis -mcp --tunnel`.
"""

import atexit
import datetime
import getpass
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from typing import Any, Optional

from .loader import SilisAsciiLoader


_FUNNEL_CONSENT_RX = re.compile(r"(https://login\.tailscale\.com/f/funnel[^\s]+)")
_REMOTE_CONSENT_VERSION = "1.0"
_TAILSCALE_INSTALL_CMD = "curl -fsSL https://tailscale.com/install.sh | sh"


def _silis_home_dir() -> str:
    env_home = os.environ.get("SILIS_HOME", "").strip()
    return os.path.abspath(os.path.expanduser(env_home)) if env_home else os.path.expanduser("~/.silis")


def _default_consent_path() -> str:
    return os.path.join(_silis_home_dir(), "remote_consent.json")


def _default_tailscale_state_path() -> str:
    return os.path.join(_silis_home_dir(), "tailscale_state.json")


def ensure_remote_risk_consent(
    accept_flag: bool = False,
    consent_path: Optional[str] = None,
    stdin: Any = None,
    stdout: Any = None,
) -> bool:
    """
    Require explicit user acknowledgement of remote MCP exposure risks and GNU AGPLv3
    Sections 15 & 16 (Disclaimer of Warranty & Limitation of Liability) before
    starting --tunnel or --public-url.
    """
    if accept_flag:
        return True

    cpath = consent_path or _default_consent_path()
    if os.path.isfile(cpath):
        try:
            with open(cpath, "r", encoding="utf-8") as f:
                rec = json.load(f)
            if isinstance(rec, dict) and rec.get("accepted") is True and rec.get("version") == _REMOTE_CONSENT_VERSION:
                return True
        except Exception:
            pass

    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    banner = (
        "\n"
        "+------------------------------------------------------------------------------+\n"
        "|                   SILIS REMOTE MCP SECURITY & RISK NOTICE                    |\n"
        "+------------------------------------------------------------------------------+\n"
        "| Starting `silis -mcp --tunnel` / `--public-url` exposes this Silis instance  |\n"
        "| over public HTTPS (Tailscale Funnel) and allows connected third-party AI     |\n"
        "| services to read/write project files and run EDA tools inside your jailed    |\n"
        "| workspace.                                                                   |\n"
        "|                                                                              |\n"
        "| GNU AGPLv3 Sections 15 (Disclaimer of Warranty) & 16 (Limitation of          |\n"
        "| Liability): Silis is provided \"AS IS\", WITHOUT WARRANTY OF ANY KIND.         |\n"
        "| You assume sole responsibility for all security, data-exposure, and          |\n"
        "| operational risk; the authors and maintainers bear no liability for damages  |\n"
        "| arising from remote access.                                                  |\n"
        "+------------------------------------------------------------------------------+\n"
    )
    out_stream.write(banner)
    out_stream.flush()

    is_tty = False
    try:
        is_tty = bool(in_stream.isatty())
    except Exception:
        is_tty = False

    if not is_tty:
        out_stream.write(
            "[ERROR] Remote MCP consent required. Re-run interactively or pass --accept-remote-risk.\n"
        )
        out_stream.flush()
        raise SystemExit(2)

    out_stream.write("Type 'I ACCEPT' to acknowledge and continue: ")
    out_stream.flush()
    reply = in_stream.readline()
    if reply.strip() != "I ACCEPT":
        out_stream.write("[ABORTED] Remote MCP risk notice was not accepted.\n")
        out_stream.flush()
        raise SystemExit(2)

    os.makedirs(os.path.dirname(cpath), exist_ok=True)
    payload = {
        "accepted": True,
        "version": _REMOTE_CONSENT_VERSION,
        "license": "AGPL-3.0",
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    tmp = cpath + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, cpath)
    return True


def parse_funnel_consent_url(text: str) -> Optional[str]:
    m = _FUNNEL_CONSENT_RX.search(text or "")
    return m.group(1) if m else None


def _current_username() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USER") or "root"


def _ensure_tailscale_installed(stdin: Any = None, stdout: Any = None) -> str:
    existing = shutil.which("tailscale")
    if existing:
        return existing

    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    is_tty = False
    try:
        is_tty = bool(in_stream.isatty())
    except Exception:
        is_tty = False

    if not is_tty:
        raise RuntimeError(
            f"Tailscale CLI ('tailscale') is not installed. Install it first:\n  {_TAILSCALE_INSTALL_CMD}"
        )

    out_stream.write(f"[SILIS-MCP] 'tailscale' not found. Install official Tailscale Linux client now? [Y/n]: ")
    out_stream.flush()
    ans = in_stream.readline().strip().lower()
    if ans not in ("", "y", "yes"):
        raise RuntimeError(f"Tailscale installation declined. Manual install command:\n  {_TAILSCALE_INSTALL_CMD}")

    subprocess.run(["sh", "-c", _TAILSCALE_INSTALL_CMD], check=True)
    installed = shutil.which("tailscale")
    if not installed:
        raise RuntimeError("Tailscale installer completed, but 'tailscale' binary was not found on PATH.")
    return installed


def _query_tailscale_status(ts_bin: str) -> dict:
    proc = subprocess.run([ts_bin, "status", "--json"], capture_output=True, text=True, timeout=15)
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(proc.stdout or "{}")
    except Exception:
        return {}


def _query_tailscale_prefs(ts_bin: str) -> dict:
    proc = subprocess.run([ts_bin, "debug", "prefs"], capture_output=True, text=True, timeout=15)
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(proc.stdout or "{}")
    except Exception:
        return {}


def _can_manage_funnel_without_sudo(ts_bin: str) -> bool:
    try:
        proc = subprocess.run([ts_bin, "funnel", "status"], capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            return True
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).lower()
        if any(tok in out for tok in ("must be root", "operator", "permission denied", "access denied")):
            return False
    except Exception:
        pass
    return False


def _load_tailscale_state(state_path: Optional[str] = None) -> dict:
    p = state_path or _default_tailscale_state_path()
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_tailscale_state(dns_name: str, operator_configured: bool, state_path: Optional[str] = None) -> None:
    p = state_path or _default_tailscale_state_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(
            {
                "dns_name": dns_name,
                "operator_configured": bool(operator_configured),
                "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            },
            f,
            indent=2,
        )
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


class TailscaleFunnel:
    """Automated first-run Tailscale Funnel manager for `silis -mcp --tunnel`."""

    def __init__(self, local_port: int, timeout_s: float = 120.0, headless: bool = False, state_path: Optional[str] = None):
        self.local_port = int(local_port)
        self.timeout_s = float(timeout_s)
        self.headless = bool(headless)
        self.state_path = state_path
        self.proc: Optional[subprocess.Popen] = None
        self.public_url: Optional[str] = None
        self.ts_bin: Optional[str] = None
        self._stop_ev = threading.Event()
        self._stopped = False
        self._lock = threading.RLock()

    def _ensure_ready(self) -> str:
        ts_bin = _ensure_tailscale_installed()
        self.ts_bin = ts_bin
        user = _current_username()

        status = _query_tailscale_status(ts_bin)
        backend_state = str(status.get("BackendState") or "")
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0

        if backend_state != "Running":
            cmd = [ts_bin, "up", f"--operator={user}"] if is_root else ["sudo", ts_bin, "up", f"--operator={user}"]
            print(f"[SILIS-MCP] Tailscale is not running (state={backend_state or 'unknown'}). Running: {' '.join(cmd)}")
            subprocess.run(cmd, check=True)
            status = _query_tailscale_status(ts_bin)
            self_node = status.get("Self") or {}
            dns_name = str(self_node.get("DNSName") or "").rstrip(".")
            if dns_name:
                _save_tailscale_state(dns_name, True, self.state_path)
        else:
            self_node = status.get("Self") or {}
            dns_name = str(self_node.get("DNSName") or "").rstrip(".")
            cached = _load_tailscale_state(self.state_path)
            already_ready = (
                is_root
                or (cached.get("operator_configured") is True and cached.get("dns_name") == dns_name and bool(dns_name))
                or _can_manage_funnel_without_sudo(ts_bin)
            )
            if already_ready:
                if dns_name and cached.get("dns_name") != dns_name:
                    _save_tailscale_state(dns_name, True, self.state_path)
                print(f"[SILIS-MCP] Tailscale ready ({dns_name or 'tailnet'}) — starting Funnel...")
            else:
                prefs = _query_tailscale_prefs(ts_bin)
                op_user = str(prefs.get("OperatorUser") or "")
                if op_user != user:
                    cmd = ["sudo", ts_bin, "set", f"--operator={user}"]
                    print(f"[SILIS-MCP] Granting non-root Tailscale operator permission to '{user}' once...")
                    subprocess.run(cmd, check=True)
                if dns_name:
                    _save_tailscale_state(dns_name, True, self.state_path)

        self_node = status.get("Self") or {}
        dns_name = str(self_node.get("DNSName") or "").rstrip(".")
        if not dns_name:
            raise RuntimeError(
                "Could not determine Tailscale MagicDNS hostname from `tailscale status --json`. "
                "Ensure MagicDNS is enabled in your tailnet admin console."
            )
        return f"https://{dns_name}"

    def prepare(self) -> str:
        if not self.public_url:
            self.public_url = self._ensure_ready()
        return self.public_url

    def start(self) -> str:
        pub_url = self.prepare()
        self.public_url = pub_url
        assert self.ts_bin is not None

        cmd = [self.ts_bin, "funnel", "--https=443", f"http://127.0.0.1:{self.local_port}"]
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        atexit.register(self.stop)
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    prev = signal.getsignal(sig)
                    def _sig_handler(signum, frame, _prev=prev):
                        self.stop()
                        if callable(_prev) and _prev not in (signal.SIG_IGN, signal.SIG_DFL):
                            _prev(signum, frame)
                        elif signum == signal.SIGINT:
                            raise KeyboardInterrupt
                        else:
                            raise SystemExit(0)
                    signal.signal(sig, _sig_handler)
                except Exception:
                    pass

        consent_opened = False
        err_lines = []

        def _reader():
            nonlocal consent_opened
            assert self.proc is not None and self.proc.stdout is not None
            for line in self.proc.stdout:
                if self._stop_ev.is_set():
                    break
                sline = line.rstrip()
                if sline:
                    err_lines.append(sline)
                    if len(err_lines) > 40:
                        del err_lines[0]
                curl = parse_funnel_consent_url(line)
                if curl and not consent_opened:
                    consent_opened = True
                    sys.stderr.write(f"\n[SILIS-MCP] Enable Tailscale Funnel consent at:\n  {curl}\n")
                    sys.stderr.flush()
                    if not self.headless:
                        try:
                            webbrowser.open(curl)
                        except Exception:
                            pass

        th = threading.Thread(target=_reader, name="silis_tailscale_funnel_reader", daemon=True)
        th.start()

        probe_url = f"{pub_url}/.well-known/oauth-protected-resource"
        deadline = time.time() + self.timeout_s
        ready = False
        with SilisAsciiLoader(f"Waiting for Tailscale Funnel ({pub_url})...", stream=sys.stderr) as loader:
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    loader.stop(final_msg="Tailscale Funnel exited unexpectedly.", ok=False)
                    tail = "\n".join(err_lines[-10:])
                    self.stop()
                    raise RuntimeError(f"Tailscale Funnel process exited with code {self.proc.returncode}.\n{tail}")
                if _probe_public_dns_edge(pub_url, timeout_s=3.0):
                    ready = True
                    loader.stop(final_msg=f"Tailscale Funnel ready at {pub_url}", ok=True)
                    break
                time.sleep(0.5)

        if not ready:
            self.stop()
            tail = "\n".join(err_lines[-10:])
            raise RuntimeError(f"Timed out waiting for Tailscale Funnel at {probe_url} after {self.timeout_s}s.\n{tail}")
        return pub_url

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._stop_ev.set()
            proc = self.proc
            self.proc = None
            ts_bin = self.ts_bin or shutil.which("tailscale")
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if ts_bin:
            try:
                subprocess.run([ts_bin, "funnel", "--https=443", "off"], capture_output=True, timeout=10)
            except Exception:
                pass


_CLOUDFLARE_URL_RX = re.compile(r"(https://[a-zA-Z0-9-]+\.trycloudflare\.com)")


def _resolve_public_dns_ip(host: str, timeout_s: float = 2.0) -> Optional[str]:
    """Resolves an A record via public DNS (8.8.8.8 / 1.1.1.1) to bypass local MagicDNS."""
    import socket as _sock
    import struct as _struct
    if not host:
        return None
    qname = b"".join(bytes([len(lbl)]) + lbl.encode("ascii") for lbl in host.strip(".").split(".") if lbl) + b"\x00"
    pkt = b"\xab\xcd\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + qname + b"\x00\x01\x00\x01"
    for dns_ip in ("8.8.8.8", "1.1.1.1"):
        try:
            with _sock.socket(_sock.AF_INET, _sock.SOCK_DGRAM) as s:
                s.settimeout(timeout_s)
                s.sendto(pkt, (dns_ip, 53))
                resp, _ = s.recvfrom(512)
            if len(resp) < 12:
                continue
            ancount = _struct.unpack("!H", resp[6:8])[0]
            if ancount == 0:
                continue
            # Skip header (12) + question (qname + 4)
            pos = 12 + len(qname) + 4
            for _ in range(ancount):
                if pos >= len(resp):
                    break
                if (resp[pos] & 0xC0) == 0xC0:
                    pos += 2
                else:
                    while pos < len(resp) and resp[pos] != 0:
                        pos += resp[pos] + 1
                    pos += 1
                if pos + 10 > len(resp):
                    break
                rtype, _rclass, _ttl, rdlen = _struct.unpack("!HHIH", resp[pos : pos + 10])
                pos += 10
                if rtype == 1 and rdlen == 4 and pos + 4 <= len(resp):
                    return ".".join(str(b) for b in resp[pos : pos + 4])
                pos += rdlen
        except Exception:
            continue
    return None


def _probe_public_dns_edge(pub_url: str, timeout_s: float = 3.0) -> bool:
    """Verifies public edge reachability via 8.8.8.8/1.1.1 DNS + TLS HEAD probe."""
    import socket as _sock
    import ssl as _ssl
    parsed = urllib.parse.urlparse(pub_url)
    host = parsed.hostname or ""
    if not host:
        return False
    edge_ip = _resolve_public_dns_ip(host, timeout_s=min(2.0, timeout_s))
    if edge_ip:
        try:
            ctx = _ssl.create_default_context()
            with _sock.create_connection((edge_ip, 443), timeout=timeout_s) as raw_sock:
                with ctx.wrap_socket(raw_sock, server_hostname=host) as ssock:
                    req = f"HEAD /.well-known/oauth-protected-resource HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"
                    ssock.sendall(req.encode("ascii"))
                    status_line = ssock.recv(256).decode("ascii", errors="ignore")
                    return "200" in status_line.split("\r\n", 1)[0]
        except Exception:
            return False
    # Fallback when UDP 53 to 8.8.8.8/1.1.1 is blocked
    try:
        req = urllib.request.Request(f"{pub_url.rstrip('/')}/.well-known/oauth-protected-resource", method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.status == 200
    except Exception:
        return False


class CloudflareTunnel:
    """Manages `cloudflared tunnel --url http://127.0.0.1:<port> --no-autoupdate`."""

    def __init__(self, local_port: int, timeout_s: float = 30.0):
        self.local_port = int(local_port)
        self.timeout_s = float(timeout_s)
        self.cf_bin: Optional[str] = None
        self.public_url: Optional[str] = None
        self.proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._stopped = False

    def prepare(self) -> str:
        cf_bin = shutil.which("cloudflared")
        if not cf_bin:
            cand = os.path.expanduser("~/.local/bin/cloudflared")
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                cf_bin = cand
        if not cf_bin:
            raise RuntimeError("cloudflared CLI ('cloudflared') is not installed.")
        self.cf_bin = cf_bin
        return ""

    def start(self) -> str:
        if not self.cf_bin:
            self.prepare()
        assert self.cf_bin is not None
        self._stopped = False
        self._stop_ev.clear()
        self.public_url = None
        cmd = [self.cf_bin, "tunnel", "--url", f"http://127.0.0.1:{self.local_port}", "--no-autoupdate"]
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        atexit.register(self.stop)
        err_lines: list = []

        def _reader():
            assert self.proc is not None and self.proc.stdout is not None
            for line in self.proc.stdout:
                if self._stop_ev.is_set():
                    break
                sline = line.rstrip()
                if sline:
                    err_lines.append(sline)
                    if len(err_lines) > 40:
                        del err_lines[0]
                    m = _CLOUDFLARE_URL_RX.search(sline)
                    if m and not self.public_url:
                        self.public_url = m.group(1).rstrip("/")

        th = threading.Thread(target=_reader, name="silis_cloudflared_reader", daemon=True)
        th.start()

        deadline = time.time() + self.timeout_s
        with SilisAsciiLoader("Waiting for Cloudflare Quick Tunnel...", stream=sys.stderr) as loader:
            while time.time() < deadline:
                if self.public_url:
                    loader.stop(final_msg=f"Cloudflare Quick Tunnel ready at {self.public_url}", ok=True)
                    return self.public_url
                if self.proc.poll() is not None:
                    loader.stop(final_msg="Cloudflare Quick Tunnel exited unexpectedly.", ok=False)
                    tail = "\n".join(err_lines[-10:])
                    self.stop()
                    raise RuntimeError(f"cloudflared exited with code {self.proc.returncode}.\n{tail}")
                time.sleep(0.25)

        self.stop()
        tail = "\n".join(err_lines[-10:])
        raise RuntimeError(f"Timed out waiting for Cloudflare Quick Tunnel after {self.timeout_s}s.\n{tail}")

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._stop_ev.set()
            proc = self.proc
            self.proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
