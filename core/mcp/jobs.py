"""
silis/core/mcp/jobs.py
Serialized asynchronous EDA job queue and OpenROAD/Yosys/Silis error forensics.
"""

import os
import re
import json
import time
import uuid
import threading
from typing import Any, Callable, Dict, List, Optional


_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_REGISTRY_PATH = os.path.join(_REPO_ROOT, "silis", "docs", "memory", "eda_error_registry.json")


def decode_eda_error(code_or_log_line: str) -> Dict[str, Any]:
    """
    Decodes OpenROAD/Yosys/KLayout/Silis error codes against eda_error_registry.json.
    """
    raw = (code_or_log_line or "").strip()
    data: Dict[str, Any] = {}
    if os.path.isfile(_REGISTRY_PATH):
        try:
            with open(_REGISTRY_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}

    matches: List[Dict[str, Any]] = []
    upper = raw.upper()
    # Extract explicit [ERROR CODE] / CODE-NNNN tokens first
    tokens = set(re.findall(r"\b[A-Z]{2,6}-\d{3,5}\b", upper))
    if upper and upper not in tokens:
        tokens.add(upper)

    for key, info in data.items():
        ku = key.upper()
        if ku in tokens or any(tok in ku or ku in tok for tok in tokens if len(tok) >= 4):
            matches.append({
                "code": key,
                "tool": info.get("tool", "Unknown"),
                "stage": info.get("stage", "Unknown"),
                "severity": info.get("severity", "ERROR"),
                "summary": info.get("summary", ""),
                "root_cause": info.get("root_cause", ""),
                "remedy": info.get("remedy", ""),
            })

    return {
        "query": raw,
        "matched": len(matches) > 0,
        "matches": matches,
    }


