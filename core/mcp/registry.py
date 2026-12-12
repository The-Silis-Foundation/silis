"""
silis/core/mcp/registry.py
Tool, Resource, and Prompt registry for the Silis Industrial MCP Server.
Enforces 100% SDK parity and live context-aware Qt6 GUI routing.
"""

import os
import json
import time
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from PyQt6.QtCore import QObject, Qt, pyqtSignal, QThread
    from PyQt6.QtWidgets import QApplication
except Exception:
    QObject = object
    Qt = None
    pyqtSignal = None
    QThread = None
    QApplication = None

from .jobs import MCPJobManager, decode_eda_error
from .flow_state import compute_flow_state, record_flow_stage, record_debug_audit
from core.sdk.log_scanner import scan_stage_log
from core.sdk.exceptions import SilisEDAError
from .workspace import (
    handle_define_rtl,
    handle_define_tb,
    handle_define_sdc,
    handle_write_upf,
    handle_write_pin_config,
    handle_workspace_file,
    jail_path,
)
from .wave_verify import handle_rtl_verify
from .fps_tool import handle_fps


_CANONICAL_ORDER = (
    "pdk",
    "project",
    "workspace",
    "rtl",
    "constraints",
    "rtl_verify",
    "fps",
    "flow",
    "debug",
    "gui",
)
_CANONICAL_SET = frozenset(_CANONICAL_ORDER) | {"execute_sdk_python"}


if QObject is not object and pyqtSignal is not None:
    class _GuiDispatcher(QObject):
        _invoke_sig = pyqtSignal(object, object, object)
        _post_sig = pyqtSignal(object)

        def __init__(self, parent: Optional[QObject] = None):
            super().__init__(parent)
            self._invoke_sig.connect(self._on_invoke, Qt.ConnectionType.QueuedConnection)
            self._post_sig.connect(self._on_post, Qt.ConnectionType.QueuedConnection)

        def _on_invoke(self, fn: Any, done_ev: Any, out_box: Any) -> None:
            try:
                out_box["result"] = fn()
            except Exception as exc:
                out_box["error"] = exc
            finally:
                done_ev.set()

        def _on_post(self, fn: Any) -> None:
            try:
                fn()
            except Exception:
                pass

        def post(self, fn: Callable[[], Any]) -> None:
            app = QApplication.instance() if QApplication else None
            if app is None or (QThread and QThread.currentThread() == app.thread()):
                try:
                    fn()
                except Exception:
                    pass
                return
            self._post_sig.emit(fn)

        def call(self, fn: Callable[[], Any], timeout: float = 15.0) -> Any:
            app = QApplication.instance() if QApplication else None
            if app is None:
                return fn()
            if QThread and QThread.currentThread() == app.thread():
                return fn()
            done_ev = threading.Event()
            out_box: Dict[str, Any] = {}
            self._invoke_sig.emit(fn, done_ev, out_box)
            if not done_ev.wait(timeout=timeout):
                raise TimeoutError("Timed out waiting for Qt main-thread GUI update")
            if "error" in out_box:
                raise out_box["error"]
            return out_box.get("result")
else:
    class _GuiDispatcher:
        def __init__(self, parent: Any = None):
            pass

        def post(self, fn: Callable[[], Any]) -> None:
            try:
                fn()
            except Exception:
                pass

        def call(self, fn: Callable[[], Any], timeout: float = 15.0) -> Any:
            return fn()


def _text_content(payload: Any, is_error: bool = False) -> Dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2, default=str)
    out: Dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if isinstance(payload, dict):
        out["structuredContent"] = payload
    if is_error:
        out["isError"] = True
    return out


_SENSITIVE_READ_PREFIXES = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    os.path.realpath(os.path.expanduser("~/.ssh")),
    os.path.realpath(os.path.expanduser("~/.aws")),
    os.path.realpath(os.path.expanduser("~/.gnupg")),
)


def _check_read_path_safe(raw_path: str) -> str:
    real = os.path.realpath(os.path.expanduser(str(raw_path)))
    for prefix in _SENSITIVE_READ_PREFIXES:
        try:
            if os.path.commonpath([prefix, real]) == prefix:
                raise ValueError(f"Path jail violation: reading '{raw_path}' inside restricted path '{prefix}' is forbidden.")
        except ValueError as exc:
            if "Path jail violation" in str(exc):
                raise
    return real


def _harvest_stage_log(proj: Any, step_name: str, tail_n: int = 40) -> Tuple[Optional[str], List[str]]:
    if proj is None or not getattr(proj, "reports_dir", None):
        return None, []
    rdir = proj.reports_dir
    s = (step_name or "").lower().strip()
    cand_map = {
        "synth": ["synthesis.log"],
        "synthesis": ["synthesis.log"],
        "fps": ["floorplan.log"],
        "floorplan": ["floorplan.log"],
        "fp": ["floorplan.log"],
        "place": ["place.log"],
        "cts": ["cts.log"],
        "clock": ["cts.log"],
        "route": ["route.log"],
        "routing": ["route.log"],
        "fill": ["fill.rpt", "fill.log"],
        "decap": ["fill.rpt", "fill.log"],
        "density": ["fill.rpt", "fill.log"],
        "gds": ["gds.log", "drc.rpt"],
        "drc": ["drc.rpt"],
        "lvs": ["lvs.rpt"],
        "sta": ["timing.rpt"],
        "pat": ["timing.rpt"],
        "antenna": ["antenna.rpt"],
    }
    for fname in cand_map.get(s, [f"{s}.log", f"{s}.rpt"]):
        p = os.path.join(rdir, fname)
        if os.path.isfile(p) and os.path.getsize(p) > 0:
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    lines = [ln.rstrip() for ln in f if ln.strip()]
                return p, lines[-tail_n:]
            except Exception:
                return p, []
    return None, []


def _jail_write_path(proj_root: str, raw_filename: str, subdir: str = "") -> str:
    if not raw_filename or os.path.isabs(raw_filename):
        raise ValueError(f"Path jail violation: filename '{raw_filename}' must be a relative path inside project_dir.")
    norm_rel = os.path.normpath(str(raw_filename))
    if norm_rel == ".." or norm_rel.startswith(".." + os.sep) or os.sep + ".." + os.sep in norm_rel:
        raise ValueError(f"Path jail violation: '{raw_filename}' escapes project_dir.")
    root_real = os.path.realpath(proj_root)
    base_dir = os.path.realpath(os.path.join(root_real, subdir)) if subdir else root_real
    dest = os.path.realpath(os.path.join(base_dir, norm_rel))
    if os.path.commonpath([base_dir, dest]) != base_dir or dest == base_dir:
        raise ValueError(f"Path jail violation: '{dest}' escapes '{base_dir}'.")
    return dest


