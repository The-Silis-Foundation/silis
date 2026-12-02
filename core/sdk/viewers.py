"""
silis/sdk/viewers.py
Standalone Window Viewers for Silis ASIC Artifacts.
Provides dedicated QMainWindow wrappers with standard window controls (minimize,
maximize, close), zoom/pan controls, and search for:
- Physical Layouts (DEF) via FastSiliconPeeker / SiliconPeeker
- 3D GDSII Structures via GDS3D
- Digital Waveforms via SignalPeeker (VCD)
- RTL / Gate Schematics via SilisSchematic
- Full GUI Environment via open_gui()
"""

import os
import sys
from typing import Optional, Any, Union, Dict

try:
    from PyQt6.QtWidgets import (
        QApplication,
        QMainWindow,
        QWidget,
        QVBoxLayout,
        QHBoxLayout,
        QPushButton,
        QLineEdit,
        QLabel,
        QToolBar,
        QFileDialog,
        QMessageBox,
        QDialog,
        QComboBox,
    )
    from PyQt6.QtCore import Qt, QSize
    from PyQt6.QtGui import QAction, QIcon
except ImportError:
    QApplication = QMainWindow = QWidget = QVBoxLayout = QHBoxLayout = object
    QPushButton = QLineEdit = QLabel = QToolBar = QFileDialog = QMessageBox = QDialog = QComboBox = object
    Qt = QSize = QAction = QIcon = None

try:
    from cli.flow import find_project_file
except ImportError:
    try:
        from cli_flow import find_project_file
    except ImportError:
        from core.cli.flow import find_project_file


import subprocess

_APP_INSTANCE: Optional[QApplication] = None


def _ensure_desktop_env():
    """
    Auto-detects and configures X11 DISPLAY and XAUTHORITY so GUI windows
    always appear on the user's active desktop without any manual environment setup.
    """
    if os.environ.get("SILIS_HEADLESS_TEST") == "1":
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        return

    if "DISPLAY" not in os.environ or not os.environ["DISPLAY"]:
        if os.path.exists("/tmp/.X11-unix"):
            sockets = sorted([s for s in os.listdir("/tmp/.X11-unix") if s.startswith("X")])
            if sockets:
                os.environ["DISPLAY"] = sockets[-1].replace("X", ":")
        if "DISPLAY" not in os.environ or not os.environ["DISPLAY"]:
            os.environ["DISPLAY"] = ":0"
    
    if "XAUTHORITY" not in os.environ or not os.environ["XAUTHORITY"]:
        for cand in [
            f"/run/user/{os.getuid()}/gdm/Xauthority",
            "/run/user/1000/gdm/Xauthority",
            os.path.expanduser("~/.Xauthority"),
        ]:
            if os.path.isfile(cand):
                os.environ["XAUTHORITY"] = cand
                break

    # If QT_QPA_PLATFORM was offscreen, clear it for visible desktop rendering
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen" and os.environ.get("SILIS_HEADLESS_TEST") != "1":
        del os.environ["QT_QPA_PLATFORM"]


def _ensure_app() -> QApplication:
    """Ensures a persistent QApplication instance is initialized for visible desktop UI."""
    global _APP_INSTANCE
    _ensure_desktop_env()
    app = QApplication.instance()
    if not app:
        is_headless = (
            os.environ.get("SILIS_HEADLESS_TEST") == "1"
            or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
        )
        platform_arg = "offscreen" if is_headless else "xcb"
        _APP_INSTANCE = QApplication(["silis", "-platform", platform_arg])
        app = _APP_INSTANCE
    else:
        _APP_INSTANCE = app
    return app


def _resolve_viewer_def(target: Any = None) -> str:
    """Resolves authoritative DEF or ODB file from a Project object, directory, file path, or active session."""
    if target is None:
        try:
            from .project import Project
            proj = Project()
            c = proj.get_def()
            if c and os.path.isfile(c):
                return os.path.abspath(c)
        except Exception:
            pass

    if hasattr(target, "get_def"):
        c = target.get_def()
        if c and os.path.isfile(c):
            return os.path.abspath(c)

    if hasattr(target, "primary_def") and target.primary_def:
        if os.path.isfile(target.primary_def):
            return os.path.abspath(target.primary_def)

    if target is None:
        raise FileNotFoundError("Could not resolve any valid layout DEF file or active project.")

    abs_path = os.path.abspath(str(target))
    if os.path.isfile(abs_path) and abs_path.endswith(".silisproj"):
        abs_path = os.path.dirname(abs_path)
    if os.path.isdir(abs_path):
        resolved = None
        try:
            from .project import Project
            proj_cand = Project(abs_path)
            resolved = proj_cand.get_def()
        except Exception:
            try:
                from silis.core.sdk.project import Project
                proj_cand = Project(abs_path)
                resolved = proj_cand.get_def()
            except Exception:
                pass

        if not resolved or not os.path.isfile(resolved):
            res_dir = os.path.join(abs_path, "results") if os.path.isdir(os.path.join(abs_path, "results")) else abs_path
            import glob
            all_defs = glob.glob(os.path.join(res_dir, "*.def")) + glob.glob(os.path.join(abs_path, "*.def"))
            valid_defs = list(set([f for f in all_defs if os.path.isfile(f) and os.path.getsize(f) > 0]))
            if valid_defs:
                temp_cands = [f for f in valid_defs if os.path.basename(f) == "temp.def"]
                milestone_names = ["filled.def", "routed.def", "cts.def", "placed.def", "floorplan.def", "floorplanned.def"]
                milestone_matches = []
                for m in milestone_names:
                    matched = [f for f in valid_defs if f.endswith(m)]
                    if matched:
                        milestone_matches.append(max(matched, key=os.path.getmtime))
                if temp_cands and (not milestone_matches or os.path.getmtime(temp_cands[0]) >= os.path.getmtime(milestone_matches[0])):
                    resolved = temp_cands[0]
                elif milestone_matches:
                    resolved = max(milestone_matches, key=os.path.getmtime)
                else:
                    resolved = max(valid_defs, key=os.path.getmtime)

        if resolved and os.path.isfile(resolved):
            return os.path.abspath(resolved)
        return abs_path

    return abs_path