class MCPJobManager:
    """
    Manages long-running EDA pipeline jobs with serialized mutation locking,
    progress notifications, tailing, and cooperative cancellation.
    """

    def __init__(self, progress_cb: Optional[Callable[[str, float, str], None]] = None):
        self._lock = threading.RLock()
        self._flow_lock = threading.RLock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._active_project_locks: Dict[str, Dict[str, str]] = {}
        self._progress_cb = progress_cb

    @staticmethod
    def _norm_project_dir(project_dir: Optional[str]) -> Optional[str]:
        if not project_dir:
            return None
        return os.path.realpath(str(project_dir))

    def acquire_project_lock(self, project_dir: Optional[str], owner_id: str, stage: str) -> Optional[str]:
        """Acquire per-project single-writer lock. Raises RuntimeError if another writer is active."""
        norm = self._norm_project_dir(project_dir)
        if not norm:
            return None
        with self._lock:
            existing = self._active_project_locks.get(norm)
            if existing and existing.get("owner_id") != owner_id:
                raise RuntimeError(
                    f"Project '{norm}' is locked by active {existing.get('stage', 'job')} "
                    f"(job_id={existing.get('owner_id')}). Wait for completion or cancel it first."
                )
            self._active_project_locks[norm] = {"owner_id": owner_id, "stage": stage}
        return norm

    def release_project_lock(self, project_dir: Optional[str], owner_id: str) -> None:
        """Release per-project single-writer lock if held by owner_id."""
        norm = self._norm_project_dir(project_dir)
        if not norm:
            return
        with self._lock:
            existing = self._active_project_locks.get(norm)
            if existing and existing.get("owner_id") == owner_id:
                self._active_project_locks.pop(norm, None)

    def submit(
        self,
        name: str,
        fn: Callable[[Callable[[float, str], None], threading.Event], Dict[str, Any]],
        wait_seconds: float = 15.0,
        project_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Starts a background EDA job under the serialized flow lock and per-project single-writer lock.
        Blocks up to wait_seconds; returns final result if finished, else RUNNING handle.
        """
        job_id = f"job_{uuid.uuid4().hex[:10]}"
        norm_proj = self.acquire_project_lock(project_dir, job_id, name)
        done_ev = threading.Event()
        cancel_ev = threading.Event()
        rec: Dict[str, Any] = {
            "job_id": job_id,
            "name": name,
            "status": "PENDING",
            "progress_pct": None,
            "message": "Queued",
            "started_at": time.time(),
            "finished_at": None,
            "result": None,
            "error": None,
            "error_decoded": None,
            "log_tail": [],
            "_done_ev": done_ev,
            "_cancel_ev": cancel_ev,
        }
        with self._lock:
            self._jobs[job_id] = rec

        def _update_progress(pct: Optional[float], msg: str):
            with self._lock:
                elapsed = round(time.time() - rec["started_at"], 1)
                rec["progress_pct"] = round(float(pct), 1) if (pct is not None and float(pct) > 0.0) else None
                rec["message"] = f"{msg} ({elapsed:.0f}s)" if (msg and rec["progress_pct"] is None) else str(msg)
                if msg:
                    pct_lbl = f"[{rec['progress_pct']:.0f}%]" if rec["progress_pct"] is not None else "[...]"
                    rec["log_tail"].append(f"{pct_lbl} {msg}")
                    if len(rec["log_tail"]) > 100:
                        rec["log_tail"] = rec["log_tail"][-100:]
            if self._progress_cb:
                try:
                    self._progress_cb(job_id, pct, msg)
                except Exception:
                    pass

        def _worker():
            with self._flow_lock:
                if cancel_ev.is_set():
                    with self._lock:
                        rec["status"] = "CANCELLED"
                        rec["finished_at"] = time.time()
                    done_ev.set()
                    return
                with self._lock:
                    rec["status"] = "RUNNING"
                _update_progress(0.0, f"Started {name}")
                try:
                    res = fn(_update_progress, cancel_ev)
                    self.release_project_lock(norm_proj, job_id)
                    with self._lock:
                        rec["status"] = "CANCELLED" if cancel_ev.is_set() else "DONE"
                        rec["progress_pct"] = 100.0 if rec["status"] == "DONE" else rec["progress_pct"]
                        rec["result"] = res
                        rec["finished_at"] = time.time()
                        fin_pct = rec["progress_pct"]
                        fin_st = rec["status"]
                    if self._progress_cb:
                        try:
                            self._progress_cb(job_id, fin_pct, f"{name} {fin_st}")
                        except Exception:
                            pass
                except Exception as exc:
                    err_txt = str(exc)
                    is_internal = isinstance(exc, (NameError, AttributeError, TypeError, ImportError, KeyError))
                    self.release_project_lock(norm_proj, job_id)
                    with self._lock:
                        rec["status"] = "FAILED"
                        rec["error"] = f"{type(exc).__name__}: {err_txt}"
                        rec["error_decoded"] = decode_eda_error(err_txt)
                        if is_internal:
                            rec["internal_sdk_error"] = True
                            rec["retryable"] = False
                        rec["finished_at"] = time.time()
                        pct = rec["progress_pct"]
                    if self._progress_cb:
                        try:
                            self._progress_cb(job_id, pct, f"ERROR: {type(exc).__name__}: {err_txt}")
                        except Exception:
                            pass
                finally:
                    self.release_project_lock(norm_proj, job_id)
                    done_ev.set()

        th = threading.Thread(target=_worker, name=f"silis_mcp_{job_id}", daemon=True)
        th.start()

        if wait_seconds and wait_seconds > 0:
            done_ev.wait(timeout=float(wait_seconds))
        return self.get_status(job_id)

    def get_status(self, job_id: str, tail_lines: int = 30) -> Dict[str, Any]:
        with self._lock:
            rec = self._jobs.get(job_id)
            if not rec:
                raise KeyError(f"Unknown job_id '{job_id}'")
            end_t = rec["finished_at"] or time.time()
            return {
                "job_id": rec["job_id"],
                "name": rec["name"],
                "status": rec["status"],
                "progress_pct": rec["progress_pct"],
                "message": rec["message"],
                "duration_s": round(end_t - rec["started_at"], 3),
                "result": rec["result"],
                "error": rec["error"],
                "error_decoded": rec["error_decoded"],
                "log_tail": rec["log_tail"][-max(1, int(tail_lines)):],
            }

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            ids = list(self._jobs.keys())
        return [self.get_status(jid, tail_lines=5) for jid in ids[-20:]]

    def is_busy(self) -> bool:
        with self._lock:
            return any(r["status"] == "RUNNING" for r in self._jobs.values())

    def cancel(self, job_id: str) -> Dict[str, Any]:
        with self._lock:
            rec = self._jobs.get(job_id)
            if not rec:
                raise KeyError(f"Unknown job_id '{job_id}'")
            rec["_cancel_ev"].set()
            if rec["status"] in ("PENDING", "RUNNING"):
                rec["message"] = "Cancellation requested"
        return self.get_status(job_id)
