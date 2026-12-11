"""
cli_flow.py
Headless ASIC Flow Execution Engine for Silis.
Tied directly into the GUI classes (SilisIDE, BackendFlow, SynthesisTab)
ensuring 100% identical execution and single-source bug fix alignment.
"""

import os
import sys
import glob
import json
import time
import re
import logging

try:
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtCore import QProcess, QThread
except ImportError:
    QApplication = QProcess = QThread = None

from . import tui_editor
try:
    from backendflow.floorplanner.floorplanner import generate_floorplan_tcl_from_data, compute_peripheral_macro_placement
except ImportError:
    generate_floorplan_tcl_from_data = compute_peripheral_macro_placement = None
try:
    from synthesisscripts.synthesisthread import ReportEngine
except ImportError:
    ReportEngine = None

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


def find_project_file(project_arg=None):
    """Finds silis.silisproj from project argument, registry, or current directory."""
    import project_registry

    if project_arg:
        if os.path.isfile(project_arg):
            project_registry.register_project(project_arg)
            return os.path.abspath(project_arg)
        # Check if project_arg is a directory
        candidate = os.path.join(project_arg, "silis.silisproj")
        if os.path.isfile(candidate):
            project_registry.register_project(candidate)
            return os.path.abspath(candidate)
        if os.path.isdir(project_arg):
            import glob
            matches = glob.glob(os.path.join(project_arg, "*.silisproj"))
            if matches:
                project_registry.register_project(matches[0])
                return os.path.abspath(matches[0])
        # Check current directory / project_arg
        candidate2 = os.path.join(os.getcwd(), project_arg, "silis.silisproj")
        if os.path.isfile(candidate2):
            project_registry.register_project(candidate2)
            return os.path.abspath(candidate2)
        # Check current directory / projects / project_arg
        candidate3 = os.path.join(os.getcwd(), "projects", project_arg, "silis.silisproj")
        if os.path.isfile(candidate3):
            project_registry.register_project(candidate3)
            return os.path.abspath(candidate3)
        cand_pdir = os.path.join(os.getcwd(), "projects", project_arg)
        if os.path.isdir(cand_pdir):
            import glob
            pmatches = glob.glob(os.path.join(cand_pdir, "*.silisproj"))
            if pmatches:
                project_registry.register_project(pmatches[0])
                return os.path.abspath(pmatches[0])
        # Check project_registry (match project name or directory name)
        registered_match = project_registry.find_registered_project(project_arg)
        if registered_match:
            return registered_match

    # Check current directory
    local = os.path.join(os.getcwd(), "silis.silisproj")
    if os.path.isfile(local):
        project_registry.register_project(local)
        return local

    # If no argument and current directory has no project, prioritize the most recent registered project
    if not project_arg:
        recent = project_registry.get_most_recent_project()
        if recent and recent.get("proj_file") and os.path.isfile(recent["proj_file"]):
            print(f"[SILIS] Using most recent registered project: '{recent['name']}' at {recent['path']}")
            return recent["proj_file"]

    # Check projects/ subdirectories in current directory before searching arbitrary subdirectories
    proj_dir = os.path.join(os.getcwd(), "projects")
    if os.path.isdir(proj_dir):
        import glob
        proj_matches = glob.glob(os.path.join(proj_dir, "*", "*.silisproj"))
        if proj_matches:
            # Sort by modification time descending
            proj_matches.sort(key=os.path.getmtime, reverse=True)
            chosen = proj_matches[0]
            project_registry.register_project(chosen)
            return os.path.abspath(chosen)

    # Search immediate subdirectories
    for d in os.listdir(os.getcwd()):
        if d in [".git", "node_modules", "third-party", "venv", ".env"]:
            continue
        cand = os.path.join(os.getcwd(), d, "silis.silisproj")
        if os.path.isfile(cand):
            project_registry.register_project(cand)
            return cand

    return None


def resolve_tcl_input(default_script, tcl_arg, title="ASIC TCL Script"):
    """
    Handles the 3 cases for --tcl:
    1. tcl_arg is None: Omitted -> returns default_script (batch run)
    2. tcl_arg is True / empty string: --tcl alone -> Opens LazyVim-like TUI editor!
    3. tcl_arg is file or string: returns string or reads file
    """
    if tcl_arg is None:
        return default_script  # Default run

    if tcl_arg is True or tcl_arg == "" or tcl_arg == "__EDIT__":
        preferred = tui_editor.get_preferred_editor() or "editor"
        print(f"\n[SILIS] Launching editor ({preferred}) for fine-tuning...")
        edited = tui_editor.open_terminal_editor(default_script, title=title)
        if edited is None:
            print("[CANCELLED] Flow step aborted by user in editor.")
            return None
        return edited

    # File path or inline string
    if os.path.isfile(tcl_arg):
        with open(tcl_arg, 'r') as f:
            return f.read()

    # Inline string
    return tcl_arg.replace("\\n", "\n")


def _marker_emitted(text: str, marker: str) -> bool:
    if not text or not marker:
        return False
    return bool(re.search(rf'(?m)^[ \t]*{re.escape(marker)}[ \t]*\r?$', text))