# ------------------------------------------------------------------------------
# 1. Layout Viewer (DEF)
# ------------------------------------------------------------------------------
def view_layout(
    def_path: Optional[Any] = None,
    parent: Optional[QWidget] = None,
    title: Optional[str] = None,
    show: bool = True,
    detach: Optional[bool] = None,
    heatmap: Optional[str] = None,
    show_rulers: bool = False,
    show_flightlines: bool = False,
) -> Any:
    """
    Opens a standalone window showing SiliconPeeker / FastSiliconPeeker canvas
    with zoom, pan, search controls, heatmap overlays (IR Drop, Congestion, Power),
    and distance rulers.
    
    By default (detach=None), when called standalone with show=True, it automatically
    launches in a detached interactive desktop process so pipeline scripts don't freeze
    and users never have to configure DISPLAY, XAUTHORITY, or subprocess wrappers.
    Pass detach=False to construct and return a QMainWindow in-process.
    """
    _ensure_desktop_env()
    abs_def = _resolve_viewer_def(def_path)

    win_title = title or f"Silis SiliconPeeker Layout — {os.path.basename(abs_def)}"

    if detach is None:
        detach = (show and parent is None)

    if detach:
        silis_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        repo_root = os.path.dirname(silis_dir)
        hm_arg = heatmap or ""
        launcher_script = (
            "import sys, os; "
            "repo_root = sys.argv[1]; silis_dir = sys.argv[2]; abs_def = sys.argv[3]; win_title = sys.argv[4]; hm = sys.argv[5] or None; "
            "sys.path.insert(0, silis_dir); sys.path.insert(0, repo_root); import silis; "
            "from PyQt6.QtWidgets import QApplication; "
            "app = QApplication(sys.argv); "
            "win = silis.view_layout(abs_def, title=win_title, show=True, detach=False, heatmap=hm); "
            "win.resize(1150, 800); win.show(); win.raise_(); win.activateWindow(); "
            "sys.exit(app.exec())"
        )
        cmd = [sys.executable, "-c", launcher_script, repo_root, silis_dir, abs_def, win_title, hm_arg]
        env = os.environ.copy()
        _ensure_desktop_env()
        env["DISPLAY"] = os.environ.get("DISPLAY", ":0")
        if "XAUTHORITY" in os.environ:
            env["XAUTHORITY"] = os.environ["XAUTHORITY"]
        env["QT_QPA_PLATFORM"] = "xcb"
        proc = subprocess.Popen(cmd, env=env, start_new_session=True)
        print(f"[SILIS] Desktop SiliconPeeker Layout window launched (PID: {proc.pid})")
        return proc
    _ensure_app()

    win = QMainWindow(parent)
    win.setWindowFlags(
        Qt.WindowType.Window
        | Qt.WindowType.WindowMinMaxButtonsHint
        | Qt.WindowType.WindowCloseButtonHint
    )
    win.setWindowTitle(win_title)
    win.resize(1150, 780)

    # Central Container
    central = QWidget(win)
    layout = QVBoxLayout(central)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)

    # Use high-performance FastSiliconPeeker (C++ native FastLayoutViewer)
    from backendflow.siliconpeeker.peeker import FastSiliconPeeker

    peeker = FastSiliconPeeker(parent=central)
    if not getattr(peeker, "core", None):
        raise RuntimeError(
            "FastSiliconPeeker native C++ engine ('fast_layout_viewer') is not built or failed to load. "
            "Please compile the native C++ modules in core/backendflow/fast_viewer/."
        )

    # Top Toolbar for Zoom / Search Controls
    tb = QToolBar("Layout Controls", win)
    tb.setIconSize(QSize(18, 18))
    tb.setMovable(False)
    tb.setStyleSheet("background: #252526; color: #f0f0f0; border-bottom: 1px solid #3c3c3c;")

    act_zoom_in = QAction("Zoom In", win)
    act_zoom_out = QAction("Zoom Out", win)
    act_fit = QAction("Fit", win)
    act_reload = QAction("Reload", win)

    def do_zoom_in():
        if hasattr(peeker, "scale"):
            peeker.scale(1.25, 1.25)
        elif hasattr(peeker, "core") and peeker.core:
            peeker.core.pan_to(peeker.core.get_center_x(), peeker.core.get_center_y(), peeker.core.get_zoom() * 1.25)

    def do_zoom_out():
        if hasattr(peeker, "scale"):
            peeker.scale(0.8, 0.8)
        elif hasattr(peeker, "core") and peeker.core:
            peeker.core.pan_to(peeker.core.get_center_x(), peeker.core.get_center_y(), peeker.core.get_zoom() * 0.8)

    def do_fit():
        if hasattr(peeker, "fit_with_slack"):
            peeker.fit_with_slack()
        elif hasattr(peeker, "core") and peeker.core:
            peeker.core.fit_in_view()

    def do_reload():
        if os.path.isfile(abs_def):
            peeker.load_def_file(abs_def)

    act_zoom_in.triggered.connect(do_zoom_in)
    act_zoom_out.triggered.connect(do_zoom_out)
    act_fit.triggered.connect(do_fit)
    act_reload.triggered.connect(do_reload)

    tb.addAction(act_zoom_in)
    tb.addAction(act_zoom_out)
    tb.addAction(act_fit)
    tb.addAction(act_reload)
    tb.addSeparator()

    # Search Box in Toolbar
    search_lbl = QLabel("  Find: ", win)
    search_lbl.setStyleSheet("color: #ccc; font-size: 11px;")
    tb.addWidget(search_lbl)

    search_input = QLineEdit(win)
    search_input.setPlaceholderText("Instance / Macro...")
    search_input.setFixedWidth(160)
    search_input.setStyleSheet("background: #1e1e1e; color: #fff; border: 1px solid #555; padding: 2px 6px; border-radius: 3px;")

    def on_search():
        txt = search_input.text().strip()
        if hasattr(peeker, "on_search_instance"):
            peeker.on_search_instance(txt)

    search_input.returnPressed.connect(on_search)
    tb.addWidget(search_input)

    btn_search = QPushButton("Search", win)
    btn_search.setStyleSheet("background: #388bfd; color: white; padding: 2px 8px; border-radius: 3px; font-size: 11px;")
    btn_search.clicked.connect(on_search)
    tb.addWidget(btn_search)
    tb.addSeparator()

    # Heatmap Selector in Toolbar
    hm_lbl = QLabel(" Heatmap: ", win)
    hm_lbl.setStyleSheet("color: #ccc; font-size: 11px;")
    tb.addWidget(hm_lbl)

    hm_combo = QComboBox(win)
    hm_combo.setStyleSheet("background: #1e1e1e; color: #fff; border: 1px solid #555; padding: 2px 6px; border-radius: 3px; font-size: 11px;")
    hm_items = [
        ("None", "none"),
        ("Static IR Drop (::psm)", "ir_drop"),
        ("Routing Congestion", "congestion"),
        ("Cell Density", "density"),
        ("Power Density", "power_density"),
        ("Pin Density", "pin_density"),
    ]
    for label, mode_key in hm_items:
        hm_combo.addItem(label, mode_key)

    def on_hm_changed(idx):
        mode_key = hm_combo.itemData(idx)
        if hasattr(peeker, "set_heatmap_mode"):
            peeker.set_heatmap_mode(mode_key)

    hm_combo.currentIndexChanged.connect(on_hm_changed)
    tb.addWidget(hm_combo)

    # Nets Toggle Action
    act_nets = QAction("Signals/Wires", win)
    act_nets.setCheckable(True)
    act_nets.setChecked(True)
    def on_toggle_nets(checked):
        peeker.show_nets = checked
        if hasattr(peeker, "redraw"):
            peeker.redraw()
    act_nets.toggled.connect(on_toggle_nets)
    tb.addAction(act_nets)

    # Ruler Toggle Action
    act_ruler = QAction("Ruler", win)
    act_ruler.setCheckable(True)
    act_ruler.setChecked(show_rulers)
    def on_toggle_ruler(checked):
        if hasattr(peeker, "toggle_ruler"):
            peeker.toggle_ruler(checked)
    act_ruler.toggled.connect(on_toggle_ruler)
    tb.addAction(act_ruler)

    win.addToolBar(tb)

    layout.addWidget(peeker)
    win.setCentralWidget(central)

    # Load File
    if os.path.isfile(abs_def):
        peeker.load_def_file(abs_def)
        if hasattr(peeker, "fit_with_slack"):
            peeker.fit_with_slack()
        elif hasattr(peeker, "core") and peeker.core:
            peeker.core.fit_in_view()

    # Apply initial heatmap if specified
    if heatmap:
        target_mode = str(heatmap).lower()
        for idx in range(hm_combo.count()):
            if hm_combo.itemData(idx) == target_mode or target_mode in hm_combo.itemText(idx).lower():
                hm_combo.setCurrentIndex(idx)
                break
        if hasattr(peeker, "set_heatmap_mode"):
            peeker.set_heatmap_mode(target_mode)

    if show_rulers and hasattr(peeker, "toggle_ruler"):
        peeker.toggle_ruler(True)

    win.peeker_widget = peeker

    if show:
        win.show()
    return win


