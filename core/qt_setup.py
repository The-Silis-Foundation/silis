import os
import sys

import glob
import re

# Locate the actual silis repository root containing third-party/ and silis.py
_curr_dir = os.path.dirname(os.path.abspath(__file__))
while _curr_dir != "/" and not os.path.isdir(os.path.join(_curr_dir, "third-party")):
    _curr_dir = os.path.dirname(_curr_dir)
REPO_ROOT = _curr_dir if os.path.isdir(os.path.join(_curr_dir, "third-party")) else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 0. Auto-configure DISPLAY, XAUTHORITY, and QT_QPA_PLATFORM for seamless GUI display
def configure_display_and_auth():
    if not os.environ.get("DISPLAY"):
        sockets = glob.glob("/tmp/.X11-unix/X*")
        nums = []
        for s in sockets:
            m = re.search(r'X(\d+)', os.path.basename(s))
            if m:
                nums.append(int(m.group(1)))
        if nums:
            disp_num = 1 if 1 in nums else sorted(nums)[0]
            os.environ["DISPLAY"] = f":{disp_num}"
        else:
            os.environ["DISPLAY"] = ":1"

    if not os.environ.get("XAUTHORITY"):
        uid = os.getuid()
        cands = [
            f"/run/user/{uid}/gdm/Xauthority",
            f"/run/user/{uid}/Xauthority",
            os.path.expanduser("~/.Xauthority")
        ]
        for c in cands:
            if os.path.isfile(c) and os.access(c, os.R_OK):
                os.environ["XAUTHORITY"] = c
                break

    if "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "xcb"

    # Force software rendering in Chromium to eliminate GBM/Vulkan driver crashes across arbitrary Linux GPUs/VMs
    _chromium_flags = "--disable-logging --log-level=3 --disable-gpu"
    if (hasattr(os, "geteuid") and os.geteuid() == 0) or os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        _chromium_flags += " --no-sandbox"
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", _chromium_flags)

configure_display_and_auth()

# 1. PDK Root default inside project directory
if "PDK_ROOT" not in os.environ:
    os.environ["PDK_ROOT"] = os.path.join(REPO_ROOT, "third-party", "pdks")
try:
    os.makedirs(os.environ["PDK_ROOT"], exist_ok=True)
except Exception:
    pass

# 1b. Third-party plugins, ordlibs, verilator, and binaries
THIRD_PARTY_PLUGINS = os.path.join(REPO_ROOT, "third-party", "plugins")
THIRD_PARTY_ORDLIBS = os.path.join(REPO_ROOT, "third-party", "ordlibs")
THIRD_PARTY_BIN = os.path.join(REPO_ROOT, "third-party", "bin")
THIRD_PARTY_VERILATOR = os.path.join(REPO_ROOT, "third-party", "share", "verilator")

os.environ["YOSYS_PLUGINS"] = THIRD_PARTY_PLUGINS
if os.path.isdir(THIRD_PARTY_VERILATOR):
    os.environ["VERILATOR_ROOT"] = THIRD_PARTY_VERILATOR

ghdl_prefix = os.path.join(THIRD_PARTY_PLUGINS, "ghdl", "gcc", "vhdl")
if os.path.isdir(ghdl_prefix):
    os.environ["GHDL_PREFIX"] = ghdl_prefix

cur_ld = os.environ.get("LD_LIBRARY_PATH", "")
ld_paths = [p for p in [THIRD_PARTY_ORDLIBS, THIRD_PARTY_PLUGINS] if os.path.isdir(p)]
for p in ld_paths:
    if p not in cur_ld:
        cur_ld = f"{p}:{cur_ld}" if cur_ld else p
os.environ["LD_LIBRARY_PATH"] = cur_ld

cur_path = os.environ.get("PATH", "")
if THIRD_PARTY_BIN not in cur_path:
    os.environ["PATH"] = f"{THIRD_PARTY_BIN}:{cur_path}"