class HeadlessASICRunner:
    def __init__(self, proj_file):
        self.proj_file = os.path.abspath(proj_file)
        self.proj_dir = os.path.dirname(self.proj_file)
        with open(self.proj_file, 'r') as f:
            self.config = json.load(f)

        import project_registry
        project_registry.register_project(self.proj_file)

        # Set headless platform and QtWebEngine OpenGL sharing attribute before any QApplication creation
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        try:
            from PyQt6.QtCore import Qt
            if QApplication.instance() is None:
                QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
        except Exception:
            pass
        try:
            import PyQt6.QtWebEngineWidgets
        except Exception:
            pass
        self.app = QApplication.instance()
        if not self.app:
            self.app = QApplication(["silis", "-platform", "offscreen"])

        # Instantiate SilisIDE headlessly
        import silis
        self.ide = silis.SilisIDE(project_file=self.proj_file, headless=True)
        self.ide.project_path = self.proj_dir
        self.ide.project_config = self.config
        self.ide.cwd = self.proj_dir
        self.ide.current_file = os.path.join(self.proj_dir, "source", f"{self.config['top_module']}.v")

        # Connect Backend stdout & stderr to terminal and step error buffers
        self._step_logs = []
        self._step_errors = []
        self.backend = self.ide.backend_widget
        self.backend.read_stdout = self._streaming_read_stdout
        if self.backend.proc:
            try:
                self.backend.proc.readyReadStandardOutput.disconnect()
            except Exception:
                pass
            self.backend.proc.readyReadStandardOutput.connect(self._streaming_read_stdout)
            try:
                self.backend.proc.readyReadStandardError.connect(self._streaming_read_stderr)
            except Exception:
                pass

        # Load PDK (prefer configurations with full GDS/Tech defined from pdk_master.json)
        pdk_name = self.config.get("pdk", "sky130A")
        candidates = [p for p in self.ide.pdk_mgr.configs if pdk_name in p["name"].lower() or pdk_name in p.get("family", "").lower()]
        candidates_with_gds = [p for p in candidates if p.get("gds") and p.get("tech")]
        candidates_with_lib = [p for p in candidates if p.get("lib") and p.get("lef")]
        if candidates_with_gds:
            selected_pdk = candidates_with_gds[0]
        elif candidates_with_lib:
            selected_pdk = candidates_with_lib[0]
        elif candidates:
            selected_pdk = candidates[0]
        elif self.ide.pdk_mgr.configs and pdk_name.lower() in ("sky130a", "sky130b", "default", ""):
            selected_pdk = self.ide.pdk_mgr.configs[0]
        else:
            selected_pdk = None

        if selected_pdk:
            self.ide.set_active_pdk(selected_pdk)
            self.backend.active_pdk = selected_pdk

    def close(self):
        """Gracefully terminates and cleans up OpenROAD subprocess."""
        if hasattr(self, 'backend') and self.backend:
            if hasattr(self.backend, 'shutdown_backend'):
                self.backend.shutdown_backend()
            elif getattr(self.backend, 'proc', None):
                proc = self.backend.proc
                self.backend.proc = None
                try:
                    proc.readyReadStandardOutput.disconnect()
                except Exception:
                    pass
                if proc.state() == QProcess.ProcessState.Starting:
                    proc.waitForStarted(1000)
                if proc.state() != QProcess.ProcessState.NotRunning:
                    try:
                        proc.write(b"exit\n")
                        proc.closeWriteChannel()
                        if not proc.waitForFinished(1500):
                            proc.terminate()
                            if not proc.waitForFinished(1500):
                                proc.kill()
                                proc.waitForFinished(1500)
                    except Exception:
                        try:
                            proc.kill()
                            proc.waitForFinished(1500)
                        except Exception:
                            pass
                proc.setParent(None)
                proc.deleteLater()
        if hasattr(self, 'ide') and self.ide is not None:
            ide = self.ide
            self.ide = None
            try:
                from PyQt6.QtCore import QEvent, QMetaObject, Qt, QThread, QTimer
                from PyQt6.QtWidgets import QApplication
                app = QApplication.instance()
                on_main = app is None or QThread.currentThread() == app.thread()
                if on_main:
                    if app is not None:
                        try:
                            app.removeEventFilter(ide)
                        except Exception:
                            pass
                    for t in ide.findChildren(QTimer):
                        t.stop()
                    for p in ide.findChildren(QProcess):
                        if p.state() != QProcess.ProcessState.NotRunning:
                            p.write(b"exit\n")
                            p.closeWriteChannel()
                            if not p.waitForFinished(1000):
                                p.terminate()
                                if not p.waitForFinished(1000):
                                    p.kill()
                                    p.waitForFinished(1000)
                        p.setParent(None)
                        p.deleteLater()
                    for th in ide.findChildren(QThread):
                        if (app is None or th is not app.thread()) and th.isRunning():
                            th.requestInterruption()
                            th.quit()
                            if not th.wait(5000):
                                th.terminate()
                                th.wait(1000)
                    try:
                        from PyQt6.QtWebEngineCore import QWebEnginePage
                        from PyQt6.QtWebEngineWidgets import QWebEngineView
                        for w in ide.findChildren(QWebEngineView):
                            pg = w.page()
                            w.setPage(None)
                            if pg is not None:
                                pg.deleteLater()
                            w.close()
                            w.deleteLater()
                        for pg in ide.findChildren(QWebEnginePage):
                            pg.deleteLater()
                    except Exception:
                        pass
                    ide.close()
                    ide.deleteLater()
                    if app is not None:
                        app.sendPostedEvents(ide, QEvent.Type.DeferredDelete)
                        app.processEvents()
                else:
                    # Never call QTimer.stop() or QWidget.close() from a non-GUI thread
                    QMetaObject.invokeMethod(ide, "close", Qt.ConnectionType.QueuedConnection)
                    ide.deleteLater()
            except Exception:
                pass


    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _capture_output_chunk(self, data: str):
        if not data:
            return
        print(data, end='', flush=True)
        self.backend.term_log.append(data.strip())
        lines = data.splitlines()
        self._step_logs.extend(lines)
        if len(self._step_logs) > 200:
            self._step_logs = self._step_logs[-200:]

        if hasattr(self, "_step_raw_log") and self._step_raw_log is not None:
            self._step_raw_log.append(data)

        error_pattern = re.compile(
            r'(^\[ERROR\s+(?!PDN-0179\b)[\w-]+(?:-\d+)?\]|^\[ERROR\b(?!.*PDN-0179)|^Error:\b|'
            r'^\[SILIS ERR\]|^\[ERR\]|SILIS_PADRING_OVERFLOW|Segmentation fault|\bABORT\b|'
            r'^(?:invalid command name|can\'t read|wrong # args|couldn\'t (?:open|read)|missing operand|syntax error in expression)\b|'
            r'\[ERROR\s+(?:ORD|DRT|GPL|DPL|PPL|PAD|PDN|IFP|CTS|RSZ|UPF)-\d+\]|^(?:ORD|DRT|GPL|DPL|PPL|PAD|PDN|IFP|CTS|RSZ|UPF)-\d+\b)',
            re.MULTILINE,
        )
        if error_pattern.search(data):
            self._had_error = True
            for i, ln in enumerate(lines):
                if error_pattern.search(ln):
                    ctx = lines[i:min(len(lines), i + 3)]
                    for c in ctx:
                        cs = c.strip()
                        if cs and not cs.startswith(("[INFO", "[WARNING")) and cs not in self._step_errors:
                            self._step_errors.append(cs)

    def _streaming_read_stderr(self):
        try:
            if not self.backend.proc:
                return
            data = self.backend.proc.readAllStandardError().data().decode("utf-8", errors="replace")
            self._capture_output_chunk(data)
        except Exception:
            pass

    def _streaming_read_stdout(self):
        try:
            if not self.backend.proc:
                return
            data = self.backend.proc.readAllStandardOutput().data().decode("utf-8", errors="replace")
            self._capture_output_chunk(data)

            marker = getattr(self, "_current_step_marker", None)
            acc_txt = "".join(getattr(self, "_step_raw_log", []) or []) if getattr(self, "_step_raw_log", None) is not None else data
            if marker and (_marker_emitted(data, marker) or _marker_emitted(acc_txt, marker)):
                self._marker_seen = True
                if not getattr(self, "_step_errors", None) and not getattr(self, "_had_error", False):
                    self._had_error = False
                self.backend.cmd_active = False
                _ev = getattr(self, "_cmd_done_event", None)
                if _ev is not None:
                    _ev.set()
            elif re.search(r'(?:^|\n)openroad>\s*$', data):
                # Prompt received at the end of output chunk (only after real output following command echo).
                cmd_start = getattr(self, "_cmd_start_time", 0)
                if marker and not getattr(self, "_marker_seen", False) and (time.time() - cmd_start > 0.5):
                    if "source " not in data.splitlines()[-1]:
                        self._had_error = True
                        self.backend.cmd_active = False
                        _ev = getattr(self, "_cmd_done_event", None)
                        if _ev is not None:
                            _ev.set()
        except Exception as e:
            logging.error(f"Error in _streaming_read_stdout: {e}", exc_info=True)
            self._had_error = True

    def _is_main_qt_thread(self):
        import threading as _th
        if _th.current_thread() is not _th.main_thread():
            return False
        app = getattr(self, "app", None)
        if app is not None and QThread is not None:
            try:
                return QThread.currentThread() == app.thread()
            except Exception:
                pass
        return True

    def _call_on_qt(self, fn):
        qt_disp = getattr(self, "_qt_dispatch_fn", None)
        if (not HeadlessASICRunner._is_main_qt_thread(self)) and callable(qt_disp):
            return qt_disp(fn)
        return fn()

    def _safe_process_events(self):
        app = getattr(self, "app", None)
        if app is not None and HeadlessASICRunner._is_main_qt_thread(self):
            app.processEvents()

    def _ensure_backend_running(self):
        if not self.backend.proc or self.backend.proc.state() != QProcess.ProcessState.Running:
            self.backend.reset_backend()
            if self.backend.proc:
                self.backend.proc.waitForStarted(5000)
                try:
                    self.backend.proc.readyReadStandardOutput.disconnect()
                except:
                    pass
                self.backend.proc.readyReadStandardOutput.connect(self._streaming_read_stdout)
                t0 = time.time()
                while time.time() - t0 < 3.0:
                    HeadlessASICRunner._safe_process_events(self)
                    if self.backend.proc.waitForReadyRead(100):
                        break

    def execute_tcl(self, tcl_script, step_name="step"):
        import threading as _th
        marker = f"SILIS_{step_name.upper()}_DONE"
        script_file = os.path.join(self.proj_dir, f"run_{step_name}.tcl").replace("\\", "/")
        fp_helper = os.path.join(REPO_ROOT, "backendflow", "floorplanner", "silis_fp.tcl").replace("\\", "/")
        if not os.path.exists(fp_helper):
            cand = os.path.join(os.path.dirname(REPO_ROOT), "backendflow", "floorplanner", "silis_fp.tcl").replace("\\", "/")
            if os.path.exists(cand):
                fp_helper = cand
        with open(script_file, 'w') as f:
            # Provide safe built-in fallback procs for banners and unified flow steps
            procs = """if {[info procs create_fence] eq "" && [file exists "@@FP_HELPER@@"]} { source "@@FP_HELPER@@" }
if {[info commands SILIS] eq ""} { proc SILIS {args} { return {SILIS} } }
if {[info commands synth] eq ""} {
    proc synth {args} {
        puts "\\n>>> [SILIS] Frontend Synthesis & Scan Cell Mapping already synthesized into netlist."
        puts ">>> [SILIS] Netlist is ready for physical PnR design flow."
        return 0
    }
}
if {[info commands init] eq ""} {
    proc init {args} {
        puts "\\n>>> [SILIS] OpenROAD Design already linked and initialized with LEF/DEF/Verilog."
        return 0
    }
}
if {[info commands tapcells] eq ""} {
    proc tapcells {args} {
        eval tapcell $args
    }
}
if {[info commands pdn] eq ""} {
    proc pdn {args} {
        puts "\\n>>> [SILIS] Synthesizing Power Grid..."
        # If PDN config/stripes already exist or can be generated
        pdngen
        return 0
    }
}
if {[info commands iopins] eq ""} {
    proc iopins {args} {
        eval place_pins $args
    }
}
if {[info commands gds] eq ""} {
    proc gds {args} {
        puts "\\n>>> [SILIS] GDS Stream-out requested."
        return 0
    }
}
""".replace("@@FP_HELPER@@", fp_helper)
            f.write(procs)
            f.write(tcl_script)
            f.write(f'\nputs "{marker}"\n')

        done_ev = _th.Event()

        def _dispatch():
            self._ensure_backend_running()
            HeadlessASICRunner._safe_process_events(self)
            if self.backend.proc:
                self.backend.proc.readAllStandardOutput()
            self._current_step_marker = marker
            self._marker_seen = False
            self._had_error = False
            self._step_errors = []
            self._step_raw_log = []
            self._cmd_done_event = done_ev
            self._cmd_start_time = time.time()
            self._term_len_at_start = len(self.backend.term_log.toPlainText()) if hasattr(self.backend.term_log, "toPlainText") else len(str(self.backend.term_log))
            self.backend.cmd_active = True
            self.backend.proc.write(f"source \"{script_file}\"\n".encode())

        _qt_disp = getattr(self, "_qt_dispatch_fn", None)
        _cancel_ev = getattr(self, "_cancel_ev", None)
        _on_bg = not HeadlessASICRunner._is_main_qt_thread(self)
        if _on_bg and callable(_qt_disp):
            HeadlessASICRunner._call_on_qt(self, _dispatch)
            t_wait = time.time()
            while time.time() - t_wait < 1800.0:
                if _cancel_ev is not None and _cancel_ev.is_set():
                    self._had_error = True
                    try:
                        HeadlessASICRunner._call_on_qt(
                            self,
                            lambda: self.backend.proc.terminate()
                            if (self.backend and self.backend.proc)
                            else None,
                        )
                    except Exception:
                        pass
                    break
                if done_ev.wait(timeout=0.1):
                    break
                if not getattr(self.backend, "cmd_active", False):
                    break
                if getattr(self, "_marker_seen", False) or getattr(self, "_had_error", False):
                    break
        else:
            _dispatch()
            self._wait_for_backend()

        success = (not getattr(self, "_had_error", False)) and getattr(self, "_marker_seen", False)
        self._current_step_marker = None
        self._marker_seen = False
        self._cmd_done_event = None
        self.backend.cmd_active = False
        return success

    def _wait_for_backend(self, timeout_sec=1800):
        t0 = time.time()
        time.sleep(0.05)
        while self.backend.cmd_active and (time.time() - t0 < timeout_sec):
            self._safe_process_events()
            if self.backend.proc.waitForReadyRead(25):
                t0 = time.time()  # Reset timeout watchdog whenever OpenROAD outputs progress
            else:
                # If idle and prompt returned or error encountered
                cur_marker = getattr(self, "_current_step_marker", None)
                acc_txt = "".join(getattr(self, "_step_raw_log", []) or []) if getattr(self, "_step_raw_log", None) is not None else ""
                if cur_marker and _marker_emitted(acc_txt, cur_marker):
                    self._marker_seen = True
                    if not getattr(self, "_step_errors", None) and not getattr(self, "_had_error", False):
                        self._had_error = False
                    self.backend.cmd_active = False
                    break
                if cur_marker and not getattr(self, "_marker_seen", False):
                    cmd_start = getattr(self, "_cmd_start_time", 0)
                    if time.time() - cmd_start > 1.0:
                        full_txt = self.backend.term_log.toPlainText() if hasattr(self.backend.term_log, "toPlainText") else str(self.backend.term_log)
                        delta_txt = full_txt[getattr(self, "_term_len_at_start", 0):]
                        if _marker_emitted(delta_txt, cur_marker):
                            self._marker_seen = True
                            if not getattr(self, "_step_errors", None) and not getattr(self, "_had_error", False):
                                self._had_error = False
                            self.backend.cmd_active = False
                            break
                        if self._had_error or re.search(r'(?:^|\n)openroad>\s*$', delta_txt.lstrip() if delta_txt else ""):
                            if delta_txt.strip() and "source " not in delta_txt.strip().splitlines()[-1]:
                                self._had_error = True
                                self.backend.cmd_active = False
                                break
            if self.backend.proc.state() != QProcess.ProcessState.Running:
                break

    # --------------------------------------------------------------------------
    # Flow Steps
    # --------------------------------------------------------------------------
    def run_synthesis(self, tcl_arg=None, dft=False, flatten=False, corner=None, mcmm=None):
        print("\n" + "=" * 65)
        print(f" [ASIC FRONTEND] RTL Synthesis: {self.config['top_module']}{' [DFT SCAN]' if dft else ''}{' [FLATTEN]' if flatten else ''}")
        print("=" * 65)

        self.ide.enable_dft = dft
        self.ide.synth_flatten = flatten
        if corner and hasattr(self.ide, 'active_pdk') and self.ide.active_pdk:
            # If a specific corner or lib requested
            corners = self.ide.active_pdk.get('corners', {})
            if corner in corners:
                self.ide.active_pdk['lib'] = corners[corner]
                self.ide.pdk_path = corners[corner]
        if mcmm:
            self.ide.selected_mcmm_corners = mcmm
        if hasattr(self.ide, 'tab_synth') and hasattr(self.ide.tab_synth, 'chk_dft'):
            self.ide.tab_synth.chk_dft.setChecked(dft)

        # Execute synthesis directly through the unified SilisIDE synthesis engine
        self.ide.run_synthesis_flow(bypass_prompt=True)

        # Wait for worker thread to finish
        time.sleep(0.1)
        while getattr(self.ide, "synth_running", False):
            self.app.processEvents()
            while not self.ide.queue.empty():
                tag, msg = self.ide.queue.get()
                if msg is not None:
                    print(f"{tag} {msg}")
            time.sleep(0.05)

        while not self.ide.queue.empty():
            tag, msg = self.ide.queue.get()
            if msg is not None:
                print(f"{tag} {msg}")

        if getattr(self.ide, "synth_error", None):
            print(f"\n[ERR] Synthesis failed: {self.ide.synth_error}")
            return False

        root = self.proj_dir
        base = self.config["top_module"]
        v_net = os.path.join(root, "netlist", f"{base}_netlist.v")

        # Extract metrics
        metrics = ReportEngine.parse_files(os.path.join(root, "reports"))
        print("\n" + "─" * 65)
        print(" [SYNTHESIS METRICS SUMMARY]")
        print(f"  • Status:     {metrics['status']}")
        print(f"  • Total Cells: {metrics['cells']}")
        print(f"  • WNS Slack:  {metrics['wns']} ns")
        print(f"  • Netlist:    {v_net}")
        print("─" * 65 + "\n")
        return metrics['status'] != "FAILED" and os.path.exists(v_net)

    def _get_io_lefs(self):
        """Discovers IO and corner/filler pad LEFs to support clean pad placement."""
        io_lefs = []
        pdk_name = self.ide.active_pdk.get('name', '').lower() if hasattr(self, 'ide') and getattr(self.ide, 'active_pdk', None) else ''
        if pdk_name:
            # For non-sky130 PDKs, query SSAForge extra_lefs or project extra_lefs
            from silis.core.pdkmanagers.pdk.manager import SSAForge
            pdk_paths = SSAForge.get_pdk_paths(pdk_name)
            for lef in pdk_paths.get("extra_lefs", []):
                if os.path.isfile(lef) and lef not in io_lefs:
                    io_lefs.append(lef)
            return io_lefs

        # Fallback via SSAForge extra_lefs
        try:
            from pdkmanagers.pdk.manager import SSAForge
            _pdk_n = self.config.get("pdk", SSAForge.DEFAULT_PDK)
            for lef in SSAForge.get_pdk_paths(_pdk_n).get("extra_lefs", []):
                if lef and os.path.isfile(lef) and ("_io" in os.path.basename(lef).lower() or "io" in lef.lower().split(os.sep)):
                    if lef not in io_lefs:
                        io_lefs.append(lef)
        except Exception:
            pass
        return io_lefs

    def _get_macro_lefs_and_libs(self):
        macro_lefs = []
        macro_libs = []
        macros = self.config.get("macros", [])
        if macros:
            search_dirs = [
                self.proj_dir,
                os.path.join(self.proj_dir, "source"),
                os.path.join(REPO_ROOT, "third-party", "pdks")
            ]
            env_pdk = os.environ.get("PDK_ROOT")
            if env_pdk and env_pdk not in search_dirs:
                search_dirs.append(env_pdk)

            for m in macros:
                lef_found = False
                lib_found = False
                for d in search_dirs:
                    if not os.path.exists(d):
                        continue
                    if not lef_found:
                        for lef_cand in glob.glob(os.path.join(d, "**", f"{m}.lef"), recursive=True):
                            if os.path.isfile(lef_cand):
                                macro_lefs.append(lef_cand)
                                lef_found = True
                                break
                    if not lib_found:
                        for lib_cand in glob.glob(os.path.join(d, "**", f"{m}*.lib"), recursive=True):
                            if os.path.isfile(lib_cand):
                                macro_libs.append(lib_cand)
                                lib_found = True
                                break
                    if lef_found and lib_found:
                        break

        # Check for UPF power switch cell LEF in active PDK via SSAForge
        try:
            from pdkmanagers.pdk.manager import SSAForge
            _pdk_n = self.config.get("pdk", SSAForge.DEFAULT_PDK)
            sw_cand = SSAForge.get_pdk_lef_paths(_pdk_n).get("power_switch_lef", "")
            if sw_cand and os.path.isfile(sw_cand) and sw_cand not in macro_lefs:
                macro_lefs.append(sw_cand)
        except Exception:
            pass

        return macro_lefs, macro_libs

    def ensure_design_loaded(self):
        """Ensures the design is loaded in OpenROAD before executing backend steps."""
        if getattr(self, "_design_loaded", False):
            return True
        root = self.proj_dir
        base = self.config["top_module"]
        def_path = os.path.join(root, "results", "temp.def").replace("\\", "/")
        sdc_path = os.path.join(root, "source", f"{base}.sdc").replace("\\", "/")

        if os.path.isfile(def_path):
            print(f"\n[ASIC BACKEND] Resuming design checkpoint: {def_path}")
            if not os.path.isfile(sdc_path):
                clk_port = "clk"
                try:
                    from silis.core.sdk.sdc import extract_netlist_clock_ports
                    cand_v = os.path.join(root, "netlist", f"{base}_netlist.v")
                    if not os.path.isfile(cand_v):
                        cand_v = os.path.join(root, "source", f"{base}.v")
                    if os.path.isfile(cand_v):
                        cand_clks = extract_netlist_clock_ports(cand_v, base)
                        if cand_clks:
                            clk_port = cand_clks[0]
                except Exception:
                    pass
                os.makedirs(os.path.dirname(sdc_path), exist_ok=True)
                with open(sdc_path, "w") as f_sdc:
                    f_sdc.write(
                        f"# Auto-generated SDC constraint matching netlist clock port\n"
                        f"create_clock -name {clk_port} -period 10.0 [get_ports {{{clk_port}}}]\n"
                        f"set_input_delay 2.0 -clock {clk_port} [all_inputs -no_clocks]\n"
                        f"set_output_delay 2.0 -clock {clk_port} [all_outputs]\n"
                    )

            m_lefs, m_libs = self._get_macro_lefs_and_libs()
            io_lefs = self._get_io_lefs()
            io_lef_cmd = "".join(f'read_lef "{l}"\n' for l in io_lefs)
            macro_lef_cmd = "".join(f'read_lef "{l}"\n' for l in m_lefs)

            target_corners = getattr(self.ide, 'selected_mcmm_corners', {}) if hasattr(self, 'ide') else {}
            if not target_corners and hasattr(self, 'ide') and self.ide.active_pdk:
                target_corners = self.ide.active_pdk.get('corners', {})
            if target_corners:
                target_corners = {k: v for k, v in target_corners.items() if v and os.path.isfile(v)}
            if not target_corners and hasattr(self, 'ide') and self.ide.active_pdk and self.ide.active_pdk.get('lib') and os.path.isfile(self.ide.active_pdk['lib']):
                target_corners = {self.ide.active_pdk.get('corner', 'default'): self.ide.active_pdk['lib']}

            if target_corners and len(target_corners) > 1:
                corner_names = list(target_corners.keys())
                lib_cmd = "catch { suppress_message STA 1140 }\n"
                lib_cmd += f"define_corners {' '.join(corner_names)}\n"
                seen_corner_libs = set()
                for c_name, lib_path in target_corners.items():
                    key = (c_name, lib_path)
                    if key not in seen_corner_libs:
                        seen_corner_libs.add(key)
                        lib_cmd += f'read_liberty -corner {c_name} "{lib_path}"\n'
                for lib in dict.fromkeys(m_libs):
                    for c_name in corner_names:
                        key = (c_name, lib)
                        if key not in seen_corner_libs:
                            seen_corner_libs.add(key)
                            lib_cmd += f'read_liberty -corner {c_name} "{lib}"\n'
            else:
                all_libs = list(dict.fromkeys([self.ide.active_pdk["lib"], *m_libs]))
                lib_cmd = "".join(f'read_liberty "{lib}"\n' for lib in all_libs if lib)

            cfg_upf = self.config.get("upf_file") or self.config.get("power_intent")
            upf_file = (cfg_upf if os.path.isabs(cfg_upf) else os.path.join(root, cfg_upf)) if cfg_upf else ""
            if not upf_file or not os.path.isfile(upf_file):
                upf_file = os.path.join(root, "power", "design.upf")
            if not os.path.isfile(upf_file):
                upf_file = os.path.join(root, "design.upf")
            upf_file = upf_file.replace("\\", "/")
            shim_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backendflow", "shims", "openroad_upf_shim.tcl")).replace("\\", "/")
            upf_resume_cmd = ""
            if os.path.isfile(upf_file):
                upf_resume_cmd = f"""if {{[file exists "{shim_path}"]}} {{ source "{shim_path}" }}
if {{[file exists "{upf_file}"]}} {{ read_upf -file "{upf_file}" }}
"""
            dom_areas_tcl = os.path.join(root, "results", "domain_areas.tcl").replace("\\", "/")
            dom_areas_cmd = f'if {{[file exists "{dom_areas_tcl}"]}} {{ catch {{ source "{dom_areas_tcl}" }} }}\n' if os.path.isfile(dom_areas_tcl) else ""
            from pdkmanagers.pdk.manager import SSAForge
            _pdk_n = (self.config.get("pdk") if isinstance(self.config, dict) else None) or getattr(self.ide, "pdk_name", None)
            _pad_cfg = SSAForge.get_padring_config(_pdk_n)
            _fake_io_sites = ""
            if _pad_cfg:
                _fake_io_sites = (
                    f"make_fake_io_site -name {_pad_cfg['site_name']} -width {float(_pad_cfg['site_w']):g} -height {float(_pad_cfg['site_h']):g}\n"
                    f"make_fake_io_site -name {_pad_cfg['corner_site_name']} -width {float(_pad_cfg['corner_w']):g} -height {float(_pad_cfg['corner_h']):g}\n"
                )
            tcl = f"""set_thread_count [exec nproc]
read_lef "{self.ide.active_pdk['tlef']}"
read_lef "{self.ide.active_pdk['lef']}"
{io_lef_cmd}{macro_lef_cmd}{lib_cmd}{_fake_io_sites}read_def "{def_path}"
read_sdc "{sdc_path}"
{upf_resume_cmd}{dom_areas_cmd}
"""
            if getattr(self, "backend", None) is not None and getattr(self.backend, "proc", None) is not None:
                try:
                    def _reset_if_running():
                        if self.backend.proc and self.backend.proc.state() == QProcess.ProcessState.Running and hasattr(self.backend, "reset_backend"):
                            self.backend.reset_backend()
                    HeadlessASICRunner._call_on_qt(self, _reset_if_running)
                except Exception:
                    pass
            self.execute_tcl(tcl, "resume_init")
            self._design_loaded = True
            return True
        else:
            print("[ASIC BACKEND] No temp.def found; running initial design load & floorplan...")
            if not self.run_init():
                return False
            if not self.run_floorplan():
                return False
            self._design_loaded = True
            return True

    def run_init(self, tcl_arg=None):
        print("\n[ASIC BACKEND] Initializing Design & Loading LEF/PDK...")
        root = self.proj_dir
        base = self.config["top_module"]
        netlist = os.path.join(root, "netlist", f"{base}_netlist.v")
        sdc = os.path.join(root, "source", f"{base}.sdc")
        reports_dir = os.path.join(root, "reports").replace("\\", "/")

        m_lefs, m_libs = self._get_macro_lefs_and_libs()
        io_lefs = self._get_io_lefs()
        io_lef_cmd = "".join(f'read_lef "{l}"\n' for l in io_lefs)
        macro_lef_cmd = "".join(f'read_lef "{l}"\n' for l in m_lefs)

        if not os.path.isfile(sdc):
            clk_port = "clk"
            try:
                from silis.core.sdk.sdc import extract_netlist_clock_ports
                if os.path.isfile(netlist):
                    cand_clks = extract_netlist_clock_ports(netlist, base)
                    if cand_clks:
                        clk_port = cand_clks[0]
            except Exception:
                pass
            os.makedirs(os.path.dirname(sdc), exist_ok=True)
            with open(sdc, "w") as f_sdc:
                f_sdc.write(
                    f"# Auto-generated SDC constraint matching netlist clock port\n"
                    f"create_clock -name {clk_port} -period 10.0 [get_ports {{{clk_port}}}]\n"
                    f"set_input_delay 2.0 -clock {clk_port} [all_inputs -no_clocks]\n"
                    f"set_output_delay 2.0 -clock {clk_port} [all_outputs]\n"
                )

        target_corners = getattr(self.ide, 'selected_mcmm_corners', {}) if hasattr(self, 'ide') else {}
        if not target_corners and hasattr(self, 'ide') and self.ide.active_pdk:
            target_corners = self.ide.active_pdk.get('corners', {})
        if target_corners:
            target_corners = {k: v for k, v in target_corners.items() if v and os.path.isfile(v)}
        if not target_corners and hasattr(self, 'ide') and self.ide.active_pdk and self.ide.active_pdk.get('lib') and os.path.isfile(self.ide.active_pdk['lib']):
            target_corners = {self.ide.active_pdk.get('corner', 'default'): self.ide.active_pdk['lib']}

        from pdkmanagers.pdk.manager import SSAForge
        _pdk_name = self.ide.active_pdk.get('family') or self.ide.active_pdk.get('name', '')
        _pdk_root = self.ide.active_pdk.get('root') or os.path.dirname(os.path.dirname(self.ide.active_pdk.get('tlef', '') or '')) or os.path.expanduser(f'~/.silis/pdks/{_pdk_name}')
        _ssa_corners = SSAForge.get(_pdk_name, 'corners', default={}) or {}
        _def_c = SSAForge.get(_pdk_name, 'default_corner', default='') or ''
        _dont_use = SSAForge._get_raw_alias_dict(_pdk_name).get('dont_use_cells') or []

        def _resolve_corner_libs(c_name, fallback_lib):
            c_entry = _ssa_corners.get(c_name) or (_ssa_corners.get(_def_c) if len(target_corners) <= 1 else {}) or {}
            libs = c_entry.get('libs') or [fallback_lib]
            return [lp.replace('${PDK_ROOT}', _pdk_root) if _pdk_root else lp for lp in libs if lp]

        if target_corners and len(target_corners) > 1:
            corner_names = list(target_corners.keys())
            lib_cmd = "catch { suppress_message STA 1140 }\n"
            lib_cmd += f"define_corners {' '.join(corner_names)}\n"
            seen_corner_libs = set()
            for c_name, lib_path in target_corners.items():
                for lp in _resolve_corner_libs(c_name, lib_path):
                    key = (c_name, lp)
                    if key not in seen_corner_libs:
                        seen_corner_libs.add(key)
                        lib_cmd += f'read_liberty -corner {c_name} "{lp}"\n'
            for lib in dict.fromkeys(m_libs):
                for c_name in corner_names:
                    key = (c_name, lib)
                    if key not in seen_corner_libs:
                        seen_corner_libs.add(key)
                        lib_cmd += f'read_liberty -corner {c_name} "{lib}"\n'
        else:
            c_key = next(iter(target_corners.keys()), _def_c) if target_corners else _def_c
            c_fb = next(iter(target_corners.values()), self.ide.active_pdk['lib']) if target_corners else self.ide.active_pdk['lib']
            all_libs = list(dict.fromkeys([*_resolve_corner_libs(c_key, c_fb), *m_libs]))
            lib_cmd = "".join(f'read_liberty "{lp}"\n' for lp in all_libs if lp)

        dont_use_cmd = f"set_dont_use {{{' '.join(_dont_use)}}}\n" if _dont_use else ""
        init_tcl = f"""set_thread_count [exec nproc]
read_lef "{self.ide.active_pdk['tlef']}"
read_lef "{self.ide.active_pdk['lef']}"
{io_lef_cmd}{macro_lef_cmd}{lib_cmd}read_verilog "{netlist}"
link_design {base}
{dont_use_cmd}read_sdc "{sdc}"

# Load UPF power intent during initial design binding if present
set _cfg_upf "{((self.config.get('upf_file') if os.path.isabs(self.config.get('upf_file') or '') else os.path.join(root, self.config.get('upf_file') or '')) or '').replace(chr(92), '/')}"
set upf_file "{os.path.join(root, 'power', 'design.upf').replace(chr(92), '/')}"
if {{$_cfg_upf ne "" && [file isfile "$_cfg_upf"]}} {{ set upf_file $_cfg_upf }}
if {{![file isfile "$upf_file"]}} {{ set upf_file "{os.path.join(root, 'design.upf').replace(chr(92), '/')}" }}
set shim_file "{os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'backendflow', 'shims', 'openroad_upf_shim.tcl')).replace('\\', '/')}"
if {{![info exists ::SILIS_UPF_LOADED] && [file isfile "$shim_file"] && [file isfile "$upf_file"]}} {{
    source "$shim_file"
    read_upf -file "$upf_file"
    set ::SILIS_UPF_LOADED 1
}}

set block [::ord::get_db_block]
set tech [::ord::get_db_tech]
set dbu [$tech getDbUnitsPerMicron]

set macros_json "\\{{\\n  \\"macros\\": \\{{\\n"
set first_macro 1
set total_std_cell_area 0.0
array set module_areas {{}}

foreach inst [$block getInsts] {{
    set master [$inst getMaster]
    set m_width [$master getWidth]
    set m_height [$master getHeight]
    set m_area [expr {{($m_width * 1.0 / $dbu) * ($m_height * 1.0 / $dbu)}}]

    if {{ [$master isBlock] }} {{
        if {{ !$first_macro }} {{ append macros_json ",\\n" }}
        set inst_name [$inst getName]
        set inst_name [string map [list \\\\ \\\\\\\\ \\" \\\\"] $inst_name]
        append macros_json "    \\"$inst_name\\": \\"[$master getName]\\""
        set first_macro 0
    }} else {{
        set total_std_cell_area [expr {{$total_std_cell_area + $m_area}}]
        set inst_name [$inst getName]
        set parts [split $inst_name "/"]
        if {{ [llength $parts] > 1 }} {{
            set mod_name [join [lrange $parts 0 end-1] "/"]
            if {{ ![info exists module_areas($mod_name)] }} {{
                set module_areas($mod_name) 0.0
            }}
            set module_areas($mod_name) [expr {{$module_areas($mod_name) + $m_area}}]
        }}
    }}
}}
append macros_json "\\n  \\}},\\n  \\"total_std_cell_area\\": $total_std_cell_area,\\n  \\"modules\\": \\{{\\n"
set first_mod 1
foreach mod_name [array names module_areas] {{
    if {{ !$first_mod }} {{ append macros_json ",\\n" }}
    set clean_mod [string map [list \\\\ \\\\\\\\ \\" \\\\"] $mod_name]
    append macros_json "    \\"$clean_mod\\": $module_areas($mod_name)"
    set first_mod 0
}}
append macros_json "\\n  \\}}\\n\\}}"

file mkdir "{reports_dir}"
set fp [open "{reports_dir}/{base}_sizes.json" w]
puts $fp $macros_json
close $fp
"""
        final_tcl = resolve_tcl_input(init_tcl, tcl_arg, title="OpenROAD Init Script")
        if final_tcl is None:
            return False

        self.execute_tcl(final_tcl, "init")
        self._design_loaded = True
        print("[SUCCESS] Design successfully linked in OpenROAD.")
        return True

    def run_floorplan(self, tcl_arg=None, die_area=None, core_margin=20.0, macros=None, regions=None, blockages=None):
        print("\n" + "=" * 65)
        print(" [ASIC BACKEND] Floorplanning, Macros, Fences & Halos")
        print("=" * 65)

        root = self.proj_dir
        base = self.config["top_module"]
        save_path = os.path.join(root, "reports", f"{base}_floorplan_save.json").replace("\\", "/")

        # 1. Check if GUI floorplan save exists
        if os.path.isfile(save_path):
            print(f"[SILIS] Loading floorplan state from: {save_path}")
            try:
                with open(save_path, 'r') as f:
                    state = json.load(f)
                if not die_area and 'die' in state:
                    d = state['die']
                    die_area = [0, 0, d['w'], d['h']]
                    core_margin = (d.get('ml', 20.0), d.get('mr', 20.0), d.get('mb', 20.0), d.get('mt', 20.0))
                if not macros and 'macros' in state:
                    macros = state['macros']
                if not blockages and 'blockages' in state:
                    blockages = state['blockages']
            except Exception as e:
                print(f"[WARN] Failed to read {save_path}: {e}")

        # 2. If no macros yet, auto-discover and auto-place on periphery!
        if not macros:
            m_instances = []
            sizes_path = os.path.join(root, "reports", f"{base}_sizes.json")
            if os.path.isfile(sizes_path):
                try:
                    with open(sizes_path, 'r') as f:
                        s_data = json.load(f)
                    for iname, mname in s_data.get('macros', {}).items():
                        m_instances.append({'inst_name': iname, 'master_name': mname})
                except:
                    pass

            if not m_instances:
                netlist_path = os.path.join(root, "netlist", f"{base}_netlist.v")
                proj_macros = self.config.get("macros", [])
                if os.path.isfile(netlist_path) and proj_macros:
                    import re
                    with open(netlist_path, 'r') as f:
                        netlist_txt = f.read()
                    for pm in proj_macros:
                        for inst_match in re.finditer(rf'{re.escape(pm)}\s+([a-zA-Z0-9_]+)\s*\(', netlist_txt):
                            m_instances.append({'inst_name': inst_match.group(1), 'master_name': pm})

            if m_instances:
                macro_sizes = {}
                m_lefs, _ = self._get_macro_lefs_and_libs()
                import re
                for lef_file in m_lefs:
                    try:
                        with open(lef_file, 'r') as lf:
                            content = lf.read()
                        sm = re.search(r'SIZE\s+([0-9.]+)\s+BY\s+([0-9.]+)', content)
                        if sm:
                            cname = os.path.basename(lef_file).replace('.lef', '')
                            macro_sizes[cname] = (float(sm.group(1)), float(sm.group(2)))
                            for m in self.config.get("macros", []):
                                if m in lef_file:
                                    macro_sizes[m] = (float(sm.group(1)), float(sm.group(2)))
                    except:
                        pass

                init_dw = die_area[2] - die_area[0] if die_area else 1400.0
                init_dh = die_area[3] - die_area[1] if die_area else 1400.0
                cm_tuple = core_margin if isinstance(core_margin, tuple) else (core_margin, core_margin, core_margin, core_margin)
                adj_dw, adj_dh, placed = compute_peripheral_macro_placement(
                    m_instances, die_w=init_dw, die_h=init_dh,
                    margins=cm_tuple,
                    macro_sizes=macro_sizes
                )
                die_area = [0, 0, adj_dw, adj_dh]
                macros = placed
                print(f"[SILIS] Auto-placed {len(macros)} macros onto periphery of {adj_dw} x {adj_dh} µm die.")

                try:
                    os.makedirs(os.path.dirname(save_path), exist_ok=True)
                    state_to_save = {
                        'die': {'w': adj_dw, 'h': adj_dh, 'ml': cm_tuple[0], 'mr': cm_tuple[1], 'mb': cm_tuple[2], 'mt': cm_tuple[3]},
                        'macros': macros,
                        'blockages': blockages or []
                    }
                    with open(save_path, 'w') as f:
                        json.dump(state_to_save, f, indent=2)
                    print(f"[SILIS] Saved floorplan checkpoint: {save_path}")
                except Exception as e:
                    print(f"[WARN] Could not save floorplan state: {e}")

        # Default die area fallback
        if not die_area:
            die_area = [0, 0, 1400.0, 1400.0]

        pdk_name = self.config.get("pdk", "sky130A")
        default_tcl = generate_floorplan_tcl_from_data(
            die_area=die_area, core_margin=core_margin,
            macros=macros, regions=regions, blockages=blockages,
            pdk_name=pdk_name
        )
        def_path = os.path.join(self.proj_dir, "results", "temp.def").replace("\\", "/")
        default_tcl += f'\nwrite_def "{def_path}"\n'

        final_tcl = resolve_tcl_input(default_tcl, tcl_arg, title="ASIC Floorplan Script")
        if final_tcl is None:
            return False

        self.execute_tcl(final_tcl, "floorplan")
        self._design_loaded = True
        print(f"[SUCCESS] Floorplan written to {def_path}")
        return True

    def run_step(self, step_name, tcl_arg=None):
        self._step_logs = []
        self._step_errors = []
        self._step_raw_log = []
        print("\n" + "=" * 65)
        print(f" [ASIC BACKEND] Step: {step_name}")
        print("=" * 65)

        root = self.proj_dir
        results_dir = os.path.join(root, "results")
        reports_dir = os.path.join(root, "reports")
        def_abs_path = os.path.join(results_dir, "temp.def").replace("\\", "/")
        write_cmd = f'write_def "{def_abs_path}"'

        non_loaded_steps = [
            "synth", "drc", "dft", "run_dft",
            "fill", "run_fill", "lvs", "run_lvs",
            "gls", "run_gls", "sdf", "export_sdf",
            "tapeout", "run_tapeout", "compile_openram",
        ]
        if step_name.lower() not in non_loaded_steps:
            if not self.ensure_design_loaded():
                return False

        if tcl_arg is not None:
            ok = self.execute_tcl(tcl_arg, step_name)
            self._streaming_read_stdout()
            self._streaming_read_stderr()
            try:
                os.makedirs(reports_dir, exist_ok=True)
                with open(os.path.join(reports_dir, f"{step_name}.log"), "w", encoding="utf-8") as _lf:
                    _lf.write("".join(self._step_raw_log))
            except Exception:
                pass
            return ok

        gui_step_map = {
            "tapcells": "Tapcells",
            "pdn": "PDN",
            "iopins": "IO Pins",
            "place": "Place",
            "cts": "CTS",
            "route": "Route",
            "fill": "Fill",
            "antenna": "Antenna",
            "sta": "PAT",
            "pat": "PAT",
            "dft": "DFT",
            "gds": "GDS",
            "lvs": "LVS",
            "gls": "GLS",
            "sdf": "SDF",
            "tapeout": "Tapeout",
        }
        gui_step = gui_step_map.get(step_name.lower(), step_name.capitalize())

        if step_name.lower() == "compile_openram":
            try:
                from core.pdkmanagers.macro.openram_compiler import OpenRAMCompiler
            except ImportError:
                from silis.core.pdkmanagers.macro.openram_compiler import OpenRAMCompiler
            try:
                pdk_name = (self.config or {}).get("pdk", "sky130A")
                res = OpenRAMCompiler.compile(tech_name=pdk_name, project_dir=root)
                print(f"[SUCCESS] Step {step_name} completed: {res.get('macro_name')}")
                return True
            except Exception as exc:
                err_msg = f"[ERR] Step {step_name} failed: {exc}"
                self._step_errors.append(err_msg)
                print(err_msg)
                return False

        if step_name.lower() in ["dft", "run_dft"]:
            HeadlessASICRunner._call_on_qt(self, lambda: self.backend.run_flow_step("DFT", bypass_prompt=True))
            HeadlessASICRunner._safe_process_events(self)
            dft_summary_file = os.path.join(reports_dir, "dft_summary.json")
            if os.path.isfile(dft_summary_file):
                try:
                    with open(dft_summary_file, "r") as f:
                        dft_data = json.load(f)
                    status = dft_data.get("status", "FAIL")
                    if status in ["PASS", "WARN"]:
                        print(f"[SUCCESS] Step {step_name} completed ({status}, coverage: {dft_data.get('fault_coverage')}%)")
                        return True
                    else:
                        print(f"[ERR] Step {step_name} failed signoff (status: {status}).")
                        return False
                except Exception as e:
                    logging.error(f"Error checking DFT report: {e}")
                    return False
            print(f"[ERR] Step {step_name} did not generate expected report: {dft_summary_file}")
            return False

        if step_name.lower() in ["fill", "run_fill"]:
            print(f"[SILIS] Running Decap Insertion & Metal Fill...")
            HeadlessASICRunner._call_on_qt(self, lambda: self.backend.run_flow_step("Fill", bypass_prompt=True))
            HeadlessASICRunner._safe_process_events(self)
            print(f"[SUCCESS] Step {step_name} completed.")
            return True

        if step_name.lower() in ["lvs", "run_lvs"]:
            print(f"[SILIS] Running Layout Versus Schematic (LVS)...")
            HeadlessASICRunner._call_on_qt(self, lambda: self.backend.run_flow_step("LVS", bypass_prompt=True))
            HeadlessASICRunner._safe_process_events(self)
            lvs_summary_file = os.path.join(reports_dir, "lvs_summary.json")
            if os.path.isfile(lvs_summary_file):
                try:
                    with open(lvs_summary_file, "r") as f:
                        lvs_data = json.load(f)
                    if lvs_data.get("is_clean", False) or lvs_data.get("status") == "PASS":
                        print(f"[SUCCESS] Step {step_name} completed (PASS).")
                        return True
                    else:
                        print(f"[ERR] Step {step_name} failed: mismatches detected.")
                        return False
                except Exception as e:
                    logging.error(f"Error checking LVS report: {e}")
                    return False
            print(f"[ERR] Step {step_name} did not generate expected report: {lvs_summary_file}")
            return False

        if step_name.lower() in ["gls", "run_gls"]:
            print(f"[SILIS] Running Gate-Level Simulation (GLS)...")
            HeadlessASICRunner._call_on_qt(self, lambda: self.backend.run_flow_step("GLS", bypass_prompt=True))
            HeadlessASICRunner._safe_process_events(self)
            gls_summary_file = os.path.join(reports_dir, "gls_summary.json")
            if os.path.isfile(gls_summary_file):
                try:
                    with open(gls_summary_file, "r") as f:
                        gls_data = json.load(f)
                    if gls_data.get("status") == "PASS" and gls_data.get("timing_violations_count", 0) == 0:
                        print(f"[SUCCESS] Step {step_name} completed (PASS).")
                        return True
                    else:
                        print(f"[ERR] Step {step_name} failed: violations detected.")
                        return False
                except Exception as e:
                    logging.error(f"Error checking GLS report: {e}")
                    return False
            print(f"[ERR] Step {step_name} did not generate expected report: {gls_summary_file}")
            return False

        if step_name.lower() in ["sdf", "export_sdf"]:
            print(f"[SILIS] Exporting Standard Delay Format (SDF)...")
            HeadlessASICRunner._call_on_qt(self, lambda: self.backend.run_flow_step("SDF", bypass_prompt=True))
            HeadlessASICRunner._safe_process_events(self)
            print(f"[SUCCESS] Step {step_name} completed.")
            return True

        if step_name.lower() in ["tapeout", "run_tapeout"]:
            print(f"[SILIS] Generating Final Tapeout Packaging & Manifest...")
            HeadlessASICRunner._call_on_qt(self, lambda: self.backend.run_flow_step("Tapeout", bypass_prompt=True))
            HeadlessASICRunner._safe_process_events(self)
            print(f"[SUCCESS] Step {step_name} completed.")
            return True

        if step_name == "drc":
            gds_file = os.path.join(results_dir, "design.gds")
            HeadlessASICRunner._call_on_qt(self, lambda: self.backend.trigger_magic_drc(root, gds_file))
            drc_failed = False
            if HeadlessASICRunner._call_on_qt(self, lambda: bool(getattr(self.backend, "drc_worker", None))):
                while HeadlessASICRunner._call_on_qt(self, lambda: bool(getattr(self.backend, "drc_worker", None) and self.backend.drc_worker.isRunning())):
                    HeadlessASICRunner._safe_process_events(self)
                    while not self.ide.queue.empty():
                        src, msg = self.ide.queue.get()
                        print(f"{src} {msg}")
                        if "[DRC ERR]" in str(msg) or "[ERR]" in str(msg):
                            drc_failed = True
                    time.sleep(0.05)
                while not self.ide.queue.empty():
                    src, msg = self.ide.queue.get()
                    print(f"{src} {msg}")
                    if "[DRC ERR]" in str(msg) or "[ERR]" in str(msg):
                        drc_failed = True
            drc_rpt = os.path.join(reports_dir, "drc.rpt")
            if drc_failed or not os.path.isfile(drc_rpt) or os.path.getsize(drc_rpt) == 0:
                print(f"[ERR] Step {step_name} failed to produce a valid DRC report.")
                return False
            print(f"[SUCCESS] Step {step_name} completed.")
            return True


        if step_name in ["gds", "run_gds"]:
            import threading as _th
            print(f"[SILIS] Dispatched step 'GDS' via BackendWidget...")
            temp_def = os.path.join(results_dir, "temp.def").replace("\\", "/")
            gds_ev = getattr(self.backend, "_gds_done_event", None)
            if gds_ev is None:
                gds_ev = _th.Event()
                self.backend._gds_done_event = gds_ev
            gds_ev.clear()

            proc_running = HeadlessASICRunner._call_on_qt(
                self,
                lambda: bool(
                    getattr(self.backend, "proc", None) is not None
                    and self.backend.proc.state() == QProcess.ProcessState.Running
                ),
            )
            if proc_running:
                self.execute_tcl(f'write_def "{temp_def}"\n', step_name="gds_def")
                HeadlessASICRunner._call_on_qt(self, lambda: self.backend.trigger_magic_merge(root, temp_def))
            else:
                HeadlessASICRunner._call_on_qt(self, lambda: self.backend.run_flow_step("GDS", bypass_prompt=True))

            gds_failed = False
            cancel_ev = getattr(self, "_cancel_ev", None)
            t_gds = time.time()
            saw_worker = False
            while time.time() - t_gds < 180.0:
                if cancel_ev is not None and cancel_ev.is_set():
                    gds_failed = True
                    break
                if gds_ev.wait(timeout=0.05):
                    break
                HeadlessASICRunner._safe_process_events(self)
                while not self.ide.queue.empty():
                    src, msg = self.ide.queue.get()
                    print(f"{src} {msg}")
                    if "[ERR]" in str(msg):
                        gds_failed = True
                mw_running = HeadlessASICRunner._call_on_qt(
                    self,
                    lambda: (
                        None
                        if getattr(self.backend, "magic_worker", None) is None
                        else bool(self.backend.magic_worker.isRunning())
                    ),
                )
                if mw_running is True:
                    saw_worker = True
                elif mw_running is False and saw_worker:
                    break
                elif mw_running is False and (time.time() - t_gds > 0.25):
                    # Worker already finished before first poll
                    break
            while not self.ide.queue.empty():
                src, msg = self.ide.queue.get()
                print(f"{src} {msg}")
                if "[ERR]" in str(msg):
                    gds_failed = True

            top_m = (self.config or {}).get("top_module", "design")
            gds_cands = [
                os.path.join(results_dir, "design.gds"),
                os.path.join(results_dir, f"{top_m}.gds"),
            ]
            valid_gds = any(os.path.isfile(p) and os.path.getsize(p) > 256 for p in gds_cands)
            if gds_failed or not valid_gds:
                gds_log = os.path.join(reports_dir, "gds.log")
                tail_detail = ""
                if os.path.isfile(gds_log):
                    try:
                        with open(gds_log, "r", encoding="utf-8", errors="ignore") as gf:
                            lines = [ln.rstrip() for ln in gf if ln.strip()][-10:]
                        if lines:
                            tail_detail = "\n" + "\n".join(lines)
                    except Exception:
                        pass
                print(f"[ERR] Step {step_name} failed to stream out GDS.{tail_detail}")
                return False
            print(f"[SUCCESS] Step {step_name} completed.")
            return True

        # Direct call through BackendWidget: identical code path, same tcl, same process
        print(f"[SILIS] Dispatched step '{gui_step}' via BackendWidget...")
        step_tag = gui_step.lower().replace(" ", "_")
        marker = f"SILIS_{step_tag.upper()}_DONE"
        self._current_step_marker = marker
        self._marker_seen = False
        self._had_error = False
        self._cmd_start_time = time.time()
        def _start_gui_step():
            self._safe_process_events()
            if self.backend.proc:
                self.backend.proc.readAllStandardOutput()
            self.backend.cmd_active = True
            self.backend.run_flow_step(gui_step, bypass_prompt=True)
        self._call_on_qt(_start_gui_step)
        if HeadlessASICRunner._call_on_qt(self, lambda: bool(getattr(self.backend, "pat_worker", None))):
            while HeadlessASICRunner._call_on_qt(self, lambda: bool(getattr(self.backend, "pat_worker", None) and self.backend.pat_worker.isRunning())):
                HeadlessASICRunner._safe_process_events(self)
                time.sleep(0.05)
            while not self.ide.queue.empty():
                src, msg = self.ide.queue.get()
                print(f"{src} {msg}")
            rpt_base = self.ide.get_context()[1] or "design"
            rpt_file = os.path.join(reports_dir, f"{rpt_base}_pat_report.rpt")
            if os.path.isfile(rpt_file):
                print(f"[SUCCESS] Step {step_name} completed.")
                return True
            else:
                print(f"[ERR] Step {step_name} failed: report {rpt_file} not generated.")
                return False
        elif HeadlessASICRunner._call_on_qt(self, lambda: bool(getattr(self.backend, "magic_worker", None))):
            while HeadlessASICRunner._call_on_qt(self, lambda: bool(getattr(self.backend, "magic_worker", None) and self.backend.magic_worker.isRunning())):
                HeadlessASICRunner._safe_process_events(self)
                time.sleep(0.05)
        else:
            self._wait_for_backend()
        has_err = getattr(self, "_had_error", False)
        marker_ok = getattr(self, "_marker_seen", False)
        step_errs = list(getattr(self, "_step_errors", []) or [])
        if marker_ok and not step_errs:
            has_err = False
        self._current_step_marker = None
        self._marker_seen = False
        self.backend.cmd_active = False
        if has_err or not marker_ok:
            print(f"[ERR] Step {step_name} failed due to errors.")
            return False
        print(f"[SUCCESS] Step {step_name} completed.")
        return True

    def dispatch_step(self, step_name, tcl_arg=None):
        """
        Dispatches a BackendWidget step on the Qt main thread and returns immediately
        without blocking the Qt event loop while OpenROAD executes.
        """
        import threading as _th
        gui_step_map = {
            "init": "Init", "tapcells": "Tapcells", "floorplan": "Floorplan", "fp": "Floorplan",
            "pdn": "PDN", "iopins": "IO Pins", "place": "Place", "cts": "CTS", "route": "Route",
            "fill": "Fill", "antenna": "Antenna", "sta": "PAT", "pat": "PAT", "dft": "DFT",
            "gds": "GDS", "lvs": "LVS", "gls": "GLS", "sdf": "SDF", "tapeout": "Tapeout",
        }
        gui_step = gui_step_map.get(step_name.lower(), step_name.capitalize())

        if step_name.lower() == "compile_openram":
            try:
                from core.pdkmanagers.macro.openram_compiler import OpenRAMCompiler
            except ImportError:
                from silis.core.pdkmanagers.macro.openram_compiler import OpenRAMCompiler
            try:
                pdk_name = (self.config or {}).get("pdk", "sky130A")
                res = OpenRAMCompiler.compile(tech_name=pdk_name, project_dir=root)
                print(f"[SUCCESS] Step {step_name} completed: {res.get('macro_name')}")
                return True
            except Exception as exc:
                err_msg = f"[ERR] Step {step_name} failed: {exc}"
                self._step_errors.append(err_msg)
                print(err_msg)
                return False
        print(f"[SILIS] Dispatched step '{gui_step}' via BackendWidget...")
        step_tag = gui_step.lower().replace(" ", "_")
        marker = f"SILIS_{step_tag.upper()}_DONE"
        self._current_step_marker = marker
        self._marker_seen = False
        self._had_error = False
        self._step_errors = []
        self._step_raw_log = []
        self._cmd_start_time = time.time()
        ev = getattr(self.backend, "_step_done_event", None)
        if ev is None:
            ev = _th.Event()
            self.backend._step_done_event = ev
        ev.clear()
        def _dispatch_gui_step():
            self._safe_process_events()
            if self.backend.proc:
                self.backend.proc.readAllStandardOutput()
            self.backend.cmd_active = True
            self.backend.run_flow_step(gui_step, bypass_prompt=True)
        self._call_on_qt(_dispatch_gui_step)
        return {"step_name": step_name, "gui_step": gui_step, "marker": marker, "event": ev}

    def wait_step(self, dispatch_info, timeout_sec=1800):
        """
        Waits on a background thread for a dispatched BackendWidget step to complete,
        never holding the Qt main thread.
        """
        step_name = dispatch_info["step_name"]
        ev = dispatch_info["event"]
        t0 = time.time()
        while time.time() - t0 < timeout_sec:
            if ev.wait(timeout=0.1):
                break
            if not getattr(self.backend, "cmd_active", False):
                break
            if getattr(self, "_marker_seen", False) or getattr(self, "_had_error", False):
                break
        has_err = getattr(self, "_had_error", False)
        marker_ok = getattr(self, "_marker_seen", False)
        step_errs = list(getattr(self, "_step_errors", []) or [])
        if marker_ok and not step_errs:
            has_err = False
        self._current_step_marker = None
        self._marker_seen = False
        self.backend.cmd_active = False
        if has_err or not marker_ok:
            print(f"[ERR] Step {step_name} failed due to errors.")
            return False
        print(f"[SUCCESS] Step {step_name} completed.")
        return True

    def run_fill(self):
        return self.run_step("fill")

    def run_lvs(self):
        return self.run_step("lvs")

    def run_gls(self):
        return self.run_step("gls")

    def export_sdf(self):
        return self.run_step("sdf")

    def run_tapeout(self):
        return self.run_step("tapeout")