# ------------------------------------------------------------------------------
# 2. 3D GDS Viewer
# ------------------------------------------------------------------------------
def view_gds3d(
    gds_path: Optional[Any] = None,
    tech_path: Optional[str] = None,
    parent: Optional[QWidget] = None,
    title: Optional[str] = None,
    show: bool = True,
    detach: Optional[bool] = None,
    fallback_def: Optional[str] = None,
) -> Any:
    """
    Opens a standalone QMainWindow showing the hardware-accelerated native 3D GDSII viewer.
    """
    _ensure_desktop_env()
    proj_fallback_def = ""
    if gds_path is None:
        from .project import Project
        proj = Project()
        proj_def = proj.get_def() if hasattr(proj, "get_def") else None
        resolved = proj.get_gds() or proj_def
        if not resolved or not os.path.isfile(resolved):
            raise FileNotFoundError("Could not find GDS or DEF layout file in active project.")
        abs_gds = os.path.abspath(resolved)
        if proj_def and os.path.isfile(proj_def) and os.path.abspath(proj_def) != abs_gds:
            proj_fallback_def = os.path.abspath(proj_def)
    elif hasattr(gds_path, "get_gds"):
        proj_def = gds_path.get_def() if hasattr(gds_path, "get_def") else None
        resolved = gds_path.get_gds() or proj_def
        if not resolved or not os.path.isfile(resolved):
            raise FileNotFoundError("Could not find GDS or DEF layout file in Project object.")
        abs_gds = os.path.abspath(resolved)
        if proj_def and os.path.isfile(proj_def) and os.path.abspath(proj_def) != abs_gds:
            proj_fallback_def = os.path.abspath(proj_def)
    else:
        cand_path = os.path.abspath(str(gds_path))
        if os.path.isfile(cand_path) and cand_path.endswith(".silisproj"):
            cand_path = os.path.dirname(cand_path)
        if os.path.isdir(cand_path):
            from .project import Project
            proj_cand = Project(cand_path)
            proj_def = proj_cand.get_def() if hasattr(proj_cand, "get_def") else None
            resolved_gds = proj_cand.get_gds() or proj_def
            if not resolved_gds or not os.path.isfile(resolved_gds):
                raise FileNotFoundError(
                    f"No GDS or DEF layout file found in project {cand_path}."
                )
            abs_gds = os.path.abspath(resolved_gds)
            if proj_def and os.path.isfile(proj_def) and os.path.abspath(proj_def) != abs_gds:
                proj_fallback_def = os.path.abspath(proj_def)
        else:
            abs_gds = cand_path

    if not os.path.isfile(abs_gds):
        raise FileNotFoundError(f"3D layout file not found: {abs_gds}")

    if fallback_def and not proj_fallback_def and os.path.isfile(fallback_def):
        proj_fallback_def = os.path.abspath(fallback_def)

    win_title = title or f"Silis GDS3D Viewer — {os.path.basename(abs_gds)}"

    if detach is None:
        detach = (show and parent is None and os.environ.get("SILIS_HEADLESS_TEST") != "1")

    if detach:
        silis_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        repo_root = os.path.dirname(silis_dir)
        launcher_script = (
            "import sys; "
            "repo_root = sys.argv[1]; silis_dir = sys.argv[2]; abs_gds = sys.argv[3]; win_title = sys.argv[4]; fb_def = sys.argv[5] or None; "
            "sys.path.insert(0, silis_dir); sys.path.insert(0, repo_root); import silis; "
            "from PyQt6.QtWidgets import QApplication; "
            "app = QApplication(sys.argv); "
            "win = silis.view_gds3d(abs_gds, title=win_title, show=True, detach=False, fallback_def=fb_def); "
            "win.resize(1150, 800); win.show(); win.raise_(); win.activateWindow(); "
            "sys.exit(app.exec())"
        )
        cmd = [sys.executable, "-c", launcher_script, repo_root, silis_dir, abs_gds, win_title, proj_fallback_def]
        env = os.environ.copy()
        env["DISPLAY"] = os.environ.get("DISPLAY", ":0")
        if "XAUTHORITY" in os.environ:
            env["XAUTHORITY"] = os.environ["XAUTHORITY"]
        env["QT_QPA_PLATFORM"] = "xcb"
        proc = subprocess.Popen(cmd, env=env, start_new_session=True)
        print(f"[SILIS] Desktop 3D Silicon Viewer window launched (PID: {proc.pid})")
        return proc

    _ensure_app()

    win = QMainWindow(parent)
    win.setWindowFlags(
        Qt.WindowType.Window
        | Qt.WindowType.WindowMinMaxButtonsHint
        | Qt.WindowType.WindowCloseButtonHint
    )
    win.setWindowTitle(win_title)
    win.resize(1150, 780)

    from backendflow.gdsviewer.gds3d import GDS3DPort

    gds_port = GDS3DPort(parent_ide=None)
    win.setCentralWidget(gds_port)

    from PyQt6.QtGui import QGuiApplication
    win.gds_port = gds_port
    win.loaded_gds = abs_gds

    # In headless offscreen test environments without a hardware OpenGL context,
    # avoid native OpenGL draw calls to prevent driver segfaults.
    is_offscreen = (
        os.environ.get("SILIS_HEADLESS_TEST") == "1"
        or (QGuiApplication.instance() and QGuiApplication.platformName() == "offscreen")
        or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
    )

    if os.path.isfile(abs_gds) and not is_offscreen:
        try:
            if tech_path and os.path.isfile(tech_path) and gds_port.core:
                gds_port.core.load_gds(abs_gds, os.path.abspath(tech_path), "")
            else:
                gds_port.load_gds(abs_gds, fallback_def=proj_fallback_def)
        except Exception as e:
            print(f"[GDS3D Warning] Failed to render 3D GDS: {e}")

    if show and not is_offscreen:
        win.show()
    return win


