import os
import sys
from PyQt6.QtWidgets import *
from PyQt6.QtSvgWidgets import *
from PyQt6.QtCore import *
from PyQt6.QtGui import *

try:
    from core.debug_trace import ui_trace
except ImportError:
    from silis.core.debug_trace import ui_trace

_sch_dir = os.path.dirname(os.path.abspath(__file__))
if _sch_dir not in sys.path:
    sys.path.append(_sch_dir)
if os.path.join(_sch_dir, "build") not in sys.path:
    sys.path.append(os.path.join(_sch_dir, "build"))

try:
    import schematic_engine
except ImportError:
    schematic_engine = None

from PyQt6 import sip
from PyQt6.QtWebEngineWidgets import QWebEngineView
import json

class SilisSchematic(QWidget):
    module_clicked = pyqtSignal(str)
    schematic_action = pyqtSignal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(0,0,0,0)
        
        self.stack = QStackedWidget(self)
        self.fast_view = None
        self.native_fast_view = None
        self._engine_loaded = False
        self._pending_load = None
        self._last_loaded_schem = None
        self.layout.addWidget(self.stack)

    def ensure_engine(self):
        from PyQt6.QtGui import QGuiApplication
        app = QGuiApplication.instance()
        plat = QGuiApplication.platformName() if app else ""
        desktop_plat = plat.lower() in ("xcb", "wayland", "wayland-egl", "cocoa", "windows")
        is_offscreen = (
            os.environ.get("SILIS_HEADLESS_TEST") == "1"
            or (plat.lower() == "offscreen")
            or (not desktop_plat and os.environ.get("QT_QPA_PLATFORM") == "offscreen")
        )
        if is_offscreen:
            ui_trace(
                f"SilisSchematic.ensure_engine skipped (is_offscreen=True, platform={plat!r}, "
                f"SILIS_HEADLESS_TEST={os.environ.get('SILIS_HEADLESS_TEST')!r}, "
                f"QT_QPA_PLATFORM={os.environ.get('QT_QPA_PLATFORM')!r})"
            )
            return None
        if self.fast_view is not None:
            return self.fast_view
        if schematic_engine:
            try:
                self.fast_view = schematic_engine.SchematicViewerCore()
                ptr = self.fast_view.get_ptr()
                self.native_fast_view = sip.wrapinstance(ptr, QWebEngineView)
                self.stack.addWidget(self.native_fast_view)
                self.stack.setCurrentWidget(self.native_fast_view)
                self.native_fast_view.installEventFilter(self)
                self.native_fast_view.titleChanged.connect(self._on_title_changed)
                if hasattr(self.native_fast_view, "loadFinished"):
                    self.native_fast_view.loadFinished.connect(self._on_engine_load_finished)
                    self._start_engine_readiness_fallback()
                else:
                    self._engine_loaded = True
                html_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "digitaljs.html"))
                self.fast_view.init_url(html_path)
            except Exception as e:
                self.fast_view = None
                self.native_fast_view = QLabel(f"Schematic Engine offline: {e}")
                self.stack.addWidget(self.native_fast_view)
        else:
            self.fast_view = None
            self.native_fast_view = QLabel("Failed to load C++ Schematic Engine. Please recompile.")
            self.native_fast_view.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.stack.addWidget(self.native_fast_view)
        return self.fast_view

    def _on_title_changed(self, title):
        prefix = "SILIS_SCHEM_MSG:"
        if not title or not title.startswith(prefix):
            return
        payload = title[len(prefix):]
        # Strip trailing seq tag if present (#<seq>)
        hash_idx = payload.rfind('#')
        if hash_idx != -1:
            payload = payload[:hash_idx]
        try:
            data = json.loads(payload)
            self.schematic_action.emit(data)
        except Exception as e:
            print(f"[Schematic Bridge] Error decoding bridge message: {e}")

    def showEvent(self, event):
        super().showEvent(event)
        self.ensure_engine()

    def eventFilter(self, obj, event):
        if obj == self.native_fast_view:
            if event.type() == QEvent.Type.MouseButtonDblClick:
                x, y = event.position().x(), event.position().y()
                if hasattr(self.fast_view, 'hit_test'):
                    module = self.fast_view.hit_test(x, y)
                    if module and module != "BOUNDARY":
                        self.module_clicked.emit(module)
                        return True
            elif event.type() == QEvent.Type.NativeGesture:
                zoom_type = getattr(Qt.NativeGestureType, "ZoomNativeGesture", None)
                if zoom_type is not None and hasattr(event, "gestureType") and event.gestureType() == zoom_type:
                    if hasattr(self.native_fast_view, "setZoomFactor"):
                        self.native_fast_view.setZoomFactor(1.0)
                    val = float(event.value()) if hasattr(event, "value") else 0.0
                    factor = max(0.5, min(2.0, 1.0 + val))
                    pos = event.position() if hasattr(event, "position") else QPointF(0, 0)
                    if hasattr(self.native_fast_view, "page"):
                        try:
                            page = self.native_fast_view.page()
                            if page is not None and hasattr(page, "runJavaScript"):
                                page.runJavaScript(
                                    f"if (typeof window.zoomSchematicByFactor === 'function') "
                                    f"{{ window.zoomSchematicByFactor({factor}, {float(pos.x())}, {float(pos.y())}); }}"
                                )
                        except Exception:
                            pass
                    return True
        return super().eventFilter(obj, event)

    def load_svg(self, path):
        self.ensure_engine()
        self.stack.setCurrentWidget(self.svg_view)
        self.svg_scene.clear()
        if not (os.path.exists(path) and path.endswith(".svg")): return
        item = QGraphicsSvgItem(path)
        self.svg_scene.addItem(item)
        self.svg_view.fitInView(self.svg_scene.itemsBoundingRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def _start_engine_readiness_fallback(self):
        if getattr(self, "_engine_loaded", False) or getattr(self, "_engine_poll_timer", None) is not None:
            return
        self._engine_poll_ticks = 0
        timer = QTimer(self)
        timer.setInterval(600)
        timer.timeout.connect(self._poll_engine_readiness)
        self._engine_poll_timer = timer
        timer.start()

    def _stop_engine_readiness_fallback(self):
        timer = getattr(self, "_engine_poll_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
            self._engine_poll_timer = None

    def _poll_engine_readiness(self):
        if getattr(self, "_engine_loaded", False):
            self._stop_engine_readiness_fallback()
            return
        self._engine_poll_ticks = getattr(self, "_engine_poll_ticks", 0) + 1
        view = getattr(self, "native_fast_view", None)
        if view is None or self._engine_poll_ticks > 9:
            self._stop_engine_readiness_fallback()
            return
        prog = getattr(view, "loadProgress", None)
        if callable(prog):
            try:
                if prog() == 100:
                    self._on_engine_load_finished(True)
                    return
            except Exception:
                pass
        page_fn = getattr(view, "page", None)
        if callable(page_fn):
            try:
                page = page_fn()
                if page is not None and hasattr(page, "runJavaScript"):
                    page.runJavaScript(
                        "Boolean(typeof window.loadCircuit === 'function' || document.readyState === 'complete')",
                        lambda ok: self._on_engine_load_finished(True) if ok else None,
                    )
            except Exception:
                pass

    def _on_engine_load_finished(self, ok):
        self._engine_loaded = bool(ok)
        if self._engine_loaded:
            self._stop_engine_readiness_fallback()
        if ok and getattr(self, "_pending_load", None):
            QTimer.singleShot(100, self._flush_pending_load)

    def _flush_pending_load(self):
        pending = getattr(self, "_pending_load", None)
        if not pending:
            return
        self._pending_load = None
        path, module, mode = pending
        self.load_json(path, module, mode)

    @staticmethod
    def _is_blackbox_or_macro(mod_name, mdata):
        attrs = (mdata or {}).get("attributes") or {}
        bb = str(attrs.get("blackbox", "")).strip()
        if bb == "1" or (bb and set(bb) <= {"0", "1"} and bb.endswith("1")):
            return True
        if str(mod_name).startswith("sky130_"):
            return True
        cells = (mdata or {}).get("cells") or {}
        return len(cells) == 0

    def _resolve_top_module_from_json(self, path, module):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                data = json.load(f) or {}
            mods = data.get("modules") or {}
            if not isinstance(mods, dict) or not mods:
                return module
            # 1. Explicit module wins if present in JSON
            if module and module in mods:
                return module
            # 2. Yosys "top" attribute (prefer non-blackbox)
            top_candidates = []
            for k, mdata in mods.items():
                attrs = (mdata or {}).get("attributes") or {}
                top_attr = str(attrs.get("top", "")).strip()
                if top_attr == "1" or (top_attr and set(top_attr) <= {"0", "1"} and top_attr.endswith("1")):
                    top_candidates.append((k, mdata))
            for k, mdata in top_candidates:
                if not self._is_blackbox_or_macro(k, mdata):
                    return k
            if top_candidates:
                return top_candidates[0][0]
            # 3. Filename stem structural_<mod>.json
            bn = os.path.basename(path)
            if bn.startswith("structural_") and bn.lower().endswith(".json"):
                stem = bn[len("structural_"):-len(".json")]
                if stem.endswith("_gate"):
                    stem = stem[:-len("_gate")]
                if stem in mods:
                    return stem
            # 4. First non-blackbox, non-$paramod module with cells
            for k, mdata in mods.items():
                if not str(k).startswith("$paramod") and not self._is_blackbox_or_macro(k, mdata):
                    return k
            return next(iter(mods.keys()))
        except Exception as exc:
            ui_trace(f"SilisSchematic._resolve_top_module_from_json error: {exc}")
            return module

    def _trace_geom(self):
        try:
            p = self.parentWidget()
            return (
                self.isVisible(),
                (self.width(), self.height()),
                p.isVisible() if p is not None else None,
            )
        except Exception:
            return (None, None, None)

    def load_json(self, path, module, mode):
        vis, sz, p_vis = self._trace_geom()
        ui_trace(
            f"SilisSchematic.load_json ENTER path={path!r} top_m={module!r} mode={mode!r} "
            f"visible={vis} size={sz} parent_visible={p_vis}"
        )
        try:
            self.ensure_engine()
            if getattr(self, "native_fast_view", None) is not None:
                self.stack.setCurrentWidget(self.native_fast_view)
            if not (schematic_engine and self.fast_view):
                ui_trace(f"SilisSchematic.load_json EXIT reason=no_fast_view path={path!r}")
                return
            if not getattr(self, "_engine_loaded", False):
                self._pending_load = (path, module, mode)
                ui_trace(f"SilisSchematic.load_json EXIT reason=deferred_pending_load path={path!r} top_m={module!r}")
                return
            if not (os.path.exists(path) and path.endswith(".json")):
                ui_trace(f"SilisSchematic.load_json EXIT reason=invalid_json path={path!r}")
                return
            mod_keys = []
            cells_count = 0
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as _mf:
                    _data = json.load(_mf) or {}
                _mods = _data.get("modules")
                if not isinstance(_mods, dict) or not _mods:
                    ui_trace(f"SilisSchematic.load_json EXIT reason=invalid_json path={path!r}")
                    return
                mod_keys = list(_mods.keys())
            except Exception:
                ui_trace(f"SilisSchematic.load_json EXIT reason=invalid_json path={path!r}")
                return
            resolved_mod = self._resolve_top_module_from_json(path, module)
            st = os.stat(path)
            cache_key = (os.path.realpath(path), st.st_mtime_ns, st.st_size, resolved_mod, mode)
            if getattr(self, "_last_loaded_schem", None) == cache_key:
                ui_trace(f"SilisSchematic.load_json EXIT reason=cached_skip(mod={resolved_mod}) path={path!r}")
                return
            self.fast_view.clear()
            cells_count = len((_mods.get(resolved_mod) or {}).get("cells") or {})
            ui_trace(
                f"SilisSchematic.load_json DISPATCH path={path!r} module={resolved_mod!r} "
                f"mode={mode!r} json_modules_keys={mod_keys!r} fast_view_type={type(self.fast_view).__name__}"
            )
            if hasattr(self, "native_fast_view") and hasattr(self.native_fast_view, "page"):
                try:
                    page = self.native_fast_view.page()
                    if page is not None and hasattr(page, "runJavaScript"):
                        page.runJavaScript(
                            f"window._silisRequestedTop = {json.dumps(resolved_mod)}; "
                            f"window._silisRequestedMode = {json.dumps(mode)};"
                        )
                except Exception:
                    pass
            self.fast_view.load_json(path, resolved_mod, mode)
            self._last_loaded_schem = cache_key
            self.fast_view.fit_in_view()
            vis2, sz2, p_vis2 = self._trace_geom()
            ui_trace(
                f"SilisSchematic.load_json EXIT reason=loaded_ok(mod={resolved_mod}, cells={cells_count}) "
                f"path={path!r} visible={vis2} size={sz2} parent_visible={p_vis2}"
            )
        except Exception as exc:
            ui_trace(f"SilisSchematic.load_json ERROR: {exc}")
            raise

    def set_wire_values(self, updates):
        if not updates: return
        self.ensure_engine()
        if hasattr(self, 'native_fast_view') and hasattr(self.native_fast_view, 'page'):
            import json
            js = f"if (typeof setSchematicWireValues === 'function') {{ setSchematicWireValues({json.dumps(updates)}); }}"
            self.native_fast_view.page().runJavaScript(js)

    def highlight_net_or_cell(self, target_name):
        if not target_name: return
        self.ensure_engine()
        if hasattr(self, 'native_fast_view') and hasattr(self.native_fast_view, 'page'):
            import json
            js = f"if (typeof highlightNetOrCell === 'function') {{ highlightNetOrCell({json.dumps(target_name)}); }}"
            self.native_fast_view.page().runJavaScript(js)

    def fitInView(self, rect=None, mode=None):
        if self.native_fast_view and self.stack.currentWidget() == self.native_fast_view:
            if hasattr(self.fast_view, 'fit_in_view'):
                self.fast_view.fit_in_view()


class SchematicTab(QWidget):
    def __init__(self, ide):
        super().__init__()
        self.ide = ide
        self.worker = None
        self.history_stack = []
        self.current_idx = -1
        
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        
        self.view = SilisSchematic()
        self.view.module_clicked.connect(self.on_module_clicked)
        self.view.schematic_action.connect(self.on_schematic_action)
        
        lay.addWidget(self.view)
        self.update_ui_state()

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, 'view') and hasattr(self.view, 'ensure_engine'):
            self.view.ensure_engine()

    def update_ui_state(self):
        can_back = self.current_idx > 0
        can_forward = self.current_idx < len(self.history_stack) - 1
        js = f"if (typeof updateNavButtons === 'function') updateNavButtons({str(can_back).lower()}, {str(can_forward).lower()});"
        if hasattr(self.view, 'native_fast_view') and hasattr(self.view.native_fast_view, 'page'):
            self.view.native_fast_view.page().runJavaScript(js)

    def go_home(self):
        self.history_stack.clear()
        self.current_idx = -1
        import json
        _, base = self.ide.get_context()
        if base:
            top_mod = base
            proj_root = self.ide.get_proj_root(base)
            proj_file = os.path.join(proj_root, "silis.silisproj") if proj_root else None
            if proj_file and os.path.exists(proj_file):
                try:
                    with open(proj_file, 'r') as f:
                        top_mod = json.load(f).get("top_module", base)
                        if not top_mod: top_mod = base
                except: pass
            self.on_module_clicked(top_mod, force_mode="top")
        else:
            self.ide.log_system("No Top Module found", "ERR")

    def go_back(self):
        if self.current_idx > 0:
            self.current_idx -= 1
            self.load_from_history()

    def go_forward(self):
        if self.current_idx < len(self.history_stack) - 1:
            self.current_idx += 1
            self.load_from_history()
            
    def load_from_history(self):
        entry = self.history_stack[self.current_idx]
        self.update_ui_state()
        self.load_from_path(entry["out_path"], entry["module"], entry["mode"])

    def load_from_path(self, path, module, mode):
        ui_trace(f"SchematicTab.load_from_path ENTER path={path!r} module={module!r} mode={mode!r}")
        if not os.path.exists(path):
            self.invoke_engine(module, mode)
            return
        if path.endswith(".svg"):
            self.view.load_svg(path)
        elif path.endswith(".json"):   # covers both .json and .hier.json
            import json
            try:
                with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                    data = json.load(f)
                mods = data.get("modules") if isinstance(data, dict) else None
                if not isinstance(mods, dict) or not mods:
                    ui_trace(f"Invalid schematic JSON (missing 'modules'), invoking Yosys engine: path={path!r}")
                    self.invoke_engine(module, mode)
                    return
                
                # Apply current theme to WebEngine
                if hasattr(self.view, 'fast_view') and self.view.fast_view is not None:
                    try:
                        from config import USER_SETTINGS
                        theme_name = USER_SETTINGS.get("theme_name", "Catppuccin Mocha")
                    except ImportError:
                        theme_name = "Catppuccin Mocha"
                        
                    color_cfg = os.path.join(os.path.dirname(os.path.dirname(__file__)), "editor", "colorconfig.json")
                    if os.path.exists(color_cfg):
                        with open(color_cfg, 'r') as cf:
                            all_themes = json.load(cf)
                            colors = all_themes.get(theme_name)
                            if not colors:
                                colors = all_themes.get("Catppuccin Mocha", {})
                        if colors:
                            if hasattr(self.view.fast_view, 'set_theme'):
                                self.view.fast_view.set_theme(json.dumps(colors))
                            
            except Exception as e:
                print("Error parsing json for UI:", e)
                
            self.view.load_json(path, module, mode)

    def on_module_clicked(self, module_name):
        # Always maintain block schematic view
        mode = "block"
        self.history_stack = self.history_stack[:self.current_idx + 1]
        self.invoke_engine(module_name, mode)
        
    def invoke_engine(self, module_name, mode):
        from schematicviewer.dotschemmaker import YosysStructuralWorker
        import glob
        import re

        if module_name and isinstance(module_name, str) and module_name.lower().endswith((".v", ".sv", ".vhd", ".vhdl")) and os.path.isfile(module_name):
            proj_top = (getattr(self.ide, "project_config", None) or {}).get("top_module")
            try:
                with open(module_name, "r", encoding="utf-8", errors="ignore") as rf:
                    mods = re.findall(r'\b(?:module|entity)\s+([a-zA-Z_][a-zA-Z0-9_$]*)', rf.read())
                non_bb = [m for m in mods if not m.startswith("sky130_")]
                if proj_top and proj_top in mods:
                    module_name = proj_top
                elif non_bb:
                    module_name = non_bb[0]
                elif proj_top:
                    module_name = proj_top
                elif mods:
                    module_name = mods[0]
            except Exception:
                if proj_top:
                    module_name = proj_top
        
        proj_root, base = self.ide.get_context()
        if not proj_root: return
        
        root = self.ide.prep_workspace(base) if base else proj_root
        
        all_src = []
        if hasattr(self.ide, 'project_config') and self.ide.project_config and self.ide.project_config.get("rtl_files"):
            for f_path in self.ide.project_config.get("rtl_files", []):
                abs_path = os.path.join(self.ide.cwd, f_path) if not os.path.isabs(f_path) else f_path
                all_src.append(abs_path)
        else:
            search_dirs = [d for d in [os.path.join(root, "rtl"), os.path.join(root, "source")] if os.path.isdir(d)]
            if not search_dirs:
                search_dirs = [root]
            for sdir in search_dirs:
                for pat in ("*.v", "*.sv", "*.vhd", "*.vhdl"):
                    for f in glob.glob(os.path.join(sdir, pat)):
                        if f not in all_src:
                            all_src.append(f)
        
        src = [f for f in all_src if not any(x in os.path.basename(f).lower() for x in ["tb_", "_tb", "test_"])]
        if mode != "gate":
            rtl_only = [
                f for f in src
                if not any(x in os.path.basename(f).lower() for x in ["_netlist.v", "_synth.v"])
                and "/netlist/" not in f.replace("\\", "/").lower()
            ]
            if rtl_only:
                src = rtl_only
        
        if not src:
            self.ide.log_system("No synthesis sources found.", "ERR")
            return
            
        pdk_lib = None
        if mode == "gate" and hasattr(self.ide, 'active_pdk') and self.ide.active_pdk:
            pdk_lib = self.ide.active_pdk.get("lib")
                
        self.ide.schem_running = True
        if hasattr(self, 'btn_home'):
            self.btn_home.setEnabled(False)
            self.btn_home.setText("Crunching...")
        
        self.worker = YosysStructuralWorker(root, src, module_name, mode, pdk_lib)
        self.worker.finished.connect(self.on_worker_finished)
        self.worker.log.connect(self.ide.log_system)
        self.worker.start()

    def on_worker_finished(self, out_path, module, mode):
        ui_trace(f"SchematicTab.on_worker_finished out_path={out_path!r} module={module!r} mode={mode!r}")
        self.ide.schem_running = False
        if hasattr(self, 'btn_home'):
            self.btn_home.setEnabled(True)
            self.btn_home.setText("Top Level")
        
        self.history_stack.append({"module": module, "mode": mode, "out_path": out_path})
        self.current_idx = len(self.history_stack) - 1
        self.update_ui_state()
        self.load_from_path(out_path, module, mode)

        # Notify DesignExplorerPanel to build real-time hierarchy
        if hasattr(self.ide, 'tab_compile') and hasattr(self.ide.tab_compile, 'explorer_panel'):
            self.ide.tab_compile.explorer_panel.load_design_json(out_path, top_module=module)

    def invalidate_cache(self):
        self.history_stack.clear()
        self.current_idx = -1
        if hasattr(self.view, 'fast_view') and self.view.fast_view:
            self.view.fast_view.clear()

    def highlight_net_or_cell(self, target_name):
        if hasattr(self, 'view') and hasattr(self.view, 'highlight_net_or_cell'):
            self.view.highlight_net_or_cell(target_name)

    def on_schematic_action(self, msg):
        """
        Handles user interactions forwarded from sv-pathfinder / DigitalJS webview.
        Supports:
          - stepInto: navigates hierarchy into the child subcircuit module
          - goToParent: navigates back to parent module in hierarchy
          - gotoSource / gotoDefinition: opens Monaco editor jumped to the source line/col
          - setPreset: switches between RTL and Gate-Level view
          - addToWaveform: adds the clicked signal/instance to the waveform viewer
          - copyName / copyValue: copies to clipboard
          - refresh: reloads current schematic
        """
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        if mtype == "contextAction":
            action = msg.get("action")
            leaf = msg.get("leafName")
            celltype = msg.get("celltype")
            source_positions = msg.get("sourcePositions", [])

            if action == "stepInto":
                target = celltype or leaf
                if target == "Core_Logic_Control":
                    if hasattr(self, "view") and hasattr(self.view, "fast_view") and self.view.fast_view:
                        try:
                            self.view.fast_view.page().runJavaScript("window._silisExpandCoreLogic = true;")
                        except Exception:
                            pass
                        self.view._last_loaded_schem = None
                    if 0 <= self.current_idx < len(self.history_stack):
                        curr = self.history_stack[self.current_idx]
                        jp = curr.get("json_path")
                        if jp and os.path.isfile(jp):
                            self.load_from_path(jp, curr["module"], "block")
                        else:
                            self.invoke_engine(curr["module"], "block")
                elif target:
                    if hasattr(self, "view") and hasattr(self.view, "fast_view") and self.view.fast_view:
                        try:
                            self.view.fast_view.page().runJavaScript("window._silisExpandCoreLogic = false;")
                        except Exception:
                            pass
                    self.on_module_clicked(target, force_mode="block")

            elif action == "gotoDefinition":
                # Always navigate to definition of module/celltype
                target = celltype or leaf
                self._handle_goto_definition(target)

            elif action == "gotoSource":
                # Navigate to instance location in source
                self._handle_goto_source(target_name=celltype or leaf, positions=source_positions)

            elif action == "copyName":
                if leaf:
                    QGuiApplication.clipboard().setText(leaf)
                    self.ide.log_system(f"Copied '{leaf}' to clipboard", "SYS")

            elif action == "copyValue":
                val = msg.get("value")
                if val is not None:
                    QGuiApplication.clipboard().setText(str(val))
                    self.ide.log_system(f"Copied value '{val}' to clipboard", "SYS")

            elif action == "addToWaveform":
                target_sig = leaf or celltype
                if target_sig and hasattr(self.ide, 'add_waveform_signal'):
                    self.ide.add_waveform_signal(target_sig)

        elif mtype == "goToParent":
            if hasattr(self, "view") and hasattr(self.view, "fast_view") and self.view.fast_view:
                try:
                    self.view.fast_view.page().runJavaScript("window._silisExpandCoreLogic = false;")
                except Exception:
                    pass
                self.view._last_loaded_schem = None
            self.go_back()

        elif mtype == "schemNavBack" or msg.get("command") == "schemNavBack":
            self.go_back()

        elif mtype == "schemNavForward" or msg.get("command") == "schemNavForward":
            self.go_forward()

        elif mtype == "setPreset":
            if hasattr(self, "view"):
                self.view._last_loaded_schem = None
            # Always maintain block schematic view
            target_mode = "block"
            if 0 <= self.current_idx < len(self.history_stack):
                curr = self.history_stack[self.current_idx]
                if curr.get("mode") != target_mode:
                    self.history_stack = self.history_stack[:self.current_idx]
                    self.current_idx -= 1
                    self.on_module_clicked(curr["module"], force_mode=target_mode)

        elif mtype == "refresh":
            if hasattr(self, "view"):
                self.view._last_loaded_schem = None
            if 0 <= self.current_idx < len(self.history_stack):
                curr = self.history_stack[self.current_idx]
                self.invoke_engine(curr["module"], curr["mode"])

    def _handle_goto_definition(self, target_name):
        import re
        import glob

        if not target_name:
            return

        proj_root, base = self.ide.get_context()
        root = self.ide.prep_workspace(base) if base else proj_root
        if not root or not os.path.exists(root):
            return

        src_candidates = (
            glob.glob(os.path.join(root, "rtl", "*.v")) +
            glob.glob(os.path.join(root, "rtl", "*.sv")) +
            glob.glob(os.path.join(root, "rtl", "*.vhd")) +
            glob.glob(os.path.join(root, "rtl", "*.vhdl")) +
            glob.glob(os.path.join(root, "tb", "*.v")) +
            glob.glob(os.path.join(root, "tb", "*.sv")) +
            glob.glob(os.path.join(root, "source", "*.v")) +
            glob.glob(os.path.join(root, "source", "*.sv")) +
            glob.glob(os.path.join(root, "source", "*.vhd")) +
            glob.glob(os.path.join(root, "source", "*.vhdl")) +
            glob.glob(os.path.join(root, "*.v")) +
            glob.glob(os.path.join(root, "*.sv"))
        )

        mod_pattern = re.compile(rf'\b(?:module|entity)\s+{re.escape(target_name)}\b')
        for path in src_candidates:
            try:
                with open(path, 'r', errors='ignore') as f:
                    for lno, line in enumerate(f, 1):
                        if mod_pattern.search(line):
                            self.ide.open_file_in_editor(path, lno, 1)
                            return
            except Exception:
                pass

    def _handle_goto_source(self, target_name, positions):
        import re
        import glob

        # 1. First attempt: check precise sourcePositions emitted from Yosys/DigitalJS
        if positions and isinstance(positions, list):
            first_pos = positions[0]
            file_name = first_pos.get("name")
            from_pos = first_pos.get("from", {})
            line = from_pos.get("line")
            col = from_pos.get("column", 1)

            if file_name:
                abs_file = file_name
                if not os.path.isabs(abs_file):
                    proj_root, base = self.ide.get_context()
                    root = self.ide.prep_workspace(base) if base else proj_root
                    abs_file = os.path.join(root, file_name)
                if os.path.exists(abs_file):
                    self.ide.open_file_in_editor(abs_file, line, col)
                    return

        # 2. Fallback attempt: search project source files for target module / instance declaration
        if not target_name:
            return

        proj_root, base = self.ide.get_context()
        root = self.ide.prep_workspace(base) if base else proj_root
        if not root or not os.path.exists(root):
            return

        src_candidates = (
            glob.glob(os.path.join(root, "rtl", "*.v")) +
            glob.glob(os.path.join(root, "rtl", "*.sv")) +
            glob.glob(os.path.join(root, "rtl", "*.vhd")) +
            glob.glob(os.path.join(root, "rtl", "*.vhdl")) +
            glob.glob(os.path.join(root, "tb", "*.v")) +
            glob.glob(os.path.join(root, "tb", "*.sv")) +
            glob.glob(os.path.join(root, "source", "*.v")) +
            glob.glob(os.path.join(root, "source", "*.sv")) +
            glob.glob(os.path.join(root, "source", "*.vhd")) +
            glob.glob(os.path.join(root, "source", "*.vhdl")) +
            glob.glob(os.path.join(root, "*.v")) +
            glob.glob(os.path.join(root, "*.sv"))
        )

        mod_pattern = re.compile(rf'\b(?:module|entity)\s+{re.escape(target_name)}\b')
        inst_pattern = re.compile(rf'\b{re.escape(target_name)}\b')

        # Check for instance name first for gotoSource
        for path in src_candidates:
            try:
                with open(path, 'r', errors='ignore') as f:
                    for lno, line in enumerate(f, 1):
                        if inst_pattern.search(line):
                            self.ide.open_file_in_editor(path, lno, 1)
                            return
            except Exception:
                pass

        # Then fallback to module definition
        for path in src_candidates:
            try:
                with open(path, 'r', errors='ignore') as f:
                    for lno, line in enumerate(f, 1):
                        if mod_pattern.search(line):
                            self.ide.open_file_in_editor(path, lno, 1)
                            return
            except Exception:
                pass