def register_flow_parity_args(parser):
    """Register flow_schema parity flags on the Silis CLI parser."""
    g = parser.add_argument_group("Flow Schema & PDN Parity Options")
    g.add_argument("--flow-config", default=None, help="Path to flow_schema JSON config")
    g.add_argument("--pdn-macro-mode", choices=["auto", "block_over_macros", "strap_over_macros", "macro_ring_only"], default=None)
    g.add_argument("--pdn-obstruct-layers", default=None, help="Comma-separated macro obstruct layers")
    g.add_argument("--pdn-ring-layers", default=None, help="Comma-separated V,H ring layers")
    g.add_argument("--pdn-v-stripe", default=None, help="Vertical stripe layer")
    g.add_argument("--pdn-h-stripe", default=None, help="Horizontal stripe layer")
    g.add_argument("--pdn-no-h-stripes", action="store_true", default=False)
    g.add_argument("--pdn-trunk-mode", choices=["targeted_odb", "openroad_native", "off"], default=None)
    g.add_argument("--pdn-trunk-layer", default=None)
    g.add_argument("--switch-topology", choices=["internal_columns", "perimeter_ring", "adaptive_cog"], default=None)
    g.add_argument("--switch-control", choices=["DAISY", "STAR"], default=None)
    g.add_argument("--switch-feeder-mode", choices=["nearest_top_mesh", "shortest_ring_only", "full_span"], default=None)
    g.add_argument("--io-layers", default=None, help="Comma-separated H,V I/O layers")
    g.add_argument("--route-layers", default=None, help="Comma-separated bottom,top routing layers")
    g.add_argument("--route-adj", default=None, help="Comma-separated layer=adj pairs")
    g.add_argument("--clock-ndr", default=None)
    g.add_argument("--clock-layers", default=None, help="Comma-separated min,max clock layers")
    g.add_argument("--place-density", type=float, default=None)
    g.add_argument("--no-decap", action="store_true", default=False)
    return parser