# ------------------------------------------------------------------------------
# 3. Waveform Viewer (VCD)
# ------------------------------------------------------------------------------
class _DummyIDE:
    """Lightweight adapter allowing SignalPeeker to run standalone."""
    def __init__(self, cwd: str):
        self.cwd = cwd

    def log_system(self, msg: str, tag: str = "INFO"):
        if str(tag).upper() in ("ERR", "ERROR"):
            sys.stderr.write(f"[{tag}] {msg}\n")


def view_waveforms(
    vcd_path: str,
    parent: Optional[QWidget] = None,
    title: Optional[str] = None,
    show: bool = True,
) -> QMainWindow:
    """
    Opens a standalone QMainWindow showing SignalPeeker for VCD waveform debugging.
    """
    _ensure_app()
    abs_vcd = os.path.abspath(vcd_path)
    win_title = title or f"Silis SignalPeeker — {os.path.basename(abs_vcd)}"

    win = QMainWindow(parent)
    win.setWindowFlags(
        Qt.WindowType.Window
        | Qt.WindowType.WindowMinMaxButtonsHint
        | Qt.WindowType.WindowCloseButtonHint
    )
    win.setWindowTitle(win_title)
    win.resize(1100, 650)

    from signalpeeker.code import SignalPeeker

    dummy_ide = _DummyIDE(os.path.dirname(abs_vcd))
    peeker = SignalPeeker(dummy_ide)
    win.setCentralWidget(peeker)

    from PyQt6.QtGui import QGuiApplication
    is_offscreen = (
        os.environ.get("SILIS_HEADLESS_TEST") == "1"
        or (QGuiApplication.instance() and QGuiApplication.platformName() == "offscreen")
        or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
    )

    if os.path.isfile(abs_vcd) and not is_offscreen:
        peeker.load_file(abs_vcd)

    win.signal_peeker = peeker

    if show and not is_offscreen:
        win.show()
    return win