# 1c. Automated Tcl & tclreadline discovery for OpenROAD / OpenSTA
THIRD_PARTY_TCL = os.path.join(REPO_ROOT, "third-party", "tcl")
appdir = os.environ.get("APPDIR")
tcl_candidates = [
    THIRD_PARTY_TCL,
    os.path.join(appdir, "third-party", "tcl") if appdir else "",
    os.path.join(appdir, "usr", "lib", "tcltk", "x86_64-linux-gnu") if appdir else "",
    os.path.join(appdir, "usr", "lib", "tcltk") if appdir else "",
    os.path.join(appdir, "opt", "python", "lib") if appdir else "",
    "/usr/lib/tcltk/x86_64-linux-gnu",
    "/usr/lib/tcltk",
    "/usr/share/tcltk",
]
valid_tcl_dirs = [d for d in tcl_candidates if d and os.path.isdir(d)]
cur_tcllib = os.environ.get("TCLLIBPATH", "")
for d in valid_tcl_dirs:
    if d not in cur_tcllib:
        cur_tcllib = f"{d} {cur_tcllib}".strip()
if cur_tcllib:
    os.environ["TCLLIBPATH"] = cur_tcllib

for d in valid_tcl_dirs:
    rl_cand = os.path.join(d, "tclreadline2.3.8")
    if os.path.isdir(rl_cand):
        os.environ["TCLRL_LIBRARY"] = rl_cand
        break

# 2. Ensure REPO_ROOT is first on sys.path
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
elif sys.path[0] != REPO_ROOT:
    sys.path.remove(REPO_ROOT)
    sys.path.insert(0, REPO_ROOT)

# 3. Add engine directories to sys.path
_core_dir = os.path.join(REPO_ROOT, "core") if os.path.isdir(os.path.join(REPO_ROOT, "core")) else REPO_ROOT
if _core_dir not in sys.path:
    sys.path.insert(0, _core_dir)

_engine_subdirs = [
    "terminal", "clocktreeviewer", "synthengine", 
    "backendflow/fast_viewer", "backendflow/siliconpeeker",
    "editor", "schematicviewer", "third-party/GDS3D"
]
for _sub in _engine_subdirs:
    _p = os.path.join(_core_dir, _sub) if os.path.isdir(os.path.join(_core_dir, _sub)) else os.path.join(REPO_ROOT, _sub)
    if _p not in sys.path:
        sys.path.append(_p)

# 4. Dynamic QtWebEngine discovery
def setup_qt_webengine():
    appdir = os.environ.get("APPDIR")
    candidate_procs = []
    
    # Check AppImage layout
    if appdir:
        candidate_procs.extend([
            os.path.join(appdir, "usr", "lib", "qt6", "libexec", "QtWebEngineProcess"),
            os.path.join(appdir, "opt", "python", "lib", f"python{sys.version_info.major}.{sys.version_info.minor}", "site-packages", "PyQt6", "Qt6", "libexec", "QtWebEngineProcess"),
        ])
    
    # Check user-local PyQt6 package
    candidate_procs.append(os.path.expanduser(f"~/.local/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages/PyQt6/Qt6/libexec/QtWebEngineProcess"))

    # Check installed PyQt6 package
    try:
        import PyQt6
        candidate_procs.append(os.path.join(os.path.dirname(PyQt6.__file__), "Qt6", "libexec", "QtWebEngineProcess"))
    except Exception:
        pass
        
    # Standard system fallbacks
    candidate_procs.extend([
        "/usr/lib/qt6/libexec/QtWebEngineProcess",
        "/usr/lib/x86_64-linux-gnu/qt6/libexec/QtWebEngineProcess",
        "/usr/local/lib/qt6/libexec/QtWebEngineProcess"
    ])
    
    for p in candidate_procs:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            os.environ["QTWEBENGINEPROCESS_PATH"] = p
            base = os.path.dirname(os.path.dirname(p))
            res_dir = os.path.join(base, "resources")
            loc_dir = os.path.join(base, "translations", "qtwebengine_locales")
            if os.path.isdir(res_dir):
                os.environ["QTWEBENGINE_RESOURCES_PATH"] = res_dir
            if os.path.isdir(loc_dir):
                os.environ["QTWEBENGINE_LOCALES_PATH"] = loc_dir
            break

setup_qt_webengine()

# 5. Enable context sharing and WebEngine pre-init across all execution modes
try:
    from PyQt6.QtCore import QCoreApplication, Qt
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
    try:
        from PyQt6.QtQuick import QQuickWindow, QSGRendererInterface
        if hasattr(QSGRendererInterface.GraphicsApi, "OpenGLRhi"):
            QQuickWindow.setGraphicsApi(QSGRendererInterface.GraphicsApi.OpenGLRhi)
    except Exception:
        pass
    try:
        import PyQt6.QtWebEngineWidgets
    except Exception:
        pass
except Exception:
    pass
