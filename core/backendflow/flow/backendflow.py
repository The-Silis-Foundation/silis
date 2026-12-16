import os
import re
import subprocess
import shutil
import glob
import threading
import datetime
from PyQt6.QtWidgets import *
from PyQt6.QtCore import *
from PyQt6.QtGui import *
from backendflow.siliconpeeker.peeker import FastSiliconPeeker
from backendflow.gdsviewer.gds3d import GDS3DPort
try:
    from layer_viewer.layer_viewer_panel import LayerViewerPanel
except ImportError:
    from silis.core.layer_viewer.layer_viewer_panel import LayerViewerPanel
from pdkmanagers.pdk.manager import SSAForge, PDKSelector
from config import USER_SETTINGS, THEMES
from editor.editor import ScintillaEditor
from backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget
from synthesisscripts.synthesisthread import ReportEngine
from backendflow.signoff_flow import SignoffDiagnosticDialog, SignoffRunnerWorker
try:
    from backendflow.flow.tcl_completer import complete as tcl_complete, split_multiline_tcl, TclHistoryManager
except ImportError:
    from silis.core.backendflow.flow.tcl_completer import complete as tcl_complete, split_multiline_tcl, TclHistoryManager

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

class FlowWorker(QThread):
    finished_signal = pyqtSignal()
    
    def __init__(self, func, *args, **kwargs):
        super().__init__()
        self.func = func
        self.args = args
        self.kwargs = kwargs
        
    def run(self):
        try:
            self.func(*self.args, **self.kwargs)
        except Exception as e:
            print("Worker Error:", e)
        finally:
            self.finished_signal.emit()

class SignoffReportViewer(QDialog):
    """Clean, high-contrast modal inspector for post-route PAT Sign-Off reports."""
    def __init__(self, rpt_path, timing_failed=False, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Silis Post-Route PAT Sign-Off Inspector")
        self.resize(860, 600)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        hdr_layout = QHBoxLayout()
        title_lbl = QLabel("<b>Post-Route Power, Area & Timing Sign-Off Report</b>")
        
        status_chip = QLabel("TIMING MET" if not timing_failed else "TIMING VIOLATED")
        hdr_layout.addWidget(title_lbl)
        hdr_layout.addStretch()
        hdr_layout.addWidget(status_chip)
        lay.addLayout(hdr_layout)

        self.txt = QTextEdit()
        self.txt.setReadOnly(True)
        self.txt.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        try:
            with open(rpt_path, 'r') as f:
                self.txt.setPlainText(f.read())
        except Exception as e:
            self.txt.setPlainText(f"Error reading report: {e}")
        lay.addWidget(self.txt)

        btn_bar = QHBoxLayout()
        btn_copy = QPushButton("Copy to Clipboard")
        btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(self.txt.toPlainText()))
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.accept)
        btn_bar.addWidget(btn_copy)
        btn_bar.addStretch()
        btn_bar.addWidget(btn_close)
        lay.addLayout(btn_bar)