# Backward-compatible alias
view_signal = view_waveforms


# ------------------------------------------------------------------------------
# 4. Schematic Viewer
# ------------------------------------------------------------------------------
def view_schematic(
    file_path: str,
    parent: Optional[QWidget] = None,
    title: Optional[str] = None,
    show: bool = True,
) -> QMainWindow:
    """
    Opens a standalone QMainWindow showing SilisSchematic.
    Supports JSON (digitaljs), SVG, or synthesized structural files.
    """
    _ensure_app()
    abs_path = os.path.abspath(file_path)
    win_title = title or f"Silis Schematic Viewer — {os.path.basename(abs_path)}"

    win = QMainWindow(parent)
    win.setWindowFlags(
        Qt.WindowType.Window
        | Qt.WindowType.WindowMinMaxButtonsHint
        | Qt.WindowType.WindowCloseButtonHint
    )
    win.setWindowTitle(win_title)
    win.resize(1100, 750)

    from schematicviewer.graphiccanvas import SilisSchematic

    schem = SilisSchematic(parent=win)

    # Top Toolbar
    tb = QToolBar("Schematic Controls", win)
    tb.setStyleSheet("background: #252526; color: #fff; border-bottom: 1px solid #333;")
    act_fit = QAction("↔ Fit In View", win)
    act_fit.triggered.connect(lambda: schem.fitInView())
    tb.addAction(act_fit)
    win.addToolBar(tb)

    win.setCentralWidget(schem)

    from PyQt6.QtGui import QGuiApplication
    is_offscreen = (
        os.environ.get("SILIS_HEADLESS_TEST") == "1"
        or (QGuiApplication.instance() and QGuiApplication.platformName() == "offscreen")
        or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
    )

    if os.path.isfile(abs_path) and not is_offscreen:
        if abs_path.endswith(".json"):
            schem.load_json(abs_path, "top", "block")
        elif abs_path.endswith(".svg"):
            schem.load_svg(abs_path)

    win.schem_widget = schem

    if show and not is_offscreen:
        win.show()
    return win