class SilisMCPContext:
    """
    Stateful MCP session context bound to a single SilisIDE instance and SDK Project/Pipeline.
    Thread-safe via project RLock and queued Qt main-thread GUI dispatch.
    """

    def __init__(
        self,
        ide: Any = None,
        project_path: Optional[str] = None,
        remote_mode: bool = False,
        remote_workspace_root: Optional[str] = None,
        allow_remote_tcl: bool = False,
    ):
        self.ide = ide
        self.remote_mode = bool(remote_mode)
        self.allow_remote_tcl = bool(allow_remote_tcl)
        if self.remote_mode:
            from .security import resolve_remote_workspace_root
            self.remote_workspace_root: Optional[str] = resolve_remote_workspace_root(remote_workspace_root)
        else:
            self.remote_workspace_root = remote_workspace_root
        self._lock = threading.RLock()
        self._dispatcher = _GuiDispatcher(ide if isinstance(ide, QObject) else None)
        self._notifier: Optional[Callable[[str, Dict[str, Any]], None]] = None
        self._design_rev = 0
        self._last_qor: Dict[str, Any] = {}
        self._project = None
        self._pipeline = None
        self._bind_error: Optional[str] = None
        self._last_gui_sync_timeout: bool = False
        self._def_cache: Dict[Tuple[str, int, str], Any] = {}

        self.jobs = MCPJobManager(progress_cb=self._on_job_progress)

        init_path = project_path
        if not init_path and ide is not None and getattr(ide, "project_config", None) and getattr(ide, "cwd", None):
            init_path = ide.cwd
        if init_path and os.path.exists(init_path):
            try:
                self._bind_project(init_path)
            except Exception as exc:
                self._bind_error = f"{type(exc).__name__}: {exc}"

        self._tools: Dict[str, Tuple[str, Dict[str, Any], Callable[[Dict[str, Any]], Any]]] = self._build_tools()

    def set_notifier(self, fn: Callable[[str, Dict[str, Any]], None]) -> None:
        self._notifier = fn

    def _on_job_progress(self, job_id: str, pct: float, msg: str) -> None:
        if self._notifier:
            self._notifier("notifications/progress", {"progressToken": job_id, "progress": pct, "total": 100.0, "message": msg})
        if self.ide is not None:
            busy = self.jobs.is_busy()
            def _sync_ui():
                self.ide._mcp_job_active = busy
                if hasattr(self.ide, "set_mcp_job_progress"):
                    self.ide.set_mcp_job_progress(busy=busy, job_id=job_id, pct=pct, msg=msg or "")
                if msg:
                    tag = "ERR" if msg.startswith("ERROR:") or "FAILED" in msg else "SYS"
                    self.ide.log_system(f"[MCP {job_id}] {msg}", tag)
                    if not hasattr(self.ide, "set_mcp_job_progress") and hasattr(self.ide, "statusBar") and self.ide.statusBar():
                        self.ide.statusBar().showMessage(f"[MCP {job_id}] {pct:.0f}% - {msg}" if busy else f"[MCP {job_id}] {msg}", 0 if busy else 4000)
            self._run_gui(_sync_ui, wait=False)

    def _run_gui(self, fn: Callable[[], Any], wait: bool = True, timeout: float = 10.0) -> Any:
        if self.ide is None:
            return None
        if not wait:
            self._dispatcher.post(fn)
            return None
        try:
            res = self._dispatcher.call(fn, timeout=float(timeout))
            self._last_gui_sync_timeout = False
            return res
        except TimeoutError:
            self._last_gui_sync_timeout = True
            return None
        except Exception:
            return None

    def request_local_approval(
        self,
        job_id: Optional[str],
        message: str,
        approval_timeout_s: float = 120.0,
        approve_fn: Optional[Callable[[threading.Event], bool]] = None,
    ) -> bool:
        """Pause an active MCP job in AWAITING_APPROVAL state while waiting for local user confirmation."""
        if job_id:
            return self.jobs.await_approval(
                job_id,
                message=message,
                approval_timeout_s=approval_timeout_s,
                approve_fn=approve_fn,
            )
        if approve_fn is None:
            return True
        ev = threading.Event()
        return bool(approve_fn(ev))

    def _run_qt_backend(self, fn: Callable[[], Any], timeout: float = 1800.0) -> Any:
        """
        Executes Pipeline/HeadlessASICRunner steps that drive QProcess and QApplication.processEvents()
        on the Qt main thread owning the QProcess and XCB event loop.
        """
        return self._dispatcher.call(fn, timeout=timeout)

    def _submit_qt_job(
        self,
        name: str,
        fn: Callable[[Callable[[float, str], None], threading.Event], Dict[str, Any]],
        wait_seconds: float = 15.0,
    ) -> Dict[str, Any]:
        with self._lock:
            proj_dir = getattr(self._project, "root_dir", None) if self._project is not None else None
        app = QApplication.instance() if QApplication else None
        if app is not None and QThread is not None and QThread.currentThread() == app.thread():
            import uuid as _uuid
            sync_owner = f"sync_{name}_{_uuid.uuid4().hex[:8]}"
            self.jobs.acquire_project_lock(proj_dir, sync_owner, name)
            try:
                cancel_ev = threading.Event()
                t_start = time.time()
                res = fn(lambda _pct, _msg, **_kw: None, cancel_ev)
                return {
                    "job_id": sync_owner,
                    "name": name,
                    "status": "DONE",
                    "progress_pct": 100.0,
                    "message": "Completed",
                    "duration_s": round(time.time() - t_start, 3),
                    "result": res,
                    "error": None,
                    "error_decoded": None,
                    "log_tail": [],
                }
            finally:
                self.jobs.release_project_lock(proj_dir, sync_owner)
        return self.jobs.submit(name, fn, wait_seconds=wait_seconds, project_dir=proj_dir)

    def _bind_project(self, path_or_name: str):
        from core.sdk.project import Project
        from core.sdk.pipeline import Pipeline
        proj = Project.load(path_or_name)
        with self._lock:
            prev_pipe = self._pipeline
            self._pipeline = None

        if prev_pipe is not None:
            def _close_prev():
                try:
                    prev_pipe.close()
                except Exception:
                    pass
            try:
                self._dispatcher.call(_close_prev, timeout=5.0)
            except Exception:
                pass

        def _init_on_main():
            return Pipeline(proj, headless=True)

        pipe = self._dispatcher.call(_init_on_main, timeout=20.0)
        with self._lock:
            self._project = proj
            self._pipeline = pipe
        return proj, pipe

    def _require_project(self):
        with self._lock:
            if self._project is None or self._pipeline is None:
                if self.ide is not None and getattr(self.ide, "project_config", None) and getattr(self.ide, "cwd", None):
                    self._bind_project(self.ide.cwd)
            if self._project is None or self._pipeline is None:
                detail = f" (startup bind error: {self._bind_error})" if self._bind_error else ""
                raise RuntimeError(f"No active Silis project. Call project(action='open' or 'create') first.{detail}")
            return self._project, self._pipeline

    def _sync_ide_project(self, proj_root: str, pdk_id: Optional[str] = None) -> None:
        if self.ide is None or not proj_root:
            return
        target_pdk = pdk_id or (getattr(self._project, "pdk", None) if self._project is not None else None)
        def _do():
            if hasattr(self.ide, "open_project"):
                cur = os.path.realpath(getattr(self.ide, "cwd", "") or "")
                if cur != os.path.realpath(proj_root):
                    self.ide.open_project(proj_root)
            if hasattr(self.ide, "switch_world"):
                self.ide.switch_world(0)
            if target_pdk and hasattr(self.ide, "set_active_pdk"):
                cur_pdk = getattr(self.ide, "active_pdk", None)
                cur_name = cur_pdk.get("name") if isinstance(cur_pdk, dict) else (str(cur_pdk) if cur_pdk else "")
                if str(cur_name).lower() != str(target_pdk).lower():
                    self.ide.set_active_pdk(target_pdk)
            if not self.remote_mode:
                if hasattr(self.ide, "load_and_show_schematic") and hasattr(self.ide, "_discover_latest_schematic"):
                    top_m = (getattr(self.ide, "project_config", None) or {}).get("top_module", "")
                    if self.ide._discover_latest_schematic(proj_root, top_m):
                        self.ide.load_and_show_schematic()
                if hasattr(self.ide, "load_and_show_waveform") and hasattr(self.ide, "_discover_latest_waveform"):
                    if self.ide._discover_latest_waveform(proj_root):
                        self.ide.load_and_show_waveform()
        self._run_gui(_do, wait=False)

    def _route_gui(
        self,
        world: int,
        subview: str = "",
        artifact_path: Optional[str] = None,
        heatmap: Optional[str] = None,
        search_instance: Optional[str] = None,
        layer_visibility: Optional[Dict[str, bool]] = None,
    ) -> Optional[Dict[str, Any]]:
        if self.ide is None or not hasattr(self.ide, "route_agent_context"):
            return None
        kw = dict(
            world=world,
            subview=subview,
            artifact_path=artifact_path,
            heatmap=heatmap,
            search_instance=search_instance,
            layer_visibility=layer_visibility,
        )
        if hasattr(self.ide, "schedule_route_agent_context"):
            self._run_gui(lambda: self.ide.schedule_route_agent_context(**kw), wait=False)
        else:
            self._run_gui(lambda: self.ide.route_agent_context(**kw), wait=False)
        return dict(getattr(self.ide, "_agent_view_state", None) or {"world": int(world), "subview": subview or "scheduled"})

    def _envelope(self, stage: str, t0: float, extra: Optional[Dict[str, Any]] = None, gui_view: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            self._design_rev += 1
            rev = self._design_rev
            proj = self._project
            pipe = self._pipeline
        qor: Dict[str, Any] = {}
        if proj is not None and pipe is not None:
            try:
                gate = pipe.inspect_signoff_gate()
                raw_gates = gate.get("gates", {})
                all_gates = ["DRC", "LVS", "ANTENNA", "STA", "DFT", "GLS"]
                completed = [g for g in all_gates if raw_gates.get(g, {}).get("status", "NOT_RUN") != "NOT_RUN"]
                not_run = [g for g in all_gates if g not in completed]
                if stage.startswith(("flow_", "inspect_", "run_drc", "job_", "test_")) or stage in ("rtl_synth", "rtl_simulate"):
                    qor["gates"] = {k: v["status"] for k, v in raw_gates.items()}
                    qor["completed_gates"] = completed
                    qor["not_run_gates"] = not_run
                    qor["flow_complete"] = len(not_run) == 0
                    qor["gate_details"] = {
                        g.lower(): {
                            "status": raw_gates.get(g, {}).get("status", "NOT_RUN"),
                            "violations": None
                            if raw_gates.get(g, {}).get("status", "NOT_RUN") == "NOT_RUN"
                            else raw_gates.get(g, {}).get("violations"),
                        }
                        for g in all_gates
                    }
                else:
                    qor["flow_complete"] = len(not_run) == 0
                qor["tapeout_ready"] = gate.get("tapeout_ready", False)
            except Exception as exc:
                qor["qor_error"] = f"{type(exc).__name__}: {exc}"
            try:
                fp = proj.get_floorplan()
                if fp and fp.die_width > 0:
                    qor["die_wh"] = [fp.die_width, fp.die_height]
                    qor["macro_count"] = len(fp.get_macros())
            except Exception as exc:
                qor.setdefault("qor_error", f"{type(exc).__name__}: {exc}")
        gui_timeout = self._last_gui_sync_timeout and gui_view is None
        try:
            fs_val = compute_flow_state(proj, pipe)
        except Exception as fs_exc:
            import sys, traceback
            traceback.print_exc(file=sys.stderr)
            fs_val = {"pdk": getattr(proj, "pdk", None) if proj else None, "phase": "error", "error": str(fs_exc), "unsupported_for_pdk": []}
        env: Dict[str, Any] = {
            "ok": True,
            "design_rev": rev,
            "stage": stage,
            "duration_s": round(time.time() - t0, 3),
            "gui_view": gui_view or (getattr(self.ide, "_agent_view_state", None) if self.ide else None),
            "qor": qor,
            "flow_state": fs_val,
        }
        if gui_timeout:
            env["gui_sync_timeout"] = True
        if extra:
            env.update(extra)
        return env

    def _canonical_envelope(
        self,
        tool: str,
        action: Optional[str],
        t0: float,
        data: Optional[Dict[str, Any]] = None,
        warnings: Optional[List[str]] = None,
        gui_view: Optional[Dict[str, Any]] = None,
        ok: bool = True,
        error: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            self._design_rev += 1
            rev = self._design_rev
            proj = self._project
            pipe = self._pipeline
        try:
            fs_val = compute_flow_state(proj, pipe)
        except Exception as fs_exc:
            import sys, traceback
            traceback.print_exc(file=sys.stderr)
            fs_val = {"pdk": getattr(proj, "pdk", None) if proj else None, "phase": "error", "error": str(fs_exc), "unsupported_for_pdk": []}
        if isinstance(data, dict):
            from .workspace import truncate_log_payload
            _lp = data.get("log_path")
            for _k in ("stdout", "stderr", "raw", "log"):
                _v = data.get(_k)
                if isinstance(_v, str) and (len(_v) > 3000 or _v.count("\n") > 40):
                    data[_k], _ = truncate_log_payload(_v, max_lines=40, max_chars=3000, log_path=_lp)
        return {
            "ok": ok,
            "tool": tool,
            "action": action,
            "design_rev": rev,
            "duration_s": round(time.time() - t0, 3),
            "data": data if data is not None else {},
            "warnings": list(warnings or []),
            "error": error,
            "flow_state": fs_val,
            "gui_view": gui_view or (getattr(self.ide, "_agent_view_state", None) if self.ide else None),
        }

    # --------------------------------------------------------------------------
    # MCP Protocol Surface: Tools / Resources / Prompts
    # --------------------------------------------------------------------------
    def list_tools(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for name in _CANONICAL_ORDER:
            if name in self._tools:
                desc, schema, _ = self._tools[name]
                out.append({"name": name, "description": desc, "inputSchema": schema})
        if (not self.remote_mode) and os.environ.get("SILIS_MCP_ALLOW_EXEC", "0") == "1" and "execute_sdk_python" in self._tools:
            desc, schema, _ = self._tools["execute_sdk_python"]
            out.append({"name": "execute_sdk_python", "description": desc, "inputSchema": schema})
        return out

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if name not in self._tools:
            raise KeyError(f"Unknown MCP tool '{name}'")
        _, schema, handler = self._tools[name]
        t0 = time.time()
        args = arguments or {}
        try:
            if not isinstance(args, dict):
                raise ValueError(f"Tool arguments for '{name}' must be a JSON object.")
            allowed = set((schema or {}).get("properties", {}).keys())
            unknown = sorted(set(args.keys()) - allowed)
            if unknown:
                raise ValueError(f"Unsupported argument(s) {unknown} for '{name}'. Allowed: {sorted(allowed)}")
            res = handler(args)
            if isinstance(res, dict) and "__mcp_content__" in res:
                out_c: Dict[str, Any] = {"content": res["__mcp_content__"]}
                if isinstance(res.get("__structured__"), dict):
                    out_c["structuredContent"] = res["__structured__"]
                return out_c
            if isinstance(res, dict) and (res.get("ok") is False or str(res.get("status", "")).upper() == "FAILED"):
                res.setdefault("ok", False)
                return _text_content(res, is_error=True)
            return _text_content(res)
        except Exception as exc:
            err_msg = str(exc)
            is_expected = isinstance(exc, (PermissionError, ValueError, FileNotFoundError, SilisEDAError)) or (
                isinstance(exc, RuntimeError) and "No active Silis project" in err_msg
            )
            if not is_expected:
                import sys, traceback
                traceback.print_exc(file=sys.stderr)
            decoded = decode_eda_error(err_msg)
            if name in _CANONICAL_SET:
                act = args.get("action") if isinstance(args, dict) else None
                enum_vals = ((schema or {}).get("properties", {}).get("action", {}) or {}).get("enum")
                hint = f"Valid actions for '{name}': {enum_vals}." if enum_vals else f"Check '{name}' inputSchema parameters."
                payload = self._canonical_envelope(
                    tool=name,
                    action=act,
                    t0=t0,
                    data={},
                    ok=False,
                    error={
                        "code": type(exc).__name__.upper(),
                        "message": err_msg,
                        "hint": hint,
                        "decoded": decoded,
                    },
                )
                return _text_content(payload, is_error=True)
            payload_leg: Dict[str, Any] = {
                "ok": False,
                "tool": name,
                "error": f"{type(exc).__name__}: {err_msg}",
                "error_decoded": decoded,
            }
            if isinstance(exc, (NameError, AttributeError, TypeError, ImportError, KeyError)):
                payload_leg["internal_sdk_error"] = True
                payload_leg["retryable"] = False
            return _text_content(payload_leg, is_error=True)

    def list_resources(self) -> List[Dict[str, Any]]:
        return [
            {"uri": "silis://project/state", "name": "Active Project State", "mimeType": "application/json"},
            {"uri": "silis://floorplan/summary", "name": "Floorplan & Utilization Summary", "mimeType": "application/json"},
            {"uri": "silis://power/upf", "name": "IEEE 1801 Power Domains & PST", "mimeType": "application/json"},
            {"uri": "silis://timing/summary", "name": "Timing & SDC Summary", "mimeType": "application/json"},
            {"uri": "silis://signoff/manifest", "name": "Pre-Tapeout Signoff Scoreboard", "mimeType": "application/json"},
            {"uri": "silis://gui/state", "name": "Live IDE World & Viewport State", "mimeType": "application/json"},
        ]

    def read_resource(self, uri: str) -> Dict[str, Any]:
        if uri == "silis://gui/state":
            state = dict(getattr(self.ide, "_agent_view_state", {"world": 0, "subview": "none"})) if self.ide else {"headless": True}
            return {"uri": uri, "mimeType": "application/json", "text": json.dumps(state, default=str)}

        proj, pipe = self._require_project()
        if uri == "silis://project/state":
            data = {
                "name": proj.name,
                "root_dir": proj.root_dir,
                "top_module": proj.top_module,
                "pdk": proj.pdk,
                "design_rev": self._design_rev,
                "rtl_files": proj.get_rtl_files(),
                "sdc_files": proj.get_sdc_files(),
                "macros": list(getattr(proj, "macros", [])),
                "primary_netlist": proj.get_netlist(),
                "primary_def": proj.get_def(),
                "primary_gds": proj.get_gds(),
            }
        elif uri == "silis://floorplan/summary":
            fp = proj.get_floorplan()
            data = {
                "die_bbox": list(fp.get_die_bbox()),
                "core_bbox": list(fp.get_core_bbox()),
                "macros": [
                    {"name": m.name, "master": m.master, "x": m.x, "y": m.y, "orient": m.orientation.value, "halo": m.halo.as_tuple()}
                    for m in fp.get_macros()
                ],
                "regions": fp.get_regions(),
                "utilization": fp.get_utilization(),
            }
        elif uri == "silis://power/upf":
            from core.pdkmanagers.pdk.manager import SSAForge
            _pdk_n = getattr(proj, "pdk", "sky130A")
            _ssa_tap = SSAForge.get(_pdk_n, "tap_cell", default=None)
            _ssa_psw = (SSAForge.get_power_switch_config(_pdk_n) or {}).get("master")
            _ssa_ls = SSAForge.get(_pdk_n, "level_shifter", default=None)
            pnet = proj.get_power_network()
            data = {
                "upf_file": proj.get_upf_file(),
                "domains": [
                    {
                        "name": d.name,
                        "voltage": d.voltage,
                        "is_top": d.is_top,
                        "elements": d.elements,
                        "area_box": getattr(d, "area_box", None),
                        "isolation_rules": len(d.get_isolation_rules()),
                        "level_shifters": len(d.get_level_shifters()),
                        "power_switches": len(d.get_power_switches()),
                    }
                    for d in pnet.get_domains()
                ],
            }
        elif uri == "silis://timing/summary":
            tg = proj.get_timing_graph()
            from core.sdk.sdc import parse_sdc_clocks
            sdc_path = proj.primary_sdc
            data = {
                "primary_sdc": sdc_path,
                "clocks": parse_sdc_clocks(sdc_path) if sdc_path and os.path.isfile(sdc_path) else [],
                "wns_ns": tg.wns,
                "tns_ns": tg.tns,
            }
        elif uri == "silis://signoff/manifest":
            data = pipe.inspect_signoff_gate()
        else:
            raise KeyError(f"Unknown resource URI '{uri}'")
        return {"uri": uri, "mimeType": "application/json", "text": json.dumps(data, default=str)}

    def list_prompts(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": "silis_rtl_to_gds",
                "description": "Guided RTL-to-GDS ASIC flow with pre-flight density enquiry, spatial dry-run, PnR, and signoff.",
                "arguments": [{"name": "project_name", "description": "Target project name", "required": False}],
            },
            {
                "name": "silis_fix_drc_or_timing",
                "description": "Closed-loop diagnostic workflow to isolate and repair timing/DRC/IR hotspots.",
                "arguments": [{"name": "focus", "description": "timing | drc | ir_drop", "required": False}],
            },
        ]

    def get_prompt(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if name == "silis_rtl_to_gds":
            proj = arguments.get("project_name", "<project>")
            text = (
                f"Design '{proj}' cleanly via Silis MCP (Declarative FPS Workflow):\n"
                "1. rtl(action='define_rtl' | 'define_tb') + constraints(action='define_sdc') + rtl(action='lint' | 'simulate').\n"
                "2. flow(action='run', steps=['synth']) and poll flow(action='status') until DONE -> debug(action='arch_audit') + debug(action='netlist') + fps(action='budget').\n"
                "3. constraints(action='write_upf') + fps(action='auto_plan', apply=True) or fps(action='declare', dry_run=True -> False).\n"
                "4. Stage I/O and dual-layer PDN rings, trunks, tapcells, and pads in fps(action='declare').\n"
                "5. Execute the unified FPS + PnR flow: flow(action='run', steps=['fps','place','cts','route','fill','gds']), polling flow(action='status') until status=='DONE'.\n"
                "6. Verify signoff cleanly: debug(action='scan_log', stage='all') + flow(action='drc_verify') + debug(action='qor', kind='signoff_gate') + gui(action='snapshot')."
            )
        elif name == "silis_fix_drc_or_timing":
            focus = arguments.get("focus", "drc/timing")
            text = (
                f"Diagnose and repair {focus} violations:\n"
                "1. project(action='checkpoint_save', tag='pre_fix').\n"
                "2. Run debug(action='scan_log', stage='all'), debug(action='qor', kind='timing_paths' | 'drc_markers' | 'ir_drop' | 'routing_layers'), and debug(action='decode_error').\n"
                "3. Capture visual context with gui(action='snapshot', heatmap='congestion' or 'ir_drop').\n"
                "4. Apply minimal surgical fix via fps(action='declare') / constraints(action='define_sdc') or rollback via project(action='checkpoint_restore')."
            )
        else:
            raise KeyError(f"Unknown prompt '{name}'")
        return {"description": name, "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}

    # --------------------------------------------------------------------------
    # Tool Handlers
    # --------------------------------------------------------------------------
    @staticmethod
    def _project_hygiene_meta(proj: Any) -> Dict[str, Any]:
        root_r = os.path.realpath(getattr(proj, "root_dir", "") or "")
        def _rel_list(paths: Any) -> List[str]:
            out: List[str] = []
            for p in paths or []:
                s = str(p)
                if root_r and os.path.isabs(s):
                    try:
                        if os.path.commonpath([root_r, os.path.realpath(s)]) == root_r:
                            s = os.path.relpath(s, root_r)
                    except Exception:
                        pass
                out.append(s)
            return out
        gen_macros = proj.get_generated_macros_info() if hasattr(proj, "get_generated_macros_info") else []
        return {
            "layout_map": {
                "rtl": "rtl/",
                "tb": "tb/",
                "constraints": "constr/",
                "power": "power/",
                "io": "io/",
                "macros": "macros/",
                "results": "results/",
                "reports": "reports/",
            },
            "registered_rtl": _rel_list(getattr(proj, "rtl_files", [])),
            "registered_tb": _rel_list(getattr(proj, "tb_files", [])),
            "generated_macros": gen_macros,
        }

    def _t_project_manage(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        action = args.get("action", "summary")
        from core.sdk.project import Project
        import project_registry

        if action == "list":
            projs = project_registry.get_registered_projects()
            return {"ok": True, "projects": projs, "count": len(projs)}
        if action == "register":
            path = args["path"]
            if self.remote_mode and self.remote_workspace_root:
                from .security import ensure_inside_remote_workspace
                ensure_inside_remote_workspace(path, self.remote_workspace_root)
            project_registry.register_project(path)
            return {"ok": True, "registered": os.path.abspath(path)}
        if action == "create":
            try:
                os.getcwd()
            except OSError:
                os.chdir(os.path.expanduser("~"))
            import uuid as _uuid
            raw_loc = args.get("loc") or args.get("location") or args.get("path")
            if self.remote_mode and self.remote_workspace_root:
                from .security import ensure_inside_remote_workspace
                if not raw_loc:
                    raw_loc = os.path.join(self.remote_workspace_root, str(args["name"]))
                raw_loc = ensure_inside_remote_workspace(str(raw_loc), self.remote_workspace_root)
            elif not raw_loc:
                safe_base = os.path.join(os.path.expanduser("~"), "silis_projects")
                os.makedirs(safe_base, exist_ok=True)
                raw_loc = os.path.join(safe_base, str(args["name"]))
            _cur_root = self._project.root_dir if self._project is not None else None
            _cur_lock = None
            if _cur_root:
                _cur_lock = f"sync_pm_{_uuid.uuid4().hex[:8]}"
                self.jobs.acquire_project_lock(_cur_root, _cur_lock, "project_manage_create")
            try:
                proj = Project.create(
                    name=args["name"],
                    top=args.get("top") or args.get("top_module"),
                    pdk=args.get("pdk", "sky130A"),
                    loc=raw_loc,
                    rtl=args.get("rtl"),
                    tb=args.get("tb"),
                    sdc=args.get("sdc"),
                    macros=args.get("macros"),
                )
                if not bool(args.get("scaffold_template", False)):
                    changed = False
                    if not args.get("rtl"):
                        _stub_v = os.path.join(proj.rtl_dir, f"{proj.top_module}.v")
                        if os.path.isfile(_stub_v):
                            try:
                                os.remove(_stub_v)
                            except Exception:
                                pass
                        if _stub_v in proj.rtl_files:
                            proj.rtl_files.remove(_stub_v)
                            changed = True
                    if not args.get("tb"):
                        _stub_tb = os.path.join(proj.tb_dir, f"tb_{proj.top_module}.v")
                        if os.path.isfile(_stub_tb):
                            try:
                                os.remove(_stub_tb)
                            except Exception:
                                pass
                        if _stub_tb in proj.tb_files:
                            proj.tb_files.remove(_stub_tb)
                            changed = True
                    if not args.get("sdc"):
                        _stub_sdc = os.path.join(proj.constr_dir, f"{proj.top_module}.sdc")
                        if os.path.isfile(_stub_sdc):
                            try:
                                os.remove(_stub_sdc)
                            except Exception:
                                pass
                        if _stub_sdc in proj.sdc_files:
                            proj.sdc_files.remove(_stub_sdc)
                            changed = True
                    if changed:
                        proj.save()
                with self._lock:
                    self._bind_project(proj.root_dir)
                try:
                    from core.sdk.project_git import ensure_project_repo
                    ensure_project_repo(proj.root_dir)
                except Exception:
                    pass
                self._sync_ide_project(proj.root_dir, proj.pdk)
                from core.pdkmanagers.pdk.manager import SSAForge as _SSA
                _pdk_ctx = _SSA.get_pdk_context(proj.pdk)
                _payload = {"project": proj.to_dict(), **self._project_hygiene_meta(proj)}
                if _pdk_ctx:
                    _payload["pdk_context"] = _pdk_ctx
                return self._envelope("project_create", t0, _payload)
            finally:
                if _cur_root and _cur_lock:
                    self.jobs.release_project_lock(_cur_root, _cur_lock)
        if action == "load":
            import uuid as _uuid
            path_or_name = args.get("path") or args.get("name")
            if self.remote_mode and self.remote_workspace_root and path_or_name:
                from .security import ensure_inside_remote_workspace
                cand_s = str(path_or_name)
                if os.path.isabs(cand_s) or os.sep in cand_s or cand_s.startswith("."):
                    ensure_inside_remote_workspace(cand_s, self.remote_workspace_root)
                else:
                    cand_dir = os.path.join(self.remote_workspace_root, cand_s)
                    if os.path.exists(cand_dir):
                        path_or_name = cand_dir
                    else:
                        ensure_inside_remote_workspace(cand_dir, self.remote_workspace_root)
            if self._project is not None and self._pipeline is not None and path_or_name:
                cand_s = str(path_or_name)
                cand_dir_real = os.path.realpath(cand_s) if os.path.exists(cand_s) else None
                cur_root_real = os.path.realpath(self._project.root_dir)
                if (cand_dir_real and cand_dir_real == cur_root_real) or cand_s == getattr(self._project, "name", None):
                    self._sync_ide_project(self._project.root_dir, self._project.pdk)
                    from core.pdkmanagers.pdk.manager import SSAForge as _SSA
                    _pdk_ctx = _SSA.get_pdk_context(self._project.pdk)
                    _payload = {"project": self._project.to_dict(), **self._project_hygiene_meta(self._project)}
                    if _pdk_ctx:
                        _payload["pdk_context"] = _pdk_ctx
                    return self._envelope("project_load", t0, _payload)
            if self._project is not None:
                _cur_lock = f"sync_pm_{_uuid.uuid4().hex[:8]}"
                self.jobs.acquire_project_lock(self._project.root_dir, _cur_lock, "project_manage_load")
                self.jobs.release_project_lock(self._project.root_dir, _cur_lock)
            with self._lock:
                proj, _ = self._bind_project(path_or_name)
            try:
                from core.sdk.project_git import ensure_project_repo
                ensure_project_repo(proj.root_dir)
            except Exception:
                pass
            self._sync_ide_project(proj.root_dir, proj.pdk)
            from core.pdkmanagers.pdk.manager import SSAForge as _SSA
            _pdk_ctx = _SSA.get_pdk_context(proj.pdk)
            _payload = {"project": proj.to_dict(), **self._project_hygiene_meta(proj)}
            if _pdk_ctx:
                _payload["pdk_context"] = _pdk_ctx
            return self._envelope("project_load", t0, _payload)
        if action == "summary":
            proj, _ = self._require_project()
            return self._envelope("project_summary", t0, {"project": proj.to_dict(), "summary": proj.summary(), **self._project_hygiene_meta(proj)})
        raise ValueError(f"Unsupported project_manage action '{action}'")

    def _t_sources_manage(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, _ = self._require_project()
        action = args.get("action", "list")
        if action not in ("add", "list"):
            raise ValueError(f"Unsupported sources_manage action '{action}'. Use 'add' (with kind, filename, content/paths) or 'list'.")
        kind = (args.get("kind") or "rtl").lower()
        paths = args.get("paths") or []
        content = args.get("content")
        filename = args.get("filename")

        if action == "add":
            import uuid as _uuid
            _lock_owner = f"sync_src_{_uuid.uuid4().hex[:8]}"
            self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "sources_manage_add")
            try:
                written: List[str] = []
                if content is not None and filename:
                    subdir = {"rtl": "rtl", "tb": "tb", "sdc": "constr", "upf": "power", "io_config": "io"}.get(kind, "rtl")
                    dest = _jail_write_path(proj.root_dir, filename, subdir=subdir)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    tmp = dest + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(content)
                    os.replace(tmp, dest)
                    paths = list(paths) + [dest]
                    written.append(dest)
                if paths:
                    paths = [_check_read_path_safe(p) for p in paths]
                for extra_key in ("lef", "lib", "gds"):
                    if args.get(extra_key):
                        _check_read_path_safe(args[extra_key])
                if kind == "rtl" and paths:
                    proj.add_rtl(*paths)
                elif kind == "tb" and paths:
                    proj.add_tb(*paths)
                elif kind == "sdc" and paths:
                    proj.add_sdc(*paths)
                elif kind == "upf" and paths:
                    for p in paths:
                        proj.import_upf(p, copy=True)
                elif kind == "io_config" and paths:
                    for p in paths:
                        proj.import_io_config(p, copy=True)
                elif kind == "macro":
                    proj.import_macro(
                        macro_name=args["macro_name"],
                        lef=args.get("lef"),
                        lib=args.get("lib"),
                        gds=args.get("gds"),
                    )
                else:
                    raise ValueError(f"Unsupported source kind '{kind}' or missing paths")
                first_file = (written or paths)[0] if (written or paths) else None
                gv = self._route_gui(0, "editor", artifact_path=first_file)
                return self._envelope("sources_add", t0, {"kind": kind, "files": written or paths}, gui_view=gv)
            finally:
                self.jobs.release_project_lock(proj.root_dir, _lock_owner)

        return self._envelope("sources_list", t0, {
            "rtl": proj.get_rtl_files(),
            "tb": proj.get_tb_files(),
            "sdc": proj.get_sdc_files(),
            "upf": proj.get_upf_file(),
            "io_config": proj.get_pin_order_file(),
            "macros": list(getattr(proj, "macros", [])),
        })

    def _t_sdc_configure(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, _ = self._require_project()
        from core.sdk.sdc import SDCBuilder

        sdc = SDCBuilder(args.get("design_name") or proj.top_module)
        for clk in args.get("clocks") or []:
            sdc.create_clock(
                name=clk["name"],
                period=float(clk["period"]),
                pin=clk.get("pin"),
                waveform=tuple(clk["waveform"]) if clk.get("waveform") else None,
                uncertainty=clk.get("uncertainty"),
                transition=clk.get("transition"),
            )
        for inp in args.get("inputs") or []:
            sdc.inputs(float(inp["delay"]), inp["pins"], clock=inp.get("clock"))
        for outp in args.get("outputs") or []:
            sdc.outputs(float(outp["delay"]), outp["pins"], clock=outp.get("clock"))
        for fp in args.get("false_paths") or []:
            sdc.set_false_path(from_pins=fp.get("from"), to_pins=fp.get("to"), through=fp.get("through"))
        for mc in args.get("multicycle_paths") or []:
            sdc.set_multicycle_path(int(mc["cycles"]), from_pins=mc.get("from"), to_pins=mc.get("to"))

        import uuid as _uuid
        _lock_owner = f"sync_sdc_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "sdc_configure")
        try:
            out_path = _jail_write_path(proj.root_dir, args.get("filename") or f"{proj.top_module}.sdc", subdir="constr")
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            sdc.write(out_path)
            proj.add_sdc(out_path)

            val_res = None
            if args.get("validate_netlist", True):
                nl = proj.get_netlist()
                if nl and os.path.isfile(nl):
                    val_res = sdc.validate_against_netlist(nl, top_module=proj.top_module)

            gv = self._route_gui(0, "editor", artifact_path=out_path)
            return self._envelope("sdc_configure", t0, {"sdc_path": out_path, "validation": val_res}, gui_view=gv)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_rtl_lint(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        _, pipe = self._require_project()
        res = pipe.lint()
        gv = self._route_gui(0, "log")
        return self._envelope("rtl_lint", t0, {"lint": res}, gui_view=gv)

    def _t_rtl_simulate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        wait_s = float(args.get("wait_seconds", 60.0))

        def _run(prog, cancel):
            prog(20.0, f"Simulating '{proj.top_module}'")
            res = self._run_qt_backend(
                lambda: pipe.simulate(
                    trace_format=args.get("trace_format", "vcd"),
                    coverage=bool(args.get("coverage", True)),
                    timeout_sec=max(5.0, min(600.0, float(args.get("timeout_sec", 60.0)))),
                )
            )
            vcds = proj.get_vcd_files()
            rep_md_path = None
            try:
                rdir = getattr(proj, "reports_dir", None) or os.path.join(proj.root_dir, "reports")
                os.makedirs(rdir, exist_ok=True)
                rep_md_path = os.path.join(rdir, "verification_report.md")
                sim_log_lines = []
                sim_lp = getattr(res, "log_path", None)
                if sim_lp and os.path.isfile(sim_lp):
                    with open(sim_lp, "r", encoding="utf-8", errors="ignore") as _lf:
                        sim_log_lines = _lf.read().splitlines()[-200:]
                try:
                    from core.verification.verificationprt import VerificationReport
                    VerificationReport.generate(
                        project_name=getattr(proj, "name", os.path.basename(proj.root_dir)),
                        top_module=getattr(proj, "top_module", "top"),
                        test_name=f"{getattr(proj, 'top_module', 'top')}_tb",
                        methodology="Verilator Simulation",
                        sim_logs=sim_log_lines or [f"Status: {getattr(res, 'status', 'DONE')}"],
                        out_path=rep_md_path,
                    )
                except Exception:
                    with open(rep_md_path, "w", encoding="utf-8") as _mf:
                        _mf.write(
                            f"# Verification Report: `{getattr(proj, 'top_module', 'top')}`\n\n"
                            f"- **Status:** {getattr(res, 'status', 'DONE')}\n"
                            f"- **Waveforms:** {', '.join(vcds) if vcds else 'None'}\n"
                        )
            except Exception:
                rep_md_path = None
            if self.ide is not None:
                _first_vcd = vcds[0] if vcds else None
                if hasattr(self.ide, "load_and_show_schematic"):
                    self._run_gui(lambda: self.ide.load_and_show_schematic(), wait=False)
                if hasattr(self.ide, "load_and_show_waveform"):
                    self._run_gui(lambda _v=_first_vcd: self.ide.load_and_show_waveform(_v), wait=False)
                if rep_md_path and os.path.isfile(rep_md_path):
                    q = getattr(self.ide, "queue", None)
                    qt = getattr(self.ide, "queue_timer", None)
                    if q is not None and qt is not None and qt.isActive():
                        q.put(("OPEN_REPORT", rep_md_path))
                    elif hasattr(self.ide, "open_file_in_editor"):
                        self._run_gui(lambda _rp=rep_md_path: self.ide.open_file_in_editor(_rp), wait=False)
            gv = self._route_gui(0, "waveform", artifact_path=vcds[0] if vcds else None)
            return self._envelope("rtl_simulate", t0, {"simulation": res, "waveforms": vcds}, gui_view=gv)

        return self._submit_qt_job("rtl_simulate", _run, wait_seconds=wait_s)

    def _t_rtl_synth(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        if not getattr(proj, "rtl_files", None):
            raise ValueError(
                "No RTL files registered on project. Call rtl(action='define_rtl', filename='<name>.v', content=...) "
                "or rtl(action='import_local', kind='rtl', paths=[...]) before running synthesis (flow(action='run', steps=['synth']))."
            )
        wait_s = float(args.get("wait_seconds", 30.0))

        def _run(prog, cancel):
            prog(15.0, f"Synthesizing '{proj.top_module}' via Yosys")
            try:
                rpt = self._run_qt_backend(
                    lambda: pipe.synth(
                        corner=args.get("corner", "tt"),
                        mcmm=args.get("mcmm"),
                        dft=bool(args.get("dft", False)),
                        flatten=bool(args.get("flatten", False)),
                    )
                )
            finally:
                lp, tail = _harvest_stage_log(proj, "synth")
                if lp or tail:
                    prog(95.0, "Synthesis log captured", log_path=lp, raw_lines=tail)
            gv = self._route_gui(0, "log")
            return self._envelope("rtl_synth", t0, {"synthesis": {"is_clean": rpt.is_clean, "summary": rpt.summary()}}, gui_view=gv)

        return self._submit_qt_job("rtl_synth", _run, wait_seconds=wait_s)

    def _t_frontend_view(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        target = args.get("target", "editor")
        fpath = _check_read_path_safe(args["file_path"]) if args.get("file_path") else None
        gv = self._route_gui(0, target, artifact_path=fpath)
        return self._envelope("frontend_view", t0, gui_view=gv)

    def _t_enquire_density(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        mod = args.get("module_or_region", "core")
        td = float(args.get("target_density", 0.40))
        ar = float(args.get("aspect_ratio", 1.0))
        req = proj.get_required_area(mod, target_density=td)
        box = proj.suggest_box(mod, target_density=td, aspect_ratio=ar)
        out: Dict[str, Any] = {"module": mod, "target_density": td, "required_area_um2": req, "suggested_box": box}
        if args.get("area") is not None:
            out["utilization"] = proj.get_utilization(mod, area=args["area"])
        if args.get("num_pads") is not None:
            cw = abs(box[2] - box[0])
            ch = abs(box[3] - box[1])
            out["min_die_for_pads"] = pipe.compute_minimum_die_for_pads(int(args["num_pads"]), cw, ch)
        return self._envelope("enquire_density", t0, out)

    def _t_spatial_inspect(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        _, pipe = self._require_project()
        q = args.get("query", "empty_cavities")
        if q == "empty_cavities":
            res = pipe.get_empty_cavities(min_w=float(args.get("min_w", 40.0)), min_h=float(args.get("min_h", 40.0)))
        elif q == "macro_pins":
            res = pipe.get_macro_pin_terminals(args["inst_or_master"])
        elif q == "channel_metrics":
            res = pipe.get_channel_metrics(args["inst_a"], args["inst_b"], min_channel_gap=float(args.get("min_channel_gap", 35.0)))
        elif q == "macro_affinity":
            res = pipe.get_macro_affinity_graph()
        else:
            raise ValueError(f"Unknown spatial query '{q}'")
        return self._envelope("spatial_inspect", t0, {"query": q, "data": res})

    def _t_floorplan_patch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        if str(args.get("action", "")).lower() == "inspect":
            return self._envelope("floorplan_inspect", t0, {"spec_fps": getattr(pipe, "_spec_fps", {})})
        from core.sdk.floorplan import Margins, Halo, Orientation

        dry_run = bool(args.get("dry_run", True))
        fp = proj.get_floorplan()

        # Always run in-memory spatial simulation first when macro mutations exist
        macros_arg = args.get("macros") or []
        patch_muts = [
            {"inst": m["name"], "loc": [m["x"], m["y"]], "orient": m.get("orient", "R0"), "master": m.get("master"), "halo": m.get("halo", 5.0)}
            for m in macros_arg if "x" in m and "y" in m
        ]
        sim_res = pipe.simulate_floorplan_patch(patch_muts) if patch_muts else None
        if dry_run:
            return self._envelope("floorplan_patch_dry_run", t0, {"dry_run": True, "simulation": sim_res})

        import uuid as _uuid
        _lock_owner = f"sync_fp_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "floorplan_patch")
        try:
            return self._apply_floorplan_patch(args, t0, proj, pipe, fp, sim_res)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _apply_floorplan_patch(self, args: Dict[str, Any], t0: float, proj, pipe, fp, sim_res) -> Dict[str, Any]:
        from core.sdk.floorplan import Margins, Halo, Orientation
        macros_arg = args.get("macros") or []

        if args.get("die_width") and args.get("die_height"):
            m_arg = args.get("margins") if args.get("margins") is not None else [20.0, 20.0, 20.0, 20.0]
            if isinstance(m_arg, dict):
                margins = Margins(left=float(m_arg.get("left", 20.0)), bottom=float(m_arg.get("bottom", 20.0)), right=float(m_arg.get("right", 20.0)), top=float(m_arg.get("top", 20.0)))
            elif isinstance(m_arg, list) and len(m_arg) == 4:
                margins = Margins(*m_arg)
            else:
                margins = Margins(float(m_arg), float(m_arg), float(m_arg), float(m_arg))
            fp.set_die_dimensions(float(args["die_width"]), float(args["die_height"]), margins=margins)

        for m in macros_arg:
            inst = fp.get_macro(m["name"])
            if m.get("master") and getattr(proj, "macros", None):
                valid_macros = [str(x) for x in proj.macros]
                if str(m["master"]) not in valid_macros:
                    raise ValueError(
                        f"Macro '{m['name']}' references unknown master '{m['master']}'. "
                        f"Registered project macros: {valid_macros}"
                    )
            orient = Orientation(m.get("orient", "R0"))
            h_raw = m.get("halo", 5.0)
            halo = Halo(h_raw, h_raw, h_raw, h_raw) if isinstance(h_raw, (int, float)) else Halo(*h_raw)
            if inst:
                inst.set_orientation(orient)
                inst.set_halo(halo.left, halo.bottom, halo.right, halo.top)
                inst.move_to(float(m["x"]), float(m["y"]))
            else:
                fp.add_macro(m["name"], m["master"], float(m["x"]), float(m["y"]), orientation=orient, halo=halo)

        for r in args.get("regions") or []:
            fp.add_region(r["name"], r["box"], module=r.get("module"), halo=r.get("halo", 0.0))

        if "blockages" in args and args["blockages"] is not None:
            fp.blockages.clear()
            for blk in args["blockages"]:
                if isinstance(blk, dict) and blk.get("box"):
                    fp.add_blockage(blk["box"], soft=bool(blk.get("soft", False)), max_density=blk.get("max_density"), name=blk.get("name"))
                elif isinstance(blk, (list, tuple)) and len(blk) == 4:
                    fp.add_blockage(blk, soft=False)

        if args.get("auto_place"):
            from core.backendflow.floorplanner import solvers
            _placed = solvers.compute_peripheral_macro_placement(
                [{"name": m.name, "master": m.master, "w": m.width, "h": m.height} for m in fp.get_macros()],
                die_w=fp.die_width, die_h=fp.die_height,
                margins=(fp.margins.left, fp.margins.bottom, fp.margins.right, fp.margins.top),
            )
            for _pm in _placed:
                _inst = fp.get_macro(_pm["name"])
                if _inst:
                    _inst.move_to(_pm["x"], _pm["y"])

        fp.verify_legal_placement()
        fp.save_session()
        _fp_kw: Dict[str, Any] = {}
        if args.get("site") is not None:
            _fp_kw["site"] = str(args["site"])
        if args.get("macro_halo") is not None:
            _mh = float(args["macro_halo"])
            _fp_kw["macro_halo"] = (_mh, _mh)
        if args.get("macro_channel") is not None:
            _mc = float(args["macro_channel"])
            _fp_kw["macro_channel"] = (_mc, _mc)
        if args.get("auto_macro_placer") is not None:
            _fp_kw["auto_macro_placer"] = "auto" if bool(args["auto_macro_placer"]) else None
        pipe.spec_floorplan(
            die_area=[0.0, 0.0, fp.die_width, fp.die_height],
            core_margin=(fp.margins.left, fp.margins.right, fp.margins.bottom, fp.margins.top),
            macros=[
                {
                    "inst": m.name,
                    "cell": m.master,
                    "pos": [m.x, m.y],
                    "loc": [m.x, m.y],
                    "orient": m.orientation.value,
                    "halo": [m.halo.left, m.halo.right, m.halo.bottom, m.halo.top],
                }
                for m in fp.get_macros()
            ],
            regions=[
                {
                    "name": rname,
                    "module": rinfo.get("module", rname),
                    "box": list(rinfo["box"]),
                    "halo": list(rinfo.get("halo", [0.0, 0.0, 0.0, 0.0])),
                }
                for rname, rinfo in fp.get_regions().items()
            ],
            blockages=list(getattr(fp, "blockages", [])),
            power_domains=proj.get_power_domains() if hasattr(proj, "get_power_domains") else None,
            **_fp_kw,
        )
        if args.get("routing_blockages") is not None:
            pipe._spec_fps.setdefault("floorplan", {})["routing_blockages"] = list(args["routing_blockages"])
        preview_def = os.path.join(proj.results_dir, ".fps_preview.def")
        fp.export_def(preview_def)

        gv = self._route_gui(1, "layout", artifact_path=preview_def)
        return self._envelope("floorplan_patch", t0, {
            "dry_run": False,
            "is_preview": True,
            "stage": "floorplan_preview",
            "simulation": sim_res,
            "preview_def_path": preview_def,
            "next_step": "Preview only (.fps_preview.def). Configure I/O and PDN via fps(action='declare') if not yet set, then call flow(action='run', steps=['fps', 'place']) to generate placed results/temp.def.",
            "next_action": "Configure fps(action='declare'), then call flow(action='run', steps=['fps', 'place', 'cts', 'route', 'fill', 'gds']).",
        }, gui_view=gv)

    def _t_io_configure(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        import uuid as _uuid
        from core.pdkmanagers.pdk.manager import SSAForge, PDKCapabilityError, PDKConfigError
        _pdk_n = getattr(proj, "pdk", None) or SSAForge.DEFAULT_PDK
        _lock_owner = f"sync_io_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "io_configure")
        try:
            mode = args.get("mode", "chip")
            try:
                if pipe._normalize_iopins_mode(mode) == "chip":
                    SSAForge.require_capability("padring", _pdk_n)
                _io_kw: Dict[str, Any] = {}
                if args.get("pin_target") is not None:
                    _io_kw["pin_target"] = str(args["pin_target"])
                if args.get("hor_layers") is not None:
                    _io_kw["hor_layers"] = str(args["hor_layers"])
                if args.get("ver_layers") is not None:
                    _io_kw["ver_layers"] = str(args["ver_layers"])
                if args.get("corner_avoidance") is not None:
                    _io_kw["corner_avoidance"] = float(args["corner_avoidance"])
                if args.get("min_distance") is not None:
                    _io_kw["min_distance"] = float(args["min_distance"])
                if args.get("pin_order_file") is not None:
                    _io_kw["pin_order_file"] = _check_read_path_safe(args["pin_order_file"])
                pipe.spec_iopins(
                    mode=mode,
                    pad_strategy=args.get("pad_strategy", "single"),
                    pad_ring_margin=float(args.get("pad_ring_margin", 250.0)),
                    upf_aware=bool(args.get("upf_aware", True)),
                    supply_pairs_per_edge=args.get("supply_pairs_per_edge"),
                    edge_assignments=args.get("edge_assignments"),
                    pin_constraints=args.get("pin_constraints"),
                    **_io_kw,
                )
                if args.get("explicit_pin_coords") is not None:
                    pipe._spec_fps.setdefault("iopins", {})["explicit_pin_coords"] = dict(args["explicit_pin_coords"])
            except PDKCapabilityError as e:
                return {"ok": False, "tool": "io_configure", "error_code": "PDK_CAPABILITY_UNSUPPORTED", "pdk": _pdk_n, "capability": "padring", "error": str(e)}
            except PDKConfigError as e:
                return {"ok": False, "tool": "io_configure", "error_code": "PDK_CONFIG_ERROR", "pdk": _pdk_n, "error": str(e)}
            return self._envelope("io_configure", t0, {
                "staged": True, "mode": mode,
                "next_action": "Staged in FloorplanSpec (_spec_fps). Call fps(action='declare') for PDN if needed, then flow(action='run', steps=['fps', 'place', 'cts', 'route', 'fill', 'gds']) to synthesize pad ring and PDN.",
            })
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_power_intent(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        import uuid as _uuid
        _skip_lock = bool(args.get("_skip_lock", False))
        _lock_owner = None
        if not _skip_lock:
            _lock_owner = f"sync_pwr_{_uuid.uuid4().hex[:8]}"
            self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "power_intent")
        try:
            from core.pdkmanagers.pdk.manager import SSAForge, PDKCapabilityError, PDKConfigError
            _pdk_n = getattr(proj, "pdk", None) or SSAForge.DEFAULT_PDK
            _ssa_tap = SSAForge.get(_pdk_n, "tap_cell", default=None)
            _ssa_psw = (SSAForge.get_power_switch_config(_pdk_n) or {}).get("master")
            _ssa_ls = SSAForge.get(_pdk_n, "level_shifter", default=None)
            _dom_list = args.get("domains") or []
            try:
                if any((d.get("power_switches") or d.get("daisy_chain_stages")) for d in _dom_list):
                    SSAForge.require_capability("power_switches", _pdk_n)
                if any(d.get("level_shifters") for d in _dom_list):
                    SSAForge.require_capability("level_shifters", _pdk_n)
            except PDKCapabilityError as e:
                _cap = "power_switches" if "power_switches" in str(e) else "level_shifters"
                return {"ok": False, "tool": "power_intent", "error_code": "PDK_CAPABILITY_UNSUPPORTED", "pdk": _pdk_n, "capability": _cap, "error": str(e)}
            except PDKConfigError as e:
                return {"ok": False, "tool": "power_intent", "error_code": "PDK_CONFIG_ERROR", "pdk": _pdk_n, "error": str(e)}
            pnet = proj.get_power_network()
            allowed_dom_keys = {"name", "voltage", "elements", "area", "isolation_rules", "level_shifters", "power_switches", "daisy_chain_stages", "tapcell"}
            dom_taps: Dict[str, str] = {}
            sw_domains: List[str] = []
            ls_rules: List[Dict[str, Any]] = []
            for dom in _dom_list:
                bad_dk = sorted(set(dom.keys()) - allowed_dom_keys)
                if bad_dk:
                    raise ValueError(f"Unsupported domain key(s) {bad_dk} on '{dom.get('name', '?')}'. Allowed: {sorted(allowed_dom_keys)}")
                pd = pnet.create_domain(dom["name"], primary_voltage=float(dom.get("voltage", 1.8)), elements=dom.get("elements"))
                pd.set_primary_voltage(float(dom.get("voltage", 1.8)))
                # Idempotent reset of domain rules/switches so retries never duplicate UPF entries
                for _attr in ("isolation_rules", "level_shifter_rules", "level_shifters", "power_switches", "switches"):
                    if hasattr(pd, _attr) and isinstance(getattr(pd, _attr), list):
                        getattr(pd, _attr).clear()
                pd.enable_physical_switch = False
                pd.power_switch_cell = None
                if hasattr(pd, "power_switch_master"):
                    pd.power_switch_master = None
                if dom.get("area"):
                    pd.set_area(list(dom["area"]))
                for iso in dom.get("isolation_rules") or []:
                    pd.add_isolation_rule(clamp_value=int(iso.get("clamp_value", 0)), applies_to=iso.get("applies_to", "outputs"))
                for ls in dom.get("level_shifters") or []:
                    pd.add_level_shifter_rule(sink_domain=ls["sink_domain"], direction=ls.get("direction", "both"))
                    ls_rules.append({"source_domain": dom["name"], "sink_domain": ls["sink_domain"], "direction": ls.get("direction", "both")})
                for sw in dom.get("power_switches") or []:
                    pd.add_power_switch(
                        name=sw.get("name"),
                        cell_master=sw.get("cell_master", _ssa_psw),
                        control_port=sw.get("control_port", "sleep"),
                        control_net=sw.get("control_net"),
                    )
                    if dom["name"] not in sw_domains:
                        sw_domains.append(dom["name"])
                if dom.get("daisy_chain_stages"):
                    pd.configure_daisy_chain(int(dom["daisy_chain_stages"]))
                if dom.get("tapcell"):
                    dom_taps[dom["name"]] = str(dom["tapcell"])
            if dom_taps:
                prev_tap = getattr(pipe, "_spec_fps", {}).get("tapcells", {})
                merged_taps = dict(prev_tap.get("domain_tapcells") or {})
                merged_taps.update(dom_taps)
                pipe.spec_tapcells(
                    distance=float(prev_tap.get("distance", 14.0)),
                    tapcell_master=prev_tap.get("tapcell_master", _ssa_tap),
                    domain_tapcells=merged_taps,
                )
            if sw_domains or args.get("power_switches"):
                sw_cfg = args.get("power_switches") or {}
                pipe.spec_power_switches(
                    cell_master=sw_cfg.get("cell_master", _ssa_psw),
                    columns=int(sw_cfg.get("columns", 2)),
                    pitch_um=float(sw_cfg.get("pitch_um", 20.0)),
                    domains=sw_cfg.get("domains") or sw_domains or None,
                    adaptive_placement=bool(sw_cfg.get("adaptive_placement", True)),
                    shrink_wrap=bool(sw_cfg.get("shrink_wrap", True)),
                    tile_size_um=float(sw_cfg.get("tile_size_um", 50.0)),
                )
            _pnet_doms = list(pnet.domains.values()) if isinstance(getattr(pnet, "domains", None), dict) else list(getattr(pnet, "domains", []) or [])
            if _pnet_doms:
                pipe._configured_power_domains = _pnet_doms
            if ls_rules or args.get("level_shifters"):
                ls_cfg = args.get("level_shifters") or {}
                pipe.spec_level_shifters(
                    cell_master=ls_cfg.get("cell_master", _ssa_ls),
                    rules=ls_cfg.get("rules") or ls_rules or None,
                )

            if "psts" in args or hasattr(pnet, "psts"):
                if hasattr(pnet, "psts") and isinstance(pnet.psts, (list, dict)):
                    pnet.psts.clear()
            for pst in args.get("psts") or []:
                if not isinstance(pst, dict) or "name" not in pst or "supplies" not in pst:
                    raise ValueError("Each PST entry in 'psts' must be a dict with 'name' and 'supplies' (e.g. {'name': 'pst_main', 'supplies': {'VDD': 1.8, 'VDD_ALU': 1.2}}).")
                pnet.create_pst(pst["name"], pst["supplies"])

            if args.get("validate", True):
                fp = proj.get_floorplan()
                core = list(fp.get_core_bbox()) if fp and fp.die_width > 0 else None
                pnet.validate_fence_drc(core_area=core)
                pnet.verify_power_intent()

            upf_out = None
            tcl_out = None
            if args.get("export", True):
                os.makedirs(proj.power_dir, exist_ok=True)
                upf_out = pnet.export_upf(os.path.join(proj.power_dir, f"{proj.top_module}.upf"))
                tcl_out = pnet.export_domain_areas_tcl(os.path.join(proj.power_dir, "domain_areas.tcl"))
                proj.import_upf(upf_out, copy=False)

            gv = self._route_gui(1, "layout", artifact_path=proj.get_def())
            return self._envelope("power_intent", t0, {"upf_path": upf_out, "domain_areas_tcl": tcl_out}, gui_view=gv)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_pdn_configure(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        import uuid as _uuid
        _lock_owner = f"sync_pdn_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "pdn_configure")
        try:
            from core.pdkmanagers.pdk.manager import PDKCapabilityError, PDKConfigError
            _pdk_n = getattr(proj, "pdk", None)
            def _opt_f(key):
                return float(args[key]) if args.get(key) is not None else None

            try:
                pipe.spec_pdn(
                    enable_ring=bool(args.get("enable_ring", True)),
                    ring_width=_opt_f("ring_width"),
                    ring_v_width=_opt_f("ring_v_width"),
                    ring_h_width=_opt_f("ring_h_width"),
                    ring_spacing=_opt_f("ring_spacing"),
                    ring_offset=_opt_f("ring_offset"),
                    ring_core_offset=_opt_f("ring_core_offset"),
                    ring_v_layer=args.get("ring_v_layer"),
                    ring_h_layer=args.get("ring_h_layer"),
                    rail_layer=args.get("rail_layer"),
                    rail_width=_opt_f("rail_width"),
                    stripe_layer=args.get("stripe_layer"),
                    stripe_width=_opt_f("stripe_width"),
                    stripe_pitch=_opt_f("stripe_pitch"),
                    stripe_offset=_opt_f("stripe_offset"),
                    v_spacing=_opt_f("v_spacing"),
                    enable_h_stripes=bool(args.get("enable_h_stripes", True)),
                    h_stripe_layer=args.get("h_stripe_layer"),
                    h_stripe_width=_opt_f("h_stripe_width"),
                    h_stripe_pitch=_opt_f("h_stripe_pitch"),
                    h_stripe_offset=_opt_f("h_stripe_offset"),
                    h_spacing=_opt_f("h_spacing"),
                    followpin_stripes=args.get("followpin_stripes"),
                    connect_pairs=args.get("connect_pairs"),
                    enable_trunks=bool(args.get("enable_trunks", True)),
                    trunk_layer=args.get("trunk_layer"),
                    trunk_width=_opt_f("trunk_width"),
                    domain_pdn=args.get("domain_pdn"),
                    macro_pdn=args.get("macro_pdn"),
                )
            except PDKCapabilityError as e:
                return {"ok": False, "tool": "pdn_configure", "error_code": "PDK_CAPABILITY_UNSUPPORTED", "pdk": _pdk_n, "error": str(e)}
            except PDKConfigError as e:
                return {"ok": False, "tool": "pdn_configure", "error_code": "PDK_CONFIG_ERROR", "pdk": _pdk_n, "error": str(e)}
            prev_taps = getattr(pipe, "_spec_fps", {}).get("tapcells", {})
            dom_taps = dict(prev_taps.get("domain_tapcells") or {})
            if args.get("domain_tapcells"):
                dom_taps.update({str(k): str(v) for k, v in dict(args["domain_tapcells"]).items()})
            if (
                args.get("tap_distance") is not None
                or args.get("tapcell_master") is not None
                or args.get("domain_tapcells") is not None
                or args.get("endcap_cpp") is not None
                or args.get("endcap_master") is not None
            ):
                _td = _opt_f("tap_distance") if args.get("tap_distance") is not None else prev_taps.get("distance")
                _ec_cpp = int(args["endcap_cpp"]) if args.get("endcap_cpp") is not None else prev_taps.get("endcap_cpp")
                _ec_master = args.get("endcap_master") if args.get("endcap_master") is not None else prev_taps.get("endcap_master")
                pipe.spec_tapcells(
                    distance=_td,
                    tapcell_master=args.get("tapcell_master") if args.get("tapcell_master") is not None else prev_taps.get("tapcell_master"),
                    endcap_cpp=_ec_cpp,
                    endcap_master=_ec_master,
                    domain_tapcells=dom_taps,
                )
            return self._envelope("pdn_configure", t0, {
                "staged": True,
                "enable_ring": bool(args.get("enable_ring", True)),
                "next_action": "Staged in FloorplanSpec (_spec_fps) with power rings & tapcells. Call flow(action='run', steps=['fps', 'place', 'cts', 'route', 'fill', 'gds']) to synthesize cleanly.",
            })
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_pdk_list(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent
        from core.pdkmanagers.pdk.manager import SSAForge as _SSA
        ag = PDKSetupAgent()
        if bool(args.get("remote", False)):
            idx = ag.list_remote()
            pdks_out = {
                pid: {**dict(meta or {}), "has_context": bool((meta or {}).get("agent_context")) or bool(_SSA.get_pdk_context(pid))}
                for pid, meta in (idx.get("pdks", {}) or {}).items()
            }
            return self._envelope("pdk_list", t0, {"remote": True, "pdks": pdks_out})
        installed = ag.list_installed() or {}
        pdks_out = {
            pid: {**dict(info or {}), "has_context": bool(_SSA.get_pdk_context(pid))}
            for pid, info in installed.items()
        }
        return self._envelope("pdk_list", t0, {"remote": False, "pdks": pdks_out})

    def _t_pdk_sync(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent
        ag = PDKSetupAgent()
        synced = ag.sync()
        return self._envelope("pdk_sync", t0, {"synced": synced})

    def _t_pdk_verify(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent
        from core.pdkmanagers.pdk.manager import SSAForge as _SSA
        ag = PDKSetupAgent()
        pdk_name = str(args["pdk_name"])
        try:
            res = dict(ag.verify(pdk_name, deep=not bool(args.get("shallow", False))) or {})
        except (RuntimeError, FileNotFoundError, OSError, ValueError) as exc:
            res = {
                "status": "error",
                "pdk": pdk_name,
                "error": str(exc),
            }
        _pdk_ctx = _SSA.get_pdk_context(pdk_name)
        if _pdk_ctx:
            res["pdk_context"] = _pdk_ctx
        return self._envelope("pdk_verify", t0, res)

    def _t_pdk_install(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent
        ag = PDKSetupAgent()
        res = ag.install(str(args["pdk_name"]), set_default=bool(args.get("set_default", False)))
        return self._envelope("pdk_install", t0, res)

    def _t_flow_run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        steps = args.get("steps") or []
        if isinstance(steps, str):
            steps = [steps]
        if not steps:
            raise ValueError("steps must be a non-empty list of flow stage names")
        if any(str(s).lower() in ("synth", "synthesis") for s in steps) and not getattr(proj, "rtl_files", None):
            raise ValueError(
                "No RTL files registered on project. Call rtl(action='define_rtl', filename='<name>.v', content=...) "
                "or rtl(action='import_local', kind='rtl', paths=[...]) before running flow(action='run', steps=['synth'])."
            )
        if any(str(s).lower() in ("fps", "floorplan") for s in steps):
            from .fps_tool import discover_netlist_macros
            nl_macros = discover_netlist_macros(proj)
            if nl_macros:
                fp_cur = proj.get_floorplan()
                placed_names = {getattr(m, "name", None) for m in (fp_cur.get_macros() if fp_cur else [])}
                for m_spec in ((getattr(pipe, "_spec_fps", {}) or {}).get("floorplan", {}) or {}).get("macros", []) or []:
                    placed_names.add(m_spec.get("inst") or m_spec.get("name"))
                missing = [m for m in nl_macros if m["inst"] not in placed_names]
                if missing:
                    return {
                        "ok": False,
                        "error_code": "UNPLACED_MACROS",
                        "missing_macros": missing,
                        "error": (
                            f"UNPLACED_MACROS: {len(missing)} hard macro instance(s) in netlist have no placed coordinates: "
                            + ", ".join(f"{m['inst']} ({m['master']}, {m.get('width_um', '?')}x{m.get('height_um', '?')} um)" for m in missing)
                            + ". Call fps(action='auto_plan', apply=True) before running flow(action='run', steps=['fps', ...])."
                        ),
                    }
        wait_s = float(args.get("wait_seconds", 30.0))

        def _run(prog, cancel):
            n = len(steps)
            extra: Dict[str, Any] = {}

            def _route_for_step(step_name: str):
                s = step_name.lower()
                if s in ("synth", "synthesis"):
                    vcds = proj.get_vcd_files() if hasattr(proj, "get_vcd_files") else []
                    synth_art = None
                    for cand in (
                        os.path.join(proj.root_dir, "results", f"{proj.top_module}_synth.json"),
                        os.path.join(proj.root_dir, "results", f"{proj.top_module}.hier.json"),
                        os.path.join(proj.root_dir, "netlist", f"{proj.top_module}_synth.json"),
                        os.path.join(proj.root_dir, "netlist", f"{proj.top_module}_netlist.v"),
                    ):
                        if os.path.isfile(cand):
                            synth_art = cand
                            break
                    if self.ide is not None:
                        if hasattr(self.ide, "load_and_show_schematic"):
                            self._run_gui(lambda _sa=synth_art: self.ide.load_and_show_schematic(_sa), wait=False)
                        if vcds and hasattr(self.ide, "load_and_show_waveform"):
                            self._run_gui(lambda _v=vcds[0]: self.ide.load_and_show_waveform(_v), wait=False)
                    return self._route_gui(0, "synth", artifact_path=synth_art or (vcds[0] if vcds else None))
                if s in ("compile_openram", "export_macro"):
                    return self._route_gui(0, "log")
                if s == "gds":
                    return self._route_gui(1, "gds3d", artifact_path=proj.get_gds())
                if s in ("floorplan", "fps", "pdn", "iopins", "place", "cts", "route"):
                    return self._route_gui(1, "layout", artifact_path=proj.get_def())
                if s in ("init", "tapcells"):
                    return None
                return self._route_gui(1, "layout", artifact_path=proj.get_def())

            _cur_step = [steps[0] if steps else ""]
            with self.jobs._lock:
                _active_jid = self.jobs._get_active_job_id_locked()
            if _active_jid:
                self.jobs.set_live_tail_fn(_active_jid, lambda: _harvest_stage_log(proj, _cur_step[0], tail_n=10))
                def _kill_backend():
                    runner = getattr(pipe, "runner", None)
                    backend = getattr(runner, "backend", None) if runner else None
                    proc = getattr(backend, "proc", None) if backend else None
                    if runner is not None:
                        ev = getattr(runner, "_cmd_done_event", None)
                        if ev is not None:
                            try:
                                ev.set()
                            except Exception:
                                pass
                        runner._design_loaded = False
                    if backend is not None:
                        backend.cmd_active = False
                    if proc is not None:
                        def _do_kill():
                            try:
                                proc.terminate()
                                if hasattr(proc, "waitForFinished") and not proc.waitForFinished(300):
                                    proc.kill()
                            except Exception:
                                pass
                        self._run_gui(_do_kill, wait=False)
                self.jobs.register_kill_hook(_active_jid, _kill_backend)

            step_options = args.get("step_options") or {}
            for idx, step in enumerate(steps):
                if cancel.is_set():
                    break
                _cur_step[0] = step
                prog((idx / n) * 100.0, f"Running step '{step}'")
                s_opts = dict(step_options.get(step, {}) or step_options.get(step.lower(), {}) or {})
                try:
                    _runner_ref = getattr(pipe, "runner", None)
                    if _runner_ref is not None:
                        _runner_ref._cancel_ev = cancel
                        if hasattr(self, "_dispatcher") and self._dispatcher is not None:
                            _runner_ref._qt_dispatch_fn = lambda f, _d=self._dispatcher: _d.call(f, timeout=60.0)
                    if step.lower() == "export_macro":
                        pkg = pipe.export_macro(macro_name=args.get("macro_name") or proj.top_module)
                        extra["export_macro"] = pkg
                    elif step.lower() == "compile_openram":
                        ws = int(args.get("word_size", 32))
                        nw = int(args.get("num_words", 128))
                        pkg = pipe.compile_openram(
                            word_size=ws,
                            num_words=nw,
                            write_size=int(args.get("write_size", 8)),
                            num_rw_ports=int(args.get("num_rw_ports", 1)),
                            num_r_ports=int(args.get("num_r_ports", 0)),
                            num_w_ports=int(args.get("num_w_ports", 0)),
                            macro_name=args.get("macro_name"),
                        )
                        out_ram = dict(pkg or {}) if isinstance(pkg, dict) else {"result": pkg}
                        out_ram.setdefault("word_size", ws)
                        out_ram.setdefault("num_words", nw)
                        out_ram.setdefault("size_bytes", (ws * nw) // 8)
                        lef_p = out_ram.get("lef")
                        if lef_p and os.path.isfile(lef_p):
                            try:
                                import re as _re
                                with open(lef_p, "r", errors="ignore") as _lf:
                                    _ltxt = _lf.read()
                                _sm = _re.search(r"\bSIZE\s+([0-9.]+)\s+BY\s+([0-9.]+)\s*;", _ltxt)
                                if _sm:
                                    out_ram.setdefault("width_um", float(_sm.group(1)))
                                    out_ram.setdefault("height_um", float(_sm.group(2)))
                                _pins = _re.findall(r"^\s*PIN\s+([A-Za-z0-9_\[\]]+)", _ltxt, _re.MULTILINE)
                                if _pins:
                                    out_ram.setdefault("ports", _pins)
                            except Exception:
                                pass
                        root_r = os.path.realpath(proj.root_dir)
                        for k_art in ("lef", "lib", "gds", "spice", "verilog"):
                            v_art = out_ram.get(k_art)
                            if v_art and os.path.isabs(str(v_art)):
                                try:
                                    if os.path.commonpath([root_r, os.path.realpath(str(v_art))]) == root_r:
                                        out_ram[k_art] = os.path.relpath(str(v_art), root_r)
                                except Exception:
                                    pass
                        out_ram["already_registered_in_rtl"] = True
                        out_ram["usage_hint"] = (
                            "Macro Verilog stub and LEF/LIB are already registered on the project; "
                            "instantiate the module directly in RTL without calling rtl(action='import_local') or workspace(action='write')."
                        )
                        extra["openram"] = out_ram
                        if hasattr(proj, "get_generated_macros_info"):
                            extra["generated_macros"] = proj.get_generated_macros_info()
                    elif step.lower() in ("fps", "floorplan", "fp"):
                        step_res = pipe.run_fps()
                    elif step.lower() in ("sta", "pat"):
                        step_res = pipe.signoff("pat")
                    elif step.lower() == "drc":
                        step_res = pipe.signoff("drc")
                    elif step.lower() == "antenna":
                        try:
                            ant_rep = pipe.signoff("antenna")
                            ant_clean = bool(getattr(ant_rep, "is_clean", False))
                            ant_cnt = int(getattr(ant_rep, "violations_count", 0))
                            ant_fp = getattr(ant_rep, "file_path", None)
                        except Exception as ant_exc:
                            ant_rep = proj.get_antenna_report() if hasattr(proj, "get_antenna_report") else None
                            ant_clean = False
                            ant_cnt = int(getattr(ant_rep, "violations_count", getattr(ant_exc, "violations_count", -1)) or -1)
                            ant_fp = getattr(ant_rep, "file_path", getattr(ant_exc, "report_path", None))
                            extra.update({
                                "antenna_clean": False,
                                "violation_count": ant_cnt,
                                "report_path": ant_fp,
                                "gate_passed": False,
                                "status": "FAILED",
                                "ok": False,
                                "error": str(ant_exc),
                            })
                            raise
                        extra.update({
                            "antenna_clean": ant_clean,
                            "violation_count": ant_cnt,
                            "report_path": ant_fp,
                            "gate_passed": ant_clean,
                        })
                        if not ant_clean:
                            extra["status"] = "FAILED"
                            extra["ok"] = False
                    elif step.lower() == "dft":
                        from core.sdk.pipeline import Pipeline as _PipeCls
                        step_res = pipe.dft(**_PipeCls._filter_stage_kwargs(pipe.dft, s_opts, "dft"))
                    elif step.lower() == "lvs":
                        step_res = pipe.lvs()
                    elif step.lower() == "gls":
                        step_res = pipe.gls()
                    elif step.lower() == "fill":
                        _fm = args.get("fill_masters") if args.get("fill_masters") is not None else s_opts.get("fill_masters")
                        _id = args.get("insert_decap") if args.get("insert_decap") is not None else s_opts.get("insert_decap", True)
                        step_res = pipe.fill(insert_decap=bool(_id), fill_masters=_fm)
                    elif step.lower() == "tapeout":
                        step_res = pipe.tapeout()
                    elif step.lower() == "signoff_all":
                        for s_gate in ("pat", "drc", "antenna"):
                            pipe.signoff(s_gate)
                        pipe.dft()
                        pipe.lvs()
                        pipe.gls()
                        pipe.tapeout()
                    else:
                        step_res = pipe.run_step(step, **s_opts)
                finally:
                    lp, tail = _harvest_stage_log(proj, step)
                    _runner_obj = getattr(pipe, "runner", None)
                    _live_errs = list(getattr(_runner_obj, "_step_errors", []) or []) if _runner_obj is not None else []
                    _live_raw = "".join(getattr(_runner_obj, "_step_raw_log", []) or []) if _runner_obj is not None else ""
                    _live_lines = [ln for ln in _live_raw.splitlines() if ln.strip()][-30:]
                    if not tail and _live_lines:
                        tail = _live_lines
                    elif _live_errs:
                        for _le in _live_errs:
                            if _le not in tail:
                                tail.append(_le)
                    if lp or tail:
                        prog(((idx + 1) / n) * 100.0, f"Finished step '{step}'", log_path=lp, raw_lines=tail)
                _failed_res = (
                    (step_res is False)
                    or (isinstance(step_res, dict) and (step_res.get("ok") is False or str(step_res.get("status", "")).upper() == "FAILED"))
                    or (extra.get("ok") is False)
                    or (str(extra.get("status", "")).upper() == "FAILED")
                )
                if _failed_res:
                    extra["ok"] = False
                    extra["status"] = "FAILED"
                    record_flow_stage(proj, step, status="FAILED")
                    _err_detail = f": {_live_errs[-1]}" if _live_errs else (f": {tail[-1]}" if tail else "")
                    raise RuntimeError(f"Step '{step}' failed (see {lp or 'stage log'}){_err_detail}")
                try:
                    _step_ok = True
                    record_flow_stage(proj, step, status="DONE")
                    step_res = None
                    if step.lower() in ("synth", "synthesis"):
                        _sc = scan_stage_log(proj, "synth")
                        if self.ide is not None and hasattr(self.ide, "on_mcp_diagnostics"):
                            _mk = [] if _sc.get("status") == "CLEAN" else list(_sc.get("file_markers") or [])
                            self._run_gui(lambda _m=_mk: self.ide.on_mcp_diagnostics(_m), wait=False)
                        rdir = getattr(proj, "reports_dir", None) or os.path.join(proj.root_dir, "reports")
                        os.makedirs(rdir, exist_ok=True)
                        synth_md = os.path.join(rdir, "synthesis_report.md")
                        if not os.path.isfile(synth_md) or os.path.getsize(synth_md) == 0:
                            net_p = os.path.join(proj.root_dir, "netlist", f"{proj.top_module}_netlist.v")
                            with open(synth_md, "w", encoding="utf-8") as _sf:
                                _sf.write(
                                    f"# Synthesis Report: `{proj.top_module}`\n\n"
                                    f"- **PDK:** `{getattr(proj, 'pdk', 'unknown')}`\n"
                                    f"- **Status:** `{_sc.get('status', 'DONE')}`\n"
                                    f"- **Errors:** {_sc.get('error_count', 0)} | **Warnings:** {_sc.get('warning_count', 0)}\n"
                                    f"- **Netlist:** `{net_p if os.path.isfile(net_p) else 'pending'}`\n"
                                )
                        if self.ide is not None and os.path.isfile(synth_md):
                            q = getattr(self.ide, "queue", None)
                            qt = getattr(self.ide, "queue_timer", None)
                            if q is not None and qt is not None and qt.isActive():
                                q.put(("OPEN_REPORT", synth_md))
                            elif hasattr(self.ide, "open_file_in_editor"):
                                self._run_gui(lambda _sm=synth_md: self.ide.open_file_in_editor(_sm), wait=False)
                    if _step_ok and step.lower() in ("synth", "synthesis", "route", "routing"):
                        from core.sdk.project_git import tag_milestone
                        _st_tag = "synth" if step.lower() in ("synth", "synthesis") else "route"
                        tag_milestone(proj.root_dir, _st_tag)
                except Exception:
                    pass
                gv = _route_for_step(step)
                if self.ide is not None and hasattr(self.ide, "refresh_layout_viewers") and step.lower() in (
                    "floorplan", "fps", "fp", "init", "tapcells", "pdn", "iopins", "io_pins", "pins",
                    "place", "cts", "clock", "route", "routing", "fill", "decap", "gds", "stream",
                ):
                    _fp_def = os.path.join(proj.root_dir, "results", f"{proj.top_module}_floorplan.def")
                    _fresh_def = _fp_def if (step.lower() in ("floorplan", "fps", "fp") and os.path.isfile(_fp_def)) else proj.get_def()
                    self._run_gui(lambda _d=_fresh_def: self.ide.refresh_layout_viewers(def_path=_d), wait=False)
            if self.ide is not None:
                self._run_gui(lambda: setattr(self.ide, "_mcp_job_active", False), wait=False)
            gv = _route_for_step(steps[-1])
            return self._envelope(f"flow_{steps[-1]}", t0, {"steps_completed": steps, **extra}, gui_view=gv)

        from core.pdkmanagers.pdk.manager import PDKCapabilityError, PDKConfigError
        try:
            return self._submit_qt_job(f"flow_{'_'.join(steps[:3])}", _run, wait_seconds=wait_s)
        except PDKCapabilityError as e:
            return {"ok": False, "tool": "flow_run", "error_code": "PDK_CAPABILITY_UNSUPPORTED", "pdk": getattr(proj, "pdk", None), "error": str(e)}
        except PDKConfigError as e:
            return {"ok": False, "tool": "flow_run", "error_code": "PDK_CONFIG_ERROR", "pdk": getattr(proj, "pdk", None), "error": str(e)}

    def _t_job_control(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = args.get("action", "status")
        qor_gates: Dict[str, Any] = {}
        with self._lock:
            proj = self._project
            pipe = self._pipeline
        if proj is not None and pipe is not None:
            try:
                gate = pipe.inspect_signoff_gate()
                raw_gates = gate.get("gates", {})
                all_gates = ["DRC", "LVS", "ANTENNA", "STA", "DFT", "GLS"]
                completed = [g for g in all_gates if raw_gates.get(g, {}).get("status", "NOT_RUN") != "NOT_RUN"]
                not_run = [g for g in all_gates if g not in completed]
                qor_gates = {
                    "flow_complete": len(not_run) == 0,
                    "tapeout_ready": gate.get("tapeout_ready", False),
                    "completed_gates": completed,
                    "not_run_gates": not_run,
                    "gate_details": {
                        g.lower(): {
                            "status": raw_gates.get(g, {}).get("status", "NOT_RUN"),
                            "violations": None
                            if raw_gates.get(g, {}).get("status", "NOT_RUN") == "NOT_RUN"
                            else raw_gates.get(g, {}).get("violations"),
                        }
                        for g in all_gates
                    },
                }
            except Exception:
                pass
        if action == "list":
            telemetry = self.jobs.get_worker_telemetry()
            return {"ok": True, "jobs": self.jobs.list_jobs(), "flow_state": compute_flow_state(proj, pipe), **telemetry, **qor_gates}
        if action not in ("status", "wait", "cancel", "kill"):
            raise ValueError(f"Unsupported job_control action '{action}'. Use 'status', 'wait', 'list', or 'cancel'/'kill'.")
        telemetry = self.jobs.get_worker_telemetry()
        jid = args.get("job_id") or telemetry.get("active_job_id")
        if not jid:
            return {
                "ok": True,
                "job": None,
                "jobs": self.jobs.list_jobs(),
                "flow_state": compute_flow_state(proj, pipe),
                **telemetry,
                **qor_gates,
            }
        if action in ("cancel", "kill"):
            j_res = self.jobs.cancel(jid)
            telemetry = self.jobs.get_worker_telemetry()
            return {"ok": True, "job": j_res, "flow_state": compute_flow_state(proj, pipe), **telemetry, **qor_gates}
        if action == "wait":
            timeout_s = max(1.0, min(180.0, float(args.get("timeout_s", 30.0))))
            j_res = self.jobs.wait(jid, timeout_s=timeout_s, tail_lines=int(args.get("tail_lines", 10)))
            telemetry = self.jobs.get_worker_telemetry()
            return {
                "ok": True,
                "job": j_res,
                "flow_state": compute_flow_state(proj, pipe),
                **telemetry,
                **qor_gates,
            }
        j_res = self.jobs.get_status(jid, tail_lines=int(args.get("tail_lines", 10)))
        telemetry = self.jobs.get_worker_telemetry()
        return {"ok": True, "job": j_res, "flow_state": compute_flow_state(proj, pipe), **telemetry, **qor_gates}

    def _t_checkpoint(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        import hashlib as _hashlib
        import re as _re
        import shutil as _shutil
        import uuid as _uuid

        _lock_owner = f"sync_ckpt_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "checkpoint")
        try:
            action = args.get("action", "save")
            raw_tag = str(args.get("tag", "stage") or "stage").strip()
            tag = _re.sub(r"[^A-Za-z0-9._-]", "_", raw_tag)
            if not tag or tag in (".", ".."):
                raise ValueError(f"Invalid checkpoint tag: '{raw_tag}'")

            cdir = os.path.join(proj.root_dir, "checkpoints")
            rdir = getattr(proj, "results_dir", None) or os.path.join(proj.root_dir, "results")

            def _sha256_file(p: str) -> str:
                h = _hashlib.sha256()
                with open(p, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
                return h.hexdigest()

            def _atomic_copy(src: str, dst: str) -> None:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = f"{dst}.tmp.{_uuid.uuid4().hex[:8]}"
                _shutil.copy2(src, tmp)
                os.replace(tmp, dst)

            def _atomic_write_json(dst: str, payload: Dict[str, Any]) -> None:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = f"{dst}.tmp.{_uuid.uuid4().hex[:8]}"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2)
                os.replace(tmp, dst)

            if action == "save":
                stage_order = ("filled", "routed", "cts", "placed", "floorplan")
                src_odb = None
                stage_name = None
                if os.path.isdir(rdir):
                    for st in stage_order:
                        cand = os.path.join(rdir, f"{st}.odb")
                        if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                            src_odb = cand
                            stage_name = st
                            break
                    if src_odb is None:
                        other_odbs = [
                            os.path.join(rdir, fn)
                            for fn in os.listdir(rdir)
                            if fn.endswith(".odb") and os.path.isfile(os.path.join(rdir, fn)) and os.path.getsize(os.path.join(rdir, fn)) > 0
                        ]
                        if other_odbs:
                            other_odbs.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                            src_odb = other_odbs[0]
                            stage_name = os.path.splitext(os.path.basename(src_odb))[0]
                if not src_odb:
                    raise FileNotFoundError(
                        "No real non-empty OpenDB (.odb) artifact found in results/ to checkpoint. "
                        "Run a backend flow stage (floorplan, place, cts, or route) first."
                    )
                os.makedirs(cdir, exist_ok=True)
                dst_odb = os.path.join(cdir, f"{tag}.odb")
                meta_path = os.path.join(cdir, f"{tag}.json")
                sha = _sha256_file(src_odb)
                bsize = os.path.getsize(src_odb)
                _atomic_copy(src_odb, dst_odb)
                flow_snap = {}
                try:
                    from .flow_state import load_flow_state
                    flow_snap = load_flow_state(proj) or {}
                except Exception:
                    flow_snap = {}
                meta = {
                    "tag": tag,
                    "stage": stage_name,
                    "source_odb": os.path.relpath(src_odb, proj.root_dir),
                    "checkpoint_odb": os.path.relpath(dst_odb, proj.root_dir),
                    "sha256": sha,
                    "byte_size": bsize,
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "flow_state": flow_snap,
                }
                _atomic_write_json(meta_path, meta)
                res = {
                    "ok": True,
                    "tag": tag,
                    "stage": stage_name,
                    "sha256": sha,
                    "byte_size": bsize,
                    "checkpoint_odb": meta["checkpoint_odb"],
                    "metadata_path": os.path.relpath(meta_path, proj.root_dir),
                }
            elif action == "restore":
                ckpt_odb = os.path.join(cdir, f"{tag}.odb")
                meta_path = os.path.join(cdir, f"{tag}.json")
                if not os.path.isfile(ckpt_odb) or os.path.getsize(ckpt_odb) == 0:
                    raise FileNotFoundError(f"Checkpoint OpenDB file not found or empty for tag '{tag}': {ckpt_odb}")
                meta = {}
                if os.path.isfile(meta_path):
                    with open(meta_path, "r", encoding="utf-8") as mf:
                        meta = json.load(mf)
                actual_sha = _sha256_file(ckpt_odb)
                expected_sha = meta.get("sha256")
                if expected_sha and actual_sha != expected_sha:
                    raise ValueError(
                        f"Checkpoint '{tag}' SHA256 integrity verification failed: "
                        f"expected {expected_sha}, got {actual_sha}."
                    )
                stage_name = str(meta.get("stage") or "floorplan")
                rel_src = meta.get("source_odb") or os.path.join("results", f"{stage_name}.odb")
                target_odb = os.path.join(proj.root_dir, rel_src)
                _atomic_copy(ckpt_odb, target_odb)
                bsize = os.path.getsize(target_odb)
                try:
                    from .flow_state import record_flow_stage
                    record_flow_stage(
                        proj,
                        stage_name,
                        status="restored",
                        details={"checkpoint_tag": tag, "sha256": actual_sha, "byte_size": bsize},
                    )
                except Exception:
                    pass
                self._route_gui(1, "layout", artifact_path=proj.get_def())
                res = {
                    "ok": True,
                    "tag": tag,
                    "stage": stage_name,
                    "sha256": actual_sha,
                    "byte_size": bsize,
                    "restored_odb": os.path.relpath(target_odb, proj.root_dir),
                }
            elif action == "stash":
                res = pipe.stash(name=tag)
            elif action == "undo":
                res = pipe.undo(name=tag)
                self._route_gui(1, "layout", artifact_path=proj.get_def())
            else:
                raise ValueError(f"Unsupported checkpoint action '{action}'")
            return self._envelope(f"checkpoint_{action}", t0, {"result": res})
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_enquire_core_budget(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        _, pipe = self._require_project()
        res = pipe.enquire_core_budget(
            target_std_util=float(args.get("target_std_util", 0.60)),
            pad_margin=float(args.get("pad_margin", 250.0)),
            halo_um=float(args.get("halo_um", 5.0)),
            die_area=args.get("die_area"),
        )
        return self._envelope("enquire_core_budget", t0, {"budget": res})

    def _t_enquire_power_domain(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        _, pipe = self._require_project()
        res = pipe.enquire_power_domain_utilization(
            domain_name=args.get("domain_name"),
            box=args.get("box"),
            target_density=float(args.get("target_density", 0.55)),
        )
        return self._envelope("enquire_power_domain_utilization", t0, res)

    def _t_enquire_fence_or_region(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        _, pipe = self._require_project()
        res = pipe.enquire_fence_or_region(
            name_or_box=args["name_or_box"],
            modules=args.get("modules"),
            target_density=float(args.get("target_density", 0.55)),
        )
        return self._envelope("enquire_fence_or_region", t0, res)

    def _t_inspect_hierarchy(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        _, pipe = self._require_project()
        res = pipe.inspect_hierarchy_and_netlist(
            depth=int(args.get("depth", 2)),
            top_module=args.get("top_module"),
        )
        return self._envelope("inspect_hierarchy", t0, res)

    def _t_inspect_qor(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        kind = args.get("kind", "signoff_gate")
        gv = None
        if kind == "timing_paths":
            data = pipe.get_critical_timing_paths(top_n=int(args.get("top_n", 5)))
        elif kind == "congestion":
            data = pipe.get_congestion_map(threshold=float(args.get("threshold", 0.80)))
            gv = self._route_gui(1, "heatmap", artifact_path=proj.get_def(), heatmap="congestion")
        elif kind == "ir_drop":
            net_name = args.get("net", "VDD")
            data = self._run_qt_backend(lambda: pipe.get_ir_drop_map(net=net_name))
            gv = self._route_gui(1, "heatmap", artifact_path=proj.get_def(), heatmap="ir_drop")
        elif kind == "drc_markers":
            data = pipe.get_drc_markers()
        elif kind == "io_ring":
            data = pipe.inspect_io_ring()
        elif kind == "pdn":
            data = pipe.inspect_pdn(net=args.get("net", "VDD"))
        elif kind == "clock_tree":
            data = pipe.inspect_clock_tree()
        elif kind == "routing_layers":
            data = pipe.inspect_routing_and_antennas()
        elif kind in ("signoff_gate", "signoff_summary"):
            data = pipe.inspect_signoff_gate()
        else:
            raise ValueError(f"Unsupported inspect_qor kind '{kind}'")
        return self._envelope(f"inspect_{kind}", t0, {"kind": kind, "data": data}, gui_view=gv)

    def _t_run_drc_verify(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, _ = self._require_project()
        fp = proj.get_floorplan()
        allow_unplaced = bool(args.get("allow_unplaced", False))
        def_p = proj.get_def(stage=args.get("stage")) if args.get("stage") and args.get("stage") != "latest" else proj.get_def()
        if not allow_unplaced and (not def_p or not os.path.isfile(def_p)):
            return self._envelope("run_drc_verify", t0, {
                "is_clean": False, "violations": 1,
                "summary": "UNPLACED_OR_INCOMPLETE_DESIGN: No committed DEF found. Run flow(action='run', steps=['fps', 'place']) before signoff DRC.",
            })
        rpt = fp.check_drc(def_path=def_p, allow_unplaced=allow_unplaced)
        return self._envelope("run_drc_verify", t0, {"is_clean": rpt.is_clean, "violations": rpt.violations_count, "summary": rpt.summary()})

    def _t_decode_eda_error(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return decode_eda_error(args.get("code_or_log_line", ""))

    def _t_execute_sdk_python(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if self.remote_mode:
            raise PermissionError("execute_sdk_python is permanently disabled in remote MCP mode.")
        if os.environ.get("SILIS_MCP_ALLOW_EXEC", "0") != "1":
            raise PermissionError("execute_sdk_python is disabled by default; set SILIS_MCP_ALLOW_EXEC=1 to enable.")
        import contextlib, io, uuid as _uuid
        t0 = time.time()
        code = args.get("code", "")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code must be a non-empty Python snippet")
        from core.sdk.project import Project
        from core.sdk.pipeline import Pipeline
        from core.pdkmanagers.pdk.manager import SSAForge

        proj = self._project
        pipe = self._pipeline
        _lock_owner = f"sync_exec_{_uuid.uuid4().hex[:8]}"
        if proj is not None:
            self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "execute_sdk_python")
        try:
            ns: Dict[str, Any] = {
                "proj": proj,
                "pipe": pipe,
                "fp": proj.get_floorplan() if proj else None,
                "pnet": proj.get_power_network() if proj else None,
                "Project": Project,
                "Pipeline": Pipeline,
                "SSAForge": SSAForge,
                "result": None,
            }
            buf = io.StringIO()
            def _exec_with_out():
                with contextlib.redirect_stdout(buf):
                    exec(compile(code, "<mcp_execute_sdk_python>", "exec"), ns, ns)
            _exec_with_out() if pipe is None else self._run_qt_backend(_exec_with_out)
            gv = None
            if args.get("refresh_gui", True) and self._project is not None:
                gv = self._route_gui(1, "layout", artifact_path=self._project.get_def())
            return self._envelope("execute_sdk_python", t0, {"result": ns.get("result"), "stdout": buf.getvalue()}, gui_view=gv)
        finally:
            if proj is not None:
                self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _render_headless_snapshot(self, args: Dict[str, Any]) -> Dict[str, Any]:
        import base64
        from PyQt6.QtGui import QImage, QPainter, QColor, QPen
        from PyQt6.QtCore import QByteArray, QBuffer, QIODevice
        from core.sdk.opendb_bridge import OpenDBBridge

        proj, _ = self._require_project()
        fp = proj.get_floorplan()
        def_p = proj.get_def()
        geom = OpenDBBridge.extract_layout_geometry(def_p) if (def_p and os.path.isfile(def_p)) else {}
        dbu = float(geom.get("dbu") or 1000.0)
        if geom.get("die"):
            die = [v / dbu for v in geom["die"]]
            core = [v / dbu for v in (geom.get("core") or geom["die"])]
        elif fp and fp.die_width > 0:
            die = list(fp.get_die_bbox())
            core = list(fp.get_core_bbox())
        else:
            raise RuntimeError("No floorplan die or DEF geometry available for headless snapshot.")

        max_w = max(256, min(4096, int(args.get("max_width", 1280))))
        dx = max(1e-3, die[2] - die[0])
        dy = max(1e-3, die[3] - die[1])
        h_px = max(256, min(max_w, int(round(max_w * (dy / dx)))))
        img = QImage(max_w, h_px, QImage.Format.Format_ARGB32)
        img.fill(QColor("#12161c"))
        p = QPainter(img)

        def _tx(x_um, y_um, w_um, h_um):
            px1 = int(((x_um - die[0]) / dx) * max_w)
            px2 = int(((x_um + w_um - die[0]) / dx) * max_w)
            py1 = int((1.0 - ((y_um + h_um - die[1]) / dy)) * h_px)
            py2 = int((1.0 - ((y_um - die[1]) / dy)) * h_px)
            return min(px1, px2), min(py1, py2), max(1, abs(px2 - px1)), max(1, abs(py2 - py1))

        def _draw_group(g, color_hex, stroke_only=False):
            xs, ys, ws, hs = g.get("x", []), g.get("y", []), g.get("w", []), g.get("h", [])
            step = max(1, len(xs) // 4000)  # shortcut: decimate >4k std cells to keep render <50ms
            col = QColor(color_hex)
            p.setPen(QPen(col, 1))
            p.setBrush(Qt.BrushStyle.NoBrush if stroke_only else col)
            for i in range(0, len(xs), step):
                p.drawRect(*_tx(xs[i] / dbu, ys[i] / dbu, ws[i] / dbu, hs[i] / dbu))

        p.setPen(QPen(QColor("#8b949e"), 2)); p.drawRect(*_tx(die[0], die[1], dx, dy))
        p.setPen(QPen(QColor("#388bfd"), 1)); p.drawRect(*_tx(core[0], core[1], core[2] - core[0], core[3] - core[1]))
        _draw_group(geom.get("std_cells", {}), "#2ea043")
        _draw_group(geom.get("tap_cells", {}), "#6e7681")
        _draw_group(geom.get("power", {}), "#d29922")
        _draw_group(geom.get("regions", {}), "#a371f7", stroke_only=True)
        _draw_group(geom.get("macros", {}), "#f85149")
        _draw_group(geom.get("pins", {}), "#58a6ff")
        if not geom.get("macros") and fp:
            p.setPen(QPen(QColor("#f85149"), 1)); p.setBrush(QColor("#f85149"))
            for m in fp.get_macros():
                p.drawRect(*_tx(m.x, m.y, m.width, m.height))
        for ov in args.get("overlays") or []:
            b = ov.get("box")
            if b and len(b) == 4:
                rx, ry, rw, rh = _tx(b[0], b[1], b[2] - b[0], b[3] - b[1])
                p.setPen(QPen(QColor(ov.get("color", "#ff3b30")), 2)); p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(rx, ry, rw, rh)
                if ov.get("label") and QApplication is not None and QApplication.instance() is not None:
                    p.drawText(rx + 4, max(14, ry - 4), str(ov["label"]))
        p.end()

        ba = QByteArray(); buf = QBuffer(ba); buf.open(QIODevice.OpenModeFlag.WriteOnly)
        img.save(buf, "PNG"); buf.close()
        return {
            "mime_type": "image/png",
            "data_b64": base64.b64encode(bytes(ba)).decode("ascii"),
            "image_px": [max_w, h_px],
            "view_state": {"world": 1, "subview": args.get("view", "layout"), "capture_mode": "headless_odb"},
            "world_bbox_um": die,
        }

    def _t_get_gui_snapshot(self, args: Dict[str, Any]) -> Dict[str, Any]:
        snap = None
        mode = "live_qt"
        if self.ide is not None and hasattr(self.ide, "capture_agent_snapshot"):
            snap = self._run_gui(
                lambda: self.ide.capture_agent_snapshot(
                    view=args.get("view", "active"),
                    heatmap=args.get("heatmap"),
                    zoom_box=args.get("zoom_box"),
                    overlays=args.get("overlays"),
                    max_width=max(256, min(4096, int(args.get("max_width", 1280)))),
                )
            )
        if not snap or "data_b64" not in snap or "mime_type" not in snap:
            mode = "headless_odb"
            try:
                snap = self._render_headless_snapshot(args)
            except Exception as _h_exc:
                gui_state = getattr(self.ide, "_agent_view_state", {}) if self.ide is not None else {}
                fallback_meta = {
                    "ok": True,
                    "snapshot_available": False,
                    "capture_mode": "unavailable",
                    "reason": str(_h_exc),
                    "view": args.get("view", "active"),
                    "gui_state": gui_state,
                }
                return {
                    "__mcp_content__": [
                        {"type": "text", "text": json.dumps(fallback_meta)},
                    ]
                }
        meta = {
            "ok": True,
            "capture_mode": mode,
            "image_px": snap["image_px"],
            "view_state": snap["view_state"],
            "world_bbox_um": snap["world_bbox_um"],
        }
        return {
            "__mcp_content__": [
                {"type": "image", "data": snap["data_b64"], "mimeType": snap["mime_type"]},
                {"type": "text", "text": json.dumps(meta)},
            ]
        }

    def _t_gui_focus(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj = self._project
        tab = args.get("tab") or args.get("subview") or args.get("view") or ""
        world = args.get("world")
        if world is None:
            tab_l = tab.lower()
            world = 0 if tab_l in ("editor", "log", "logs", "terminal", "waveform", "waves", "schematic", "schem") else 1
        art = _check_read_path_safe(args["artifact_path"]) if args.get("artifact_path") else None
        if not art and proj and int(world) == 1:
            art = proj.get_gds() if (tab.lower() in ("gds3d", "3d", "gds")) else proj.get_def()
        gv = self._route_gui(
            int(world),
            tab,
            artifact_path=art,
            heatmap=args.get("heatmap"),
            search_instance=args.get("search_instance"),
            layer_visibility=args.get("layer_visibility"),
        )
        return self._envelope("gui_focus", t0, gui_view=gv)

    def _t_define_rtl(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, _ = self._require_project()
        import uuid as _uuid
        _lock_owner = f"sync_rtl_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "define_rtl", wait_timeout=5.0)
        try:
            res = handle_define_rtl(self, proj, args)
            gv = res.pop("gui_view", None)
            return self._envelope("define_rtl", t0, res, gui_view=gv)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_define_tb(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, _ = self._require_project()
        import uuid as _uuid
        _lock_owner = f"sync_tb_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "define_tb", wait_timeout=5.0)
        try:
            res = handle_define_tb(self, proj, args)
            gv = res.pop("gui_view", None)
            return self._envelope("define_tb", t0, res, gui_view=gv)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_define_sdc(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, _ = self._require_project()
        import uuid as _uuid
        _lock_owner = f"sync_sdc_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "define_sdc", wait_timeout=5.0)
        try:
            res = handle_define_sdc(self, proj, args)
            gv = res.pop("gui_view", None)
            return self._envelope("define_sdc", t0, res, gui_view=gv)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_write_upf(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        import uuid as _uuid
        _lock_owner = f"sync_upf_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "write_upf", wait_timeout=5.0)
        try:
            res = handle_write_upf(self, proj, pipe, args)
            if not res.get("ok", True):
                return res
            gv = res.pop("gui_view", None)
            return self._envelope("write_upf", t0, res, gui_view=gv)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_write_pin_config(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        import uuid as _uuid
        _lock_owner = f"sync_pin_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "write_pin_config", wait_timeout=5.0)
        try:
            res = handle_write_pin_config(self, proj, pipe, args)
            gv = res.pop("gui_view", None)
            return self._envelope("write_pin_config", t0, res, gui_view=gv)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _t_workspace_file(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, _ = self._require_project()
        action = args.get("action", "")
        if action in ("patch", "delete"):
            import uuid as _uuid
            _lock_owner = f"sync_ws_{_uuid.uuid4().hex[:8]}"
            self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, f"workspace_file_{action}", wait_timeout=5.0)
            try:
                res = handle_workspace_file(self, proj, args)
            finally:
                self.jobs.release_project_lock(proj.root_dir, _lock_owner)
        else:
            res = handle_workspace_file(self, proj, args)
        return self._envelope(f"workspace_{action}", t0, res)

    def _t_rtl_verify(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, pipe = self._require_project()
        res = handle_rtl_verify(self, proj, pipe, args)
        if args.get("action") == "simulate":
            return res
        gv = res.pop("gui_view", None)
        return self._envelope(f"rtl_verify_{args.get('action')}", t0, res, gui_view=gv)

    def _t_def_inspect(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        proj, _ = self._require_project()
        from core.sdk.def_inspector import DefInspector
        import re as _re

        action = args["action"]
        stage = (args.get("stage") or "auto").lower()
        if args.get("def_path"):
            def_p = jail_path(proj.root_dir, args["def_path"])
        elif stage == "preview":
            def_p = os.path.join(proj.results_dir, ".fps_preview.def")
        elif stage == "auto":
            def_p = proj.get_def()
        else:
            def_p = proj.get_def(stage=stage)
        if not def_p or not os.path.isfile(def_p):
            raise FileNotFoundError(f"No DEF file found for stage '{stage}'.")

        upf_p = jail_path(proj.root_dir, args["upf_path"]) if args.get("upf_path") else proj.get_upf_file()
        max_items = max(1, min(200, int(args.get("max_items", 25))))
        halo_um = float(args.get("halo_um", 10.0))
        chan_um = float(args.get("channel_tracks_um", 15.0))
        _pdk_str = str(getattr(proj, "pdk", None) or "")
        _def_real = os.path.realpath(def_p)
        try:
            _def_mtime = os.stat(_def_real).st_mtime_ns
        except OSError:
            _def_mtime = 0
        _dkey = (_def_real, _def_mtime, _pdk_str)
        insp = self._def_cache.get(_dkey)
        if insp is None:
            insp = DefInspector(def_p, pdk_name=getattr(proj, "pdk", None))
            while len(self._def_cache) >= 4:
                self._def_cache.pop(next(iter(self._def_cache)))
            self._def_cache[_dkey] = insp

        def _cap_lists(obj: Any) -> Any:
            if isinstance(obj, list):
                return obj[:max_items]
            if isinstance(obj, dict):
                return {k: (_cap_lists(v) if k != "density_heatmap" else v[:10]) for k, v in obj.items()}
            return obj

        if action == "summary":
            out = {"summary": insp.get_summary()}
        elif action == "check":
            out = {"check": _cap_lists(insp.check_collisions_and_drc(halo_um=halo_um, channel_tracks_um=chan_um))}
        elif action == "pdn":
            out = {"pdn": _cap_lists(insp.check_pdn_continuity_and_domains(upf_path=upf_p))}
        elif action == "placement":
            out = {"placement": _cap_lists(insp.audit_standard_cell_placement(upf_path=upf_p))}
        elif action == "trace_electrons":
            out = {"trace_electrons": _cap_lists(insp.trace_electrons(upf_path=upf_p))}
        elif action == "verify_all":
            out = {
                "summary": insp.get_summary(),
                "check": _cap_lists(insp.check_collisions_and_drc(halo_um=halo_um, channel_tracks_um=chan_um)),
                "pdn": _cap_lists(insp.check_pdn_continuity_and_domains(upf_path=upf_p)),
                "placement": _cap_lists(insp.audit_standard_cell_placement(upf_path=upf_p)),
                "trace_electrons": _cap_lists(insp.trace_electrons(upf_path=upf_p)),
            }
        elif action == "map":
            w = max(20, min(160, int(args.get("width", 64))))
            h = max(10, min(80, int(args.get("height", 26))))
            out = {"ascii_map": insp.render_ascii_floorplan(width_chars=w, height_chars=h)}
        elif action == "components":
            insts = insp.get_placed_instances(filter_macros=bool(args.get("macros_only", False)))
            pat = args.get("pattern")
            if pat:
                rx = _re.compile(pat, _re.IGNORECASE)
                insts = [i for i in insts if rx.search(i["name"]) or rx.search(i["master"])]
            lim = max(1, min(200, int(args.get("limit", 50))))
            out = {"total_matching": len(insts), "components": insts[:lim]}
        else:
            raise ValueError(f"Unsupported def_inspect action '{action}'.")

        try:
            _audit_val = out.get(action) if isinstance(out.get(action), dict) else out
            record_debug_audit(proj, f"def_{action}", _audit_val, def_path=def_p)
        except Exception:
            pass
        return self._envelope(f"def_inspect_{action}", t0, {"def_path": def_p, "max_items": max_items, **out})

    # --------------------------------------------------------------------------
    # Pass 2B: 10 Canonical Tools (Universal Structured Envelope)
    # --------------------------------------------------------------------------
    @staticmethod
    def _strip_legacy_meta(d: Dict[str, Any]) -> Dict[str, Any]:
        skip = {"ok", "design_rev", "stage", "duration_s", "gui_view", "qor", "flow_state", "gui_sync_timeout"}
        return {k: v for k, v in d.items() if k not in skip}

    def _c_pdk(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        if act == "list":
            res = self._t_pdk_list({"remote": bool(args.get("remote", False))})
        elif act == "sync":
            res = self._t_pdk_sync({})
        elif act == "install":
            pdk_arg = args.get("pdk_name") or args.get("pdk")
            if not pdk_arg:
                raise ValueError("pdk(action='install') requires 'pdk_name'.")
            res = self._t_pdk_install({"pdk_name": pdk_arg, "set_default": bool(args.get("set_default", False))})
        elif act == "verify":
            pdk_arg = args.get("pdk_name") or args.get("pdk")
            if not pdk_arg:
                raise ValueError("pdk(action='verify') requires 'pdk_name'.")
            res = self._t_pdk_verify({"pdk_name": pdk_arg, "shallow": bool(args.get("shallow", False))})
        else:
            raise ValueError(f"Unsupported pdk action '{act}'.")
        return self._canonical_envelope("pdk", act, t0, data=res)

    def _c_project(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        if act in ("list", "create", "register"):
            pm_args = {k: v for k, v in args.items() if k != "action"}
            pm_args["action"] = act
            res = self._t_project_manage(pm_args)
            return self._canonical_envelope("project", act, t0, data=self._strip_legacy_meta(res))
        if act == "open":
            pm_args = {k: v for k, v in args.items() if k != "action"}
            pm_args["action"] = "load"
            res = self._t_project_manage(pm_args)
            return self._canonical_envelope("project", act, t0, data=self._strip_legacy_meta(res))
        if act == "clone":
            import shutil as _shutil
            from core.sdk.project import Project
            from core.pdkmanagers.pdk.manager import SSAForge as _SSA

            src_arg = args.get("src_path") or args.get("src_name")
            if src_arg:
                src_s = str(src_arg)
                if self.remote_mode and self.remote_workspace_root:
                    from .security import ensure_inside_remote_workspace
                    if os.path.isabs(src_s) or os.sep in src_s or src_s.startswith("."):
                        src_dir = ensure_inside_remote_workspace(src_s, self.remote_workspace_root)
                    else:
                        src_dir = ensure_inside_remote_workspace(os.path.join(self.remote_workspace_root, src_s), self.remote_workspace_root)
                elif os.path.isdir(src_s):
                    src_dir = os.path.abspath(src_s)
                else:
                    src_dir = os.path.join(os.path.expanduser("~"), "silis_projects", src_s)
            elif self._project is not None:
                src_dir = self._project.root_dir
            else:
                raise ValueError("project(action='clone') requires 'src_path' or 'src_name' (or an active project).")
            if not os.path.isdir(src_dir):
                raise FileNotFoundError(f"Source project directory not found: {src_dir}")

            src_proj = Project(src_dir)
            target_pdk = str(args.get("pdk") or src_proj.pdk or "sky130A")
            src_name = getattr(src_proj, "name", os.path.basename(src_dir))
            target_name = str(args.get("name") or f"{src_name}_{target_pdk}")
            raw_loc = args.get("location") or args.get("loc") or args.get("path")
            if self.remote_mode and self.remote_workspace_root:
                from .security import ensure_inside_remote_workspace
                if not raw_loc:
                    raw_loc = os.path.join(self.remote_workspace_root, target_name)
                raw_loc = ensure_inside_remote_workspace(str(raw_loc), self.remote_workspace_root)
            elif not raw_loc:
                safe_base = os.path.join(os.path.expanduser("~"), "silis_projects")
                os.makedirs(safe_base, exist_ok=True)
                raw_loc = os.path.join(safe_base, target_name)

            dst_proj = Project.create(
                name=target_name,
                top=args.get("top") or args.get("top_module") or getattr(src_proj, "top_module", "top"),
                pdk=target_pdk,
                loc=raw_loc,
            )
            # Clear default scaffold stubs before cloning source directories
            for stub_list_attr in ("rtl_files", "tb_files", "sdc_files"):
                for sp in list(getattr(dst_proj, stub_list_attr, []) or []):
                    if os.path.isfile(sp):
                        try:
                            os.remove(sp)
                        except Exception:
                            pass
                setattr(dst_proj, stub_list_attr, [])
            dst_proj.save()

            include_dirs = list(args.get("include_dirs") or ["rtl", "tb", "constr", "io"])
            excluded = {"results", "reports", "obj_dir", "netlist", "checkpoints", ".git", "__pycache__"}
            copied_files: List[str] = []
            for dname in include_dirs:
                d_clean = str(dname).strip().strip("/\\")
                if not d_clean or d_clean in excluded or ".." in d_clean:
                    continue
                s_sub = os.path.join(src_dir, d_clean)
                d_sub = os.path.join(dst_proj.root_dir, d_clean)
                if not os.path.isdir(s_sub):
                    continue
                for cur, dirs, fns in os.walk(s_sub, followlinks=False):
                    dirs[:] = [dn for dn in sorted(dirs) if dn not in excluded]
                    for fn in sorted(fns):
                        src_f = os.path.join(cur, fn)
                        rel_in_sub = os.path.relpath(src_f, s_sub)
                        dst_f = os.path.join(d_sub, rel_in_sub)
                        os.makedirs(os.path.dirname(dst_f), exist_ok=True)
                        _shutil.copy2(src_f, dst_f)
                        rel_dst = os.path.relpath(dst_f, dst_proj.root_dir).replace("\\", "/")
                        copied_files.append(rel_dst)
                        low_f = fn.lower()
                        if d_clean == "rtl" and low_f.endswith((".v", ".sv", ".vh", ".svh")):
                            dst_proj.add_rtl(dst_f)
                        elif d_clean == "tb" and low_f.endswith((".v", ".sv", ".vh", ".svh")):
                            dst_proj.add_tb(dst_f)
                        elif d_clean == "constr" and low_f.endswith(".sdc"):
                            dst_proj.add_sdc(dst_f)

            with self._lock:
                self._bind_project(dst_proj.root_dir)
            try:
                from core.sdk.project_git import ensure_project_repo
                ensure_project_repo(dst_proj.root_dir)
            except Exception:
                pass
            self._sync_ide_project(dst_proj.root_dir, dst_proj.pdk)
            _pdk_ctx = _SSA.get_pdk_context(dst_proj.pdk)
            payload: Dict[str, Any] = {
                "project": dst_proj.to_dict(),
                "cloned_from": src_dir,
                "copied_files": copied_files,
                "count": len(copied_files),
                **self._project_hygiene_meta(dst_proj),
            }
            if _pdk_ctx:
                payload["pdk_context"] = _pdk_ctx
            return self._canonical_envelope("project", act, t0, data=payload)
        if act == "checkpoint_save":
            res = self._t_checkpoint({"action": "save", "tag": args.get("tag", "stage")})
            return self._canonical_envelope("project", act, t0, data=self._strip_legacy_meta(res))
        if act == "checkpoint_restore":
            res = self._t_checkpoint({"action": "restore", "tag": args.get("tag", "stage")})
            return self._canonical_envelope("project", act, t0, data=self._strip_legacy_meta(res), gui_view=res.get("gui_view"))
        if act == "checkpoint_list":
            proj, _ = self._require_project()
            cdir = os.path.join(proj.root_dir, "checkpoints")
            ckpts = []
            if os.path.isdir(cdir):
                seen_tags = set()
                for fn in sorted(os.listdir(cdir)):
                    if fn.endswith(".json"):
                        p = os.path.join(cdir, fn)
                        try:
                            with open(p, "r", encoding="utf-8") as mf:
                                meta = json.load(mf)
                            tname = meta.get("tag") or fn[:-5]
                            seen_tags.add(tname)
                            ckpts.append({
                                "tag": tname,
                                "stage": meta.get("stage"),
                                "sha256": meta.get("sha256"),
                                "byte_size": meta.get("byte_size"),
                                "timestamp": meta.get("timestamp"),
                                "checkpoint_odb": meta.get("checkpoint_odb"),
                            })
                        except Exception:
                            pass
                for fn in sorted(os.listdir(cdir)):
                    if fn.endswith(".odb") and fn[:-4] not in seen_tags:
                        p = os.path.join(cdir, fn)
                        ckpts.append({
                            "tag": fn[:-4],
                            "stage": None,
                            "sha256": None,
                            "byte_size": os.path.getsize(p) if os.path.isfile(p) else 0,
                            "timestamp": None,
                            "checkpoint_odb": os.path.relpath(p, proj.root_dir),
                        })
            return self._canonical_envelope("project", act, t0, data={"checkpoints": ckpts})
        if act in ("git_status", "git_log", "git_diff", "git_restore", "git_checkpoint"):
            proj, _ = self._require_project()
            from core.sdk.project_git import git_status, git_log, git_diff, git_restore, git_checkpoint
            if act == "git_status":
                return self._canonical_envelope("project", act, t0, data=git_status(proj.root_dir))
            if act == "git_log":
                return self._canonical_envelope("project", act, t0, data=git_log(proj.root_dir, limit=int(args.get("limit", 15)), path=args.get("path")))
            if act == "git_diff":
                return self._canonical_envelope("project", act, t0, data=git_diff(proj.root_dir, rev=args.get("rev"), rev2=args.get("rev2"), path=args.get("path"), max_lines=int(args.get("max_lines", 250))))
            if act == "git_restore":
                import uuid as _uuid
                rev = args.get("rev")
                if not rev:
                    raise ValueError("project(action='git_restore') requires 'rev'.")
                _lock_owner = f"sync_git_{_uuid.uuid4().hex[:8]}"
                self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, "project_git_restore")
                try:
                    res = git_restore(proj.root_dir, rev=str(rev), path=args.get("path"), paths=args.get("paths"))
                finally:
                    self.jobs.release_project_lock(proj.root_dir, _lock_owner)
                if self.ide is not None and res.get("restored_files"):
                    for r_rel in res["restored_files"]:
                        abs_r = os.path.join(os.path.realpath(proj.root_dir), r_rel)
                        if os.path.isfile(abs_r) and hasattr(self.ide, "on_mcp_file_edited"):
                            try:
                                with open(abs_r, "r", encoding="utf-8", errors="ignore") as _rf:
                                    _rtxt = _rf.read()
                                self._run_gui(lambda _p=abs_r, _t=_rtxt: self.ide.on_mcp_file_edited(_p, _t, {"tool": "git_restore", "added_count": 0, "deleted_count": 0, "summary": f"Restored from {res.get('restored_from')}"}), wait=False)
                            except Exception:
                                pass
                return self._canonical_envelope("project", act, t0, data=res)
            if act == "git_checkpoint":
                lbl = args.get("label") or args.get("tag")
                if not lbl:
                    raise ValueError("project(action='git_checkpoint') requires 'label'.")
                return self._canonical_envelope("project", act, t0, data=git_checkpoint(proj.root_dir, label=str(lbl)))
        raise ValueError(f"Unsupported project action '{act}'.")

    def _c_workspace(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        proj, _ = self._require_project()
        if act in ("write", "write_batch", "patch", "delete", "move"):
            import uuid as _uuid
            _lock_owner = f"sync_ws_{_uuid.uuid4().hex[:8]}"
            self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, f"workspace_{act}", wait_timeout=5.0)
            try:
                res = handle_workspace_file(self, proj, args)
            finally:
                self.jobs.release_project_lock(proj.root_dir, _lock_owner)
        else:
            res = handle_workspace_file(self, proj, args)
        return self._canonical_envelope("workspace", act, t0, data=self._strip_legacy_meta(res))

    def _c_rtl(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        proj, pipe = self._require_project()
        if act in ("lint", "simulate", "patch_and_sim", "probe_waves", "wave_signals", "wave_sample", "wave_find", "wave_window", "wave_assert"):
            res = handle_rtl_verify(self, proj, pipe, args)
            if act == "simulate":
                return self._canonical_envelope("rtl", act, t0, data={"job": res})
            gv = res.pop("gui_view", None)
            ok_flag = bool(res.get("ok", True))
            err_obj = None if ok_flag else {"code": f"RTL_{act.upper()}_FAILED", "message": f"rtl({act}) failed.", "hint": "Inspect data.results or data.lint for details."}
            return self._canonical_envelope("rtl", act, t0, data=self._strip_legacy_meta(res), gui_view=gv, ok=ok_flag, error=err_obj)
        if act == "import_local":
            if self.remote_mode:
                raise PermissionError("rtl(action='import_local') is disabled in remote MCP mode; use define_rtl or define_tb instead.")
            res = self._t_sources_manage({
                "action": "add",
                "kind": args.get("kind", "rtl"),
                "paths": args.get("paths") or [],
                "macro_name": args.get("macro_name"),
                "lef": args.get("lef"),
                "lib": args.get("lib"),
                "gds": args.get("gds"),
            })
            return self._canonical_envelope("rtl", act, t0, data=self._strip_legacy_meta(res), gui_view=res.get("gui_view"))
        import uuid as _uuid
        _lock_owner = f"sync_rtl_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, f"rtl_{act}", wait_timeout=5.0)
        try:
            if act == "define_rtl":
                res = handle_define_rtl(self, proj, args)
            elif act == "define_tb":
                res = handle_define_tb(self, proj, args)
            elif act == "define_batch":
                from .workspace import handle_define_batch
                res = handle_define_batch(self, proj, pipe, args)
            else:
                raise ValueError(f"Unsupported rtl action '{act}'.")
            gv = res.pop("gui_view", None)
            warns = res.pop("warnings", [])
            return self._canonical_envelope("rtl", act, t0, data=self._strip_legacy_meta(res), warnings=warns, gui_view=gv)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _c_constraints(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        proj, pipe = self._require_project()
        import uuid as _uuid
        _lock_owner = f"sync_con_{_uuid.uuid4().hex[:8]}"
        self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, f"constraints_{act}", wait_timeout=5.0)
        try:
            if act == "define_sdc":
                res = handle_define_sdc(self, proj, args)
                warns = list(res.get("port_warnings") or [])
            elif act == "write_upf":
                res = handle_write_upf(self, proj, pipe, args)
                if not res.get("ok", True):
                    return self._canonical_envelope(
                        "constraints", act, t0, data={}, ok=False,
                        error={"code": res.get("error_code", "PDK_CAPABILITY_UNSUPPORTED"), "message": res.get("error", ""), "hint": f"PDK '{res.get('pdk')}' does not support this UPF capability."},
                    )
                warns = list(res.get("instance_warnings") or [])
            elif act == "write_pin_config":
                res = handle_write_pin_config(self, proj, pipe, args)
                warns = list(res.get("directive_warnings") or []) + list(res.get("port_warnings") or [])
            else:
                raise ValueError(f"Unsupported constraints action '{act}'.")
            gv = res.pop("gui_view", None)
            return self._canonical_envelope("constraints", act, t0, data=self._strip_legacy_meta(res), warnings=warns, gui_view=gv)
        finally:
            self.jobs.release_project_lock(proj.root_dir, _lock_owner)

    def _c_rtl_verify(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        proj, pipe = self._require_project()
        res = handle_rtl_verify(self, proj, pipe, args)
        if act == "simulate":
            return self._canonical_envelope("rtl_verify", act, t0, data={"job": res})
        gv = res.pop("gui_view", None)
        ok_flag = bool(res.get("ok", True))
        err_obj = None if ok_flag else {"code": f"RTL_VERIFY_{act.upper()}_FAILED", "message": f"rtl_verify({act}) failed.", "hint": "Inspect data.results or data.lint for details."}
        return self._canonical_envelope("rtl_verify", act, t0, data=self._strip_legacy_meta(res), gui_view=gv, ok=ok_flag, error=err_obj)

    def _c_fps(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        proj, pipe = self._require_project()
        import uuid as _uuid
        if act in ("declare", "write_tcl", "emit_tcl", "auto_plan"):
            _lock_owner = f"sync_fps_{_uuid.uuid4().hex[:8]}"
            try:
                self.jobs.acquire_project_lock(proj.root_dir, _lock_owner, f"fps_{act}", wait_timeout=5.0)
            except RuntimeError as exc:
                import re as _re
                m_jid = _re.search(r"job_id=([^)\s]+)", str(exc))
                active_jid = m_jid.group(1) if m_jid else None
                return self._canonical_envelope(
                    "fps",
                    act,
                    t0,
                    data={"active_job_id": active_jid} if active_jid else {},
                    ok=False,
                    error={
                        "code": "PROJECT_LOCKED",
                        "message": str(exc),
                        "active_job_id": active_jid,
                        "hint": f"Wait for active job via flow(action='wait', job_id='{active_jid or '<job_id>'}') before mutating fps.",
                    },
                )
            try:
                res = handle_fps(self, proj, pipe, args)
            finally:
                self.jobs.release_project_lock(proj.root_dir, _lock_owner)
        else:
            res = handle_fps(self, proj, pipe, args)
        gv = res.pop("gui_view", None)
        warns = res.pop("warnings", [])
        return self._canonical_envelope("fps", act, t0, data=self._strip_legacy_meta(res), warnings=warns, gui_view=gv)

    def _c_flow(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        if act == "run":
            async_mode = bool(args.get("async_mode", False))
            wait_s = 0.0 if async_mode else float(args.get("wait_seconds", 12.0))
            if self.remote_mode:
                wait_s = min(wait_s, 12.0)
            run_args = {
                "steps": args.get("steps"),
                "wait_seconds": wait_s,
                "step_options": args.get("step_options"),
                "macro_name": args.get("macro_name"),
                "word_size": args.get("word_size"),
                "num_words": args.get("num_words"),
                "write_size": args.get("write_size"),
                "num_rw_ports": args.get("num_rw_ports"),
                "num_r_ports": args.get("num_r_ports"),
                "num_w_ports": args.get("num_w_ports"),
            }
            res = self._t_flow_run({k: v for k, v in run_args.items() if v is not None})
            if res.get("ok") is False and "error_code" in res:
                return self._canonical_envelope(
                    "flow", act, t0, data={}, ok=False,
                    error={"code": res["error_code"], "message": res.get("error", ""), "hint": "Adjust PDK-supported steps or IO/PDN mode via fps(action='declare')."},
                )
            job_obj = dict(res)
            job_obj.setdefault("steps", args.get("steps") or [])
            st_up = str(job_obj.get("status", "")).upper()
            if st_up in ("QUEUED", "RUNNING"):
                job_obj["status"] = "running"
                job_obj["poll_hint"] = "Call flow(action='status') or flow(action='list_jobs')"
            is_failed = (st_up == "FAILED")
            err_obj = None
            if is_failed:
                err_obj = {
                    "code": "FLOW_STEP_FAILED",
                    "message": job_obj.get("error") or "Flow job failed.",
                    "hint": "Inspect data.job.log_tail and data.job.error_decoded.",
                    "decoded": job_obj.get("error_decoded"),
                }
            return self._canonical_envelope("flow", act, t0, data={"job": job_obj}, ok=(not is_failed), error=err_obj)

        if act in ("wait", "status", "cancel"):
            jc_args = {"action": act, "job_id": args.get("job_id"), "tail_lines": int(args.get("tail_lines", 30))}
            if act == "wait":
                ts = float(args.get("timeout_s", 20.0 if self.remote_mode else 30.0))
                if self.remote_mode:
                    ts = min(ts, 20.0)
                jc_args["timeout_s"] = ts
            res = self._t_job_control(jc_args)
            return self._canonical_envelope("flow", act, t0, data={"job": res["job"], **{k: v for k, v in res.items() if k not in ("ok", "job", "flow_state")}})

        if act == "list_jobs":
            res = self._t_job_control({"action": "list"})
            return self._canonical_envelope("flow", act, t0, data={
                "jobs": res.get("jobs", []),
                "queue_depth": res.get("queue_depth", 0),
                "active_job_id": res.get("active_job_id"),
                "worker_state": res.get("worker_state", "idle"),
            })

        if act == "drc_verify":
            res = self._t_run_drc_verify({"stage": args.get("stage"), "allow_unplaced": bool(args.get("allow_unplaced", False))})
            return self._canonical_envelope("flow", act, t0, data=self._strip_legacy_meta(res), gui_view=res.get("gui_view"))

        raise ValueError(f"Unsupported flow action '{act}'.")

    def _c_debug(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        if act == "qor":
            res = self._t_inspect_qor({
                "kind": args.get("kind") or "signoff_summary",
                "top_n": args.get("top_n", 10),
                "threshold": args.get("threshold"),
                "net": args.get("net"),
            })
            return self._canonical_envelope("debug", act, t0, data=self._strip_legacy_meta(res), gui_view=res.get("gui_view"))
        if act == "netlist":
            res = self._t_inspect_hierarchy({"depth": int(args.get("depth", 2)), "top_module": args.get("top_module")})
            return self._canonical_envelope("debug", act, t0, data=self._strip_legacy_meta(res))
        if act == "decode_error":
            res = self._t_decode_eda_error({"code_or_log_line": args["code_or_log_line"]})
            return self._canonical_envelope("debug", act, t0, data=res)
        if act == "scan_log":
            proj, _ = self._require_project()
            res = scan_stage_log(proj, str(args.get("stage") or "all"), max_items=int(args.get("max_items", 25)))
            try:
                record_debug_audit(proj, "scan_log", res)
            except Exception:
                pass
            return self._canonical_envelope("debug", act, t0, data=res)
        if act == "arch_audit":
            proj, pipe = self._require_project()
            res = pipe.intro.arch_audit()
            try:
                record_debug_audit(proj, "arch_audit", res)
            except Exception:
                pass
            return self._canonical_envelope("debug", act, t0, data=res)
        if act.startswith("def_"):
            sub_act = act[4:]  # summary|check|pdn|placement|trace_electrons|verify_all|map|components
            di_args = {k: v for k, v in args.items() if k != "action"}
            di_args["action"] = sub_act
            res = self._t_def_inspect(di_args)
            return self._canonical_envelope("debug", act, t0, data=self._strip_legacy_meta(res))
        raise ValueError(f"Unsupported debug action '{act}'.")

    def _c_gui(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        act = args["action"]
        if act == "focus":
            res = self._t_gui_focus({k: v for k, v in args.items() if k != "action"})
            return self._canonical_envelope("gui", act, t0, data={}, gui_view=res.get("gui_view"))
        if act == "snapshot":
            res = self._t_get_gui_snapshot({k: v for k, v in args.items() if k != "action"})
            text_item = next((c["text"] for c in res.get("__mcp_content__", []) if c.get("type") == "text"), "{}")
            snap_meta = json.loads(text_item)
            env = self._canonical_envelope("gui", act, t0, data=snap_meta)
            res["__structured__"] = env
            return res
        raise ValueError(f"Unsupported gui action '{act}'.")

    def _build_tools(self) -> Dict[str, Tuple[str, Dict[str, Any], Callable[[Dict[str, Any]], Any]]]:
        def _obj(props: Dict[str, Any], req: Optional[List[str]] = None) -> Dict[str, Any]:
            s: Dict[str, Any] = {"type": "object", "properties": props}
            if req:
                s["required"] = req
            return s

        _pins_schema = {
            "oneOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "string"}},
            ],
            "description": "Port name or list of port names",
        }
        _box_or_num_schema = {
            "oneOf": [
                {"type": "number"},
                {"type": "array", "items": {"type": "number"}},
                {"type": "object"},
            ]
        }
        _flow_step_enum = [
            "synthesis", "synth", "init", "floorplan", "fp", "fps", "tapcells",
            "pdn", "iopins", "io_pins", "pins", "place", "cts", "clock",
            "route", "routing", "gds", "stream", "fill", "decap", "density",
            "signoff", "pat", "sta", "drc", "antenna", "dft", "atpg", "scan",
            "lvs", "gls", "sdf", "tapeout", "manifest",
            "signoff_all", "compile_openram", "export_macro",
        ]

        tools = {
            # --- 10 Canonical Tools (exposed in tools/list) ---
            "pdk": ("Manage PDKs via SSA (list, sync, install, verify).", _obj({
                "action": {"type": "string", "enum": ["list", "sync", "install", "verify"]},
                "pdk_name": {"type": "string"}, "pdk": {"type": "string"}, "remote": {"type": "boolean"},
                "set_default": {"type": "boolean"}, "shallow": {"type": "boolean"},
            }, ["action"]), self._c_pdk),
            "project": ("Manage projects, cloning, checkpoints, and git history.", _obj({
                "action": {"type": "string", "enum": ["list", "create", "open", "clone", "register", "checkpoint_save", "checkpoint_restore", "checkpoint_list", "git_status", "git_log", "git_diff", "git_restore", "git_checkpoint"]},
                "name": {"type": "string"}, "path": {"type": "string"}, "paths": {"type": "array", "items": {"type": "string"}},
                "src_path": {"type": "string"}, "src_name": {"type": "string"},
                "include_dirs": {"type": "array", "items": {"type": "string"}},
                "top": {"type": "string"}, "top_module": {"type": "string"},
                "pdk": {"type": "string"}, "loc": {"type": "string"}, "location": {"type": "string"},
                "scaffold_template": {"type": "boolean"},
                "rtl": {"type": "array", "items": {"type": "string"}}, "tb": {"type": "array", "items": {"type": "string"}},
                "sdc": {"type": "array", "items": {"type": "string"}}, "macros": {"type": "array", "items": {"type": "string"}},
                "tag": {"type": "string"}, "limit": {"type": "integer"}, "rev": {"type": "string"}, "rev2": {"type": "string"},
                "label": {"type": "string"}, "max_lines": {"type": "integer"},
            }, ["action"]), self._c_project),
            "workspace": ("Jailed workspace file & AST ops (tree, list, read, write, write_batch, patch, move, search, stat, delete, read_ast, read_symbol).", _obj({
                "action": {"type": "string", "enum": ["tree", "list", "read", "write", "write_batch", "patch", "move", "search", "stat", "delete", "read_ast", "read_symbol"]},
                "path": {"type": "string"}, "subdir": {"type": "string"}, "glob": {"type": "string"},
                "content": {"type": "string"}, "overwrite": {"type": "boolean"}, "encoding": {"type": "string"},
                "files": {"type": "array", "items": _obj({"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"])},
                "src": {"type": "string"}, "dst": {"type": "string"},
                "register": {"type": "boolean"}, "set_top": {"type": "boolean"}, "top_module": {"type": "string"},
                "max_depth": {"type": "integer"}, "include_artifacts": {"type": "boolean"},
                "start_line": {"type": "integer"}, "end_line": {"type": "integer"},
                "max_lines": {"type": "integer"}, "with_line_numbers": {"type": "boolean"},
                "old_text": {"type": "string"}, "new_text": {"type": "string"},
                "edits": {"type": "array", "items": _obj({"old_text": {"type": "string"}, "new_text": {"type": "string"}}, ["old_text", "new_text"])},
                "expected_sha256": {"type": "string"}, "replace_all": {"type": "boolean"}, "dry_run": {"type": "boolean"},
                "pattern": {"type": "string"}, "regex": {"type": "boolean"}, "case_sensitive": {"type": "boolean"},
                "context_lines": {"type": "integer"}, "max_hits": {"type": "integer"},
                "module": {"type": "string"}, "filter_kinds": {"type": "array", "items": {"type": "string"}},
                "format": {"type": "string", "enum": ["tree", "json"]},
                "include_lines": {"type": "boolean"}, "include_ports": {"type": "boolean"},
                "symbol": {"type": "string"},
                "kind": {"type": "string", "enum": ["any", "module", "function", "task", "always", "instance", "typedef", "param", "package", "interface"]},
            }, ["action"]), self._c_workspace),
            "rtl": ("Author RTL/TB sources (define_rtl, define_tb, define_batch, import_local) or run lint/sim/patch_and_sim. Use rtl_verify for waveform probing.", _obj({
                "action": {"type": "string", "enum": ["define_rtl", "define_tb", "define_batch", "import_local", "lint", "simulate", "patch_and_sim"]},
                "filename": {"type": "string"}, "content": {"type": "string"}, "path": {"type": "string"}, "subdir": {"type": "string"},
                "files": {"type": "array", "items": {"type": "object"}},
                "language": {"type": "string", "enum": ["auto", "verilog", "sv", "vhdl"]},
                "register": {"type": "boolean"}, "set_top": {"type": "boolean"}, "top_module": {"type": "string"}, "top_tb": {"type": "string"},
                "lint": {"type": "boolean"}, "lint_strict": {"type": "boolean"}, "simulate": {"type": "boolean"},
                "auto_format": {"type": "boolean"}, "defines": {"type": "object"}, "include_dirs": {"type": "array", "items": {"type": "string"}},
                "overwrite": {"type": "boolean"}, "return_ast_summary": {"type": "boolean"},
                "check_dump": {"type": "boolean"}, "check_finish": {"type": "boolean"},
                "kind": {"type": "string", "enum": ["rtl", "tb", "sdc", "upf", "io_config", "macro"]},
                "paths": {"type": "array", "items": {"type": "string"}},
                "macro_name": {"type": "string"}, "lef": {"type": "string"}, "lib": {"type": "string"}, "gds": {"type": "string"},
                "edits": {"type": "array", "items": _obj({"old_text": {"type": "string"}, "new_text": {"type": "string"}}, ["old_text", "new_text"])},
                "old_text": {"type": "string"}, "new_text": {"type": "string"}, "replace_all": {"type": "boolean"},
                "strict": {"type": "boolean"}, "plusargs": {"type": "array", "items": {"type": "string"}},
                "timeout_sec": {"type": "number"}, "wait_seconds": {"type": "number"},
                "trace": {"type": "boolean"}, "coverage": {"type": "boolean"},
                "signals": {"type": "array", "items": {"type": "string"}},
                "checks": {"type": "array", "items": {"type": "object"}},
            }, ["action"]), self._c_rtl),
            "constraints": (
                "Author & validate SDC, UPF, or pin_order.cfg (#NORTH/#SOUTH/#EAST/#WEST).",
                _obj({
                    "action": {"type": "string", "enum": ["define_sdc", "write_upf", "write_pin_config"]},
                    "filename": {"type": "string"}, "content": {"type": "string"}, "overwrite": {"type": "boolean"},
                    "clocks": {"type": "array", "items": _obj({
                        "name": {"type": "string"}, "port": {"type": "string"}, "pin": {"type": "string"},
                        "period_ns": {"type": "number"}, "period": {"type": "number"},
                        "waveform": {"type": "array", "items": {"type": "number"}}, "uncertainty_ns": {"type": "number"},
                    }, ["name"])},
                    "clock_port": {"type": "string"}, "period_ns": {"type": "number"},
                    "input_delay_ns": {"type": "number"}, "output_delay_ns": {"type": "number"},
                    "false_paths": {"type": "array", "items": {"type": "object"}},
                    "max_fanout": {"type": "integer"}, "max_transition": {"type": "number"}, "load_pf": {"type": "number"},
                    "clock_groups": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                    "validate_ports": {"type": "boolean"}, "set_primary": {"type": "boolean"},
                    "domains": {"type": "array", "items": {"type": "object"}},
                    "supplies": {"type": "object"}, "psts": {"type": "array", "items": {"type": "object"}},
                    "isolation": {"type": "array", "items": {"type": "object"}},
                    "level_shifters": {"type": "array", "items": {"type": "object"}},
                    "power_switches": {"type": "array", "items": {"type": "object"}},
                    "validate_pdk": {"type": "boolean"}, "validate_instances": {"type": "boolean"}, "stage_into_flow": {"type": "boolean"},
                    "edges": {"type": "object"}, "min_distance": {"type": "number"}, "bus_sort": {"type": "boolean"},
                    "pad_entries": {"type": "array", "items": {"type": "string"}},
                    "validate_directives": {"type": "boolean"}, "validate_against_ports": {"type": "boolean"}, "stage_into_io": {"type": "boolean"},
                }, ["action"]), self._c_constraints,
            ),
            "rtl_verify": ("Verilator lint, simulation, patch_and_sim, and VCD/FST waveform debugger.", _obj({
                "action": {"type": "string", "enum": ["lint", "simulate", "patch_and_sim", "probe_waves", "wave_signals", "wave_sample", "wave_find", "wave_window", "wave_assert"]},
                "path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"},
                "edits": {"type": "array", "items": _obj({"old_text": {"type": "string"}, "new_text": {"type": "string"}}, ["old_text", "new_text"])},
                "replace_all": {"type": "boolean"},
                "vcd_path": {"type": "string"}, "trigger": {"type": "string"},
                "window_before": {"type": "integer"}, "window_after": {"type": "integer"}, "max_events": {"type": "integer"},
                "files": {"type": "array", "items": {"type": "string"}}, "strict": {"type": "boolean"},
                "defines": {"type": "object"}, "top_tb": {"type": "string"},
                "plusargs": {"type": "array", "items": {"type": "string"}},
                "timeout_sec": {"type": "number"}, "wait_seconds": {"type": "number"},
                "trace": {"type": "boolean"}, "coverage": {"type": "boolean"},
                "wave_path": {"type": "string"}, "scope": {"type": "string"}, "pattern": {"type": "string"},
                "max_signals": {"type": "integer"}, "signals": {"type": "array", "items": {"type": "string"}},
                "at_time": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                "times": {"type": "array", "items": {"oneOf": [{"type": "integer"}, {"type": "string"}]}},
                "radix": {"type": "string", "enum": ["hex", "bin", "dec", "signed"]},
                "signal": {"type": "string"}, "expr": {"type": "string"},
                "edge": {"type": "string", "enum": ["any", "posedge", "negedge", "change"]},
                "value": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
                "t_start": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                "t_end": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                "occurrence": {"type": "string", "enum": ["first", "last", "all"]},
                "limit": {"type": "integer"}, "clock": {"type": "string"},
                "context_signals": {"type": "array", "items": {"type": "string"}}, "context_cycles": {"type": "integer"},
                "max_rows": {"type": "integer"}, "changes_only": {"type": "boolean"},
                "checks": {"type": "array", "items": {"type": "object"}},
            }, ["action"]), self._c_rtl_verify),
            "fps": (
                "Declarative Floorplan Synthesis: declare, auto_plan, inspect, emit_tcl, write_tcl, or budget.",
                _obj({
                    "action": {"type": "string", "enum": ["declare", "inspect", "emit_tcl", "write_tcl", "budget", "auto_plan"]},
                    "section": {"type": "string", "enum": ["all", "floorplan", "io", "power", "pdn", "stages"]},
                    "spec": {"type": "object"}, "dry_run": {"type": "boolean"},
                    "mode": {"type": "string", "enum": ["auto", "chip", "block"]},
                    "target_util": {"type": "number"}, "apply": {"type": "boolean"}, "pad_ring_margin": {"type": "number"},
                    "target": {"type": "string", "enum": ["fp", "place", "cts", "route", "fill", "dft"]},
                    "content": {"type": "string"},
                    "kind": {"type": "string", "enum": ["density", "core_budget", "domain_util", "fence_region", "spatial"]},
                    "module_or_region": {"type": "string"}, "target_density": {"type": "number"}, "target_std_util": {"type": "number"},
                    "pad_margin": {"type": "number"}, "halo_um": {"type": "number"}, "die_area": {"type": "array", "items": {"type": "number"}},
                    "area": _box_or_num_schema, "aspect_ratio": {"type": "number"}, "num_pads": {"type": "integer"},
                    "domain_name": {"type": "string"}, "box": {"type": "array", "items": {"type": "number"}},
                    "name_or_box": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "number"}}]},
                    "modules": {"type": "array", "items": {"type": "string"}},
                    "query": {"type": "string", "enum": ["empty_cavities", "macro_pins", "channel_metrics", "macro_affinity"]},
                    "min_w": {"type": "number"}, "min_h": {"type": "number"}, "inst_or_master": {"type": "string"},
                    "inst_a": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "number"}}]},
                    "inst_b": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "number"}}]},
                    "min_channel_gap": {"type": "number"},
                }, ["action"]), self._c_fps,
            ),
            "flow": ("Run PnR & signoff pipeline jobs, wait/status/cancel/list_jobs, or drc_verify.", _obj({
                "action": {"type": "string", "enum": ["run", "wait", "status", "cancel", "list_jobs", "drc_verify"]},
                "steps": {"type": "array", "items": {"type": "string", "enum": _flow_step_enum}},
                "wait_seconds": {"type": "number"}, "async_mode": {"type": "boolean"}, "step_options": {"type": "object"},
                "fill_masters": {"type": "array", "items": {"type": "string"}},
                "insert_decap": {"type": "boolean"},
                "job_id": {"type": "string"}, "timeout_s": {"type": "number"}, "tail_lines": {"type": "integer"},
                "stage": {"type": "string"}, "allow_unplaced": {"type": "boolean"},
                "macro_name": {"type": "string"}, "word_size": {"type": "integer"}, "num_words": {"type": "integer"},
                "write_size": {"type": "integer"}, "num_rw_ports": {"type": "integer"},
                "num_r_ports": {"type": "integer"}, "num_w_ports": {"type": "integer"},
            }, ["action"]), self._c_flow),
            "debug": ("Inspect QoR, netlist, stage logs, area audit, error codes, and DEF checks.", _obj({
                "action": {"type": "string", "enum": [
                    "scan_log", "arch_audit",
                    "qor", "netlist", "decode_error",
                    "def_summary", "def_check", "def_pdn", "def_placement",
                    "def_trace_electrons", "def_verify_all", "def_map", "def_components",
                ]},
                "kind": {"type": "string", "enum": [
                    "timing_paths", "congestion", "ir_drop", "drc_markers",
                    "io_ring", "pdn", "clock_tree", "routing_layers", "signoff_gate", "signoff_summary",
                ]},
                "top_n": {"type": "integer"}, "threshold": {"type": "number"}, "net": {"type": "string"},
                "depth": {"type": "integer"}, "top_module": {"type": "string"},
                "code_or_log_line": {"type": "string"},
                "stage": {"type": "string", "enum": ["all", "auto", "preview", "lint", "sim", "synth", "fps", "floorplan", "place", "placed", "cts", "route", "routed", "fill", "filled", "drc", "lvs", "antenna", "sta", "gds"]},
                "def_path": {"type": "string"}, "upf_path": {"type": "string"},
                "halo_um": {"type": "number"}, "channel_tracks_um": {"type": "number"},
                "pattern": {"type": "string"}, "macros_only": {"type": "boolean"},
                "limit": {"type": "integer"}, "max_items": {"type": "integer"},
                "width": {"type": "integer"}, "height": {"type": "integer"},
            }, ["action"]), self._c_debug),
            "gui": ("Focus live SilisIDE panes/layers/heatmaps or capture calibrated PNG viewport snapshot.", _obj({
                "action": {"type": "string", "enum": ["focus", "snapshot"]},
                "world": {"type": "integer"}, "tab": {"type": "string"}, "artifact_path": {"type": "string"},
                "heatmap": {"type": "string"}, "search_instance": {"type": "string"}, "layer_visibility": {"type": "object"},
                "view": {"type": "string"}, "zoom_box": {"type": "array", "items": {"type": "number"}},
                "overlays": {"type": "array", "items": {"type": "object"}}, "max_width": {"type": "integer"},
            }, ["action"]), self._c_gui),

            # --- Hidden Backward-Compatible Legacy Aliases (callable via call_tool) ---
            "project_manage": ("List, load, create, register, or summarize Silis ASIC projects and sync IDE.", _obj({
                "action": {"type": "string", "enum": ["list", "load", "create", "register", "summary"]},
                "name": {"type": "string"}, "path": {"type": "string"},
                "paths": {"type": "array", "items": {"type": "string"}},
                "top": {"type": "string"}, "top_module": {"type": "string"},
                "pdk": {"type": "string"}, "loc": {"type": "string"}, "location": {"type": "string"},
                "rtl": {"type": "array", "items": {"type": "string"}},
                "tb": {"type": "array", "items": {"type": "string"}},
                "sdc": {"type": "array", "items": {"type": "string"}},
                "macros": {"type": "array", "items": {"type": "string"}},
            }, ["action"]), self._t_project_manage),
            "sources_manage": ("Add (`action='add'`, `kind`, `filename`, `content`/`paths`) or list RTL/TB/SDC/UPF/IO/Macro assets.", _obj({
                "action": {"type": "string", "enum": ["add", "list"]},
                "kind": {"type": "string", "enum": ["rtl", "tb", "sdc", "upf", "io_config", "macro"]},
                "paths": {"type": "array", "items": {"type": "string"}},
                "filename": {"type": "string"}, "content": {"type": "string"}, "macro_name": {"type": "string"},
                "lef": {"type": "string"}, "lib": {"type": "string"}, "gds": {"type": "string"},
            }, ["action"]), self._t_sources_manage),
            "sdc_configure": ("Synthesize and validate IEEE 1497 SDC constraints against the netlist.", _obj({
                "design_name": {"type": "string"}, "filename": {"type": "string"},
                "clocks": {"type": "array", "items": _obj({"name": {"type": "string"}, "period": {"type": "number"}, "pin": {"type": "string"}, "waveform": {"type": "array", "items": {"type": "number"}}, "uncertainty": {"type": "number"}, "transition": {"type": "number"}}, ["name", "period"])},
                "inputs": {"type": "array", "items": _obj({"delay": {"type": "number"}, "pins": _pins_schema, "clock": {"type": "string"}}, ["delay", "pins"])},
                "outputs": {"type": "array", "items": _obj({"delay": {"type": "number"}, "pins": _pins_schema, "clock": {"type": "string"}}, ["delay", "pins"])},
                "false_paths": {"type": "array", "items": {"type": "object"}},
                "multicycle_paths": {"type": "array", "items": {"type": "object"}},
                "validate_netlist": {"type": "boolean"},
            }), self._t_sdc_configure),
            "rtl_lint": ("Run Verilator lint and route GUI to frontend Log view.", _obj({}), self._t_rtl_lint),
            "rtl_simulate": ("Simulate RTL/TB to FST/VCD and load waveforms in SignalPeeker.", _obj({
                "trace_format": {"type": "string"}, "coverage": {"type": "boolean"},
                "timeout_sec": {"type": "number"}, "wait_seconds": {"type": "number"},
            }), self._t_rtl_simulate),
            "rtl_synth": ("Run Yosys synthesis silently (no modal) on RTL files already added via sources_manage(action='add', kind='rtl', ...), and update frontend Log/Schematic. Equivalent to flow_run(steps=['synth']).", _obj({
                "corner": {"type": "string"}, "mcmm": {"type": "array", "items": {"type": "string"}},
                "dft": {"type": "boolean"}, "flatten": {"type": "boolean"}, "wait_seconds": {"type": "number"},
            }), self._t_rtl_synth),
            "frontend_view": ("Switch SilisIDE cleanly to a frontend pane (editor/schematic/waveform/log).", _obj({
                "target": {"type": "string", "enum": ["editor", "schematic", "waveform", "log", "terminal"]},
                "file_path": {"type": "string"},
            }, ["target"]), self._t_frontend_view),
            "enquire_density": ("Enquire module utilization, required area, suggested box, and pad-limited die.", _obj({
                "module_or_region": {"type": "string"}, "target_density": {"type": "number"},
                "area": _box_or_num_schema, "aspect_ratio": {"type": "number"}, "num_pads": {"type": "integer"},
            }), self._t_enquire_density),
            "spatial_inspect": ("Inspect empty cavities, macro pin COG/dominant face, channel tracks, or macro affinity.", _obj({
                "query": {"type": "string", "enum": ["empty_cavities", "macro_pins", "channel_metrics", "macro_affinity"]},
                "min_w": {"type": "number"}, "min_h": {"type": "number"},
                "inst_or_master": {"type": "string"},
                "inst_a": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "number"}}]},
                "inst_b": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "number"}}]},
                "min_channel_gap": {"type": "number"},
            }, ["query"]), self._t_spatial_inspect),
            "floorplan_patch": ("Stage die/margin/macro/region/blockage mutations into FloorplanSpec. Only generates a floorplan preview (.fps_preview.def) and does NOT run placement (call flow_run(steps=['fps', 'place']) to execute fps/place). (`action='inspect'` reads `_spec_fps`, `dry_run=True` checks collisions, `dry_run=False` saves session + preview DEF).", _obj({
                "action": {"type": "string", "enum": ["patch", "inspect"]},
                "dry_run": {"type": "boolean"}, "die_width": {"type": "number"}, "die_height": {"type": "number"},
                "margins": _box_or_num_schema, "site": {"type": "string"}, "macro_halo": {"type": "number"},
                "macro_channel": {"type": "number"}, "auto_macro_placer": {"type": "boolean"},
                "macros": {"type": "array", "items": _obj({"name": {"type": "string"}, "master": {"type": "string"}, "x": {"type": "number"}, "y": {"type": "number"}, "orient": {"type": "string"}, "halo": _box_or_num_schema}, ["name", "x", "y"])},
                "regions": {"type": "array", "items": _obj({"name": {"type": "string"}, "module": {"type": "string"}, "box": {"type": "array", "items": {"type": "number"}}, "halo": _box_or_num_schema}, ["name", "box"])},
                "blockages": {"type": "array", "items": _obj({"box": {"type": "array", "items": {"type": "number"}}, "soft": {"type": "boolean"}, "max_density": {"type": "number"}, "name": {"type": "string"}, "layers": {"type": "array", "items": {"type": "string"}}}, ["box"])},
                "routing_blockages": {"type": "array", "items": _obj({"box": {"type": "array", "items": {"type": "number"}}, "layers": {"type": "array", "items": {"type": "string"}}}, ["box", "layers"])},
                "auto_place": {"type": "boolean"},
            }), self._t_floorplan_patch),
            "io_configure": ("Stage single/staggered IO bond-pad ring or block pins into FloorplanSpec (then run `flow_run(['fps'])`).", _obj({
                "mode": {"type": "string", "enum": ["chip", "block"]}, "pad_strategy": {"type": "string"}, "pad_ring_margin": {"type": "number"},
                "upf_aware": {"type": "boolean"}, "supply_pairs_per_edge": {"type": "integer"},
                "edge_assignments": {"type": "object"}, "pin_constraints": {"type": "array", "items": {"type": "object"}},
                "pin_target": {"type": "string"}, "hor_layers": {"type": "string"}, "ver_layers": {"type": "string"},
                "corner_avoidance": {"type": "number"}, "min_distance": {"type": "number"}, "pin_order_file": {"type": "string"},
                "explicit_pin_coords": {"type": "object"},
            }), self._t_io_configure),
            "power_intent": ("Configure IEEE 1801 UPF domains, isolation, level shifters, power switches, per-domain tapcells (aliases: tap1, tap2, sw1, ls_lh, ls_hl), and PST.", _obj({
                "domains": {"type": "array", "items": _obj({
                    "name": {"type": "string"}, "voltage": {"type": "number"}, "elements": {"type": "array", "items": {"type": "string"}},
                    "area": {"type": "array", "items": {"type": "number"}},
                    "isolation_rules": {"type": "array", "items": {"type": "object"}},
                    "level_shifters": {"type": "array", "items": _obj({"sink_domain": {"type": "string"}, "direction": {"type": "string"}}, ["sink_domain"])},
                    "power_switches": {"type": "array", "items": {"type": "object"}},
                    "daisy_chain_stages": {"type": "integer"}, "tapcell": {"type": "string"},
                }, ["name"])},
                "psts": {"type": "array", "items": {"type": "object"}},
                "validate": {"type": "boolean"}, "export": {"type": "boolean"},
            }), self._t_power_intent),
            "pdn_configure": ("Stage dual-layer PDN power rings, trunks, rails, and tapcells into FloorplanSpec (then run `flow_run(['fps'])`).", _obj({
                "enable_ring": {"type": "boolean"},
                "ring_width": {"type": "number"}, "ring_v_width": {"type": "number"}, "ring_h_width": {"type": "number"},
                "ring_spacing": {"type": "number"}, "ring_offset": {"type": "number"}, "ring_core_offset": {"type": "number"},
                "ring_v_layer": {"type": "string"}, "ring_h_layer": {"type": "string"},
                "rail_layer": {"type": "string"}, "rail_width": {"type": "number"},
                "followpin_stripes": {"type": "array", "items": {"type": "object"}},
                "stripe_layer": {"type": "string"}, "stripe_width": {"type": "number"},
                "stripe_pitch": {"type": "number"}, "stripe_offset": {"type": "number"}, "v_spacing": {"type": "number"},
                "enable_h_stripes": {"type": "boolean"}, "h_stripe_layer": {"type": "string"},
                "h_stripe_width": {"type": "number"}, "h_stripe_pitch": {"type": "number"},
                "h_stripe_offset": {"type": "number"}, "h_spacing": {"type": "number"},
                "connect_pairs": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                "enable_trunks": {"type": "boolean"}, "trunk_layer": {"type": "string"}, "trunk_width": {"type": "number"},
                "domain_pdn": {"type": "object"}, "macro_pdn": {"type": "object"},
                "tap_distance": {"type": "number"},
                "tapcell_master": {"type": "string"}, "domain_tapcells": {"type": "object"},
                "endcap_cpp": {"type": "integer"}, "endcap_master": {"type": "string"},
            }), self._t_pdn_configure),
            "pdk_list": ("List locally installed PDKs or remote PDKs from silis-pdk-configs.", _obj({
                "remote": {"type": "boolean"},
            }), self._t_pdk_list),
            "pdk_sync": ("Sync PDK manifests from silis-pdk-configs into $SILIS_HOME/ssa/pdks/.", _obj({}), self._t_pdk_sync),
            "pdk_verify": ("Verify a PDK installation (LEFs, Liberty, DBU, site, OpenROAD, Yosys).", _obj({
                "pdk_name": {"type": "string"},
                "shallow": {"type": "boolean"},
            }, ["pdk_name"]), self._t_pdk_verify),
            "pdk_install": ("Install a PDK cleanly via PDKSetupAgent.install().", _obj({
                "pdk_name": {"type": "string"},
                "set_default": {"type": "boolean"},
            }, ["pdk_name"]), self._t_pdk_install),
            "flow_run": ("Execute PnR & signoff stages (`synth`, `fps`, `place`, `cts`, `route`, `fill`, `gds`, `sta`, `drc`, `antenna`, `dft`, `lvs`, `gls`, `tapeout`, `signoff_all`, `compile_openram`, `export_macro`).", _obj({
                "steps": {"type": "array", "items": {"type": "string", "enum": _flow_step_enum}},
                "wait_seconds": {"type": "number"},
                "step_options": {"type": "object"},
                "macro_name": {"type": "string", "description": "Optional OpenRAM or export_macro target name."},
                "word_size": {"type": "integer", "description": "OpenRAM word width in bits (e.g. 32)."},
                "num_words": {"type": "integer", "description": "OpenRAM word depth (e.g. 256 for 1 KB at 32-bit, 128 for 512 B at 32-bit)."},
                "write_size": {"type": "integer", "description": "OpenRAM write mask granularity in bits (default 8)."},
                "num_rw_ports": {"type": "integer", "description": "OpenRAM read/write ports (default 1)."},
                "num_r_ports": {"type": "integer"}, "num_w_ports": {"type": "integer"},
            }, ["steps"]), self._t_flow_run),
            "job_control": ("Inspect, wait on, tail, list, or cancel/kill asynchronous EDA jobs.", _obj({
                "action": {"type": "string", "enum": ["status", "wait", "list", "cancel", "kill"]},
                "job_id": {"type": "string"}, "tail_lines": {"type": "integer"},
                "timeout_s": {"type": "number"},
            }, ["action"]), self._t_job_control),
            "define_rtl": ("Write a Verilog/SV/VHDL source file under rtl/, register in silis.silisproj, and run inline Verilator lint.", _obj({
                "filename": {"type": "string"}, "content": {"type": "string"},
                "subdir": {"type": "string"},
                "language": {"type": "string", "enum": ["auto", "verilog", "sv", "vhdl"]},
                "register": {"type": "boolean"}, "set_top": {"type": "boolean"}, "top_module": {"type": "string"},
                "lint": {"type": "boolean"}, "lint_strict": {"type": "boolean"},
                "auto_format": {"type": "boolean"},
                "defines": {"type": "object"}, "include_dirs": {"type": "array", "items": {"type": "string"}},
                "overwrite": {"type": "boolean"}, "return_ast_summary": {"type": "boolean"},
            }, ["filename", "content"]), self._t_define_rtl),
            "define_tb": ("Write a testbench under tb/, register in silis.silisproj, check $dumpfile/$finish, and run lint.", _obj({
                "filename": {"type": "string"}, "content": {"type": "string"},
                "subdir": {"type": "string"},
                "language": {"type": "string", "enum": ["auto", "verilog", "sv", "vhdl"]},
                "register": {"type": "boolean"}, "lint": {"type": "boolean"},
                "defines": {"type": "object"}, "check_dump": {"type": "boolean"},
                "check_finish": {"type": "boolean"}, "overwrite": {"type": "boolean"},
            }, ["filename", "content"]), self._t_define_tb),
            "define_sdc": ("Write IEEE 1497 SDC constraints (raw content or structured clocks/delays) under constr/ and validate port names.", _obj({
                "filename": {"type": "string"}, "content": {"type": "string"},
                "clocks": {"type": "array", "items": _obj({
                    "name": {"type": "string"}, "port": {"type": "string"}, "pin": {"type": "string"},
                    "period_ns": {"type": "number"}, "period": {"type": "number"},
                    "waveform": {"type": "array", "items": {"type": "number"}}, "uncertainty_ns": {"type": "number"},
                }, ["name"])},
                "clock_port": {"type": "string"}, "period_ns": {"type": "number"},
                "input_delay_ns": {"type": "number"}, "output_delay_ns": {"type": "number"},
                "false_paths": {"type": "array", "items": {"type": "object"}},
                "max_fanout": {"type": "integer"}, "max_transition": {"type": "number"}, "load_pf": {"type": "number"},
                "clock_groups": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                "validate_ports": {"type": "boolean"}, "set_primary": {"type": "boolean"}, "overwrite": {"type": "boolean"},
            }), self._t_define_sdc),
            "write_upf": ("Write IEEE 1801 UPF power intent under power/, validate PDK capabilities & instances, and stage domains.", _obj({
                "filename": {"type": "string"}, "content": {"type": "string"},
                "domains": {"type": "array", "items": {"type": "object"}},
                "supplies": {"type": "object"}, "psts": {"type": "array", "items": {"type": "object"}},
                "isolation": {"type": "array", "items": {"type": "object"}},
                "level_shifters": {"type": "array", "items": {"type": "object"}},
                "power_switches": {"type": "array", "items": {"type": "object"}},
                "validate_pdk": {"type": "boolean"}, "validate_instances": {"type": "boolean"},
                "stage_into_flow": {"type": "boolean"}, "overwrite": {"type": "boolean"},
            }), self._t_write_upf),
            "write_pin_config": (
                "Write Silis pin_order.cfg under io/ using Silis directive syntax: edge headers '#NORTH', '#SOUTH', '#EAST', '#WEST' "
                "(aliases '#N'/'#S'/'#E'/'#W') with one pin name or regex per line, plus optional '# @bus_sort', '# @min_distance <um>', "
                "and '$pins' / pad entries. Validates against top-module ports and stages pin_order_file into IOSpec.",
                _obj({
                    "filename": {"type": "string"}, "content": {"type": "string"},
                    "edges": {"type": "object", "description": "Dict mapping N/S/E/W to list of pin names"},
                    "min_distance": {"type": "number"}, "bus_sort": {"type": "boolean"},
                    "pad_entries": {"type": "array", "items": {"type": "string"}},
                    "validate_directives": {"type": "boolean"}, "validate_against_ports": {"type": "boolean"},
                    "stage_into_io": {"type": "boolean"}, "overwrite": {"type": "boolean"},
                }), self._t_write_pin_config,
            ),
            "workspace_file": ("Shell-free jailed file operations: list, read, patch, search, stat, delete, read_ast, read_symbol.", _obj({
                "action": {"type": "string", "enum": ["list", "read", "patch", "search", "stat", "delete", "read_ast", "read_symbol"]},
                "path": {"type": "string"}, "subdir": {"type": "string"}, "glob": {"type": "string"},
                "max_depth": {"type": "integer"}, "include_artifacts": {"type": "boolean"},
                "start_line": {"type": "integer"}, "end_line": {"type": "integer"},
                "max_lines": {"type": "integer"}, "with_line_numbers": {"type": "boolean"},
                "old_text": {"type": "string"}, "new_text": {"type": "string"},
                "edits": {"type": "array", "items": _obj({"old_text": {"type": "string"}, "new_text": {"type": "string"}}, ["old_text", "new_text"])},
                "expected_sha256": {"type": "string"}, "replace_all": {"type": "boolean"}, "dry_run": {"type": "boolean"},
                "pattern": {"type": "string"}, "regex": {"type": "boolean"}, "case_sensitive": {"type": "boolean"},
                "context_lines": {"type": "integer"}, "max_hits": {"type": "integer"},
                "module": {"type": "string"}, "filter_kinds": {"type": "array", "items": {"type": "string"}},
                "format": {"type": "string", "enum": ["tree", "json"]},
                "include_lines": {"type": "boolean"}, "include_ports": {"type": "boolean"},
                "symbol": {"type": "string"},
                "kind": {"type": "string", "enum": ["any", "module", "function", "task", "always", "instance", "typedef", "param", "package", "interface"]},
            }, ["action"]), self._t_workspace_file),
            "def_inspect": ("Deep physical DEF inspection via DefInspector (summary, check, pdn, placement, trace_electrons, verify_all, map, components).", _obj({
                "action": {"type": "string", "enum": ["summary", "check", "pdn", "placement", "trace_electrons", "verify_all", "map", "components"]},
                "stage": {"type": "string", "enum": ["all", "auto", "preview", "lint", "sim", "synth", "fps", "floorplan", "place", "placed", "cts", "route", "routed", "fill", "filled", "drc", "lvs", "antenna", "sta", "gds"]},
                "def_path": {"type": "string"}, "upf_path": {"type": "string"},
                "halo_um": {"type": "number"}, "channel_tracks_um": {"type": "number"},
                "pattern": {"type": "string"}, "macros_only": {"type": "boolean"},
                "limit": {"type": "integer"}, "max_items": {"type": "integer"},
                "width": {"type": "integer"}, "height": {"type": "integer"},
            }, ["action"]), self._t_def_inspect),
            "checkpoint": ("Save, restore, stash, or undo physical design DB checkpoints.", _obj({
                "action": {"type": "string", "enum": ["save", "restore", "stash", "undo"]},
                "tag": {"type": "string"},
            }, ["action"]), self._t_checkpoint),
            "enquire_core_budget": ("Compute die/core/pad/macro-halo/switch budget and free std-cell utilization.", _obj({
                "target_std_util": {"type": "number"}, "pad_margin": {"type": "number"},
                "halo_um": {"type": "number"}, "die_area": {"type": "array", "items": {"type": "number"}},
            }), self._t_enquire_core_budget),
            "enquire_power_domain_utilization": ("Enquire UPF PowerDomain cell area vs fence utilization and suggested box.", _obj({
                "domain_name": {"type": "string"}, "box": {"type": "array", "items": {"type": "number"}},
                "target_density": {"type": "number"},
            }), self._t_enquire_power_domain),
            "enquire_fence_or_region": ("Enquire floorplan fence/region utilization, site capacity, and suggested box.", _obj({
                "name_or_box": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "number"}}]},
                "modules": {"type": "array", "items": {"type": "string"}}, "target_density": {"type": "number"},
            }, ["name_or_box"]), self._t_enquire_fence_or_region),
            "inspect_hierarchy_and_netlist": ("Inspect netlist hierarchy, seq/comb counts, SRAM macros, and clock ports.", _obj({
                "depth": {"type": "integer"}, "top_module": {"type": "string"},
            }), self._t_inspect_hierarchy),
            "inspect_qor": ("Inspect timing, congestion, IR drop, DRC clusters, IO ring, PDN, CTS, routing, or signoff gate.", _obj({
                "kind": {"type": "string", "enum": [
                    "timing_paths", "congestion", "ir_drop", "drc_markers",
                    "io_ring", "pdn", "clock_tree", "routing_layers", "signoff_gate", "signoff_summary",
                ]},
                "top_n": {"type": "integer"}, "threshold": {"type": "number"}, "net": {"type": "string"},
            }, ["kind"]), self._t_inspect_qor),
            "run_drc_verify": ("Run geometric + OpenROAD check_placement DRC verification on DEF.", _obj({
                "stage": {"type": "string"}, "allow_unplaced": {"type": "boolean"},
            }), self._t_run_drc_verify),
            "decode_eda_error": ("Decode OpenROAD/Yosys/KLayout error codes using eda_error_registry.json.", _obj({
                "code_or_log_line": {"type": "string"},
            }, ["code_or_log_line"]), self._t_decode_eda_error),
            "get_gui_snapshot": ("Capture live Qt6/OpenGL PNG snapshot with calibrated micron bbox and optional CAD overlays.", _obj({
                "view": {"type": "string"}, "heatmap": {"type": "string"},
                "zoom_box": {"type": "array", "items": {"type": "number"}},
                "overlays": {"type": "array", "items": {"type": "object"}}, "max_width": {"type": "integer"},
            }), self._t_get_gui_snapshot),
            "gui_focus": ("Focus Frontend/Backend IDE pane, heatmap, metal visibility, or search instance live.", _obj({
                "world": {"type": "integer"}, "tab": {"type": "string"}, "artifact_path": {"type": "string"},
                "heatmap": {"type": "string"}, "search_instance": {"type": "string"}, "layer_visibility": {"type": "object"},
            }), self._t_gui_focus),
        }
        if os.environ.get("SILIS_MCP_ALLOW_EXEC", "0") == "1":
            tools["execute_sdk_python"] = (
                "Execute Python directly against live proj/fp/pipe/pnet SDK objects (assign `result`).",
                _obj({"code": {"type": "string"}, "refresh_gui": {"type": "boolean"}}, ["code"]),
                self._t_execute_sdk_python,
            )
        return tools