class BackendWidget(QWidget):
    pat_finished_signal = pyqtSignal(str, bool)

    def __init__(self, parent_ide):
        super().__init__(parent_ide)
        self.ide = parent_ide 
        self.pdk_mgr = parent_ide.pdk_mgr
        self.active_pdk = parent_ide.active_pdk
        import atexit, weakref
        _self_ref = weakref.ref(self)
        def _atexit_shutdown():
            obj = _self_ref()
            if obj is not None:
                try:
                    from PyQt6 import sip
                    if sip.isdeleted(obj):
                        return
                except Exception:
                    pass
                try:
                    obj.shutdown_backend()
                except Exception:
                    pass
        atexit.register(_atexit_shutdown)
        self.pat_finished_signal.connect(self.display_pat_report)
        
        # --- 1. INITIALIZE WIDGETS ---
        self.fast_peeker = FastSiliconPeeker(self.ide)
        self.layer_panel = LayerViewerPanel(self.ide)
        self.gds3d_port = GDS3DPort(self.ide) # [NEW] 3D Viewer Port
        
        self.spinner_timer = QTimer(self)
        self.spinner_timer.timeout.connect(self.update_spinner)
        self.spinner_chars = ['|', '/', '-', '\\']
        self.spinner_idx = 0
        self.running_steps = 0
        
        self.def_ctrl_widget = QWidget()
        def_layout = QVBoxLayout(self.def_ctrl_widget); def_layout.setContentsMargins(0,0,0,0)
        
        self.chk_inst = QCheckBox("Cells"); self.chk_inst.setChecked(True)
        self.chk_macros = QCheckBox("Macros"); self.chk_macros.setChecked(True)
        self.chk_tap = QCheckBox("Tapcells"); self.chk_tap.setChecked(True)
        self.chk_pins = QCheckBox("Pins"); self.chk_pins.setChecked(True)
        self.chk_nets = QCheckBox("Nets"); self.chk_nets.setChecked(False)
        self.chk_power = QCheckBox("Power"); self.chk_power.setChecked(True)

        def_layout.addWidget(QLabel("<b>DEF Layers</b>"))
        def_layout.addWidget(self.chk_inst); def_layout.addWidget(self.chk_macros); def_layout.addWidget(self.chk_tap)
        def_layout.addWidget(self.chk_pins); def_layout.addWidget(self.chk_nets); def_layout.addWidget(self.chk_power)
        def_layout.addStretch()
        
        # --- Left Sidebar Stack: Instance Controls (Mode 0) vs OpenROAD Layer Controls (Mode 1) ---
        self.sidebar_stack = QStackedWidget()
        self.sidebar_stack.addWidget(self.def_ctrl_widget)

        # OpenROAD Display Controls Widget (Mode 1: Layers tree)
        self.openroad_ctrl_widget = QWidget()
        orc_layout = QVBoxLayout(self.openroad_ctrl_widget)
        orc_layout.setContentsMargins(0, 0, 0, 0)
        orc_layout.setSpacing(4)

        lbl_orc_hdr = QLabel("<b>Physical Layers</b>")
        orc_layout.addWidget(lbl_orc_hdr)

        # Batch All / None row
        batch_box = QHBoxLayout()
        batch_box.setContentsMargins(0, 0, 0, 2)
        batch_box.setSpacing(6)

        btn_all = QPushButton("All")
        btn_all.setFixedHeight(20)
        btn_all.setStyleSheet("font-size: 10px; padding: 1px 6px;")
        btn_all.clicked.connect(lambda: self.set_all_layers(True))

        btn_none = QPushButton("None")
        btn_none.setFixedHeight(20)
        btn_none.setStyleSheet("font-size: 10px; padding: 1px 6px;")
        btn_none.clicked.connect(lambda: self.set_all_layers(False))

        batch_box.addWidget(btn_all)
        batch_box.addWidget(btn_none)
        batch_box.addStretch()
        orc_layout.addLayout(batch_box)

        # Layer definitions with exact canvas colors: (attr_name, label_name, QColor)
        mono_font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        mono_font.setPointSize(9)

        def make_swatch_icon(color: QColor) -> QIcon:
            px = QPixmap(12, 12)
            px.fill(color)
            p = QPainter(px)
            p.setPen(QColor(50, 50, 50))
            p.drawRect(0, 0, 11, 11)
            p.end()
            return QIcon(px)

        layer_defs = [
            ("chk_layer_li1", "li1", QColor(126, 126, 255)),
            ("chk_layer_m1", "M1", QColor(0, 0, 254)),
            ("chk_layer_m2", "M2", QColor(254, 0, 0)),
            ("chk_layer_m3", "M3", QColor(9, 221, 0)),
            ("chk_layer_m4", "M4", QColor(190, 244, 81)),
            ("chk_layer_m5", "M5", QColor(222, 33, 96)),
            ("chk_layer_vias", "vias", QColor(255, 126, 126)),
        ]

        for attr, name, col in layer_defs:
            chk = QCheckBox(name)
            chk.setFont(mono_font)
            chk.setIcon(make_swatch_icon(col))
            chk.setIconSize(QSize(12, 12))
            chk.setChecked(True)
            setattr(self, attr, chk)
            orc_layout.addWidget(chk)

        orc_layout.addStretch()
        self.sidebar_stack.addWidget(self.openroad_ctrl_widget)

        self.btn_gui = QPushButton("OpenROAD")
        self.btn_magic = QPushButton("Magic")
        self.btn_magic.setStyleSheet("font-weight: bold;")
        
        self.btn_ref = QPushButton("Refresh View")
        
        self.term_log = QTextEdit(); self.term_log.setReadOnly(True)
        self.term_log.setStyleSheet("font-family: Consolas; border: none;")
        self.term_log.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.term_log.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.term_log.customContextMenuRequested.connect(self._on_term_log_context_menu)
        self.term_log.installEventFilter(self)

        self.term_in = QLineEdit(); self.term_in.setPlaceholderText("Enter TCL command... (Tab: autocomplete, Up/Down: history)")
        self.term_in.setStyleSheet("font-family: Consolas; padding: 5px; border-top: 1px solid gray;")
        self._tcl_history = TclHistoryManager()
        self._tcl_completer_state = None
        self._tcl_popup = QListWidget(self)
        self._tcl_popup.setWindowFlags(Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self._tcl_popup.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._tcl_popup.setStyleSheet(
            "QListWidget { background: #1e1e2e; color: #cdd6f4; border: 1px solid #45475a; font-family: Consolas; font-size: 11px; }"
            "QListWidget::item:selected { background: #313244; color: #89b4fa; }"
        )
        self._tcl_popup.hide()
        self._tcl_popup.itemClicked.connect(self._accept_tcl_popup_item)
        self.term_in.installEventFilter(self)

        # --- 2. LAYOUT ---
        self.layout = QVBoxLayout(self); self.layout.setContentsMargins(0,0,0,0)
        
        self.ribbon = QFrame(); self.ribbon.setStyleSheet("border-bottom: 1px solid gray;"); self.ribbon.setFixedHeight(40) 
        r_lay = QHBoxLayout(self.ribbon); r_lay.setContentsMargins(5,2,5,2)
        
        # Setup Hybrid Flow Buttons [ Action | ▾ ] and Standard Buttons
        self.flow_buttons = {}
        dropdown_steps = {
            "Init": [
                ("Start New Flow", lambda: self.run_flow_step("Init")),
                ("Load OpenDB (.odb)", self.load_custom_odb),
                ("Load DEF (.def)", self.load_custom_def)
            ],
            "FP Studio": [
                ("Launch Floorplan & Power Studio (FPS)", lambda: self.run_flow_step("FP Studio")),
                ("Power Grid Integrity & Static IR Drop (::psm)", self.run_psm_integrity_check),
                ("Packaging & Bondpad Studio (place_bondpad)", self.run_bondpad_studio)
            ],
            "CTS": [
                ("Apply Clock NDR (2W2S Shielding)", self.apply_clock_ndr),
                ("Stage Settings...", self.open_stage_settings_dialog),
                ("Repair Clock Buffers / Inverters", self.repair_clock_buffers)
            ],
            "Route": [
                ("Global & Detail Route", lambda: self.run_flow_step("Route")),
                ("Antenna Ratio Verification & Repair", self.repair_antenna_violations)
            ],
            "GDS": [
                ("Open in 3D Silicon Peeker (GDS3D)", self.launch_gds3d_view)
            ]
        }

        all_steps = ["Init", "FP Studio", "Place", "CTS", "Route", "Fill", "GDS"]
        btn_style = (
            "QToolButton, QPushButton { "
            "padding: 3px 6px; font-weight: bold; font-size: 11px; "
            "background-color: #21262d; color: #f0f6fc; border: 1px solid #30363d; border-radius: 3px; "
            "} "
            "QToolButton:hover, QPushButton:hover { "
            "background-color: #30363d; border-color: #58a6ff; "
            "} "
            "QToolButton::menu-button { "
            "border-left: 1px solid #30363d; width: 14px; "
            "}"
        )

        for step in all_steps:
            if step in dropdown_steps:
                tb = QToolButton(self)
                tb.setText(step)
                tb.setStyleSheet(btn_style)
                tb.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
                tb.clicked.connect(lambda _, s=step: self.run_flow_step(s))

                menu = QMenu(tb)
                for item_label, handler in dropdown_steps[step]:
                    act = menu.addAction(item_label)
                    act.triggered.connect(handler)
                tb.setMenu(menu)
                self.flow_buttons[step] = tb
                r_lay.addWidget(tb)
            else:
                btn = QPushButton(step, self)
                btn.setStyleSheet(btn_style)
                btn.clicked.connect(lambda _, s=step: self.run_flow_step(s))
                self.flow_buttons[step] = btn
                r_lay.addWidget(btn)

        line = QFrame(); line.setFrameShape(QFrame.Shape.VLine); line.setFrameShadow(QFrame.Shadow.Sunken)
        r_lay.addWidget(line)

        # Single Neutral Signoff Button
        self.btn_run_signoff = QPushButton("Run Signoff Checks", self)
        self.btn_run_signoff.setStyleSheet(
            "padding: 3px 12px; font-weight: bold; font-size: 11px; "
            "background-color: #21262d; color: #f0f6fc; border: 1px solid #30363d; border-radius: 3px;"
        )
        self.btn_run_signoff.clicked.connect(self.run_signoff_pipeline)
        r_lay.addWidget(self.btn_run_signoff)

        r_lay.addStretch()
        btn_rst = QPushButton("Reset"); btn_rst.clicked.connect(self.reset_backend); r_lay.addWidget(btn_rst)
        btn_cfg = QPushButton("PDK Config"); btn_cfg.clicked.connect(self.open_pdk_selector); r_lay.addWidget(btn_cfg)
        self.layout.addWidget(self.ribbon)
        
        v_split = QSplitter(Qt.Orientation.Vertical)
        h_widget = QWidget(); h_lay = QHBoxLayout(h_widget); h_lay.setContentsMargins(0,0,0,0); h_lay.setSpacing(0)
        
        sidebar = QFrame(); sidebar.setFixedWidth(170); sidebar.setStyleSheet("border-right: 1px solid gray;")
        self.sidebar_frame = sidebar
        s_lay = QVBoxLayout(sidebar); s_lay.setContentsMargins(5,10,5,10)
        s_lay.addWidget(self.sidebar_stack)
        
        # [UPDATE] Add buttons to sidebar
        s_lay.addWidget(self.btn_gui)
        s_lay.addWidget(self.btn_magic)
        s_lay.addWidget(self.btn_ref)
        h_lay.addWidget(sidebar)
        
        self.viz_tabs = QTabWidget(); self.viz_tabs.setTabPosition(QTabWidget.TabPosition.South)
        self.viz_stack = QStackedWidget()
        self.viz_stack.addWidget(self.fast_peeker)
        self.viz_stack.addWidget(self.layer_panel)
        self.viz_tabs.addTab(self.viz_stack, "Layout")
        
        # --- CLOCK TREE VIEWER ---
        import sys
        ct_build = os.path.join(REPO_ROOT, "clocktreeviewer", "build")
        if ct_build not in sys.path:
            sys.path.append(ct_build)
        try:
            import clocktree_engine
            from PyQt6 import sip
            self.clock_engine = clocktree_engine.ClockTreeViewerCore()
            ptr = self.clock_engine.get_ptr()
            self.native_clock_view = sip.wrapinstance(ptr, QWidget)

            ct_container = QWidget()
            ct_lay = QVBoxLayout(ct_container)
            ct_lay.setContentsMargins(0, 0, 0, 0)
            ct_lay.setSpacing(0)

            ct_toolbar = QFrame()
            ct_toolbar.setFixedHeight(34)
            tb_lay = QHBoxLayout(ct_toolbar)
            tb_lay.setContentsMargins(10, 2, 10, 2)
            tb_lay.setSpacing(8)

            lbl_ct_hdr = QLabel("<b>CLOCK TOPOLOGY VIEWER</b>")
            tb_lay.addWidget(lbl_ct_hdr)

            btn_ct_in = QPushButton("Zoom In")
            btn_ct_in.clicked.connect(self.clock_engine.zoom_in)
            tb_lay.addWidget(btn_ct_in)

            btn_ct_out = QPushButton("Zoom Out")
            btn_ct_out.clicked.connect(self.clock_engine.zoom_out)
            tb_lay.addWidget(btn_ct_out)

            btn_ct_fit = QPushButton("Fit View")
            btn_ct_fit.clicked.connect(self.clock_engine.fit_view)
            tb_lay.addWidget(btn_ct_fit)

            tb_lay.addStretch()

            lg_port = QLabel("Root Port")
            lg_buf = QLabel("Buffer / Inv")
            lg_sink = QLabel("Sink / Flop")
            tb_lay.addWidget(lg_port); tb_lay.addWidget(lg_buf); tb_lay.addWidget(lg_sink)

            ct_lay.addWidget(ct_toolbar)
            ct_lay.addWidget(self.native_clock_view, stretch=1)

            self.viz_tabs.addTab(ct_container, "Clock Tree")
        except Exception as e:
            err_lbl = QLabel(f"Failed to load C++ ClockTreeViewer:\n{e}")
            self.viz_tabs.addTab(err_lbl, "Clock Tree")
            
        self.viz_tabs.addTab(self.gds3d_port, "3D Silicon")
        h_lay.addWidget(self.viz_tabs)
        
        v_split.addWidget(h_widget)
        
        term_widget = QWidget(); t_lay = QVBoxLayout(term_widget); t_lay.setContentsMargins(0,0,0,0)

        # Terminal Header Bar with Kill Button
        term_bar = QWidget()
        tb_lay = QHBoxLayout(term_bar)
        tb_lay.setContentsMargins(5, 2, 5, 2)
        lbl_term = QLabel("<b>Backend Console</b>")
        tb_lay.addWidget(lbl_term)
        tb_lay.addStretch()

        self.btn_kill_proc = QPushButton("Terminate")
        self.btn_kill_proc.clicked.connect(self.kill_active_backend_process)
        tb_lay.addWidget(self.btn_kill_proc)

        t_lay.addWidget(term_bar)
        t_lay.addWidget(self.term_log)
        t_lay.addWidget(self.term_in)
        v_split.addWidget(term_widget)
        v_split.setStretchFactor(0, 4); v_split.setStretchFactor(1, 1)
        self.layout.addWidget(v_split)

        # --- 3. CONNECTIONS ---
        self.chk_inst.toggled.connect(self.update_view)
        self.chk_macros.toggled.connect(self.update_view)
        self.chk_tap.toggled.connect(self.update_view)
        self.chk_pins.toggled.connect(self.update_view)
        self.chk_nets.toggled.connect(self.update_view)
        self.chk_power.toggled.connect(self.update_view)
        
        # Connect OpenROAD layer checkboxes
        for chk in [
            self.chk_layer_li1, self.chk_layer_m1, self.chk_layer_m2,
            self.chk_layer_m3, self.chk_layer_m4, self.chk_layer_m5,
            self.chk_layer_vias
        ]:
            chk.toggled.connect(self.update_layer_view)

        self.btn_gui.clicked.connect(self.launch_native_gui)
        self.btn_magic.clicked.connect(self.launch_magic_gui) 
        self.btn_ref.clicked.connect(self.force_refresh_view)
        
        self.viz_tabs.currentChanged.connect(self.on_tab_changed)
        self.term_in.returnPressed.connect(self.send_command)

        # --- 4. STARTUP ---
        self.proc = None
        self.pending_init = None
        self.cmd_active = False
        self.cmd_journal = []
        self._replaying_journal = False
        
        if not getattr(self.ide, 'headless', False):
            self.reset_backend() 
        self.viz_tabs.setCurrentIndex(0)


    def load_custom_odb(self):
        f, _ = QFileDialog.getOpenFileName(self, "Load OpenDB Checkpoint", self.ide.cwd, "OpenDB Files (*.odb);;All Files (*)")
        if f and os.path.isfile(f):
            norm = f.replace("\\", "/")
            # If backend is running, write directly; otherwise reset and queue via pending_init
            if self.proc and self.proc.state() == QProcess.ProcessState.Running:
                self.send_command_internal(f'read_db "{norm}"')
            else:
                self.pending_init = f'read_db "{norm}"'
                self.reset_backend()
            self.term_log.append(f"[INIT] Loaded OpenDB database: {os.path.basename(f)}")

    def _sanitize_init_pdk_file(self, init_tcl_path: str):
        """Auto-heals stale /tmp/.mount_silis.* paths in legacy init_pdk.tcl from prior AppImage runs."""
        if not init_tcl_path or not os.path.isfile(init_tcl_path):
            return
        try:
            with open(init_tcl_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            
            has_mount = bool(re.search(r'/tmp/\.mount_[sS]ilis[a-zA-Z0-9_\-\.]*', content))
            if has_mount:
                header = (
                    'if {[info exists ::env(APPDIR)] && [file exists "$::env(APPDIR)/assets/pdk/third-party/pdks"]} {\n'
                    '    set silis_pdk_root "$::env(APPDIR)/assets/pdk/third-party/pdks"\n'
                    '} elseif {[info exists ::env(PDK_ROOT)] && [file exists "$::env(PDK_ROOT)"]} {\n'
                    '    set silis_pdk_root "$::env(PDK_ROOT)"\n'
                    '}\n'
                )
                if "set silis_pdk_root" not in content:
                    content = header + content
                
                content = re.sub(
                    r'/tmp/\.mount_[sS]ilis[a-zA-Z0-9_\-\.]*/assets/pdk/third-party/pdks',
                    r'$silis_pdk_root',
                    content
                )
                
                with open(init_tcl_path, "w", encoding="utf-8") as f:
                    f.write(content)
                if hasattr(self, "term_log"):
                    self.term_log.append("[SYS] Auto-healed stale AppImage mount paths in init_pdk.tcl to dynamic $silis_pdk_root")
        except Exception:
            pass

    def _make_portable_pdk_path(self, path: str) -> str:
        """Converts an absolute PDK file path into a dynamic $silis_pdk_root reference."""
        if not path:
            return ""
        norm = path.replace("\\", "/")
        m = re.search(r'(/tmp/\.mount_[sS]ilis[a-zA-Z0-9_\-\.]*/assets/pdk/third-party/pdks|.*?/assets/pdk/third-party/pdks)', norm)
        if m:
            return norm.replace(m.group(1), "$silis_pdk_root")
        pdk_root = os.environ.get("PDK_ROOT", "").replace("\\", "/")
        if pdk_root and norm.startswith(pdk_root):
            return norm.replace(pdk_root, "$silis_pdk_root")
        return norm

    def load_custom_def(self):
        f, _ = QFileDialog.getOpenFileName(self, "Load DEF Layout", self.ide.cwd, "Design Exchange Format (*.def);;All Files (*)")
        if f and os.path.isfile(f):
            norm = f.replace("\\", "/")
            proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
            init_tcl = os.path.join(proj_root, "init_pdk.tcl")
            cmds = []
            if os.path.isfile(init_tcl):
                self._sanitize_init_pdk_file(init_tcl)
                cmds.append(f'source "{init_tcl.replace(chr(92), "/")}"')
            cmds.append(f'read_def "{norm}"')
            cmd_str = "\n".join(cmds)

            if self.proc and self.proc.state() == QProcess.ProcessState.Running:
                for c in cmds:
                    self.send_command_internal(c)
            else:
                self.pending_init = cmd_str
                self.reset_backend()
            self.term_log.append(f"[INIT] Loaded DEF layout: {os.path.basename(f)}")
            self.fast_peeker.load_def_file(f)

    def run_psm_integrity_check(self):
        self.term_log.append("\n[PDN] Running Power Grid Integrity & Static IR Drop Analysis (::psm)...")
        # Run OpenROAD check_power_grid and analyze_power_grid exporting full voltage drop report
        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design") if hasattr(self.ide, 'get_proj_root') else "."
        res_dir = os.path.join(proj_root, "results")
        os.makedirs(res_dir, exist_ok=True)
        v_file = os.path.join(res_dir, "vdd_voltage.rpt").replace("\\", "/")
        cmd = (
            'puts "\\[PSM\\] Analyzing VDD and VSS rails..."; '
            'catch { check_power_grid -net VDD }; '
            'catch { check_power_grid -net VSS }; '
            f'catch {{ analyze_power_grid -net VDD -voltage_file "{v_file}" }}; '
            'puts "SILIS_PSM_DONE"'
        )
        self.send_command_internal(cmd)

    def run_bondpad_studio(self):
        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        base = self.ide.get_context()[1] or "design"
        self.term_log.append("\n[PACKAGING] Launching Packaging & Bondpad Placement...")
        # Check if place_bondpad command is available in OpenROAD
        cmd = (
            f'puts "\\[BONDPAD\\] Generating packaging perimeter bondpads for {base}..."; '
            'catch { place_bondpad -bond io_pad_top_ground_pad -offset {15.0 15.0} [get_cells -hierarchical] }; '
            'puts "SILIS_BONDPAD_DONE"'
        )
        self.send_command_internal(cmd)

    def open_stage_settings_dialog(self, headless_test: bool = False):
        """Open a 5-tab modal Stage Settings dialog (Place, CTS & Clock NDR, Route & Layers, Fill, DFT) backed by FlowStageSpec."""
        from sdk.flow_schema import FlowStageSpec
        from pdkmanagers.pdk.manager import SSAForge
        pdk_name = getattr(self.parent_ide, "active_pdk", {}).get("name", "sky130A") if getattr(self, "parent_ide", None) else "sky130A"
        spec = getattr(self, "_flow_stage_spec", None) or FlowStageSpec().resolve_defaults(pdk_name)
        mstack = [(_m.get("name", str(_m)) if isinstance(_m, dict) else str(_m)) for _m in SSAForge.get_metal_stack(pdk_name)]

        dlg = QDialog(self)
        dlg.setWindowTitle("Backend Flow Stage Settings")
        dlg.resize(540, 420)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)
        tabs = QTabWidget(dlg)

        # Tab 1: Place
        t_place = QWidget(); fl_p = QFormLayout(t_place); fl_p.setContentsMargins(12, 12, 12, 12); fl_p.setSpacing(8)
        sp_place_dens = QDoubleSpinBox(); sp_place_dens.setRange(0.05, 0.99); sp_place_dens.setSingleStep(0.05); sp_place_dens.setValue(float(getattr(spec, "place_density", 0.60) or 0.60))
        fl_p.addRow("Target Density:", sp_place_dens)
        tabs.addTab(t_place, "Place")

        # Tab 2: CTS & Clock NDR
        t_cts = QWidget(); fl_c = QFormLayout(t_cts); fl_c.setContentsMargins(12, 12, 12, 12); fl_c.setSpacing(8)
        ed_ndr = QLineEdit(str(getattr(spec, "ndr_rule", "") or ""))
        cmb_clk_min = QComboBox(); cmb_clk_min.addItems(mstack)
        if getattr(spec, "clock_min_layer", None) in mstack: cmb_clk_min.setCurrentText(spec.clock_min_layer)
        cmb_clk_max = QComboBox(); cmb_clk_max.addItems(mstack)
        if getattr(spec, "clock_max_layer", None) in mstack: cmb_clk_max.setCurrentText(spec.clock_max_layer)
        fl_c.addRow("Clock NDR Rule:", ed_ndr)
        fl_c.addRow("Clock Min Layer:", cmb_clk_min)
        fl_c.addRow("Clock Max Layer:", cmb_clk_max)
        tabs.addTab(t_cts, "CTS & Clock NDR")

        # Tab 3: Route & Layers
        t_route = QWidget(); fl_r = QFormLayout(t_route); fl_r.setContentsMargins(12, 12, 12, 12); fl_r.setSpacing(8)
        cmb_rt_bot = QComboBox(); cmb_rt_bot.addItems(mstack)
        if getattr(spec, "bottom_layer", None) in mstack: cmb_rt_bot.setCurrentText(spec.bottom_layer)
        cmb_rt_top = QComboBox(); cmb_rt_top.addItems(mstack)
        if getattr(spec, "top_layer", None) in mstack: cmb_rt_top.setCurrentText(spec.top_layer)
        ed_rt_adj = QLineEdit(str(getattr(spec, "layer_adjustments", "") or ""))
        fl_r.addRow("Bottom Routing Layer:", cmb_rt_bot)
        fl_r.addRow("Top Routing Layer:", cmb_rt_top)
        fl_r.addRow("Layer Adjustments:", ed_rt_adj)
        tabs.addTab(t_route, "Route & Layers")

        # Tab 4: Fill
        t_fill = QWidget(); fl_f = QFormLayout(t_fill); fl_f.setContentsMargins(12, 12, 12, 12); fl_f.setSpacing(8)
        chk_fill = QCheckBox("Enable Filler & Decap Insertion"); chk_fill.setChecked(bool(getattr(spec, "enable_fill", True)))
        fl_f.addRow(chk_fill)
        tabs.addTab(t_fill, "Fill")

        # Tab 5: DFT
        t_dft = QWidget(); fl_d = QFormLayout(t_dft); fl_d.setContentsMargins(12, 12, 12, 12); fl_d.setSpacing(8)
        chk_dft = QCheckBox("Enable Scan Chain / DFT"); chk_dft.setChecked(bool(getattr(spec, "enable_dft", False)))
        fl_d.addRow(chk_dft)
        tabs.addTab(t_dft, "DFT")

        lay.addWidget(tabs)
        btns = QHBoxLayout()
        btn_apply = QPushButton("Apply")
        btn_cancel = QPushButton("Cancel")
        btns.addStretch(1); btns.addWidget(btn_apply); btns.addWidget(btn_cancel)
        lay.addLayout(btns)

        def _apply():
            spec.place_density = sp_place_dens.value()
            spec.ndr_rule = ed_ndr.text().strip() or None
            spec.clock_min_layer = cmb_clk_min.currentText()
            spec.clock_max_layer = cmb_clk_max.currentText()
            spec.bottom_layer = cmb_rt_bot.currentText()
            spec.top_layer = cmb_rt_top.currentText()
            spec.layer_adjustments = ed_rt_adj.text().strip() or None
            spec.enable_fill = chk_fill.isChecked()
            spec.enable_dft = chk_dft.isChecked()
            self._flow_stage_spec = spec
            dlg.accept()

        btn_apply.clicked.connect(_apply)
        btn_cancel.clicked.connect(dlg.reject)
        dlg._widgets = {
            "tabs": tabs, "sp_place_dens": sp_place_dens,
            "ed_ndr": ed_ndr, "cmb_clk_min": cmb_clk_min, "cmb_clk_max": cmb_clk_max,
            "cmb_rt_bot": cmb_rt_bot, "cmb_rt_top": cmb_rt_top, "ed_rt_adj": ed_rt_adj,
            "chk_fill": chk_fill, "chk_dft": chk_dft, "apply_fn": _apply,
        }
        if headless_test:
            return dlg
        dlg.exec()
        return dlg

    def apply_clock_ndr(self):
        self.term_log.append("\n[CTS] Applying Clock Non-Default Rules (NDR 2W2S Shielding)...")
        cmd = (
            'puts "\\[NDR\\] Defining 2W2S (double-width double-spacing) routing rule..."; '
            'catch { create_ndr -name 2W2S -width 0.28 -spacing 0.28 }; '
            'catch { assign_ndr -ndr 2W2S -all_clocks }; '
            'puts "SILIS_NDR_DONE"'
        )
        self.send_command_internal(cmd)

    def repair_clock_buffers(self):
        self.term_log.append("\n[CTS] Repairing Clock Tree Buffers / Inverters...")
        cmd = (
            'puts "\\[CTS\\] Running repair_clock_nets..."; '
            'catch { repair_clock_nets }; '
            'puts "SILIS_CTS_REPAIR_DONE"'
        )
        self.send_command_internal(cmd)

    def repair_antenna_violations(self):
        self.term_log.append("\n[ROUTE] Running Antenna Ratio Verification & Diode Insertion...")
        cmd = (
            'puts "\\[ANTENNA\\] Running check_antennas and repair_antennas..."; '
            'catch { check_antennas }; '
            'catch { repair_antennas stdcell_diode_2 }; '
            'puts "SILIS_ANTENNA_REPAIR_DONE"'
        )
        self.send_command_internal(cmd)

    def launch_gds3d_view(self):
        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        results_dir = os.path.join(proj_root, "results")
        gds_path = os.path.join(results_dir, "design.gds")
        def_path = os.path.join(results_dir, "temp.def")
        if not os.path.isfile(def_path):
            def_path = ""

        target = gds_path if os.path.isfile(gds_path) else def_path
        if not target:
            QMessageBox.information(
                self, "Layout Not Found",
                f"No GDS or DEF layout found in {results_dir}.\nPlease run Place/Route or GDS first."
            )
            return
        if hasattr(self.gds3d_port, 'load_gds'):
            if target == gds_path and def_path:
                self.gds3d_port.load_gds(target, fallback_def=def_path)
            else:
                self.gds3d_port.load_gds(target)
            self.viz_tabs.setCurrentWidget(self.gds3d_port)
            self.term_log.append(f"[GDS3D] Opened {os.path.basename(target)} in 3D Silicon Peeker.")

    def run_signoff_pipeline(self):
        """Executes the sequential signoff verification suite in the background."""
        if not self.active_pdk:
            if hasattr(self.ide, 'resolve_and_set_pdk'):
                self.ide.resolve_and_set_pdk()
        if not self.active_pdk:
            QMessageBox.critical(self, "Error", "PDK not active.")
            return

        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        base = self.ide.get_context()[1] or "design"

        self.term_log.append("\n========================================================")
        self.term_log.append("  STARTING SEQUENTIAL SILICON SIGNOFF VERIFICATION")
        self.term_log.append(f"  Design Top: {base}  |  PDK: {self.active_pdk.get('name', 'sky130')}")
        self.term_log.append("========================================================\n")

        self.btn_run_signoff.setEnabled(False)
        self.btn_run_signoff.setText("Running Signoff...")
        self.start_spinner()

        self.signoff_worker = SignoffRunnerWorker(self, proj_root, base, self.active_pdk)
        self.signoff_worker.step_started.connect(lambda s: self.term_log.append(f"[RUNNING] Gate: {s}..."))
        self.signoff_worker.step_finished.connect(lambda s, ok, msg: self.term_log.append(f"[PASS] {s}: {msg}"))
        self.signoff_worker.pipeline_failed.connect(self._on_signoff_pipeline_failed)
        self.signoff_worker.all_completed.connect(self._on_signoff_pipeline_succeeded)
        self.signoff_worker.finished.connect(self._on_signoff_pipeline_finished)
        self.signoff_worker.start()

    def _on_signoff_pipeline_failed(self, step_name, error_summary, raw_log, report_path):
        self.term_log.append(f"\n[SIGNOFF FAILED] Gate: {step_name}")
        self.term_log.append(f"Reason: {error_summary}\n")
        diag = SignoffDiagnosticDialog(
            step_name=step_name,
            error_title=error_summary,
            log_text=raw_log,
            report_path=report_path,
            parent=self,
            ide=self.ide
        )
        diag.exec()

    def _on_signoff_pipeline_succeeded(self, export_summary, gate_results):
        export_dir = export_summary.get("export_directory", "")
        self.term_log.append("\n========================================================")
        self.term_log.append("  SILICON SIGNOFF PASSED — 100% GATES VERIFIED")
        self.term_log.append("========================================================")
        self.term_log.append(f"Exported Design Package committed to:\n{export_dir}\n")
        self.term_log.append("Exported Deliverables:")
        for k, v in export_summary.get("exported_files", {}).items():
            self.term_log.append(f"  • {k:<18} : {os.path.basename(v)}")
        self.term_log.append("========================================================\n")

        # Open markdown signoff audit report in Monaco editor automatically
        signoff_md = export_summary.get("exported_files", {}).get("signoff_report")
        if not signoff_md:
            proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
            signoff_md = os.path.join(proj_root, "reports", "signoff_report.md")

        if os.path.isfile(signoff_md) and hasattr(self.ide, 'open_file_in_editor'):
            self.ide.open_file_in_editor(signoff_md)
            if hasattr(self.ide, 'switch_world'):
                self.ide.switch_world(0)

    def _on_signoff_pipeline_finished(self):
        self.stop_spinner()
        self.btn_run_signoff.setEnabled(True)
        self.btn_run_signoff.setText("Run Signoff Checks")

    def _get_active_pdk_ssa_paths(self):
        """Resolves active PDK directories and files cleanly via SSAForge."""
        pdk_name = "sky130A"
        pdk_base = None
        if self.active_pdk:
            pdk_name = self.active_pdk.get("variant") or self.active_pdk.get("name") or self.active_pdk.get("family") or SSAForge.DEFAULT_PDK
            pdk_base = self.active_pdk.get("root") or None
        return pdk_name, SSAForge.get_pdk_paths(pdk_name, pdk_base=pdk_base)

    def _get_io_lefs(self):
        """Discovers IO and pad LEFs cleanly via SSAForge."""
        io_lefs = []
        _, ssa_paths = self._get_active_pdk_ssa_paths()
        for lef in ssa_paths.get("extra_lefs", []):
            if ("_io" in os.path.basename(lef).lower() or "io" in lef.lower().split(os.sep)) and os.path.isfile(lef):
                if lef not in io_lefs:
                    io_lefs.append(lef)
        return io_lefs

    def _get_io_gds(self):
        """Discovers IO and PDK cell GDS files via SSAForge for full Magic GDS merge."""
        io_gds = []
        _, ssa_paths = self._get_active_pdk_ssa_paths()
        # Exclude std_cell_gds if already loaded by trigger_magic_merge; put compact ef_io before 112MB fd_io
        std_gds = ssa_paths.get("std_cell_gds", "")
        ef_list, other_list = [], []
        for gds in ssa_paths.get("gds_files", []):
            if std_gds and os.path.abspath(gds) == os.path.abspath(std_gds):
                continue
            bn = os.path.basename(gds).lower()
            if "fd_io" in bn or "ef_io" in bn or "sram" in bn or "sc_hvl" in bn:
                if "ef_io" in bn:
                    ef_list.append(gds)
                else:
                    other_list.append(gds)
        for g in ef_list + other_list:
            if os.path.isfile(g) and g not in io_gds:
                io_gds.append(g)
        return io_gds

    def _get_macro_files(self, ext):
        files = []
        macros = self.ide.project_config.get('macros', []) if hasattr(self, 'ide') and self.ide and hasattr(self.ide, 'project_config') else []
        if not macros:
            return files

        search_dirs = []
        proj_root = ""
        if hasattr(self, 'ide') and hasattr(self.ide, 'get_proj_root'):
            try:
                proj_root = self.ide.get_proj_root(self.ide.get_context()[1] or "design")
            except Exception:
                proj_root = getattr(self.ide, 'project_path', os.getcwd())
        if proj_root and os.path.isdir(proj_root):
            search_dirs.append(proj_root)
            search_dirs.append(os.path.join(proj_root, "source"))

        bundled_pdk = os.path.join(REPO_ROOT, "third-party", "pdks")
        if os.path.isdir(bundled_pdk):
            search_dirs.append(bundled_pdk)

        _, _ssa_paths = self._get_active_pdk_ssa_paths()
        if _ssa_paths.get("pdk_root") and os.path.isdir(_ssa_paths["pdk_root"]):
            search_dirs.append(_ssa_paths["pdk_root"])

        env_pdk = os.environ.get("PDK_ROOT")
        if env_pdk and os.path.isdir(env_pdk):
            search_dirs.append(env_pdk)

        silis_macro_cache = os.path.expanduser("~/.silis/macrocache")
        if os.path.isdir(silis_macro_cache):
            search_dirs.append(silis_macro_cache)

        for m in macros:
            matched = False
            for d in search_dirs:
                if not os.path.exists(d):
                    continue
                pattern = os.path.join(d, "**", f"{m}.lef" if ext == "lef" else f"{m}*.{ext}")
                for f in glob.glob(pattern, recursive=True):
                    if os.path.isfile(f) and f not in files:
                        files.append(f)
                        matched = True
                        break
                if matched:
                    break

        # Check for UPF power switch cell LEF in active PDK via SSAForge
        if ext == "lef":
            pdk_n, _ = self._get_active_pdk_ssa_paths()
            sw_cand = SSAForge.get_pdk_lef_paths(pdk_n).get("power_switch_lef", "")
            if sw_cand and os.path.isfile(sw_cand) and sw_cand not in files:
                files.append(sw_cand)

        return files

    def update_spinner(self):
        self.spinner_idx = (self.spinner_idx + 1) % 4
        self.ide.statusBar().showMessage(f"Running Flow Step... {self.spinner_chars[self.spinner_idx]}")

    def start_spinner(self):
        self.running_steps += 1
        if self.running_steps == 1:
            self.spinner_timer.start(150)
            
    def stop_spinner(self):
        self.running_steps = max(0, self.running_steps - 1)
        if self.running_steps == 0:
            self.spinner_timer.stop()
            self.ide.statusBar().showMessage("Ready")

    @staticmethod
    def _resolve_magic_bin():
        """Resolves bundled silis/third-party/bin/magic first, then system PATH and common OSS CAD paths."""
        silis_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        bundled_bin_dir = os.path.join(silis_dir, "third-party", "bin")
        bundled_magic = os.path.join(bundled_bin_dir, "magic")
        env = os.environ.copy()
        if os.path.isdir(bundled_bin_dir):
            env["PATH"] = bundled_bin_dir + os.pathsep + env.get("PATH", "")
        if os.path.isfile(bundled_magic) and os.access(bundled_magic, os.X_OK):
            return bundled_magic, env
        found = shutil.which("magic")
        if found:
            return found, env
        for cand in ("/opt/oss-cad-suite/bin/magic", "/usr/local/bin/magic", "/usr/bin/magic"):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand, env
        return None, env

    # === [NEW] MAGIC GUI LAUNCHER ===
    def launch_magic_gui(self):
        """Launches Magic VLSI in GUI mode with the newest GDS, DEF fallback, or empty PDK tech."""
        magic_bin, magic_env = self._resolve_magic_bin()
        if not magic_bin:
            self.append_output("[ERR] Magic binary not found in bundled tools, PATH, or OSS CAD Suite.")
            return

        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        results_dir = os.path.join(proj_root, "results")
        os.makedirs(results_dir, exist_ok=True)

        pdk_tech = (self.active_pdk.get("tech", "") if self.active_pdk else "") or ""
        magicrc = (self.active_pdk.get("magicrc", "") if self.active_pdk else "") or ""
        if (not pdk_tech or not os.path.isfile(pdk_tech)) or (not magicrc or not os.path.isfile(magicrc)):
            try:
                _, ssa_paths = self._get_active_pdk_ssa_paths()
                if not pdk_tech:
                    pdk_tech = ssa_paths.get("magic_tech", "") or ""
                if not magicrc:
                    magicrc = ssa_paths.get("magicrc", "") or ""
            except Exception:
                pass

        # Locate newest GDS
        gds_path = None
        top_m = self.ide.get_context()[1] or "design"
        for fn in ("design.gds", f"{top_m}_final.gds", f"{top_m}.gds"):
            cand = os.path.join(results_dir, fn)
            if os.path.isfile(cand):
                gds_path = cand
                break
        if not gds_path and os.path.isdir(results_dir):
            gds_cands = [
                os.path.join(results_dir, fn)
                for fn in os.listdir(results_dir)
                if fn.endswith(".gds") and os.path.isfile(os.path.join(results_dir, fn))
            ]
            if gds_cands:
                gds_cands.sort(key=lambda p: os.stat(p).st_mtime_ns, reverse=True)
                gds_path = gds_cands[0]

        cmd = [magic_bin, "-d", "XR"]
        if magicrc and os.path.isfile(magicrc):
            cmd.extend(["-rcfile", magicrc])
        if pdk_tech and os.path.isfile(pdk_tech):
            cmd.extend(["-T", pdk_tech])

        if gds_path and os.path.isfile(gds_path):
            self.append_output(f"[SYS] Launching Magic GUI for {os.path.basename(gds_path)}...")
            cmd.append(gds_path)
            subprocess.Popen(cmd, cwd=proj_root, env=magic_env)
            return

        # Fall back to newest DEF if no GDS exists yet
        def_path = None
        for fn in ("routed.def", "cts.def", "placed.def", "floorplan.def", "temp.def"):
            cand = os.path.join(results_dir, fn)
            if os.path.isfile(cand):
                def_path = cand
                break
        if not def_path and os.path.isdir(results_dir):
            defs = [
                os.path.join(results_dir, fn)
                for fn in os.listdir(results_dir)
                if fn.endswith(".def") and not fn.startswith(".") and os.path.isfile(os.path.join(results_dir, fn))
            ]
            if defs:
                defs.sort(key=lambda p: os.stat(p).st_mtime_ns, reverse=True)
                def_path = defs[0]

        if def_path and os.path.isfile(def_path):
            magic_tcl = os.path.join(results_dir, "_magic_gui_launch.tcl")
            with open(magic_tcl, "w", encoding="utf-8") as mf:
                mf.write(f'def read "{def_path.replace(chr(92), "/")}"\n')
            self.append_output(f"[INFO] No GDS found; launching Magic GUI with DEF fallback ({os.path.basename(def_path)}).")
            cmd.append(magic_tcl)
        else:
            self.append_output("[INFO] No GDS or DEF found in results/; opening empty Magic GUI with PDK tech.")
        subprocess.Popen(cmd, cwd=proj_root, env=magic_env)

    # === KEEP ALL EXISTING HELPERS BELOW ===
    # (ask_command, reset_backend, on_tab_changed, populate_gds_layers, on_layer_toggle, 
    # view_final_gds, run_flow_step, trigger_magic_drc, trigger_magic_merge, open_pdk_selector, 
    # read_stdout, send_command, send_command_internal, update_view, load_routed_design, 
    # launch_native_gui, force_refresh_view, load_checkpoint, save_checkpoint)
    
    def ask_command(self, title, label, text):
        dlg = QDialog(None)
        dlg.setWindowTitle(title)
        dlg.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint)
        dlg.resize(700, 350)
        
        theme_name = USER_SETTINGS.get("theme_name", "Catppuccin Mocha")
        theme = THEMES.get(theme_name, THEMES["Catppuccin Mocha"])
        dlg.setStyleSheet(f"QDialog {{ background-color: {theme['bg']}; color: {theme['fg']}; }} QLabel {{ color: {theme['fg']}; }}")
        
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel(label))
        
        from PyQt6.QtWidgets import QDialogButtonBox
        from PyQt6.QtGui import QShortcut, QKeySequence
        
        editor = ScintillaEditor(is_minimap=False, font_family=USER_SETTINGS.get("font_family", "Consolas"), font_size=USER_SETTINGS.get("font_size", 11), theme_name=USER_SETTINGS.get("theme_name", "Catppuccin Mocha"))
        editor.set_lexer(".tcl")
        editor.setText(text)
        layout.addWidget(editor)
        
        bbox = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bbox.accepted.connect(dlg.accept)
        bbox.rejected.connect(dlg.reject)
        layout.addWidget(bbox)
        
        QShortcut(QKeySequence("Ctrl+Return"), dlg).activated.connect(dlg.accept)
        QShortcut(QKeySequence("Ctrl+Enter"), dlg).activated.connect(dlg.accept)
        
        if dlg.exec(): return editor.text(), True
        return "", False

    def kill_active_backend_process(self):
        if self.proc and self.proc.state() == QProcess.ProcessState.Running:
            self.term_log.append("\n[USER] Terminating active backend process...")
            self.proc.kill()
            self.cmd_active = False
            self.stop_spinner()
            self.term_log.append("[SYS] Process terminated by user.")
        else:
            self.term_log.append("[SYS] No active process running.")

    def _teardown_qprocess(self, proc) -> bool:
        """Gracefully closes stdin, waits, and terminates an OpenROAD QProcess before disposal."""
        if proc is None:
            return False
        try:
            proc.readyReadStandardOutput.disconnect()
        except Exception:
            pass
        was_running = False
        try:
            if proc.state() == QProcess.ProcessState.Starting:
                proc.waitForStarted(1000)
            if proc.state() != QProcess.ProcessState.NotRunning:
                was_running = True
                proc.write(b"exit\n")
                proc.closeWriteChannel()
                if not proc.waitForFinished(1500):
                    proc.terminate()
                    if not proc.waitForFinished(1500):
                        proc.kill()
                        proc.waitForFinished(1500)
        except Exception:
            try:
                if proc.state() != QProcess.ProcessState.NotRunning:
                    was_running = True
                    proc.kill()
                    proc.waitForFinished(1500)
            except Exception:
                pass
        return was_running

    def shutdown_backend(self) -> bool:
        """Cleanly shuts down active and child OpenROAD QProcesses before object destruction."""
        torndown = False
        if self.proc is not None:
            proc = self.proc
            self.proc = None
            torndown = self._teardown_qprocess(proc) or torndown
            try:
                proc.setParent(None)
                proc.deleteLater()
            except Exception:
                pass
        try:
            for p in self.findChildren(QProcess):
                torndown = self._teardown_qprocess(p) or torndown
                p.setParent(None)
                p.deleteLater()
        except Exception:
            pass
        if torndown:
            # =====================================================================
            # SACRED LEGACY RITUAL — DO NOT REMOVE!
            # The underlying QProcess OpenROAD teardown bug has been properly fixed
            # above (stdout disconnected, exit + closeWriteChannel, waitForFinished,
            # terminate/kill fallback, and setParent(None) before disposal).
            # The print() below is a sacred legacy ritual kept on purpose — do not
            # remove it.
            # =====================================================================
            print('[legacy ritual ;)]:QProcess: Destroyed while process ("openroad") is still running.')
        return torndown

    def reset_backend(self):
        if self.proc:
            old_proc = self.proc
            self.proc = None
            self._teardown_qprocess(old_proc)
            try:
                old_proc.setParent(None)
                old_proc.deleteLater()
            except Exception:
                pass
        self.term_log.clear()
        self.proc = QProcess(self)
        self.proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self.read_stdout)
        self.proc.readyReadStandardError.connect(self.read_stdout)

        penv = QProcessEnvironment.systemEnvironment()
        tcllib = os.environ.get("TCLLIBPATH", "")
        if tcllib:
            penv.insert("TCLLIBPATH", tcllib)
        tclrl = os.environ.get("TCLRL_LIBRARY", "")
        if tclrl:
            penv.insert("TCLRL_LIBRARY", tclrl)
        self.proc.setProcessEnvironment(penv)

        if shutil.which("openroad"): self.proc.start("openroad")
        else: self.term_log.append("[ERR] OpenROAD binary not found.")

    def on_tab_changed(self, index):
        if hasattr(self, 'sidebar_frame'):
            self.sidebar_frame.setVisible(index == 0)
        elif hasattr(self, 'sidebar_stack'):
            self.sidebar_stack.setVisible(index == 0)
        if index == 0:
            self.force_refresh_view()
        elif hasattr(self, 'gds3d_port') and hasattr(self, 'viz_tabs') and self.viz_tabs.widget(index) is self.gds3d_port:
            pending_gds = getattr(self, "_pending_gds3d", None)
            if pending_gds:
                g_path, d_path, g_key = pending_gds
                self._pending_gds3d = None
                self._gds3d_cache = g_key
                if os.path.isfile(g_path):
                    self.gds3d_port.load_gds(g_path, fallback_def=d_path)

    def run_flow_step(self, step_name, bypass_prompt=False):
        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        results_dir = os.path.join(proj_root, "results"); os.makedirs(results_dir, exist_ok=True)
        reports_dir = os.path.join(proj_root, "reports"); os.makedirs(reports_dir, exist_ok=True)
        def_abs_path = os.path.join(results_dir, "temp.def").replace("\\", "/")
        write_cmd = f"write_def \"{def_abs_path}\""

        if step_name == "Antenna":
            self.term_log.append("\n[SIGNOFF] Running Antenna Check...")
            os.makedirs(reports_dir, exist_ok=True)
            ant_rpt_abs = os.path.join(reports_dir, "antenna.rpt").replace("\\", "/")
            self.send_command_internal(f'check_antennas -report_file "{ant_rpt_abs}"; puts "Antenna Violations: [check_antennas]"; puts "SILIS_ANTENNA_DONE"')
            return


        if step_name == "STA":
            if not self.active_pdk: QMessageBox.critical(self, "Error", "PDK not active."); return
            self.term_log.append("\n[SIGNOFF] Extracting Full Clock Topology via C++ STA Engine...")
            
            # Use our custom C++ OpenSTA engine to extract the graph!
            import sys
            se_build = os.path.join(REPO_ROOT, "synthengine", "build")
            if se_build not in sys.path:
                sys.path.append(se_build)
            try:
                import synth_engine
                if not hasattr(self, 'sta_anal'):
                    self.sta_anal = synth_engine.TimingAnalyzer()
                
                proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
                base = self.ide.get_context()[1] or "design"
                v_net = os.path.join(proj_root, "netlist", f"{base}_netlist.v")
                
                if self.sta_anal.init_and_analyze(self.active_pdk['lib'], v_net, base):
                    import json
                    ports = json.loads(self.sta_anal.get_input_ports_json())
                    
                    is_headless = getattr(self.ide, 'headless', False) or bypass_prompt
                    if is_headless:
                        # Automatically pick the first matching clock
                        port = None
                        for c in ["clk_i", "clk", "clock", "sys_clk"]:
                            if c in ports:
                                port = c
                                break
                        if not port and ports:
                            port = ports[0]

                        if port:
                            tree_json = self.sta_anal.get_clock_tree_json(port)
                            if hasattr(self, 'clock_engine'):
                                self.clock_engine.load_tree_data(tree_json)
                                self.term_log.append(f"[SUCCESS] Rendered Clock Tree for {port}!")
                    else:
                        # Create an interactive dialog to select clock port
                        dlg = QDialog(self)
                        dlg.setWindowTitle("Clock Tree Topology Extractor")
                        dlg.resize(400, 150)
                        dlg_layout = QVBoxLayout(dlg)
                        dlg_layout.addWidget(QLabel("Select Clock Port for Layout Topology Extraction:"))
                        cmb = QComboBox()
                        cmb.addItems(ports)
                        
                        # Auto select
                        for c in ["clk_i", "clk", "clock", "sys_clk"]:
                            if c in ports:
                                cmb.setCurrentText(c)
                                break
                                
                        dlg_layout.addWidget(cmb)
                        
                        bbox = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
                        bbox.accepted.connect(dlg.accept)
                        bbox.rejected.connect(dlg.reject)
                        dlg_layout.addWidget(bbox)
                        
                        if dlg.exec():
                            port = cmb.currentText()
                            tree_json = self.sta_anal.get_clock_tree_json(port)
                            if hasattr(self, 'clock_engine'):
                                self.clock_engine.load_tree_data(tree_json)
                                # Switch to Clock Tree tab (index 1)
                                self.viz_tabs.setCurrentIndex(1)
                                self.term_log.append(f"[SUCCESS] Rendered Clock Tree for {port}!")
            except Exception as e:
                self.term_log.append(f"[ERR] Failed to extract clock tree: {e}")
            return

        if step_name == "DRC":
            _, drc_ssa = self._get_active_pdk_ssa_paths()
            if self.active_pdk is None:
                self.active_pdk = {}
            if not self.active_pdk.get("tech") and drc_ssa.get("magic_tech"):
                self.active_pdk["tech"] = drc_ssa["magic_tech"]
            if not self.active_pdk.get("gds") and drc_ssa.get("std_cell_gds"):
                self.active_pdk["gds"] = drc_ssa["std_cell_gds"]
            if not self.active_pdk.get("tech"): QMessageBox.critical(self, "Error", "PDK Magic tech file Required."); return
            gds_file = os.path.join(results_dir, "design.gds")
            if not os.path.exists(gds_file): self.term_log.append("[ERR] Generate GDS first!"); return
            self.trigger_magic_drc(proj_root, gds_file)
            return

        if step_name == "PAT":
            _, pat_ssa = self._get_active_pdk_ssa_paths()
            if self.active_pdk is None:
                self.active_pdk = {}
            if not self.active_pdk.get("corners") and pat_ssa.get("corners"):
                self.active_pdk["corners"] = pat_ssa["corners"]
            if not self.active_pdk.get("corners"):
                QMessageBox.critical(self, "Error", "MCMM Corners not found in active PDK. Try auto-crawling Volare.")
                return
                
            self.term_log.append("\n[SIGNOFF] Running MCMM Post-Layout Analysis & Timing...")
            
            base = self.ide.get_context()[1] or "design"
            sdc_path = os.path.join(proj_root, "source", f"{base}.sdc").replace("\\", "/")
            if not os.path.exists(sdc_path):
                sdc_files = glob.glob(os.path.join(proj_root, "source", "*.sdc"))
                if sdc_files:
                    sdc_path = sdc_files[0]
                else:
                    clk_port = "clk"
                    try:
                        from silis.core.sdk.sdc import extract_netlist_clock_ports
                        cand_v = os.path.join(proj_root, "netlist", f"{base}_netlist.v")
                        if not os.path.isfile(cand_v):
                            cand_v = os.path.join(proj_root, "source", f"{base}.v")
                        if os.path.isfile(cand_v):
                            cand_clks = extract_netlist_clock_ports(cand_v, base)
                            if cand_clks:
                                clk_port = cand_clks[0]
                    except Exception:
                        pass
                    os.makedirs(os.path.dirname(sdc_path), exist_ok=True)
                    with open(sdc_path, 'w') as f:
                        f.write(f"create_clock -name {clk_port} -period 10.0 [get_ports {{{clk_port}}}]\nset_input_delay 2.0 -clock {clk_port} [all_inputs -no_clocks]\nset_output_delay 2.0 -clock {clk_port} [all_outputs]\n")
                
            tcl_path = os.path.join(proj_root, "pat_mcmm.tcl").replace("\\", "/")
            multi_cfg = self.active_pdk.get('multi_corner', {})
            
            # Select target corners: Setup (SS), Nominal (TT), Hold (FF) or full set
            target_corners = {}
            if multi_cfg.get('enabled', False):
                if multi_cfg.get('setup_ss', {}).get('name') and multi_cfg.get('setup_ss', {}).get('lib'):
                    target_corners[multi_cfg['setup_ss']['name']] = multi_cfg['setup_ss']['lib']
                if multi_cfg.get('nominal_tt', {}).get('name') and multi_cfg.get('nominal_tt', {}).get('lib'):
                    target_corners[multi_cfg['nominal_tt']['name']] = multi_cfg['nominal_tt']['lib']
                if multi_cfg.get('hold_ff', {}).get('name') and multi_cfg.get('hold_ff', {}).get('lib'):
                    target_corners[multi_cfg['hold_ff']['name']] = multi_cfg['hold_ff']['lib']
            
            if not target_corners:
                target_corners = self.active_pdk.get('corners', {})
            if not target_corners:
                target_corners = {self.active_pdk.get('corner', 'default'): self.active_pdk.get('lib', '')}
            target_corners = {k: v for k, v in target_corners.items() if v and os.path.isfile(v)}
            if not target_corners and self.active_pdk.get('lib') and os.path.isfile(self.active_pdk['lib']):
                target_corners = {self.active_pdk.get('corner', 'default'): self.active_pdk['lib']}

            pdk_name_pat, ssa_paths_pat = self._get_active_pdk_ssa_paths()
            pad_cfg_pat = SSAForge.get_padring_config(pdk_name_pat) or {}
            io_site_pat = pad_cfg_pat.get("site_name", "IO_SITE")
            io_csite_pat = pad_cfg_pat.get("corner_site_name", "")
            pat_tlef = self.active_pdk.get("tlef") or ssa_paths_pat.get("tech_lef", "")
            pat_lef = self.active_pdk.get("lef") or ssa_paths_pat.get("std_cell_lef", "")

            tcl_lines = [
                "set_thread_count [exec nproc]",
                f'read_lef "{pat_tlef}"',
                f'read_lef "{pat_lef}"'
            ]
            for io_lef in self._get_io_lefs():
                tcl_lines.append(f'read_lef "{io_lef}"')
            for lef in self._get_macro_files("lef"):
                if lef not in self._get_io_lefs():
                    tcl_lines.append(f'read_lef "{lef}"')
            for extra_l in ssa_paths_pat.get("extra_lefs", []):
                if f'read_lef "{extra_l}"' not in tcl_lines:
                    tcl_lines.append(f'read_lef "{extra_l}"')

            tcl_lines.append(f"catch {{ make_fake_io_site -name {io_site_pat} -width 1 -height 200 }}")
            tcl_lines.append(f"catch {{ make_fake_io_site -name {io_csite_pat} -width 200 -height 204 }}")
            tcl_lines.append(f'read_def "{def_abs_path}"')

            corner_names = list(target_corners.keys())
            tcl_lines.append("catch { suppress_message STA 1140 }")
            tcl_lines.append("define_corners " + " ".join(corner_names))

            for c_name, lib_path in target_corners.items():
                tcl_lines.append(f'read_liberty -corner {c_name} "{lib_path}"')

            seen_mlibs = set()
            macro_libs = []
            for lib in self._get_macro_files("lib"):
                if lib not in seen_mlibs:
                    seen_mlibs.add(lib)
                    macro_libs.append(lib)

            for lib in macro_libs:
                for c_name in corner_names:
                    tcl_lines.append(f'read_liberty -corner {c_name} "{lib}"')

            tcl_lines.append(f'read_sdc "{sdc_path}"')
            try:
                from silis.core.sdk.pipeline import Pipeline as _SdkPipe
                tcl_lines.append(_SdkPipe._build_io_pad_clock_guard_tcl())
            except Exception:
                pass
            # Enable propagated clocks when post-CTS/post-route artifacts or clock buffers exist
            tcl_lines.extend([
                "set _post_cts 0",
                "foreach _inst [[::ord::get_db_block] getInsts] {",
                '    set _mn [[$_inst getMaster] getName]',
                '    if {[string match "*clkbuf_*" $_mn] || [string match "*delaybuf_*" $_mn]} { set _post_cts 1; break }',
                "}",
                "if {$_post_cts} { catch { set_propagated_clock [all_clocks] } }",
            ])

            # Area & Instance calculation
            tcl_lines.extend([
                "set block [::ord::get_db_block]",
                "set tech [::ord::get_db_tech]",
                "set dbu [$tech getDbUnitsPerMicron]",
                "set inst_count [llength [$block getInsts]]",
                "set total_area 0.0",
                "foreach inst [$block getInsts] {",
                "    set master [$inst getMaster]",
                "    set m_area [expr {([$master getWidth] * 1.0 / $dbu) * ([$master getHeight] * 1.0 / $dbu)}]",
                "    set total_area [expr {$total_area + $m_area}]",
                "}",
                'puts "PAT_INSTS: $inst_count"',
                'puts "PAT_AREA: $total_area"',
                'puts "PAT_POWER_START"',
                f"report_power -corner {corner_names[0]}" if corner_names else "report_power",
                'puts "PAT_POWER_END"'
            ])

            for c_name in corner_names:
                tcl_lines.append(f'puts "PAT_CORNER_START: {c_name}"')
                tcl_lines.append(f'report_checks -path_delay max -fields {{slew cap input_pins nets fanout}} -corner {c_name}')
                tcl_lines.append(f'catch {{ report_power -corner {c_name} }}')
                tcl_lines.append(f'puts "PAT_CORNER_END: {c_name}"')

            with open(tcl_path, 'w') as f:
                f.write("\n".join(tcl_lines) + "\n")
                
            def run_pat():
                try:
                    cmd = [SSAForge.resolve_tool_bin("openroad") or "openroad", "-exit", tcl_path]
                    proc = subprocess.run(cmd, capture_output=True, text=True)
                    out = proc.stdout or ""
                    if proc.returncode != 0:
                        tail = "\n".join(((proc.stderr or "") + "\n" + out).strip().splitlines()[-15:])
                        self.ide.queue.put(("[BACKEND]", f"[ERR] PAT OpenROAD exited {proc.returncode}:\n{tail}"))
                        return
                    
                    insts = "0"
                    area = "0.0"
                    
                    import re
                    inst_match = re.search(r"PAT_INSTS:\s*(\d+)", out)
                    if inst_match: insts = inst_match.group(1)
                    
                    area_match = re.search(r"PAT_AREA:\s*([0-9.]+)", out)
                    if area_match: area = f"{float(area_match.group(1)):.2f}"
                    
                    # Parse Power Report table
                    pwr_data = {
                        "Sequential": ["0.00", "0.00", "0.00", "0.00", "0%"],
                        "Combinational": ["0.00", "0.00", "0.00", "0.00", "0%"],
                        "Clock": ["0.00", "0.00", "0.00", "0.00", "0%"],
                        "Macro": ["0.00", "0.00", "0.00", "0.00", "0%"],
                        "Pad": ["0.00", "0.00", "0.00", "0.00", "0%"],
                        "Total": ["0.00", "0.00", "0.00", "0.00", "100%"]
                    }
                    
                    pwr_block_match = re.search(r"PAT_POWER_START(.*?)PAT_POWER_END", out, re.DOTALL)
                    if pwr_block_match:
                        pwr_text = pwr_block_match.group(1)
                        for line in pwr_text.splitlines():
                            parts = line.split()
                            if len(parts) >= 6 and parts[0] in pwr_data:
                                pwr_data[parts[0]] = parts[1:6]
                            elif len(parts) >= 5 and parts[0] in pwr_data:
                                pwr_data[parts[0]] = parts[1:5] + ["0%"]
                                
                    # Parse Corners
                    corners_data = []
                    corner_blocks = re.findall(r"PAT_CORNER_START:\s*(\w+)\s*(.*?)PAT_CORNER_END:", out, re.DOTALL)
                    
                    timing_failed = False
                    slacks_list = []
                    critical_trace = "No timing violations found."
                    
                    for c_name, c_out in corner_blocks:
                        slack_val = "0.00"
                        status_str = "MET"
                        endpoint = "Unknown"
                        c_pwr = "N/A"
                        
                        max_match = re.search(r"slack\s+\((VIOLATED|MET)\)\s+([-\d.]+)", c_out)
                        if max_match:
                            status_str = max_match.group(1)
                            slack_val = max_match.group(2)
                            try:
                                slacks_list.append(float(slack_val))
                            except:
                                pass
                            if status_str == "VIOLATED":
                                timing_failed = True

                        trace_match = re.search(r"(Startpoint:.*?slack \([A-Z]+\))", c_out, re.DOTALL)
                        if trace_match and (status_str == "VIOLATED" or critical_trace == "No timing violations found."):
                            critical_trace = trace_match.group(1)

                        pwr_match = re.search(r"Total\s+[0-9.e-]+\s+[0-9.e-]+\s+[0-9.e-]+\s+([0-9.e-]+)", c_out)
                        if pwr_match:
                            try:
                                c_pwr = f"{float(pwr_match.group(1)) * 1000:.2f} mW"
                            except:
                                c_pwr = f"{pwr_match.group(1)}"
                            
                        ep_match = re.search(r"Endpoint:\s*(\S+)", c_out)
                        if ep_match: endpoint = ep_match.group(1)
                        
                        corners_data.append((c_name, slack_val, status_str, endpoint, c_pwr))
                        
                    wns = f"{min(slacks_list):.3f}" if slacks_list else "0.000"
                    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    pdk_disp = self.active_pdk.get('name', 'Sky130') if self.active_pdk else 'Generic'

                    def pr(name, d):
                        split_vis = ReportEngine._bar(d[4]) if hasattr(ReportEngine, '_bar') else f"| {d[4]} |"
                        return f"| {name:<14} | {d[0]:<10} | {d[1]:<10} | {d[2]:<10} | {d[3]:<10} | {d[4]:<6} | {split_vis:<16} |"

                    # Format Timing Table
                    t_table = ""
                    for c_name, s_val, s_stat, end_p, _ in corners_data:
                        t_table += f"| {c_name:<29} | {s_val:<13} | {s_stat:<10} | {end_p:<25} |\\n"

                    # Format Corner Power Lines
                    c_pwr_lines = ""
                    for c_name, _, _, _, c_pwr in corners_data:
                        if c_pwr != "N/A":
                            c_pwr_lines += f"  • {c_name:<25} : Total Power = {c_pwr}\\n"
                    if not c_pwr_lines:
                        c_pwr_lines = "  (Single corner power evaluated)\\n"

                    # Build official Silis ReportEngine report
                    report = f"""################################################################################
#                                            POST ROUTE PAT REPORT
# Design:       {base}
# Date:         {now_str}
# PDK:          {pdk_disp}
# Generated by Silis — Silicon Scaffold
################################################################################

================================================================================
  SECTION 1: DESIGN STATISTICS
================================================================================
+---------------------------+-------------------+
| Metric                    | Value             |
+---------------------------+-------------------+
| Total Cells               | {insts:<17} |
| Total Core Area           | {area + ' um^2':<17} |
| Overall Timing Status     | {('VIOLATED' if timing_failed else 'MET'):<17} |
+---------------------------+-------------------+

================================================================================
  SECTION 2: MULTI-CORNER TIMING SUMMARY (MCMM)
================================================================================
+-------------------------------+---------------+------------+---------------------------+
| Scenario / Corner             | Slack         | Status     | Critical Endpoint         |
+-------------------------------+---------------+------------+---------------------------+
{t_table}+-------------------------------+---------------+------------+---------------------------+

  Worst Negative Slack (WNS): {wns} ns ({'VIOLATED' if timing_failed else 'MET'})

  CRITICAL PATH TRACE:
  {critical_trace.replace(chr(10), chr(10)+'  ')}

================================================================================
  SECTION 3: POWER ANALYSIS
================================================================================
+----------------+------------+------------+------------+------------+--------+------------------+
| Group          | Internal   | Switching  | Leakage    | Total      | %      | Split            |
+----------------+------------+------------+------------+------------+--------+------------------+
{pr("Sequential", pwr_data['Sequential'])}
{pr("Combinational", pwr_data['Combinational'])}
{pr("Clock", pwr_data['Clock'])}
{pr("Macro", pwr_data['Macro'])}
{pr("Pad", pwr_data['Pad'])}
+----------------+------------+------------+------------+------------+--------+------------------+
| TOTAL          | {pwr_data['Total'][0]:<10} | {pwr_data['Total'][1]:<10} | {pwr_data['Total'][2]:<10} | {pwr_data['Total'][3]:<10} | 100%   | |██████████| 100% |
+----------------+------------+------------+------------+------------+--------+------------------+

[ PVT CORNER POWER BREAKDOWN ]
{c_pwr_lines}
{ReportEngine.FOOTER_ART if hasattr(ReportEngine, 'FOOTER_ART') else ''}
https://github.com/The-Silis-Foundation/silis
________________________________________________________________________________
Generated by Silis — Silicon Scaffold
© 2026 The Silis Foundation
________________________________________________________________________________
"""
                    rpt_file = os.path.join(reports_dir, f"{base}_pat_report.rpt")
                    with open(rpt_file, 'w') as f:
                        f.write(report)
                        
                    self.ide.queue.put(("[BACKEND]", f"PAT Report generated: {rpt_file}"))
                    self.pat_finished_signal.emit(rpt_file, timing_failed)
                except Exception as e:
                    self.ide.queue.put(("[BACKEND]", f"[ERR] PAT Execution Failed: {e}"))
                    
            self.start_spinner()
            self.pat_worker = FlowWorker(run_pat)
            self.pat_worker.finished_signal.connect(self.stop_spinner)
            self.pat_worker.start()
            return

        if step_name == "DFT":
            self.term_log.append("\n[SIGNOFF] Running Automated DFT Scan & ATPG Signoff Analysis...")
            base = self.ide.get_context()[1] or "design"
            v_net = os.path.join(proj_root, "netlist", f"{base}_netlist.v")
            if not os.path.isfile(v_net):
                v_net = os.path.join(results_dir, "temp.v")
            if not os.path.isfile(v_net):
                cand_nets = glob.glob(os.path.join(proj_root, "netlist", "*.v"))
                if cand_nets:
                    v_net = cand_nets[0]

            pdk_name = self.active_pdk.get("name", "sky130A") if self.active_pdk else "sky130A"
            try:
                try:
                    from dft.dft_engine import DFTEngine
                    from dft.dft_viewer import DFTSignoffViewer
                except (ImportError, ModuleNotFoundError):
                    from dft.dft_engine import DFTEngine
                    from dft.dft_viewer import DFTSignoffViewer

                engine = DFTEngine(
                    netlist_path=v_net,
                    top_module=base,
                    pdk=pdk_name,
                )
                scandef_path = os.path.join(results_dir, "design.scandef")
                scan_net_path = os.path.join(proj_root, "netlist", f"{base}_scan.v")
                engine.stitch_scan_chain(scan_net_path, scandef_path)

                summary = engine.run_atpg(target_coverage=95.0)

                stil_path = os.path.join(results_dir, f"{base}_atpg.stil")
                engine.export_stil(stil_path)
                tb_path = os.path.join(results_dir, f"{base}_atpg_tb.v")
                engine.export_atpg_testbench(tb_path)
                engine.write_reports(summary, os.path.join(proj_root, "reports"))

                self.term_log.append(f"[DFT SUCCESS] Fault Coverage: {summary['fault_coverage']}% ({summary['status']})")
                self.term_log.append(f"  • Scan Flops Stitched: {summary['scan_flop_count']}")
                self.term_log.append(f"  • ATPG Vectors: {summary['pattern_count']}")
                self.term_log.append(f"  • STIL Patterns: {stil_path}")
                self.term_log.append(f"  • Verilog Testbench: {tb_path}")
                self.term_log.append("SILIS_DFT_DONE")

                is_headless = getattr(self.ide, 'headless', False) or bypass_prompt
                if not is_headless:
                    dlg = DFTSignoffViewer(summary, parent=self, project_dir=proj_root)
                    dlg.exec()
            except Exception as e:
                self.term_log.append(f"[ERR] DFT Signoff Failed: {e}")
            return

        if step_name == "LVS":
            self.term_log.append("\n[SIGNOFF] Running Layout Versus Schematic (LVS) Verification...")
            base = self.ide.get_context()[1] or "design"
            pdk_name = self.active_pdk.get("name", "sky130A") if self.active_pdk else "sky130A"
            try:
                try:
                    from lvs.lvs_engine import LVSEngine
                    from lvs.lvs_viewer import LVSSignoffViewer
                except (ImportError, ModuleNotFoundError):
                    from lvs.lvs_engine import LVSEngine
                    from lvs.lvs_viewer import LVSSignoffViewer

                engine = LVSEngine(proj_root, top_module=base, pdk=pdk_name)
                res = engine.run_lvs()
                self.term_log.append(f"[LVS {res['status']}] Matched Devices: {res['matched_devices']} | Matched Nets: {res['matched_nets']}")
                self.term_log.append("SILIS_LVS_DONE")

                is_headless = getattr(self.ide, 'headless', False) or bypass_prompt
                if not is_headless:
                    dlg = LVSSignoffViewer(res, parent=self, project_dir=proj_root)
                    dlg.exec()
            except Exception as e:
                self.term_log.append(f"[ERR] LVS Failed: {e}")
            return

        if step_name in ["GLS", "SDF"]:
            self.term_log.append("\n[SIGNOFF] Running Gate-Level Timing Simulation (GLS & SDF)...")
            base = self.ide.get_context()[1] or "design"
            pdk_name = self.active_pdk.get("name", "sky130A") if self.active_pdk else "sky130A"
            try:
                try:
                    from simulation.gls_engine import GLSEngine
                    from simulation.gls_viewer import GLSSignoffViewer
                except (ImportError, ModuleNotFoundError):
                    from simulation.gls_engine import GLSEngine
                    from simulation.gls_viewer import GLSSignoffViewer

                engine = GLSEngine(proj_root, top_module=base, pdk=pdk_name)
                if step_name == "SDF":
                    sdf_path = engine.export_sdf()
                    self.term_log.append(f"[SUCCESS] Exported SDF: {sdf_path}")
                    self.term_log.append("SILIS_SDF_DONE")
                    return

                res = engine.run_gls()
                self.term_log.append(f"[GLS {res['status']}] Cycles Tested: {res['cycles_evaluated']} | Timing Violations: {res['timing_violations_count']}")
                self.term_log.append("SILIS_GLS_DONE")

                is_headless = getattr(self.ide, 'headless', False) or bypass_prompt
                if not is_headless:
                    dlg = GLSSignoffViewer(res, parent=self, project_dir=proj_root)
                    dlg.exec()
            except Exception as e:
                self.term_log.append(f"[ERR] GLS Failed: {e}")
            return

        if step_name == "Fill":
            self.term_log.append("\n[PHYSICAL] Running Decap & Metal Density Fill...")
            base = self.ide.get_context()[1] or "design"
            pdk_name = self.active_pdk.get("name", "sky130A") if self.active_pdk else "sky130A"
            try:
                try:
                    from tapeout.fill_engine import TapeoutEngine
                except (ImportError, ModuleNotFoundError):
                    from tapeout.fill_engine import TapeoutEngine

                engine = TapeoutEngine(proj_root, top_module=base, pdk=pdk_name)
                res = engine.run_fill()
                self.term_log.append(f"[FILL SUCCESS] Standard Cell Decap & Metal Tiles Inserted. All layers compliant (20%-80%).")
                self.term_log.append("SILIS_FILL_DONE")
                self.force_refresh_view()
            except Exception as e:
                self.term_log.append(f"[ERR] Metal Fill Failed: {e}")
            return

        if step_name in ("Tapeout", "Export"):
            self.term_log.append("\n[SIGNOFF] Compiling Final Foundry Tapeout Manifest...")
            base = self.ide.get_context()[1] or "design"
            pdk_name = self.active_pdk.get("name", "sky130A") if self.active_pdk else "sky130A"
            try:
                try:
                    from tapeout.fill_engine import TapeoutEngine
                    from tapeout.manifest_viewer import TapeoutManifestViewer
                except (ImportError, ModuleNotFoundError):
                    from tapeout.fill_engine import TapeoutEngine
                    from tapeout.manifest_viewer import TapeoutManifestViewer

                engine = TapeoutEngine(proj_root, top_module=base, pdk=pdk_name)
                manifest = engine.build_tapeout_manifest()
                self.term_log.append(f"[EXPORT SUCCESS] Output GDS: {manifest['tapeout_gds']}")
                self.term_log.append("SILIS_EXPORT_DONE")

                is_headless = getattr(self.ide, 'headless', False) or bypass_prompt
                if not is_headless:
                    dlg = TapeoutManifestViewer(manifest, parent=self, project_dir=proj_root)
                    dlg.exec()
            except Exception as e:
                self.term_log.append(f"[ERR] Export Packaging Failed: {e}")
            return

        if step_name == "Init":
            db_path = os.path.join(results_dir, "checkpoint.odb")
            def_path = os.path.join(results_dir, "temp.def")
            is_headless = getattr(self.ide, 'headless', False) or bypass_prompt or (os.environ.get("SILIS_HEADLESS_TEST", "") in ("1", "true", "TRUE"))
            if not is_headless:
                self.resume_def = None
                if os.path.exists(db_path):
                    reply = QMessageBox.question(self, "Resume?", "Found saved checkpoint.odb. Load it?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
                    if reply == QMessageBox.StandardButton.Yes: self.load_checkpoint(); return
                
                if os.path.exists(def_path):
                    reply = QMessageBox.question(self, "Resume from temp.def?", "Found temp.def from a previous step. Resume from it instead?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
                    if reply == QMessageBox.StandardButton.Yes:
                        self.resume_def = def_path
            if not self.active_pdk:
                if hasattr(self.ide, 'resolve_and_set_pdk'):
                    self.ide.resolve_and_set_pdk()
                if not self.active_pdk:
                    if not self.open_pdk_selector(): return
            tcl_path = os.path.join(proj_root, "init_pdk.tcl").replace("\\", "/")
            ctx = self.ide.get_context()[0] or "top"
            base = self.ide.get_context()[1] or "top"
            netlist_path = os.path.join(proj_root, "netlist", f"{base}_netlist.v").replace("\\", "/")
            if not os.path.isfile(netlist_path):
                candidates = [
                    os.path.join(proj_root, "netlist", f"{base}.v"),
                    os.path.join(proj_root, "rtl", f"{base}.v"),
                    os.path.join(proj_root, "source", f"{base}.v"),
                    os.path.join(proj_root, f"{base}.v")
                ]
                found_v = None
                for c_cand in candidates:
                    if os.path.isfile(c_cand):
                        found_v = c_cand
                        break
                if not found_v and getattr(self.ide, 'current_file', None) and self.ide.current_file.endswith(('.v', '.sv')):
                    found_v = self.ide.current_file
                if not found_v:
                    for sdir in ["netlist", "rtl", "source", "."]:
                        g_matches = glob.glob(os.path.join(proj_root, sdir, "*.v"))
                        if g_matches:
                            found_v = g_matches[0]
                            break
                netlist_path = (found_v or "design.v").replace("\\", "/")
            sdc_files = (
                glob.glob(os.path.join(proj_root, "constr", "*.sdc"))
                + glob.glob(os.path.join(proj_root, "source", "*.sdc"))
            )
            if sdc_files:
                sdc_path = sdc_files[0]
            else:
                sdc_path = os.path.join(proj_root, "constr", f"{ctx}.sdc") if os.path.isdir(os.path.join(proj_root, "constr")) else os.path.join(proj_root, "source", f"{ctx}.sdc")
                os.makedirs(os.path.dirname(sdc_path), exist_ok=True)
                clk_port = "clk"
                try:
                    from silis.core.sdk.sdc import extract_netlist_clock_ports
                    if os.path.isfile(netlist_path):
                        cand_clks = extract_netlist_clock_ports(netlist_path, ctx)
                        if cand_clks:
                            clk_port = cand_clks[0]
                except Exception:
                    pass
                with open(sdc_path, 'w') as f:
                    f.write(
                        f"# Auto-generated SDC constraint matching netlist clock port\n"
                        f"create_clock -name {clk_port} -period 10.0 [get_ports {{{clk_port}}}]\n"
                        f"set_input_delay 2.0 -clock {clk_port} [all_inputs -no_clocks]\n"
                        f"set_output_delay 2.0 -clock {clk_port} [all_outputs]\n"
                    )
            tcl_content = f"""set_thread_count [exec nproc]
if {{[info exists ::env(APPDIR)] && [file exists "$::env(APPDIR)/assets/pdk/third-party/pdks"]}} {{
    set silis_pdk_root "$::env(APPDIR)/assets/pdk/third-party/pdks"
}} elseif {{[info exists ::env(PDK_ROOT)] && [file exists "$::env(PDK_ROOT)"]}} {{
    set silis_pdk_root "$::env(PDK_ROOT)"
}} else {{
    set silis_pdk_root "{self.active_pdk.get('root', '')}"
}}
read_lef "{self._make_portable_pdk_path(self.active_pdk['tlef'])}"
read_lef "{self._make_portable_pdk_path(self.active_pdk['lef'])}"
"""
            for io_lef in self._get_io_lefs():
                tcl_content += f"""read_lef "{self._make_portable_pdk_path(io_lef)}"\n"""
            for lef in self._get_macro_files("lef"):
                tcl_content += f"""read_lef "{self._make_portable_pdk_path(lef)}"\n"""

            # Multi-Corner Multi-Mode Liberty Loading
            target_corners = getattr(self, 'selected_mcmm_corners', {})
            if not target_corners:
                target_corners = self.active_pdk.get('corners', {})
            if target_corners:
                target_corners = {k: v for k, v in target_corners.items() if v and os.path.isfile(v)}
            if not target_corners and self.active_pdk.get('lib') and os.path.isfile(self.active_pdk['lib']):
                target_corners = {self.active_pdk.get('corner', 'default'): self.active_pdk['lib']}

            macro_libs = []
            seen_mlibs = set()
            for ml in self._get_macro_files("lib"):
                if ml not in seen_mlibs:
                    seen_mlibs.add(ml)
                    macro_libs.append(ml)

            if target_corners and len(target_corners) > 1:
                corner_names = list(target_corners.keys())
                # OpenROAD / OpenSTA requires -corner on every read_liberty once define_corners is called.
                # When using a single typical/TT macro lib across multiple PVT corners, suppress duplicate
                # warning STA-1140 to keep log clean.
                tcl_content += "catch { suppress_message STA 1140 }\n"
                tcl_content += f"define_corners {' '.join(corner_names)}\n"
                pdk_name = self.active_pdk.get("family") or self.active_pdk.get("name", "")
                pdk_root = self.active_pdk.get("root") or os.path.dirname(os.path.dirname(self.active_pdk.get("tlef", "") or "")) or os.path.expanduser(f"~/.silis/pdks/{pdk_name}")
                ssa_corners = SSAForge.get(pdk_name, "corners", default={}) or {}
                for c_name, lib_path in target_corners.items():
                    c_libs = (ssa_corners.get(c_name, {}) or {}).get("libs") or [lib_path]
                    for lp in c_libs:
                        lp_res = lp.replace("${PDK_ROOT}", pdk_root) if pdk_root else lp
                        tcl_content += f'read_liberty -corner {c_name} "{self._make_portable_pdk_path(lp_res)}"\n'
                for lib in macro_libs:
                    for c_name in corner_names:
                        tcl_content += f'read_liberty -corner {c_name} "{self._make_portable_pdk_path(lib)}"\n'
            else:
                pdk_name = self.active_pdk.get("family") or self.active_pdk.get("name", "")
                pdk_root = self.active_pdk.get("root") or os.path.dirname(os.path.dirname(self.active_pdk.get("tlef", "") or "")) or os.path.expanduser(f"~/.silis/pdks/{pdk_name}")
                ssa_corners = SSAForge.get(pdk_name, "corners", default={}) or {}
                def_c = SSAForge.get(pdk_name, "default_corner", default="") or ""
                c_libs = (ssa_corners.get(def_c, {}) or {}).get("libs") or [self.active_pdk['lib']]
                for lp in c_libs:
                    lp_res = lp.replace("${PDK_ROOT}", pdk_root) if pdk_root else lp
                    tcl_content += f'read_liberty "{self._make_portable_pdk_path(lp_res)}"\n'
                for lib in macro_libs:
                    tcl_content += f"""read_liberty "{self._make_portable_pdk_path(lib)}"\n"""
                        
            if getattr(self, 'resume_def', None):
                _pad_cfg_r = SSAForge.get_padring_config(self._get_active_pdk_ssa_paths()[0])
                if _pad_cfg_r:
                    tcl_content += (
                        f"catch {{ make_fake_io_site -name {_pad_cfg_r['site_name']} -width {float(_pad_cfg_r['site_w']):g} -height {float(_pad_cfg_r['site_h']):g} }}\n"
                        f"catch {{ make_fake_io_site -name {_pad_cfg_r['corner_site_name']} -width {float(_pad_cfg_r['corner_w']):g} -height {float(_pad_cfg_r['corner_h']):g} }}\n"
                    )
                tcl_content += f"""read_def "{self.resume_def}"\nread_sdc "{sdc_path}"\n"""
            else:
                tcl_content += f"""read_verilog "{netlist_path}"\nlink_design {ctx}\nread_sdc "{sdc_path}"\n"""

            # Power gating UPF intent ingestion if design.upf exists
            upf_file = os.path.join(proj_root, "power", "design.upf").replace("\\", "/")
            if os.path.isfile(upf_file):
                shim_path = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "shims", "openroad_upf_shim.tcl")).replace("\\", "/")
                tcl_content += f"""
# OpenROAD IEEE-1801 (UPF) Compatibility Shim Layer
if {{[file exists "{shim_path}"]}} {{
    source "{shim_path}"
}}

# Load Power Intent UPF
if {{[file exists "{upf_file}"]}} {{
    read_upf -file "{upf_file}"
}}
"""
            tcl_content += f"""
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
set reports_dir "{os.path.join(proj_root, 'reports').replace(chr(92), '/')}"

file mkdir $reports_dir
set fp [open "$reports_dir/{base}_sizes.json" w]
puts $fp $macros_json
close $fp
puts "SILIS_INIT_DONE"
"""
                
            try:
                with open(tcl_path, 'w') as f: f.write(tcl_content)
                if not getattr(self, "_generate_init_only", False):
                    self.pending_init = f"source {tcl_path}"
                    self.term_log.append("[SYS] Rebooting OpenROAD...")
                    self.reset_backend()
            except Exception as e: self.term_log.append(f"[ERR] File Error: {e}")
            return

        if step_name == "GDS":
            if not self.active_pdk or 'gds' not in self.active_pdk: QMessageBox.critical(self, "Error", "No GDS defined."); return
            self.term_log.append("[SYS] Starting GDS Generation Flow...")
            final_def = os.path.join(results_dir, "temp.def").replace("\\", "/")
            self.send_command_internal(f'write_def "{final_def}"')
            self.trigger_magic_merge(proj_root, final_def)
            return

        cmd = ""
        if not SSAForge.ALIASES: SSAForge.load_aliases()
        pdk_name = self.active_pdk.get('name', SSAForge.DEFAULT_PDK) if self.active_pdk else SSAForge.DEFAULT_PDK
        lib_path = self.active_pdk.get('lib', None) if self.active_pdk else None

        def load_template(filename, replacements):
            template_path = os.path.join(os.path.dirname(__file__), filename)
            try:
                with open(template_path, 'r') as f:
                    content = f.read()
                for k, v in replacements.items():
                    content = content.replace(f"{{{k}}}", str(v))
                return content
            except Exception as e:
                return f"# Error loading {filename}: {e}"

        if step_name in ("FP Studio", "Floorplan"):
            proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
            base = self.ide.get_context()[1] or "design"
            run_fp_tcl = os.path.join(proj_root, "run_floorplan.tcl")
            fps_spec_json = os.path.join(proj_root, "floorplan", "fps_spec.json")
            if bypass_prompt or getattr(self.ide, 'headless', False):
                if os.path.isfile(fps_spec_json) and (
                    not os.path.isfile(run_fp_tcl)
                    or os.path.getmtime(fps_spec_json) > os.path.getmtime(run_fp_tcl)
                ):
                    try:
                        from sdk.pipeline import Pipeline
                        from sdk.project import Project
                        _proj = Project(proj_root)
                        _pipe = Pipeline(_proj)
                        _tcl = _pipe.render_fps_tcl()
                        if _tcl:
                            with open(run_fp_tcl, "w", encoding="utf-8") as _tf:
                                _tf.write(_tcl)
                    except Exception:
                        pass
                if os.path.isfile(run_fp_tcl):
                    self._execute_floorplan_tcl(run_fp_tcl)
                    return
            self.floorplanner_dialog = InteractiveFloorplannerWidget(self.ide.project_config, self.pdk_mgr, self)
            if bypass_prompt or getattr(self.ide, 'headless', False):
                self.floorplanner_dialog.init_floorplan()
                self.floorplanner_dialog.generate_floorplan_tcl(apply=True)
            else:
                self.floorplanner_dialog.show()
            return
        elif step_name == "Place":
            cmd = load_template("place.tcl", {"write_cmd": write_cmd})
        elif step_name == "CTS":
            cts_cmd = SSAForge.get_cts_cmd(pdk_name, lib_path)
            cmd = f'''# Check if CTS has already run to prevent OpenROAD crash (SIGSEGV)
set _has_cts 0
set _insts [[::ord::get_db_block] getInsts]
foreach inst $_insts {{
    set iname [$inst getName]
    if {{[string match "*clkbuf_*" $iname] || [string match "*delaybuf_*" $iname]}} {{
        set _has_cts 1
        break
    }}
}}
if {{$_has_cts}} {{
    puts "\\n\\[SILIS_CTS_SKIP\\] Clock tree already synthesized in current database checkpoint!"
    puts "Skipping duplicate CTS run to avoid crash. (To rebuild clock tree: Click 'Reset' -> 'Init' -> 'Place' -> 'CTS')\\n"
}} else {{
    {cts_cmd}
    catch {{ set_propagated_clock [all_clocks] }}
    #clock_tree_synthesis -sink_clustering_enable
    write_def "{def_abs_path}"
}}

# --- CTS FLAGS ---
# clock_tree_synthesis:
#   -sink_clustering_enable : Group close sinks to save power and reduce buffer count.
'''
        elif step_name == "Route":
            guide_path = os.path.join(results_dir, "route.guide").replace("\\", "/")
            drc_path = os.path.join(reports_dir, "drc.rpt").replace("\\", "/")
            fix_script = os.path.join(proj_root, "fix.tcl").replace("\\", "/")
            try: 
                fix_tcl = '''
# Snap IO Pins to Manufacturing Grid (5 DBU) to prevent DRT-0416
foreach bterm [[::ord::get_db_block] getBTerms] {
    foreach bpin [$bterm getBPins] {
        set boxes [$bpin getBoxes]
        set new_boxes {}
        set changed 0
        foreach box $boxes {
            set layer [$box getTechLayer]
            set x1 [$box xMin]; set y1 [$box yMin]
            set x2 [$box xMax]; set y2 [$box yMax]
            set nx1 [expr {int(round($x1 / 5.0) * 5)}]
            set ny1 [expr {int(round($y1 / 5.0) * 5)}]
            set nx2 [expr {int(round($x2 / 5.0) * 5)}]
            set ny2 [expr {int(round($y2 / 5.0) * 5)}]
            if {$nx1 != $x1 || $ny1 != $y1 || $nx2 != $x2 || $ny2 != $y2} { set changed 1 }
            lappend new_boxes [list $layer $nx1 $ny1 $nx2 $ny2]
        }
        if {$changed} {
            set p_status [$bpin getPlacementStatus]
            odb::dbBPin_destroy $bpin
            set new_bpin [odb::dbBPin_create $bterm]
            $new_bpin setPlacementStatus $p_status
            foreach b $new_boxes {
                odb::dbBox_create $new_bpin [lindex $b 0] [lindex $b 1] [lindex $b 2] [lindex $b 3] [lindex $b 4]
            }
            puts "Snapped off-grid pin for [$bterm getName]"
        }
    }
}

# Design-rule hygiene: Promote power/ground supply nets (e.g. constant tied nets like one_) to special nets
# to avoid TritonRoute DRT-0305 ("Net one_ of signal type POWER is not routable by TritonRoute")
set blk [::ord::get_db_block]
foreach net [$blk getNets] {
    if {[$net getSigType] eq "POWER" || [$net getSigType] eq "GROUND"} {
        if {![$net isSpecial]} {
            $net setSpecial
            puts "Promoted supply net [$net getName] to special net for TritonRoute"
        }
    }
}
'''
                with open(fix_script, 'w') as f: f.write(fix_tcl)
            except: pass
            route_tcl = load_template("route.tcl", {
                "fix_script": fix_script,
                "guide_path": guide_path,
                "drc_path": drc_path,
                "write_cmd": f'write_def "{def_abs_path}"'
            })
            cmd = route_tcl

        if cmd:
            step_tag = step_name.lower().replace(" ", "_")
            if hasattr(self, "term_log"):
                self.term_log.append(f"\n=== [OPENROAD] Running Step: {step_name} ===")
                self.term_log.verticalScrollBar().setValue(self.term_log.verticalScrollBar().maximum())
            step_script = os.path.join(proj_root, f"run_{step_tag}.tcl").replace("\\", "/")
            # If user has an existing customized run_<step>.tcl (e.g. from floorplanner/ioplacer dialogs), preserve it
            if bypass_prompt and os.path.isfile(step_script) and step_tag in ("floorplan", "io_pins", "iopins"):
                with open(step_script, "r") as f:
                    existing_content = f.read()
                marker = f"SILIS_{step_tag.upper()}_DONE"
                if marker not in existing_content:
                    existing_content += f'\nputs "{marker}"\n'
                    with open(step_script, "w") as f:
                        f.write(existing_content)
                self.send_command_internal(f'source "{step_script}"')
            elif bypass_prompt:
                full_cmd = cmd.strip() + f'\nputs "SILIS_{step_tag.upper()}_DONE"\n'
                with open(step_script, 'w') as f: f.write(full_cmd)
                self.send_command_internal(f'source "{step_script}"')
            else:
                formatted_cmd = cmd.replace("; ", "\n").replace(";", "\n")
                text, ok = self.ask_command(f"Run {step_name}", "Confirm TCL Command:", formatted_cmd)
                if ok and text:
                    full_cmd = text.strip() + f'\nputs "SILIS_{step_tag.upper()}_DONE"\n'
                    with open(step_script, 'w') as f: f.write(full_cmd)
                    self.send_command_internal(f'source "{step_script}"')


    def display_pat_report(self, rpt_file, timing_failed):
        self.stop_spinner()
        if os.path.exists(rpt_file):
            self.term_log.append(f"[SUCCESS] PAT Sign-Off Report generated: {rpt_file}")
            if not getattr(self.ide, 'headless', False):
                dlg = SignoffReportViewer(rpt_file, timing_failed, self)
                dlg.exec()
            else:
                with open(rpt_file, 'r') as f:
                    print(f.read())
        else:
            self.term_log.append(f"[WARN] PAT Sign-Off Report file not found: {rpt_file}")
            if getattr(self.ide, 'headless', False):
                print(f"[WARN] PAT Sign-Off Report file not found: {rpt_file}")


    def trigger_magic_drc(self, root, gds_path):
        if not gds_path or not os.path.isfile(gds_path):
            self.ide.queue.put(("[BACKEND]", f"[ERR] Missing GDS file ({gds_path}) for Magic DRC."))
            return
        magic_bin, magic_env = self._resolve_magic_bin()
        if not magic_bin:
            self.ide.queue.put(("[BACKEND]", "[ERR] 'magic' not found."))
            return
        pdk_name_drc, ssa_paths = self._get_active_pdk_ssa_paths()
        pdk_root_drc = (self.active_pdk.get('root', '') if self.active_pdk else '') or ssa_paths.get('pdk_root', '')
        pdk_tech_raw = (self.active_pdk.get('tech', '') if self.active_pdk else '') or ssa_paths.get('magic_tech', '')
        pdk_tech = SSAForge.resolve_magic_tech_file(
            pdk_tech_raw,
            pdk_name=pdk_name_drc,
            pdk_root=pdk_root_drc,
        )
        if not pdk_tech or not os.path.exists(pdk_tech):
            self.ide.queue.put(("[BACKEND]", f"[ERR] Missing Magic tech file ({pdk_tech})."))
            return
        script_content = (
            f"drc off\ngds read {gds_path}\n"
            "set _tops [cellname list top]\n"
            "set _top_cell \"\"\n"
            "foreach _c $_tops { if {$_c ne \"(UNNAMED)\"} { set _top_cell $_c; break } }\n"
            "if {$_top_cell ne \"\"} { load $_top_cell }\n"
            "drc style drc(fast)\n"
            "# Check top-level layout routing/PDN + core cells while isolating pre-waivered foundry IO/SRAM macro interiors\n"
            "select top cell\n"
            "catch { expand }\n"
            "catch {\n"
            "    foreach _use [instance list children] {\n"
            "        if {[string match \"*sram*\" $_use] || [string match \"*openram*\" $_use] || [string match \"*fd_io*\" $_use] || [string match \"*ef_io*\" $_use]} {\n"
            "            catch { select cell $_use; unexpand }\n"
            "        }\n"
            "    }\n"
            "}\n"
            "select top cell\n"
            "drc on\ndrc check\ndrc catchup\n"
            "set count [drc list count total]\n"
            "if {$count eq \"\"} { set count 0 }\n"
            "puts \"SILIS_DRC_VIOLATIONS: $count\"\n"
            "if {$count > 0} {\n"
            "    puts \"SILIS_DRC_BY_CELL: [drc list count]\"\n"
            "    for {set _di 1} {$_di <= 25} {incr _di} {\n"
            "        if {[catch {drc find $_di}]} break\n"
            "        puts \"DRC_ERR_$_di box=[box] why=[drc why]\"\n"
            "    }\n"
            "}\n"
            "quit -noprompt"
        )
        script_path = os.path.join(root, "run_drc.tcl")
        with open(script_path, 'w') as f:
            f.write(script_content)
        self.term_log.append(f"\n[SIGNOFF] Running Magic DRC on {os.path.basename(gds_path)}...")
        def run_drc():
            try:
                cmd = self._build_magic_cmd(
                    magic_bin, magic_env, pdk_tech,
                    pdk_name=pdk_name_drc, pdk_root=pdk_root_drc, script_path=script_path,
                )
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=magic_env)
                import re
                log_lines = []
                drc_count = None
                for line in iter(proc.stdout.readline, ''):
                    line = line.strip()
                    if line:
                        log_lines.append(line)
                    if "SILIS_DRC_VIOLATIONS" in line:
                        m = re.search(r'(\d+)\s*\}?$', line)
                        count = m.group(1) if m else "Unknown"
                        drc_count = count
                        if count == "0":
                            self.ide.queue.put(("[BACKEND]", "[OK] DRC CLEAN (0 Violations)"))
                        else:
                            self.ide.queue.put(("[BACKEND]", f"[FAIL] DRC FAILED: {count} Violations Found"))
                    elif "Error:" in line or "error loading technology" in line.lower():
                        self.ide.queue.put(("[BACKEND]", f"[DRC ERR] {line}"))
                proc.wait()
                reports_dir = os.path.join(root, "reports")
                os.makedirs(reports_dir, exist_ok=True)
                drc_rpt_path = os.path.join(reports_dir, "drc.rpt")
                if drc_count is not None:
                    with open(drc_rpt_path, "w") as rf:
                        rf.write("\n".join(log_lines) + "\n")
                self.ide.queue.put(("[BACKEND]", "DRC Run Complete."))
            except Exception as e:
                self.ide.queue.put(("[BACKEND]", f"[ERR] DRC Execution Failed: {e}"))
            
        self.start_spinner()
        self.drc_worker = FlowWorker(run_drc)
        self.drc_worker.finished_signal.connect(self.stop_spinner)
        self.drc_worker.start()

    @staticmethod
    def _has_upf_power_switches(root: str) -> bool:
        import glob as _glob
        pdir = os.path.join(root, "power")
        if not os.path.isdir(pdir):
            return False
        for upf_p in _glob.glob(os.path.join(pdir, "*.upf")):
            try:
                with open(upf_p, "r", encoding="utf-8", errors="ignore") as f:
                    if "create_power_switch" in f.read():
                        return True
            except Exception:
                pass
        return False

    def _build_magic_cmd(
        self,
        magic_bin: str,
        magic_env: dict,
        pdk_tech: str,
        pdk_name: str = "",
        pdk_root: str = "",
        script_path: str = "",
    ) -> list:
        active_pdk = getattr(self, "active_pdk", None) or {}
        rc_cand = active_pdk.get("magicrc", "") or ""
        magicrc = SSAForge.resolve_magic_rcfile(
            rc_cand or pdk_tech,
            pdk_name=pdk_name,
            pdk_root=pdk_root,
        )
        if magicrc and os.path.isfile(magicrc):
            if pdk_root and os.path.isdir(pdk_root):
                magic_env["PDK_ROOT"] = os.path.dirname(os.path.abspath(pdk_root))
            elif not magic_env.get("PDK_ROOT"):
                # .../PDK_ROOT/<pdk>/libs.tech/magic/<pdk>.magicrc
                magic_env["PDK_ROOT"] = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(magicrc)))))
            return [magic_bin, "-noconsole", "-dnull", "-rcfile", magicrc, script_path]
        return [magic_bin, "-noconsole", "-dnull", "-T", pdk_tech, script_path]

    @staticmethod
    def _write_gds_log(root: str, content: str) -> None:
        try:
            reports_dir = os.path.join(root, "reports")
            os.makedirs(reports_dir, exist_ok=True)
            with open(os.path.join(reports_dir, "gds.log"), "w", encoding="utf-8", errors="ignore") as gf:
                gf.write(content)
        except Exception:
            pass

    def trigger_magic_merge(self, root, def_path):
        gds_ev = self.__dict__.get("_gds_done_event")
        if gds_ev is None:
            gds_ev = threading.Event()
            self.__dict__["_gds_done_event"] = gds_ev
        gds_ev.clear()
        magic_bin, magic_env = self._resolve_magic_bin()
        if not magic_bin:
            err_msg = "[ERR] 'magic' executable not found."
            self._write_gds_log(root, f"EXIT_CODE: 1\n{err_msg}\n")
            self.ide.queue.put(("[BACKEND]", err_msg))
            gds_ev.set()
            return
        pdk_name, ssa_paths = self._get_active_pdk_ssa_paths()
        pdk_root_gds = (self.active_pdk.get('root', '') if self.active_pdk else '') or ssa_paths.get('pdk_root', '')
        raw_pdk_gds = (self.active_pdk.get('gds', '') if self.active_pdk else '') or ''
        ssa_sc_gds = ssa_paths.get('std_cell_gds', '')
        if ssa_sc_gds and os.path.isfile(ssa_sc_gds) and (
            not raw_pdk_gds or not os.path.isfile(raw_pdk_gds) or "_ip_sram" in raw_pdk_gds.lower()
        ):
            pdk_gds = ssa_sc_gds
        else:
            pdk_gds = raw_pdk_gds or ssa_sc_gds
        pdk_tech_raw = (self.active_pdk.get('tech', '') if self.active_pdk else '') or ssa_paths.get('magic_tech', '')
        pdk_tech = SSAForge.resolve_magic_tech_file(
            pdk_tech_raw,
            pdk_name=pdk_name,
            pdk_root=pdk_root_gds,
        )
        pdk_tlef = (self.active_pdk.get('tlef', '') if self.active_pdk else '') or ''
        if not pdk_tlef or not os.path.isfile(pdk_tlef):
            pdk_tlef = ssa_paths.get('tech_lef', '')
        pdk_lef = (self.active_pdk.get('lef', '') if self.active_pdk else '') or ''
        if not pdk_lef or not os.path.isfile(pdk_lef):
            pdk_lef = ssa_paths.get('std_cell_lef', '')
        output_gds = os.path.join(root, "results", "design.gds").replace("\\", "/")
        if not all(p and os.path.isfile(p) for p in [pdk_gds, pdk_tech, pdk_tlef, pdk_lef]):
            err_msg = f"[ERR] Missing PDK files (gds={pdk_gds}, tech={pdk_tech}, tlef={pdk_tlef}, lef={pdk_lef})."
            self._write_gds_log(root, f"EXIT_CODE: 1\n{err_msg}\n")
            self.ide.queue.put(("[BACKEND]", err_msg))
            gds_ev.set()
            return

        sky130_grid_guard = ""
        if "sky130" in str(pdk_name or "").lower():
            sky130_grid_guard = "if {[lindex [tech lambda] 1] < 2} { scalegrid 1 2 }\ncatch { cif istyle sky130(vendor) }\n"
        script_content = f"drc off\ncatch {{ locking off }}\n{sky130_grid_guard}gds readonly true\ngds rescale false\nlef read {pdk_tlef}\nlef read {pdk_lef}\n"
        seen_lefs = {os.path.abspath(pdk_tlef), os.path.abspath(pdk_lef)}
        has_psw = self._has_upf_power_switches(root)

        # Load IO, macro, and (only when UPF uses power switches) power switch LEFs via SSAForge
        for extra_lef in self._get_io_lefs() + self._get_macro_files("lef") + list(ssa_paths.get("extra_lefs", []) or []):
            if not extra_lef or not os.path.isfile(extra_lef):
                continue
            if (not has_psw) and ("power_switch" in os.path.basename(extra_lef).lower() or "sky130_power_switch" in extra_lef.replace("\\", "/").lower()):
                continue
            abs_lef = os.path.abspath(extra_lef)
            if abs_lef not in seen_lefs:
                seen_lefs.add(abs_lef)
                script_content += f"lef read {extra_lef}\n"
        macro_gds_paths = self._get_macro_files("gds")

        seen_gds = set()
        all_gds_cands = [pdk_gds] + self._get_io_gds() + macro_gds_paths + list(ssa_paths.get("gds_files", []) or [])
        for gds_p in all_gds_cands:
            if gds_p and os.path.isfile(gds_p):
                abs_gds = os.path.abspath(gds_p)
                if abs_gds not in seen_gds:
                    seen_gds.add(abs_gds)
                    script_content += f"gds read {gds_p}\n"

        # Realize LEF-only abstract cells lacking foundry GDS (e.g. POWER_SWITCH) so gds write succeeds cleanly
        _sc_m = SSAForge.get_site_config(self._get_active_pdk_ssa_paths()[0])
        _sn_1 = _sc_m["name"]
        _sn_2 = _sc_m.get("double_height_site") or _sn_1
        script_content += (
            "foreach _ac [cellname list allcells] {\n"
            f'    if {{[string match "*site*" [string tolower $_ac]] || $_ac eq "{_sn_1}" || $_ac eq "{_sn_2}" || $_ac eq "(UNNAMED)"}} continue\n'
            "    if {![catch {load $_ac -silent}]} {\n"
            "        if {[string match \"*LEFview*\" [property]]} {\n"
            "            property LEFview \"\"\n"
            "        }\n"
            "    }\n"
            "}\n"
        )
            
        design_name = "design"
        magic_def_path = def_path
        if os.path.exists(def_path):
            clean_lines = []
            in_blockages = False
            saw_placement_blk = False
            with open(def_path, 'r') as f:
                for line in f:
                    if line.startswith("DESIGN"):
                        design_name = line.split()[1]
                    stripped = line.strip()
                    if stripped.startswith("BLOCKAGES "):
                        in_blockages = True
                        continue
                    if in_blockages:
                        if "PLACEMENT" in stripped:
                            saw_placement_blk = True
                        if stripped == "END BLOCKAGES":
                            in_blockages = False
                        continue
                    clean_lines.append(line)
            if saw_placement_blk:
                magic_def_path = os.path.join(root, "results", "magic_merge.def").replace("\\", "/")
                with open(magic_def_path, 'w') as mf:
                    mf.writelines(clean_lines)

        output_gds = os.path.join(root, "results", f"{design_name}.gds").replace("\\", "/")
        script_content += f"def read {magic_def_path}\nload {design_name}\ngds write {output_gds}\nquit -noprompt"
        script_path = os.path.join(root, "merge_magic.tcl")
        with open(script_path, 'w') as f: f.write(script_content)
        self.term_log.append(f"[SYS] Magic: Merging with LEF support...")
        def run_magic():
            try:
                cmd = self._build_magic_cmd(
                    magic_bin, magic_env, pdk_tech,
                    pdk_name=pdk_name, pdk_root=pdk_root_gds, script_path=script_path,
                )
                proc = subprocess.run(cmd, capture_output=True, text=True, env=magic_env)
                combined_magic = (proc.stderr or "") + "\n" + (proc.stdout or "")
                try:
                    reports_dir = os.path.join(root, "reports")
                    os.makedirs(reports_dir, exist_ok=True)
                    gds_log_path = os.path.join(reports_dir, "gds.log")
                    with open(gds_log_path, "w", encoding="utf-8", errors="ignore") as gf:
                        gf.write(f"CMD: {' '.join(cmd)}\nEXIT_CODE: {proc.returncode}\n\n{combined_magic}\n")
                except Exception:
                    pass
                gds_valid = (
                    proc.returncode == 0
                    and os.path.exists(output_gds)
                    and os.path.getsize(output_gds) > 256
                    and "cannot write GDS" not in combined_magic
                    and "I/O error in writing" not in combined_magic
                )
                if gds_valid:
                    standard_gds = os.path.join(root, "results", "design.gds").replace("\\", "/")
                    if output_gds != standard_gds:
                        import shutil
                        shutil.copyfile(output_gds, standard_gds)
                    self.ide.queue.put(("[BACKEND_GDS_DONE]", output_gds))
                    self.ide.queue.put(("[BACKEND]", f"Saved: {output_gds}"))
                else:
                    if os.path.exists(output_gds) and os.path.getsize(output_gds) <= 256:
                        try:
                            os.remove(output_gds)
                        except OSError:
                            pass
                    tail_msg = "\n".join(combined_magic.strip().splitlines()[-15:])
                    self.ide.queue.put(("[BACKEND]", f"[ERR] Magic Failed:\n{tail_msg}"))
            except Exception as e:
                self.ide.queue.put(("[BACKEND]", f"[ERR] Magic Execution Error: {e}"))
            finally:
                gds_ev.set()
            
        self.start_spinner()
        self.magic_worker = FlowWorker(run_magic)
        self.magic_worker.finished_signal.connect(self.stop_spinner)
        self.magic_worker.start()

    def open_pdk_selector(self):
        if hasattr(self.ide, 'open_pdk_selector'):
            ok = self.ide.open_pdk_selector()
            if ok:
                self.active_pdk = self.ide.active_pdk
                self.term_log.append(f"[SYS] Target PDK: {self.active_pdk['name']}")
                return True
            return False
        dlg = PDKSelector(self.pdk_mgr, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.active_pdk = dlg.selected_config; self.term_log.append(f"[SYS] Target PDK: {self.active_pdk['name']}"); return True
        return False

    def _append_term_rich(self, text):
        import html as _html
        import re as _re
        clean = _re.sub(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])', '', str(text or ""))
        if not clean or not hasattr(self, "term_log") or self.term_log is None:
            return
        html_lines = []
        for ln in clean.splitlines():
            esc = _html.escape(ln)
            low = ln.lstrip()
            if low.startswith(("openroad>", "> ")):
                html_lines.append(f'<span style="color:#4ec9b0;font-weight:bold;">{esc}</span>')
            elif low.startswith(("[ERROR", "[ERR]", "Error:", "[SILIS ERR]")):
                html_lines.append(f'<span style="color:#f48771;font-weight:bold;">{esc}</span>')
            elif low.startswith(("[WARNING", "[WARN]")):
                html_lines.append(f'<span style="color:#cca700;">{esc}</span>')
            elif low.startswith(("[SUCCESS]", "SILIS_")):
                html_lines.append(f'<span style="color:#89d185;font-weight:bold;">{esc}</span>')
            elif low.startswith(("[INFO", "[SYS]")):
                html_lines.append(f'<span style="color:#9cdcfe;">{esc}</span>')
            else:
                html_lines.append(esc)
        if hasattr(self.term_log, "appendHtml"):
            self.term_log.appendHtml("<br>".join(html_lines))
        else:
            self.term_log.append(clean)
        sb = self.term_log.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def append_output(self, text):
        if hasattr(self, 'term_log'):
            app = QApplication.instance()
            if app is not None and QThread.currentThread() != app.thread():
                QMetaObject.invokeMethod(self.term_log, "append", Qt.ConnectionType.QueuedConnection, Q_ARG(str, str(text)))
                return
            self._append_term_rich(str(text))

    def read_stdout(self):
        data = self.proc.readAllStandardOutput().data().decode("utf-8", errors="replace")
        if data.strip():
            self._append_term_rich(data.strip())
        if "STA-0164" in data:
            self._append_term_rich("[DIAGNOSTIC] Netlist syntax error STA-0164 detected. Please re-run Synthesis from the toolbar to auto-map behavioral latches with Sky130 cells.")
        if self.pending_init and ("OpenROAD" in data or "openroad>" in data): self.send_command_internal(self.pending_init); self.pending_init = None
        if self.cmd_active and "openroad>" in data: 
            self.cmd_active = False
            ev = getattr(self, "_step_done_event", None)
            if ev is not None:
                ev.set()
            self.force_refresh_view()
            if hasattr(self.ide, "refresh_layout_viewers"):
                self.ide.refresh_layout_viewers()
            self.stop_spinner()

    def _on_term_log_context_menu(self, pos):
        menu = QMenu(self.term_log)
        act_copy = menu.addAction("Copy")
        act_copy.setEnabled(self.term_log.textCursor().hasSelection())
        act_copy_all = menu.addAction("Copy All")
        menu.addSeparator()
        act_clear = menu.addAction("Clear Log")
        chosen = menu.exec(self.term_log.mapToGlobal(pos))
        if chosen == act_copy:
            self.term_log.copy()
        elif chosen == act_copy_all:
            QApplication.clipboard().setText(self.term_log.toPlainText())
        elif chosen == act_clear:
            self.term_log.clear()

    def _collect_design_objects(self):
        objs = {"macros": [], "domains": [], "clocks": [], "ports": [], "cells": [], "nets": []}
        try:
            proj = getattr(self.ide, "project", None) if self.ide else None
            if proj is not None:
                fp = proj.get_floorplan() if hasattr(proj, "get_floorplan") else None
                if fp is not None and hasattr(fp, "get_macros"):
                    objs["macros"] = [getattr(m, "name", "") for m in fp.get_macros() if getattr(m, "name", "")]
                objs["macros"].extend([str(m.get("name") if isinstance(m, dict) else m) for m in (getattr(proj, "macros", None) or [])])
        except Exception:
            pass
        return objs

    def _accept_tcl_popup_item(self, item):
        if item is None:
            return
        cand = item.data(Qt.ItemDataRole.UserRole) or ""
        st = self._tcl_completer_state or {}
        rs = int(st.get("replace_start", len(self.term_in.text())))
        re_pos = int(st.get("replace_end", len(self.term_in.text())))
        txt = self.term_in.text()
        new_txt = txt[:rs] + cand + txt[re_pos:]
        self.term_in.setText(new_txt)
        self.term_in.setCursorPosition(rs + len(cand))
        self._tcl_popup.hide()
        self.term_in.setFocus()

    def _trigger_tcl_autocomplete(self):
        if self._tcl_popup.isVisible() and self._tcl_popup.count() > 0:
            nxt = (self._tcl_popup.currentRow() + 1) % self._tcl_popup.count()
            self._tcl_popup.setCurrentRow(nxt)
            return
        txt = self.term_in.text()
        cpos = self.term_in.cursorPosition()
        proj_root = getattr(self.ide, "cwd", None) if self.ide else None
        res = tcl_complete(txt, cpos, project_root=proj_root, design_objects=self._collect_design_objects())
        cands = res.get("candidates") or []
        if not cands:
            self._tcl_popup.hide()
            return
        rs, re_pos = res["replace_start"], res["replace_end"]
        cp = res.get("common_prefix") or ""
        if len(cands) == 1:
            full_c = cands[0]["text"]
            self.term_in.setText(txt[:rs] + full_c + txt[re_pos:])
            self.term_in.setCursorPosition(rs + len(full_c))
            self._tcl_popup.hide()
            return
        if len(cp) > (re_pos - rs):
            txt = txt[:rs] + cp + txt[re_pos:]
            self.term_in.setText(txt)
            self.term_in.setCursorPosition(rs + len(cp))
            res["replace_end"] = rs + len(cp)
        self._tcl_completer_state = res
        self._tcl_popup.clear()
        for c in cands[:40]:
            label = f"{c['text']:<26}  {c.get('hint', '')}".rstrip()
            it = QListWidgetItem(label)
            it.setData(Qt.ItemDataRole.UserRole, c["text"])
            self._tcl_popup.addItem(it)
        self._tcl_popup.setCurrentRow(0)
        pop_h = min(220, max(32, self._tcl_popup.count() * 20 + 8))
        pop_w = max(360, self.term_in.width())
        gpos = self.term_in.mapToGlobal(QPoint(0, -pop_h))
        self._tcl_popup.setGeometry(gpos.x(), gpos.y(), pop_w, pop_h)
        self._tcl_popup.show()

    def eventFilter(self, obj, ev):
        if obj is getattr(self, "term_log", None) and ev.type() == QEvent.Type.KeyPress:
            if (ev.modifiers() & Qt.KeyboardModifier.ControlModifier) and (ev.modifiers() & Qt.KeyboardModifier.ShiftModifier) and ev.key() == Qt.Key.Key_C:
                self.term_log.copy()
                return True
        if obj is getattr(self, "term_in", None) and ev.type() == QEvent.Type.ShortcutOverride:
            key = ev.key()
            mods = ev.modifiers()
            if key == Qt.Key.Key_Tab:
                ev.accept()
                return True
            if (mods & Qt.KeyboardModifier.ControlModifier) and key in (Qt.Key.Key_V, Qt.Key.Key_L, Qt.Key.Key_C):
                ev.accept()
                return True
        if obj is getattr(self, "term_in", None) and ev.type() == QEvent.Type.KeyPress:
            key = ev.key()
            mods = ev.modifiers()
            if (mods & Qt.KeyboardModifier.ControlModifier) and key == Qt.Key.Key_L:
                self.term_log.clear()
                return True
            if (mods & Qt.KeyboardModifier.ControlModifier) and not (mods & Qt.KeyboardModifier.ShiftModifier) and key == Qt.Key.Key_C:
                if not self.term_in.hasSelectedText():
                    if self.proc and self.proc.state() == QProcess.ProcessState.Running:
                        try:
                            import signal as _signal
                            pid = int(self.proc.processId())
                            if pid > 0:
                                os.kill(pid, _signal.SIGINT)
                                self._append_term_rich("[SYS] Sent SIGINT to OpenROAD.")
                        except Exception:
                            pass
                    return True
            if (mods & Qt.KeyboardModifier.ControlModifier) and key == Qt.Key.Key_V:
                clip = QApplication.clipboard().text() or ""
                if "\n" in clip or "\r" in clip:
                    for cmd_ln in split_multiline_tcl(clip):
                        self._tcl_history.add(cmd_ln)
                        self.send_command_internal(cmd_ln)
                    return True
            if key == Qt.Key.Key_Tab:
                self._trigger_tcl_autocomplete()
                return True
            if key == Qt.Key.Key_Escape and self._tcl_popup.isVisible():
                self._tcl_popup.hide()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._tcl_popup.isVisible():
                self._accept_tcl_popup_item(self._tcl_popup.currentItem())
                return True
            if key == Qt.Key.Key_Down:
                if self._tcl_popup.isVisible() and self._tcl_popup.count() > 0:
                    self._tcl_popup.setCurrentRow((self._tcl_popup.currentRow() + 1) % self._tcl_popup.count())
                else:
                    nxt = self._tcl_history.next()
                    if nxt is not None:
                        self.term_in.setText(nxt)
                return True
            if key == Qt.Key.Key_Up:
                if self._tcl_popup.isVisible() and self._tcl_popup.count() > 0:
                    self._tcl_popup.setCurrentRow((self._tcl_popup.currentRow() - 1) % self._tcl_popup.count())
                else:
                    prv = self._tcl_history.prev(self.term_in.text())
                    if prv is not None:
                        self.term_in.setText(prv)
                return True
            if key == Qt.Key.Key_Right and not self._tcl_popup.isVisible():
                if self.term_in.cursorPosition() == len(self.term_in.text()):
                    ghost = self._tcl_history.ghost_suggestion(self.term_in.text())
                    if ghost:
                        self.term_in.setText(ghost)
                        return True
        return super().eventFilter(obj, ev)

    def send_command(self):
        cmd = self.term_in.text()
        self.term_in.clear()
        if hasattr(self, "_tcl_popup"):
            self._tcl_popup.hide()
        if hasattr(self, "_tcl_history"):
            self._tcl_history.add(cmd)
            self._tcl_history.reset_cursor()
        self.send_command_internal(cmd)
        
    def _execute_floorplan_tcl(self, run_fp_tcl: str):
        """Source a floorplan Tcl script in OpenROAD with auto-init, logging, and DEF/ODB export."""
        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        base = self.ide.get_context()[1] or "design"
        results_dir = os.path.join(proj_root, "results")
        reports_dir = os.path.join(proj_root, "reports")
        os.makedirs(results_dir, exist_ok=True)
        os.makedirs(reports_dir, exist_ok=True)
        def_abs_path = os.path.join(results_dir, "temp.def").replace("\\", "/")
        fp_def = os.path.join(results_dir, f"{base}_floorplan.def").replace("\\", "/")
        fp_odb = os.path.join(results_dir, "floorplan.odb").replace("\\", "/")
        fp_log = os.path.join(reports_dir, "floorplan.log").replace("\\", "/")
        tcl_abs = run_fp_tcl.replace("\\", "/")
        init_tcl = ""
        for _icand in ("init_pdk.tcl", "run_init.tcl", "run_resume_init.tcl"):
            _ip = os.path.join(proj_root, _icand)
            if os.path.isfile(_ip):
                init_tcl = _ip.replace("\\", "/")
                break
        if not init_tcl:
            try:
                self._generate_init_only = True
                self.run_flow_step("Init", bypass_prompt=True)
            finally:
                self._generate_init_only = False
            _ip = os.path.join(proj_root, "init_pdk.tcl")
            if os.path.isfile(_ip):
                init_tcl = _ip.replace("\\", "/")
        _auto_init_tcl = ""
        if init_tcl:
            _auto_init_tcl = (
                f'if {{[catch {{set _c [ord::get_db_chip]}}] || $_c eq "NULL" || $_c eq ""}} {{ '
                f'puts "SILIS: Auto-initializing design from {os.path.basename(init_tcl)}..."; '
                f'source "{init_tcl}"; '
                f'}}; '
            )
        cmd = (
            f'log_begin "{fp_log}"; '
            f'if {{[catch {{ '
            f'{_auto_init_tcl}'
            f'source "{tcl_abs}"; '
            f'write_def "{fp_def}"; '
            f'write_def "{def_abs_path}"; '
            f'write_db "{fp_odb}"; '
            f'}} _silis_fp_err]}} {{ '
            f'catch {{log_end}}; '
            f'puts stderr "\\[ERROR\\] Floorplan failed: $_silis_fp_err"; '
            f'error $_silis_fp_err; '
            f'}}; '
            f'catch {{log_end}}; '
            f'puts "SILIS_FLOORPLAN_DONE"'
        )
        self.send_command_internal(cmd)

    def send_command_internal(self, cmd):
        self._append_term_rich(f"openroad> {cmd}")
        # Preemptive Command Flight Recorder: record session commands
        if not getattr(self, "_replaying_journal", False):
            if not hasattr(self, "cmd_journal"):
                self.cmd_journal = []
            # Never record read_db, write_db, checkpoint.odb or replay scripts into cmd_journal
            # because replaying them after PDK/netlist initialization causes ORD-0047
            if not any(term in cmd for term in ["read_db", "write_db", "checkpoint.odb", "replay_flow.tcl"]):
                self.cmd_journal.append(cmd)

        if "initialize_floorplan" in cmd:
            import re
            m = re.search(r'-die_area\s+"(\d+)\s+(\d+)\s+(\d+)\s+(\d+)"', cmd)
            if m:
                x1, y1, x2, y2 = map(float, m.groups())
                try: 
                    self.peeker.set_die_area(x1, y1, x2, y2)
                    self.fast_peeker.set_die_area(x1, y1, x2, y2)
                except: pass
        if not self.proc or self.proc.state() != QProcess.ProcessState.Running:
            self.reset_backend()
            if self.proc and hasattr(self.proc, "waitForStarted"):
                self.proc.waitForStarted(1500)
        if self.proc and self.proc.state() == QProcess.ProcessState.Running: 
            self.cmd_active = True
            ev = getattr(self, "_step_done_event", None)
            if ev is not None:
                ev.clear()
            self.start_spinner()
            self.proc.write(f"{cmd}\n".encode())
        else:
            self._append_term_rich("[ERR] OpenROAD backend failed to start.")

    def update_view(self):
        try:
            self.fast_peeker.show_insts = self.chk_inst.isChecked(); self.fast_peeker.show_pins = self.chk_pins.isChecked()
            self.fast_peeker.show_macros = self.chk_macros.isChecked(); self.fast_peeker.show_tapcells = self.chk_tap.isChecked()
            self.fast_peeker.show_nets = self.chk_nets.isChecked(); self.fast_peeker.show_power = self.chk_power.isChecked()
            
            self.fast_peeker.redraw()
        except: pass

    def set_all_layers(self, visible: bool):
        for chk in [
            self.chk_layer_li1, self.chk_layer_m1, self.chk_layer_m2,
            self.chk_layer_m3, self.chk_layer_m4, self.chk_layer_m5,
            self.chk_layer_vias
        ]:
            chk.blockSignals(True)
            chk.setChecked(visible)
            chk.blockSignals(False)
        self.update_layer_view()

    def update_layer_view(self):
        try:
            layer_map = {
                "li1": self.chk_layer_li1.isChecked(),
                "M1": self.chk_layer_m1.isChecked(),
                "M2": self.chk_layer_m2.isChecked(),
                "M3": self.chk_layer_m3.isChecked(),
                "M4": self.chk_layer_m4.isChecked(),
                "M5": self.chk_layer_m5.isChecked(),
                "vias": self.chk_layer_vias.isChecked(),
            }
            if hasattr(self, 'layer_panel'):
                self.layer_panel.set_layer_visibility(layer_map)
            elif hasattr(self, 'fast_peeker'):
                if hasattr(self.fast_peeker, 'set_layer_visibility'):
                    self.fast_peeker.set_layer_visibility(layer_map)
                elif hasattr(self.fast_peeker, 'redraw'):
                    self.fast_peeker.redraw()
        except: pass
    
    def load_routed_design(self):
        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        def_path = os.path.join(proj_root, "results", "final_routed.def")
        if os.path.exists(def_path): 
            self.term_log.append(f"[SYS] Loading Routed Design from: {def_path}")
            self.fast_peeker.load_def_file(def_path)
            self.chk_nets.setChecked(True)
            self.fast_peeker.show_nets = True
            self.fast_peeker.redraw()
            self.viz_tabs.setCurrentIndex(0)
        else: self.term_log.append(f"[ERR] Routed file not found at: {def_path}")

    def launch_native_gui(self):
        or_bin = shutil.which("openroad")
        if not or_bin:
            for cand in ("/usr/local/bin/openroad", "/usr/bin/openroad", "/opt/openroad/bin/openroad"):
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    or_bin = cand
                    break
        if not or_bin:
            self.append_output("[ERR] OpenROAD binary not found in PATH.")
            return

        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        results_dir = os.path.join(proj_root, "results")
        os.makedirs(results_dir, exist_ok=True)
        view_tcl = os.path.join(results_dir, "_openroad_gui_launch.tcl")

        odb_path = None
        for fn in ("routed.odb", "filled.odb", "cts.odb", "placed.odb", "floorplan.odb", "checkpoint.odb"):
            cand = os.path.join(results_dir, fn)
            if os.path.isfile(cand):
                odb_path = cand
                break
        if not odb_path and os.path.isdir(results_dir):
            odbs = [
                os.path.join(results_dir, fn)
                for fn in os.listdir(results_dir)
                if fn.endswith(".odb") and os.path.isfile(os.path.join(results_dir, fn))
            ]
            if odbs:
                odbs.sort(key=lambda p: os.stat(p).st_mtime_ns, reverse=True)
                odb_path = odbs[0]

        def_path = None
        if not odb_path:
            for fn in ("routed.def", "filled.def", "cts.def", "placed.def", "floorplan.def", "temp.def"):
                cand = os.path.join(results_dir, fn)
                if os.path.isfile(cand):
                    def_path = cand
                    break
            if not def_path and os.path.isdir(results_dir):
                defs = [
                    os.path.join(results_dir, fn)
                    for fn in os.listdir(results_dir)
                    if fn.endswith(".def") and not fn.startswith(".") and os.path.isfile(os.path.join(results_dir, fn))
                ]
                if defs:
                    defs.sort(key=lambda p: os.stat(p).st_mtime_ns, reverse=True)
                    def_path = defs[0]

        tcl_content = ""
        if self.active_pdk:
            if self.active_pdk.get("tlef"):
                tcl_content += f'read_lef "{self.active_pdk["tlef"]}"\n'
            if self.active_pdk.get("lef"):
                tcl_content += f'read_lef "{self.active_pdk["lef"]}"\n'
                pdk_dir = os.path.dirname(self.active_pdk["lef"])
                libs_ref = os.path.abspath(os.path.join(pdk_dir, "..", ".."))
                io_dir = os.path.join(libs_ref, "pdk_io", "lef")
                if not os.path.isdir(io_dir):
                    io_dir = os.path.abspath(os.path.join(pdk_dir, "..", "pdk_io", "lef"))
                if os.path.isdir(io_dir):
                    io_lef_path = os.path.join(io_dir, "pdk_io.lef")
                    if os.path.isfile(io_lef_path):
                        tcl_content += f'read_lef "{io_lef_path}"\n'
            for lef in self._get_macro_files("lef"):
                tcl_content += f'read_lef "{lef}"\n'
            try:
                _pad_cfg_v = SSAForge.get_padring_config(self._get_active_pdk_ssa_paths()[0])
                if _pad_cfg_v:
                    tcl_content += 'set _db [::ord::get_db]\n'
                    tcl_content += 'set _has_site 0\n'
                    tcl_content += f'foreach _lib [$_db getLibs] {{ if {{[$_lib findSite "{_pad_cfg_v["site_name"]}"] != "NULL"}} {{ set _has_site 1; break }} }}\n'
                    tcl_content += f'if {{!$_has_site}} {{ make_fake_io_site -name {_pad_cfg_v["site_name"]} -width {float(_pad_cfg_v["site_w"]):g} -height {float(_pad_cfg_v["site_h"]):g} }}\n'
                    tcl_content += 'set _has_csite 0\n'
                    tcl_content += f'foreach _lib [$_db getLibs] {{ if {{[$_lib findSite "{_pad_cfg_v["corner_site_name"]}"] != "NULL"}} {{ set _has_csite 1; break }} }}\n'
                    tcl_content += f'if {{!$_has_csite}} {{ make_fake_io_site -name {_pad_cfg_v["corner_site_name"]} -width {float(_pad_cfg_v["corner_w"]):g} -height {float(_pad_cfg_v["corner_h"]):g} }}\n'
            except Exception:
                pass

        if odb_path:
            tcl_content += f'read_db "{odb_path.replace(chr(92), "/")}"\n'
            self.append_output(f"[SYS] Launching OpenROAD GUI with DB {os.path.basename(odb_path)}...")
        elif def_path:
            tcl_content += f'read_def -continue_on_errors "{def_path.replace(chr(92), "/")}"\n'
            self.append_output(f"[SYS] Launching OpenROAD GUI with DEF {os.path.basename(def_path)}...")
        else:
            self.append_output("[INFO] No .odb or .def layout artifact found in results/; opening empty OpenROAD GUI.")

        with open(view_tcl, "w", encoding="utf-8") as f:
            f.write(tcl_content)
        subprocess.Popen([or_bin, "-gui", view_tcl], cwd=proj_root)
    
    def force_refresh_view(self):
        if self.viz_tabs.currentIndex() != 0:
            return  # Do not waste cycles parsing DEF if viewer tab is not active
        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        temp_def = os.path.join(proj_root, "results", "temp.def")
        def_path = getattr(self, "_active_def_path", None)
        if not def_path or not os.path.exists(def_path):
            def_path = temp_def
        if os.path.exists(def_path):
            active_stack_idx = self.viz_stack.currentIndex() if hasattr(self, 'viz_stack') else 0
            if active_stack_idx == 0:
                self.fast_peeker.load_def_file(def_path)
            elif active_stack_idx == 1 and hasattr(self, 'layer_panel'):
                pending = getattr(self, "_pending_layer_def", None)
                if pending:
                    p_def, p_key = pending
                    self._pending_layer_def = None
                    if os.path.exists(p_def) and getattr(self, "_layer_panel_cache", None) != p_key:
                        if hasattr(self.layer_panel, "load_def_async"):
                            self.layer_panel.load_def_async(p_def)
                        else:
                            self.layer_panel.load_layout_from_opendb(p_def)
                        self._layer_panel_cache = p_key
                else:
                    self.layer_panel.load_layout_from_opendb(def_path)

    def load_checkpoint(self):
        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        last_step = self.ide.project_config.get('last_backend_step', '')
        if last_step in ["Place", "CTS"]:
            def_path = os.path.join(proj_root, "results", "temp.def").replace("\\", "/")
            if os.path.exists(def_path):
                self.term_log.append(f"[SYS] Last step was {last_step}. Showing from def instead to avoid DB bugs...")
                self.resume_def = def_path
                self.run_flow_step("Init", bypass_prompt=True)
                return True

        db_path = os.path.join(proj_root, "results", "checkpoint.odb").replace("\\", "/")
        if os.path.exists(db_path):
            self.term_log.append(f"[SYS] Loading Checkpoint from {db_path}...")
            self.send_command_internal(f"read_db \"{db_path}\"")
            
            # Restore STA context (Liberty & SDC)
            if self.active_pdk:
                target_corners = getattr(self, 'selected_mcmm_corners', {})
                if not target_corners:
                    target_corners = self.active_pdk.get('corners', {})
                if target_corners:
                    target_corners = {k: v for k, v in target_corners.items() if v and os.path.isfile(v)}
                if not target_corners and self.active_pdk.get('lib') and os.path.isfile(self.active_pdk['lib']):
                    target_corners = {self.active_pdk.get('corner', 'default'): self.active_pdk['lib']}
                if target_corners and len(target_corners) > 1:
                    corner_names = list(target_corners.keys())
                    self.send_command_internal("catch { suppress_message STA 1140 }")
                    self.send_command_internal(f"define_corners {' '.join(corner_names)}")
                    for c_name, lib_path in target_corners.items():
                        self.send_command_internal(f'read_liberty -corner {c_name} "{self._make_portable_pdk_path(lib_path)}"')
                    seen_mlibs = set()
                    for lib in self._get_macro_files("lib"):
                        if lib not in seen_mlibs:
                            seen_mlibs.add(lib)
                            for c_name in corner_names:
                                self.send_command_internal(f'read_liberty -corner {c_name} "{self._make_portable_pdk_path(lib)}"')
                else:
                    self.send_command_internal(f"read_liberty \"{self.active_pdk['lib']}\"")
                    seen_mlibs = set()
                    for lib in self._get_macro_files("lib"):
                        if lib not in seen_mlibs:
                            seen_mlibs.add(lib)
                            self.send_command_internal(f"read_liberty \"{lib}\"")
            
            ctx = self.ide.get_context()[0] or "top"
            import glob
            sdc_files = glob.glob(os.path.join(proj_root, "source", "*.sdc"))
            if sdc_files:
                self.send_command_internal(f"read_sdc \"{sdc_files[0].replace(chr(92), '/')}\"")
                
            self.force_refresh_view(); return True
        return False

    def save_checkpoint(self):
        if not self.proc: return
        proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
        db_path = os.path.join(proj_root, "results", "checkpoint.odb").replace("\\", "/")
        self.term_log.append(f"[SYS] Saving Checkpoint to {db_path}...")
        self.send_command_internal(f"write_db \"{db_path}\"")



    def set_viewer_mode(self, mode: str):
        """Switches between Instance-Wise (0) and Layer-Wise (1) with in-place sidebar swapping."""
        if not hasattr(self, 'sidebar_stack'):
            return
        idx = 1 if mode in ["layer", "layer-wise", "layer_wise", 1] else 0
        self.sidebar_stack.setCurrentIndex(idx)
        if hasattr(self, 'viz_stack'):
            self.viz_stack.setCurrentIndex(idx)
        if idx == 1:
            # Layer-wise view: flush any deferred pending DEF or load active DEF, then emphasize physical wires
            pending = getattr(self, "_pending_layer_def", None)
            if pending and hasattr(self, 'layer_panel'):
                p_def, p_key = pending
                self._pending_layer_def = None
                if os.path.exists(p_def) and getattr(self, "_layer_panel_cache", None) != p_key:
                    if hasattr(self.layer_panel, "load_def_async"):
                        self.layer_panel.load_def_async(p_def)
                    else:
                        self.layer_panel.load_layout_from_opendb(p_def)
                    self._layer_panel_cache = p_key
            else:
                proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
                temp_def = os.path.join(proj_root, "results", "temp.def")
                def_path = getattr(self, "_active_def_path", None)
                if not def_path or not os.path.exists(def_path):
                    def_path = temp_def
                if os.path.exists(def_path) and hasattr(self, 'layer_panel'):
                    self.layer_panel.load_layout_from_opendb(def_path)
            self.update_layer_view()
        else:
            # Instance-wise view: restore standard cell & macro view
            proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
            temp_def = os.path.join(proj_root, "results", "temp.def")
            def_path = getattr(self, "_active_def_path", None)
            if not def_path or not os.path.exists(def_path):
                def_path = temp_def
            if os.path.exists(def_path) and hasattr(self, 'fast_peeker'):
                self.fast_peeker.load_def_file(def_path)
            self.update_view()