# ------------------------------------------------------------------------------
# 5. Full Silis GUI
# ------------------------------------------------------------------------------
def open_gui(
    project_path: Optional[str] = None,
    target_tab: Optional[str] = None,
    exec_loop: bool = False,
    show: bool = True,
    headless: Optional[bool] = None,
) -> QMainWindow:
    """
    Launches the full interactive SilisIDE window.
    """
    app = _ensure_app()

    proj_to_open = None
    if project_path:
        proj_to_open = find_project_file(project_path)
        if not proj_to_open and os.path.isdir(project_path):
            proj_to_open = os.path.abspath(project_path)

    import silis
    SilisIDE = getattr(silis, "SilisIDE", None)
    if not SilisIDE:
        from silis import SilisIDE
    from pdkmanagers.pdk.manager import SSAForge

    SSAForge.load_aliases()

    is_headless = (
        headless
        if headless is not None
        else (os.environ.get("SILIS_HEADLESS_TEST") == "1" or os.environ.get("QT_QPA_PLATFORM") == "offscreen")
    )
    window = SilisIDE(project_file=proj_to_open, headless=is_headless)

    if target_tab:
        t = target_tab.lower()
        if t in ["synth", "synthesis", "4"]:
            window.switch_world(0)
            if hasattr(window, 'tab_compile') and hasattr(window.tab_compile, 'bottom_tabs'):
                window.tab_compile.bottom_tabs.setCurrentIndex(1)
        elif t in ["schem", "schematic", "3"]:
            window.switch_world(0)
            window.generate_schematic()
        elif t in ["waves", "waveform", "2"]:
            window.switch_world(0)
            if hasattr(window, 'tab_compile') and hasattr(window.tab_compile, 'bottom_tabs'):
                window.tab_compile.bottom_tabs.setCurrentIndex(2)
        elif t in ["compile", "editor", "1"]:
            window.switch_world(0)
            if hasattr(window, 'tab_compile') and hasattr(window.tab_compile, 'bottom_tabs'):
                window.tab_compile.bottom_tabs.setCurrentIndex(0)
        elif t in ["layout", "backend", "floorplan", "place", "route"]:
            window.switch_world(1)
            window.backend_widget.viz_tabs.setCurrentIndex(0)

    _is_headless = os.environ.get("SILIS_HEADLESS_TEST") == "1" or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
    if show and not _is_headless:
        window.show()

    if exec_loop and not _is_headless:
        app.exec()
    return window


def _resolve_viewer_project_config(project_path: Optional[str] = None) -> Dict[str, Any]:
    """Resolves project configuration dictionary from explicit path or active/most-recent project."""
    from .project import Project
    if project_path:
        proj = Project.load(project_path)
        return proj.config if proj else {}
    proj_file = find_project_file(None)
    if proj_file:
        proj = Project.load(proj_file)
        return proj.config if proj else {}
    return {}


def open_floorplanner(
    project_path: Optional[str] = None,
    exec_loop: bool = True,
    show: bool = True,
) -> QDialog:
    """
    Launches the Interactive Floorplanner Studio dialog directly via the Python SDK.
    Enables visual die sizing, core margin tuning, macro placement/rotation,
    halo margin adjustments, and blockage creation.
    """
    app = _ensure_app()
    from pdkmanagers.pdk.manager import SSAForge
    from backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget

    pdk_mgr = SSAForge()
    p_cfg = _resolve_viewer_project_config(project_path)
    dialog = InteractiveFloorplannerWidget(p_cfg, pdk_mgr)
    _is_headless = os.environ.get("SILIS_HEADLESS_TEST") == "1" or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
    if show and not _is_headless:
        dialog.show()

    if exec_loop and not _is_headless:
        app.exec()
    return dialog


def open_ioplacer(
    project_path: Optional[str] = None,
    exec_loop: bool = True,
    show: bool = True,
) -> QDialog:
    """
    Launches the Silis I/O Placer Studio dialog directly via the Python SDK.
    Enables visual peripheral pin distribution, edge grouping, pitch tuning,
    wirebond pad ring generation (Single & Dual Staggered), and macro packaging.
    """
    app = _ensure_app()
    from pdkmanagers.pdk.manager import SSAForge
    from backendflow.floorplanner.ioplacer import IOPlacerDialog

    pdk_mgr = SSAForge()
    p_cfg = _resolve_viewer_project_config(project_path)
    dialog = IOPlacerDialog(p_cfg, pdk_mgr)
    _is_headless = os.environ.get("SILIS_HEADLESS_TEST") == "1" or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
    if show and not _is_headless:
        dialog.show()

    if exec_loop and not _is_headless:
        app.exec()
    return dialog