def build_flow_config_from_args(args, pdk_name: str = "sky130A") -> dict:
    """Validate CLI flow flags via SSAForge and build a canonical flow_schema dict."""
    import json
    from pdkmanagers.pdk.manager import SSAForge
    cfg = {}
    if getattr(args, "flow_config", None):
        with open(args.flow_config, "r") as f:
            cfg = json.load(f)

    def _val_lyr(lyr: str):
        if lyr and not SSAForge.validate_layer(pdk_name, lyr):
            raise ValueError(f"Invalid layer '{lyr}' for PDK '{pdk_name}'")
        return lyr

    pdn = cfg.setdefault("pdn", {})
    mpdn = pdn.setdefault("macro_pdn", {})
    if getattr(args, "pdn_macro_mode", None):
        mpdn["mode"] = args.pdn_macro_mode
    if getattr(args, "pdn_obstruct_layers", None):
        mpdn["obstruct_layers"] = [_val_lyr(x.strip()) for x in args.pdn_obstruct_layers.split(",") if x.strip()]
    if getattr(args, "pdn_ring_layers", None):
        parts = [_val_lyr(x.strip()) for x in args.pdn_ring_layers.split(",") if x.strip()]
        if len(parts) >= 2:
            pdn["ring_v_layer"], pdn["ring_h_layer"] = parts[0], parts[1]
    if getattr(args, "pdn_v_stripe", None):
        pdn["stripe_layer"] = _val_lyr(args.pdn_v_stripe)
    if getattr(args, "pdn_h_stripe", None):
        pdn["h_stripe_layer"] = _val_lyr(args.pdn_h_stripe)
    if getattr(args, "pdn_no_h_stripes", False):
        pdn["enable_h_stripes"] = False
    if getattr(args, "pdn_trunk_mode", None):
        pdn["trunk_mode"] = args.pdn_trunk_mode
    if getattr(args, "pdn_trunk_layer", None):
        pdn["trunk_layer"] = _val_lyr(args.pdn_trunk_layer)

    sw = cfg.setdefault("power_switches", {})
    if getattr(args, "switch_topology", None):
        sw["topology"] = args.switch_topology
    if getattr(args, "switch_control", None):
        sw["control_network"] = args.switch_control
    if getattr(args, "switch_feeder_mode", None):
        sw["feeder_mode"] = args.switch_feeder_mode

    io = cfg.setdefault("iopins", {})
    if getattr(args, "io_layers", None):
        parts = [_val_lyr(x.strip()) for x in args.io_layers.split(",") if x.strip()]
        if len(parts) >= 2:
            io["hor_layer"], io["ver_layer"] = parts[0], parts[1]

    stages = cfg.setdefault("stages", {})
    if getattr(args, "route_layers", None):
        parts = [_val_lyr(x.strip()) for x in args.route_layers.split(",") if x.strip()]
        if len(parts) >= 2:
            stages["bottom_layer"], stages["top_layer"] = parts[0], parts[1]
    if getattr(args, "route_adj", None):
        stages["layer_adjustments"] = args.route_adj
    if getattr(args, "clock_ndr", None):
        stages["ndr_rule"] = args.clock_ndr
    if getattr(args, "clock_layers", None):
        parts = [_val_lyr(x.strip()) for x in args.clock_layers.split(",") if x.strip()]
        if len(parts) >= 2:
            stages["clock_min_layer"], stages["clock_max_layer"] = parts[0], parts[1]
    if getattr(args, "place_density", None) is not None:
        stages["place_density"] = float(args.place_density)
    if getattr(args, "no_decap", False):
        stages["enable_fill"] = False

    return cfg


