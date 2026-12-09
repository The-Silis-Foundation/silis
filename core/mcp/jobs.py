"""
silis/core/mcp/jobs.py
Serialized asynchronous EDA job queue and OpenROAD/Yosys/Silis error forensics.
"""

import os
import re
import sys
import json
import time
import uuid
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple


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
        matched_code = ku in tokens or any(tok in ku or ku in tok for tok in tokens if len(tok) >= 4)
        matched_pat = False
        if not matched_code:
            for pat in info.get("patterns", []) or []:
                try:
                    if re.search(pat, raw, re.IGNORECASE):
                        matched_pat = True
                        break
                except re.error:
                    if str(pat).lower() in raw.lower():
                        matched_pat = True
                        break
        if matched_code or matched_pat:
            matches.append({
                "code": key,
                "tool": info.get("tool", "Unknown"),
                "stage": info.get("stage", "Unknown"),
                "severity": info.get("severity", "ERROR"),
                "summary": info.get("summary", ""),
                "root_cause": info.get("root_cause", ""),
                "remedy": info.get("remedy", ""),
                "suggested_fix": info.get("suggested_fix", ""),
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

    def _trim_jobs_locked(self, max_finished: int = 100) -> None:
        finished_ids = [
            jid for jid, r in self._jobs.items()
            if r.get("status") in ("DONE", "FAILED", "CANCELLED")
        ]
        excess = len(finished_ids) - max_finished
        for jid in finished_ids[:max(0, excess)]:
            self._jobs.pop(jid, None)

    def append_log(self, job_id: str, lines: List[str], log_path: Optional[str] = None) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if not rec:
                return
            if log_path:
                rec["log_path"] = log_path
            if lines:
                rec["log_tail"].extend(str(ln).rstrip() for ln in lines if str(ln).strip())
                if len(rec["log_tail"]) > 100:
                    rec["log_tail"] = rec["log_tail"][-100:]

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
            "log_path": None,
            "log_tail": [],
            "_project_dir": norm_proj,
            "_procs": [],
            "_kill_hooks": [],
            "_live_tail_fn": None,
            "_done_ev": done_ev,
            "_cancel_ev": cancel_ev,
        }
        with self._lock:
            self._jobs[job_id] = rec
            self._trim_jobs_locked(100)

        def _update_progress(pct: Optional[float], msg: str, log_path: Optional[str] = None, raw_lines: Optional[List[str]] = None):
            with self._lock:
                if log_path:
                    rec["log_path"] = log_path
                elapsed = round(time.time() - rec["started_at"], 1)
                rec["progress_pct"] = round(float(pct), 1) if (pct is not None and float(pct) > 0.0) else None
                rec["message"] = f"{msg} ({elapsed:.0f}s)" if (msg and rec["progress_pct"] is None) else str(msg)
                if raw_lines:
                    rec["log_tail"].extend(str(ln).rstrip() for ln in raw_lines if str(ln).strip())
                elif msg:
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
            from .loader import SilisAsciiLoader
            loader: Optional[SilisAsciiLoader] = None
            try:
                with self._flow_lock:
                    if cancel_ev.is_set():
                        with self._lock:
                            rec["status"] = "CANCELLED"
                            rec["finished_at"] = time.time()
                        return
                    with self._lock:
                        rec["status"] = "RUNNING"
                    loader = SilisAsciiLoader(f"{name}: starting...", stream=sys.stderr).start()
                    _update_progress(0.0, f"Started {name}")
                    try:
                        def _prog_with_loader(pct: Optional[float], msg: str, log_path: Optional[str] = None, raw_lines: Optional[List[str]] = None):
                            if loader is not None and msg:
                                loader.set_message(f"{name}: {msg}")
                            _update_progress(pct, msg, log_path=log_path, raw_lines=raw_lines)

                        res = fn(_prog_with_loader, cancel_ev)
                        self.release_project_lock(norm_proj, job_id)
                        res_failed = isinstance(res, dict) and (
                            res.get("ok") is False or str(res.get("status", "")).upper() == "FAILED"
                        )
                        with self._lock:
                            if cancel_ev.is_set():
                                rec["status"] = "CANCELLED"
                            elif res_failed:
                                rec["status"] = "FAILED"
                                rec["error"] = res.get("error") or "Job returned FAILED"
                            else:
                                rec["status"] = "DONE"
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
                            tail_txt = "\n".join(rec["log_tail"])
                            if cancel_ev.is_set():
                                rec["status"] = "CANCELLED"
                                rec["message"] = "Cancelled"
                            else:
                                rec["status"] = "FAILED"
                                rec["error"] = f"{type(exc).__name__}: {err_txt}"
                                rec["error_decoded"] = decode_eda_error(f"{tail_txt}\n{err_txt}".strip())
                                if is_internal:
                                    rec["internal_sdk_error"] = True
                                    rec["retryable"] = False
                            rec["finished_at"] = time.time()
                            pct = rec["progress_pct"]
                            st_now = rec["status"]
                        if self._progress_cb:
                            try:
                                cb_msg = f"{name} CANCELLED" if st_now == "CANCELLED" else f"ERROR: {type(exc).__name__}: {err_txt}"
                                self._progress_cb(job_id, pct, cb_msg)
                            except Exception:
                                pass
            finally:
                if loader is not None:
                    with self._lock:
                        st = rec.get("status", "DONE")
                    loader.stop(final_msg=f"{name} {st}", ok=(st == "DONE"))
                self.release_project_lock(norm_proj, job_id)
                done_ev.set()

        th = threading.Thread(target=_worker, name=f"silis_mcp_{job_id}", daemon=True)
        th.start()

        if wait_seconds and wait_seconds > 0:
            done_ev.wait(timeout=float(wait_seconds))
        return self.get_status(job_id)

    def register_process(self, job_id: str, proc: Any) -> None:
        if proc is None:
            return
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is not None and proc not in rec["_procs"]:
                rec["_procs"].append(proc)

    def unregister_process(self, job_id: str, proc: Any) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is not None and proc in rec["_procs"]:
                rec["_procs"].remove(proc)

    def register_kill_hook(self, job_id: str, hook: Callable[[], None]) -> None:
        if hook is None:
            return
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is not None and hook not in rec["_kill_hooks"]:
                rec["_kill_hooks"].append(hook)

    def set_live_tail_fn(
        self, job_id: str, fn: Optional[Callable[[], Tuple[Optional[str], List[str]]]]
    ) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is not None:
                rec["_live_tail_fn"] = fn

    def _get_active_job_id_locked(self) -> Optional[str]:
        for jid, r in self._jobs.items():
            if r.get("status") == "RUNNING":
                return jid
        return None

    def get_status(self, job_id: str, tail_lines: int = 10) -> Dict[str, Any]:
        n_tail = max(1, int(tail_lines))
        live_fn = None
        log_path = None
        is_running = False
        with self._lock:
            rec = self._jobs.get(job_id)
            if not rec:
                raise KeyError(f"Unknown job_id '{job_id}'")
            is_running = rec["status"] == "RUNNING"
            live_fn = rec.get("_live_tail_fn") if is_running else None
            log_path = rec.get("log_path")

        live_lines: List[str] = []
        if is_running:
            if live_fn is not None:
                try:
                    lp, lines = live_fn()
                    if lp:
                        log_path = lp
                    if lines:
                        live_lines = [str(ln).rstrip() for ln in lines if str(ln).strip()][-n_tail:]
                except Exception:
                    pass
            if not live_lines and log_path and os.path.isfile(log_path):
                try:
                    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                        live_lines = [ln.rstrip() for ln in f if ln.strip()][-n_tail:]
                except Exception:
                    pass

        with self._lock:
            rec = self._jobs.get(job_id)
            if not rec:
                raise KeyError(f"Unknown job_id '{job_id}'")
            end_t = rec["finished_at"] or time.time()
            tail_out = live_lines if live_lines else rec["log_tail"][-n_tail:]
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
                "log_path": log_path or rec.get("log_path"),
                "log_tail": tail_out,
            }

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            ids = list(self._jobs.keys())
        return [self.get_status(jid, tail_lines=5) for jid in ids[-20:]]

    def is_busy(self) -> bool:
        with self._lock:
            return any(r["status"] == "RUNNING" for r in self._jobs.values())

    @staticmethod
    def _terminate_proc(proc: Any) -> None:
        if proc is None:
            return
        try:
            if hasattr(proc, "poll"):
                if proc.poll() is not None:
                    return
                proc.terminate()
                try:
                    proc.wait(timeout=0.3)
                except Exception:
                    if proc.poll() is None:
                        proc.kill()
            elif hasattr(proc, "kill") and hasattr(proc, "terminate"):
                proc.terminate()
                if hasattr(proc, "waitForFinished") and not proc.waitForFinished(300):
                    proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def cancel(self, job_id: str) -> Dict[str, Any]:
        procs: List[Any] = []
        hooks: List[Callable[[], None]] = []
        proj_dir: Optional[str] = None
        cb_name = ""
        cb_pct = None
        with self._lock:
            rec = self._jobs.get(job_id)
            if not rec:
                raise KeyError(f"Unknown job_id '{job_id}'")
            rec["_cancel_ev"].set()
            procs = list(rec.get("_procs") or [])
            hooks = list(rec.get("_kill_hooks") or [])
            proj_dir = rec.get("_project_dir")
            if rec["status"] in ("PENDING", "RUNNING"):
                rec["status"] = "CANCELLED"
                rec["message"] = "Cancelled"
                rec["finished_at"] = time.time()
            cb_name = rec.get("name", "")
            cb_pct = rec.get("progress_pct")

        for p in procs:
            self._terminate_proc(p)
        for h in hooks:
            try:
                h()
            except Exception:
                pass
        self.release_project_lock(proj_dir, job_id)
        if self._progress_cb:
            try:
                self._progress_cb(job_id, cb_pct, f"{cb_name} CANCELLED")
            except Exception:
                pass
        return self.get_status(job_id)

    def wait(self, job_id: str, timeout_s: float = 30.0, tail_lines: int = 10) -> Dict[str, Any]:
        with self._lock:
            rec = self._jobs.get(job_id)
            if not rec:
                raise KeyError(f"Unknown job_id '{job_id}'")
            done_ev = rec.get("_done_ev")
        wait_t = max(1.0, min(180.0, float(timeout_s)))
        if done_ev is not None:
            done_ev.wait(timeout=wait_t)
        return self.get_status(job_id, tail_lines=tail_lines)