# ------------------------------------------------------------------------------
# 6. Third-Party EDA Viewers (Magic, KLayout, GTKWave, OpenROAD GUI)
# ------------------------------------------------------------------------------
def view_magic(gds_path: str, tech_path: Optional[str] = None, launch: bool = True) -> Optional[subprocess.Popen]:
    """
    Launches Magic VLSI layout GUI in an independent window displaying the given GDS.
    """
    if not launch or os.environ.get("SILIS_HEADLESS_TEST") == "1":
        return None
    _ensure_desktop_env()
    abs_gds = os.path.abspath(gds_path)
    if not os.path.isfile(abs_gds):
        raise FileNotFoundError(f"GDS file not found: {abs_gds}")

    # Discover PDK tech file if not supplied
    tech_file = tech_path
    if not tech_file:
        silis_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        parent_root = os.path.dirname(silis_root)
        cands = []
        for base in [silis_root, parent_root]:
            cands.extend([
                os.path.join(base, "third-party", "pdks", "volare", "sky130", "versions", "0fe599b2afb6708d281543108caf8310912f54af", "sky130A", "libs.tech", "magic", "sky130A.tech"),
                os.path.join(base, "third-party", "pdks", "volare", "sky130", "versions", "0fe599b2afb6708d281543108caf8310912f54af", "sky130A", "libs.tech", "magic", "sky130A.magicrc"),
                os.path.join(base, "third-party", "pdks", "sky130A", "libs.tech", "magic", "sky130A.tech"),
                os.path.join(base, "third-party", "pdks", "sky130A", "libs.tech", "magic", "sky130A.magicrc"),
            ])
        for c in cands:
            if os.path.isfile(c):
                tech_file = c
                break

    silis_pkg_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    bundled_magic = os.path.join(silis_pkg_root, "third-party", "bin", "magic")
    magic_bin = bundled_magic if os.path.isfile(bundled_magic) and os.access(bundled_magic, os.X_OK) else "magic"
    cmd = [magic_bin, "-d", "XR"]
    if tech_file and tech_file.endswith(".tech"):
        cmd.extend(["-T", tech_file])
    cmd.append(abs_gds)

    env = os.environ.copy()
    bundled_bin_dir = os.path.join(silis_pkg_root, "third-party", "bin")
    if os.path.isdir(bundled_bin_dir):
        env["PATH"] = bundled_bin_dir + os.pathsep + env.get("PATH", "")
    env["DISPLAY"] = os.environ.get("DISPLAY", ":0")
    if "XAUTHORITY" in os.environ:
        env["XAUTHORITY"] = os.environ["XAUTHORITY"]

    proc = subprocess.Popen(cmd, cwd=os.path.dirname(abs_gds), env=env, start_new_session=True)
    print(f"[SILIS] Magic GUI launched for '{os.path.basename(abs_gds)}' (PID: {proc.pid})")
    return proc


def view_gtkwave(vcd_path: str, launch: bool = True) -> Optional[subprocess.Popen]:
    """
    Launches GTKWave in an independent window displaying the given VCD simulation dump.
    """
    if not launch or os.environ.get("SILIS_HEADLESS_TEST") == "1":
        return None
    _ensure_desktop_env()
    abs_vcd = os.path.abspath(vcd_path)
    if not os.path.isfile(abs_vcd):
        raise FileNotFoundError(f"VCD file not found: {abs_vcd}")

    env = os.environ.copy()
    env["DISPLAY"] = os.environ.get("DISPLAY", ":0")
    if "XAUTHORITY" in os.environ:
        env["XAUTHORITY"] = os.environ["XAUTHORITY"]

    proc = subprocess.Popen(["gtkwave", abs_vcd], cwd=os.path.dirname(abs_vcd), env=env, start_new_session=True)
    print(f"[SILIS] GTKWave launched for '{os.path.basename(abs_vcd)}' (PID: {proc.pid})")
    return proc


def view_openroad_gui(def_or_odb_path: str, launch: bool = True) -> Optional[subprocess.Popen]:
    """
    Launches native OpenROAD GUI in an independent window displaying the routed DEF/ODB.
    """
    if not launch or os.environ.get("SILIS_HEADLESS_TEST") == "1":
        return None
    _ensure_desktop_env()
    abs_file = os.path.abspath(def_or_odb_path)
    if not os.path.isfile(abs_file):
        raise FileNotFoundError(f"DEF/ODB file not found: {abs_file}")

    env = os.environ.copy()
    env["DISPLAY"] = os.environ.get("DISPLAY", ":0")
    if "XAUTHORITY" in os.environ:
        env["XAUTHORITY"] = os.environ["XAUTHORITY"]

    if abs_file.endswith(".odb"):
        cmd = ["openroad", "-gui", "-db", abs_file]
    else:
        silis_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        parent_root = os.path.dirname(silis_root)
        cands_tlef = []
        cands_sc = []
        for base in [silis_root, parent_root]:
            cands_tlef.extend([
                os.path.join(base, "third-party", "pdks", "sky130A", "libs.ref", "sky130_fd_sc_hd", "techlef", "sky130_fd_sc_hd__nom.tlef"),
                os.path.join(base, "third-party", "pdks", "volare", "sky130", "versions", "0fe599b2afb6708d281543108caf8310912f54af", "sky130A", "libs.ref", "sky130_fd_sc_hd", "techlef", "sky130_fd_sc_hd__nom.tlef"),
            ])
            cands_sc.extend([
                os.path.join(base, "third-party", "pdks", "sky130A", "libs.ref", "sky130_fd_sc_hd", "lef", "sky130_fd_sc_hd.lef"),
                os.path.join(base, "third-party", "pdks", "volare", "sky130", "versions", "0fe599b2afb6708d281543108caf8310912f54af", "sky130A", "libs.ref", "sky130_fd_sc_hd", "lef", "sky130_fd_sc_hd.lef"),
            ])
        tlef = next((c for c in cands_tlef if os.path.isfile(c)), "")
        sc_lef = next((c for c in cands_sc if os.path.isfile(c)), "")
        
        # Look for IO LEFs and Macro LEFs
        io_lefs = []
        if sc_lef:
            libs_ref = os.path.abspath(os.path.join(os.path.dirname(sc_lef), "..", ".."))
            io_dir = os.path.join(libs_ref, "sky130_fd_io", "lef")
            if os.path.isdir(io_dir):
                for ef in ["sky130_fd_io.lef", "sky130_ef_io.lef"]:
                    fp = os.path.join(io_dir, ef)
                    if os.path.isfile(fp):
                        io_lefs.append(fp)
            sram_dir = os.path.join(libs_ref, "sky130_sram_macros", "lef")
            if os.path.isdir(sram_dir):
                for sf in os.listdir(sram_dir):
                    if sf.endswith(".lef"):
                        io_lefs.append(os.path.join(sram_dir, sf))
            for pf in [
                os.path.join(libs_ref, "sky130_power_switch", "lef", "power_switch.lef"),
                os.path.join(libs_ref, "sky130_fd_sc_hd", "lef", "sky130_power_switch.lef")
            ]:
                if os.path.isfile(pf):
                    io_lefs.append(pf)
        
        loader_script = os.path.join(os.path.dirname(abs_file), "_openroad_gui_loader.tcl")
        lines = []
        if tlef:
            lines.append(f'read_lef "{tlef}"')
        if sc_lef:
            lines.append(f'read_lef "{sc_lef}"')
        for il in io_lefs:
            lines.append(f'read_lef "{il}"')
        lines.append(f'read_def "{abs_file}"')
        lines.append('gui::show')
        with open(loader_script, "w") as f:
            f.write("\n".join(lines) + "\n")
        cmd = ["openroad", "-gui", loader_script]

    proc = subprocess.Popen(cmd, cwd=os.path.dirname(abs_file), env=env, start_new_session=True)
    print(f"[SILIS] OpenROAD Native GUI launched for '{os.path.basename(abs_file)}' (PID: {proc.pid})")
    return proc


# ------------------------------------------------------------------------------
# 8. OpenROAD C++ Native Layer Viewer
# ------------------------------------------------------------------------------
def view_layers(
    def_or_odb_path: Optional[Any] = None,
    parent: Optional[QWidget] = None,
    title: Optional[str] = None,
    show: bool = True,
    detach: Optional[bool] = None,
    layer_visibility: Optional[Dict[str, bool]] = None,
) -> Any:
    """
    Opens a standalone window hosting the high-performance OpenROAD C++ Layer Viewer
    (SilisNativeLayerViewer & LayerViewerPanel) with physical layer rendering,
    macro/standard cell internal pin/obstruction inspection, flightlines, and inspector panel.

    By default (detach=None), when called standalone with show=True, it automatically
    launches in a detached interactive desktop process so scripts never block.
    Pass detach=False to construct and return a QMainWindow in-process.
    """
    _ensure_desktop_env()
    abs_file = _resolve_viewer_def(def_or_odb_path)

    win_title = title or f"Silis OpenROAD Native Layer Viewer — {os.path.basename(abs_file)}"

    if detach is None:
        detach = (show and parent is None)

    if detach:
        sdk_dir = os.path.dirname(os.path.abspath(__file__))
        core_dir = os.path.dirname(sdk_dir)
        silis_dir = os.path.dirname(core_dir)
        repo_root = os.path.dirname(silis_dir)
        import json
        vis_json = json.dumps(layer_visibility or {})
        launcher_script = (
            "import sys, os, json; "
            "repo_root = sys.argv[1]; silis_dir = sys.argv[2]; core_dir = sys.argv[3]; abs_file = sys.argv[4]; win_title = sys.argv[5]; vis_json = sys.argv[6]; "
            "sys.path = [repo_root, silis_dir, core_dir] + [p for p in sys.path if 'silis' not in p]; import silis; "
            "from PyQt6.QtWidgets import QApplication; "
            "app = QApplication(sys.argv); "
            "layer_vis = json.loads(vis_json) if vis_json else None; "
            "win = silis.view_layers(abs_file, title=win_title, show=True, detach=False, layer_visibility=layer_vis); "
            "win.resize(1200, 800); win.show(); win.raise_(); win.activateWindow(); "
            "sys.exit(app.exec())"
        )
        cmd = [sys.executable, "-c", launcher_script, repo_root, silis_dir, core_dir, abs_file, win_title, vis_json]
        env = os.environ.copy()
        _ensure_desktop_env()
        env["DISPLAY"] = os.environ.get("DISPLAY", ":0")
        if "XAUTHORITY" in os.environ:
            env["XAUTHORITY"] = os.environ["XAUTHORITY"]
        env["QT_QPA_PLATFORM"] = "xcb"
        proc = subprocess.Popen(
            cmd,
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        print(f"[SILIS] Desktop OpenROAD Layer Viewer window launched (PID: {proc.pid})")
        return proc

    _ensure_app()
    from layer_viewer.layer_viewer_panel import LayerViewerPanel

    win = QMainWindow(parent)
    win.setWindowFlags(
        Qt.WindowType.Window
        | Qt.WindowType.WindowMinMaxButtonsHint
        | Qt.WindowType.WindowCloseButtonHint
    )
    win.setWindowTitle(win_title)
    win.resize(1200, 800)

    panel = LayerViewerPanel(ide=None, parent=win)
    win.setCentralWidget(panel)
    win.layer_panel = panel

    if os.path.isfile(abs_file):
        panel.load_layout_from_opendb(abs_file)

    if layer_visibility and hasattr(panel, "set_layer_visibility"):
        panel.set_layer_visibility(layer_visibility)

    if show:
        win.show()
    return win


