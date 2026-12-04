import os
import sys
import json
import glob
from typing import Optional, List, Dict, Any
try:
    from PyQt6.QtWidgets import (
        QDialog, QFormLayout, QLineEdit, QPushButton, QFileDialog, QMessageBox,
        QVBoxLayout, QHBoxLayout, QSplitter, QTreeWidget, QTreeWidgetItem,
        QLabel, QGroupBox, QComboBox, QCheckBox, QScrollArea, QWidget,
        QHeaderView, QAbstractItemView, QFrame, QPlainTextEdit
    )
    from PyQt6.QtCore import Qt, pyqtSignal
    from PyQt6.QtGui import QFont, QColor, QBrush
except ImportError:
    QDialog = QWidget = object
    def pyqtSignal(*args, **kwargs):
        return None


class SSAForge:
    """
    Silis Standard Aliases (SSA) - The Forge
    Decouples the IDE from specific PDK naming conventions.
    Supports drop-in configurations from ~/.silis/ssa/<family>/config.json and ./.silis_ssa.json.
    """
    DEFAULT_PDK = "stdcell_lib"
    _CONFIGS = {}
    _INITIALIZED = False

    ALIASES = {
        "stdcell_lib": {
            "desc": "SkyWater 130nm High Density",
            "site": "unithd",
            "site_double": "unithddbl",
            "tap_cell": "stdcell_tapvpwrvgnd_1",
            "tap_dist": 14,
            "cts_root": "stdcell_clkbuf_16",
            "cts_leaf": "stdcell_clkbuf_4",
            "fill": "stdcell_fill_*",
            "tie_hi": "stdcell_conb_1",
            "tie_lo": "stdcell_conb_1",
            "min_layer": "M1",
            "max_layer": "M5",
            "driver": "stdcell_buf_1"
        },
        "pdk_fd_sc_mcu9t5v0": {
            "desc": "GlobalFoundries 180nm MCU 9-Track 5V",
            "site": "GF018hv5v_green_sc9",
            "tap_cell": "pdk_fd_sc_mcu9t5v0__filltie",
            "tap_dist": 20,
            "cts_root": "pdk_fd_sc_mcu9t5v0__clkbuf_16",
            "cts_leaf": "pdk_fd_sc_mcu9t5v0__clkbuf_4",
            "fill": "pdk_fd_sc_mcu9t5v0__fill_*",
            "tie_hi": "pdk_fd_sc_mcu9t5v0__tieh",
            "tie_lo": "pdk_fd_sc_mcu9t5v0__tiel",
            "min_layer": "M1",
            "max_layer": "M5",
            "driver": "pdk_fd_sc_mcu9t5v0__buf_4"
        },
        "pdk_fd_sc_mcu7t5v0": {
            "desc": "GlobalFoundries 180nm MCU 7-Track 5V",
            "site": "GF018hv5v_green_sc7",
            "tap_cell": "pdk_fd_sc_mcu7t5v0__filltie",
            "tap_dist": 20,
            "cts_root": "pdk_fd_sc_mcu7t5v0__clkbuf_16",
            "cts_leaf": "pdk_fd_sc_mcu7t5v0__clkbuf_4",
            "fill": "pdk_fd_sc_mcu7t5v0__fill_*",
            "tie_hi": "pdk_fd_sc_mcu7t5v0__tieh",
            "tie_lo": "pdk_fd_sc_mcu7t5v0__tiel",
            "min_layer": "M1",
            "max_layer": "M5",
            "driver": "pdk_fd_sc_mcu7t5v0__buf_4"
        }
    }

    @classmethod
    def _ensure_initialized(cls):
        """Loads user and project drop-in SSA configurations."""
        if cls._INITIALIZED:
            return
        cls._INITIALIZED = True
        cls.load_dropin_configs()

    @classmethod
    def load_dropin_configs(cls):
        """Discovers and parses ~/.silis/ssa/pdks/<id>/config.json (highest priority), AppDir/repo assets, and ./.silis_ssa.json."""
        silis_home = os.path.abspath(os.path.expanduser(os.environ.get("SILIS_HOME") or "~/.silis"))
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        repo_root = os.path.abspath(os.path.join(curr_dir, "..", "..", ".."))
        appdir = os.environ.get("APPDIR")

        # Load lowest-priority bundled assets first, then $SILIS_HOME so synced configs override bundled ones.
        candidate_dirs = [
            os.path.join(repo_root, "assets", "ssa"),
            os.path.join(repo_root, "assets", "ssa", "pdks"),
        ]
        if appdir:
            candidate_dirs.extend([
                os.path.join(appdir, "assets", "ssa"),
                os.path.join(appdir, "assets", "ssa", "pdks"),
            ])
        candidate_dirs.extend([
            os.path.join(silis_home, "ssa"),
            os.path.join(silis_home, "ssa", "pdks"),
        ])

        for base_dir in candidate_dirs:
            if os.path.isdir(base_dir):
                for entry in sorted(os.listdir(base_dir)):
                    cfg_path = os.path.join(base_dir, entry, "config.json")
                    if os.path.isfile(cfg_path):
                        cls._load_single_config(cfg_path)

        # Local project drop-in override
        proj_cfg = os.path.abspath(".silis_ssa.json")
        if os.path.isfile(proj_cfg):
            cls._load_single_config(proj_cfg)

    @classmethod
    def _load_single_config(cls, cfg_path: str):
        try:
            with open(cfg_path, "r") as f:
                raw_data = json.load(f)
            ssa_section = raw_data.get("ssa") if isinstance(raw_data.get("ssa"), dict) else {}
            data = dict(raw_data)
            if ssa_section:
                for k, v in ssa_section.items():
                    data.setdefault(k, v)
            pdk_name = (data.get("pdk") or data.get("id") or "").strip().lower()
            if not pdk_name:
                pdk_name = os.path.basename(os.path.dirname(cfg_path)).lower()
            
            cfg_dir = os.path.dirname(os.path.abspath(cfg_path))
            data["_cfg_dir"] = cfg_dir
            cls._CONFIGS[pdk_name] = data
            all_aliases = list(data.get("aliases_pdk", [])) + list(data.get("aliases", []))
            for alias in all_aliases:
                cls._CONFIGS[str(alias).lower()] = data

            # Sync canonical scalar properties into legacy ALIASES
            cells = data.get("cells", {})
            interconnect = data.get("interconnect", {})
            site_info = data.get("site") or data.get("site_config") or {}
            legacy_entry = {
                "desc": data.get("display_name", pdk_name),
                "site": site_info.get("name", "unithd"),
                "site_double": site_info.get("double_height_site", "unithddbl"),
                "tap_cell": cells.get("tapcells", {}).get("default", "stdcell_tapvpwrvgnd_1"),
                "tap_dist": site_info.get("tap_dist", 14),
                "cts_root": cells.get("clock_tree", {}).get("root", "stdcell_clkbuf_16"),
                "cts_leaf": cells.get("clock_tree", {}).get("leaf", "stdcell_clkbuf_4"),
                "tie_hi": cells.get("ties", {}).get("tie_hi", "stdcell_conb_1"),
                "tie_lo": cells.get("ties", {}).get("tie_lo", "stdcell_conb_1"),
                "min_layer": interconnect.get("min_layer", "M1"),
                "max_layer": interconnect.get("max_layer", "M5"),
                "driver": cells.get("clock_tree", {}).get("leaf", "stdcell_buf_1"),
            }
            cls.ALIASES[pdk_name] = legacy_entry
            for alias in all_aliases:
                cls.ALIASES[str(alias).lower()] = legacy_entry
        except Exception as e:
            print(f"[SSA WARNING] Failed to load SSA drop-in config {cfg_path}: {e}")

    @staticmethod
    def load_aliases(json_filename="pdk_aliases.json"):
        """Loads aliases from disk across standard environment, AppDir, and user directories."""
        SSAForge._ensure_initialized()
        paths_to_check = [
            os.path.abspath(json_filename),
        ]
        if hasattr(sys, 'argv') and sys.argv:
            script_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
            paths_to_check.append(os.path.join(script_dir, json_filename))

        # Standard Silis configuration paths
        dot_silis = os.path.expanduser("~/.silis")
        paths_to_check.extend([
            os.path.join(dot_silis, "ssa", json_filename),
            os.path.join(dot_silis, "pdks", json_filename),
            os.path.join(dot_silis, "config", json_filename),
        ])

        # AppDir bundle paths
        appdir = os.environ.get("APPDIR")
        if appdir:
            paths_to_check.extend([
                os.path.join(appdir, "assets", "ssa", json_filename),
                os.path.join(appdir, "assets", "pdk", json_filename),
            ])

        # Core repo fallback paths
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        paths_to_check.append(os.path.join(curr_dir, json_filename))
        repo_root = os.path.abspath(os.path.join(curr_dir, "..", "..", ".."))
        paths_to_check.extend([
            os.path.join(repo_root, "assets", "ssa", json_filename),
            os.path.join(repo_root, "assets", "pdk", json_filename),
        ])

        loaded = False
        seen_paths = set()
        for path in paths_to_check:
            if not path or path in seen_paths:
                continue
            seen_paths.add(path)
            if os.path.isfile(path):
                try:
                    with open(path, 'r') as f:
                        data = json.load(f)
                        SSAForge.ALIASES.update(data)
                        loaded = True
                        break
                except Exception as e:
                    print(f"[SSA] Error parsing {path}: {e}")
        if not loaded and not SSAForge.ALIASES:
            print(f"[SSA] No external JSON found. Using built-in defaults.")

    @classmethod
    def resolve_pdk_key(cls, pdk_name, lib_path=None):
        """Matches a name or file path to a known PDK key."""
        cls._ensure_initialized()
        pdk_name = str(pdk_name).strip().lower() if pdk_name else ""
        lib_path = str(lib_path).strip().lower() if lib_path else ""

        # 1. Exact match in registered configs
        if pdk_name in cls._CONFIGS:
            return pdk_name
        for k, cfg in cls._CONFIGS.items():
            if k == pdk_name or k in pdk_name or (lib_path and k in os.path.basename(lib_path)):
                return k

        # 2. Match in ALIASES
        for key in cls.ALIASES:
            key_lower = key.lower()
            if key_lower == pdk_name: return key
            if key_lower in pdk_name: return key
            if lib_path and key_lower in os.path.basename(lib_path):
                return key

        if "gf180" in pdk_name or "gf180" in lib_path:
            if "7t" in pdk_name or "7t" in lib_path:
                return "pdk_fd_sc_mcu7t5v0"
            return "pdk_fd_sc_mcu9t5v0"
        if "sky130a" in pdk_name or "sky130b" in pdk_name or "sky130a" in lib_path or "sky130b" in lib_path:
            return "stdcell_lib"
        return cls.DEFAULT_PDK

    @classmethod
    def resolve(cls, category: str, alias_or_physical: str, pdk: Optional[str] = None) -> str:
        """
        Maps an alias (e.g. 'tap1', 'sw1') to its physical cell master.
        If alias_or_physical is already a physical cell or not mapped, returns alias_or_physical as-is (pass-through).
        """
        cls._ensure_initialized()
        if not alias_or_physical:
            return ""
        pdk_key = cls.resolve_pdk_key(pdk)
        cfg = cls._CONFIGS.get(pdk_key, {})
        cells = cfg.get("cells", {})
        cat_map = cells.get(category, {})

        # Check in specified category
        if alias_or_physical in cat_map:
            return cat_map[alias_or_physical]

        # Check default in category
        if alias_or_physical == "default" and "default" in cat_map:
            return cat_map["default"]

        # Search across all categories in cells
        for cat_name, c_dict in cells.items():
            if isinstance(c_dict, dict) and alias_or_physical in c_dict:
                return c_dict[alias_or_physical]

        # Pass-through identity: treat as raw physical cell
        return str(alias_or_physical)

    @classmethod
    def get(cls, pdk_name, key, lib_path=None, default=""):
        """Retrieves a scalar configuration property for the given PDK."""
        cls._ensure_initialized()
        family = cls.resolve_pdk_key(pdk_name, lib_path)
        val = cls.ALIASES.get(family, {}).get(key, "")
        if not val and family in cls._CONFIGS:
            cfg = cls._CONFIGS[family]
            if key in cfg: val = cfg[key]
            elif "site" in cfg and key in cfg["site"]: val = cfg["site"][key]
            elif "interconnect" in cfg and key in cfg["interconnect"]: val = cfg["interconnect"][key]
        if not val and family != cls.DEFAULT_PDK:
            val = cls.ALIASES.get(cls.DEFAULT_PDK, {}).get(key, "")
        return val if val != "" else default

    @classmethod
    def get_alias_category(cls, pdk_name: Optional[str], category: str) -> dict:
        """Returns all alias mappings for a given category (e.g. 'tapcells', 'io')."""
        cls._ensure_initialized()
        family = cls.resolve_pdk_key(pdk_name)
        cfg = cls._CONFIGS.get(family, {})
        return dict(cfg.get("cells", {}).get(category, {}))

    @classmethod
    def resolve_tool_bin(cls, tool_name: str) -> Optional[str]:
        """Resolves a bundled EDA binary from third-party/bin or APPDIR before system PATH."""
        import shutil
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        silis_root = os.path.abspath(os.path.join(curr_dir, "..", "..", ".."))
        appdir = os.environ.get("APPDIR", "")
        candidates = [
            os.path.join(silis_root, "third-party", "bin", tool_name),
            os.path.join(silis_root, "third-party", "OpenSTA", "build", tool_name),
            os.path.join(silis_root, "third-party", "OpenROAD", "build", "src", tool_name),
        ]
        if appdir:
            candidates.extend([
                os.path.join(appdir, "third-party", "bin", tool_name),
                os.path.join(appdir, "third-party", "OpenSTA", "build", tool_name),
                os.path.join(appdir, "third-party", "OpenROAD", "build", "src", tool_name),
            ])
        for cand in candidates:
            if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        return shutil.which(tool_name)

    @classmethod
    def get_site_config(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns normalized site geometry and standard/IO site names for the PDK."""
        cls._ensure_initialized()
        family = cls.resolve_pdk_key(pdk_name)
        cfg = cls._CONFIGS.get(family, {})
        site = dict(cfg.get("site", {}))
        return {
            "name": site.get("name") or cls.get(pdk_name, "site", default="unithd"),
            "height_um": float(site.get("height_um", 2.72)),
            "width_um": float(site.get("width_um", 0.46)),
            "double_height_site": site.get("double_height_site") or cls.get(pdk_name, "site_double", default="unithddbl"),
            "double_height_um": float(site.get("double_height_um", float(site.get("height_um", 2.72)) * 2.0)),
            "io_site": site.get("io_site", "IO_SITE"),
            "io_corner_site": site.get("io_corner_site", "IO_CSITE"),
        }

    @classmethod
    def _get_raw_alias_dict(cls, pdk_name: Optional[str] = None) -> dict:
        import json
        from pathlib import Path
        _canon_map = {
            "sky130a": "sky130A", "bundled_sky130a": "sky130A", "stdcell_lib": "sky130A",
            "sky130b": "sky130B", "bundled_sky130b": "sky130B",
            "gf180mcu": "gf180mcuD", "gf180mcud": "gf180mcuD", "gf180": "gf180mcuD",
            "asap7": "asap7", "bundled_asap7": "asap7", "asap_7nm": "asap7", "asap7sc7p5t": "asap7",
            "freepdk45": "freepdk45", "nangate45": "freepdk45",
        }
        raw_key = str(pdk_name or "sky130A").strip()
        canon_id = _canon_map.get(raw_key.lower())
        if not canon_id:
            cls._ensure_initialized()
            cfg_hit = cls._CONFIGS.get(raw_key.lower())
            if isinstance(cfg_hit, dict) and cfg_hit.get("id"):
                canon_id = str(cfg_hit["id"])
            else:
                canon_id = raw_key
        silis_home = Path(os.environ.get("SILIS_HOME") or os.path.expanduser("~/.silis")).resolve()
        cands = [
            Path.cwd() / ".silis_ssa.json",
            silis_home / "ssa" / "pdks" / canon_id / "config.json",
            Path(__file__).resolve().parents[3] / "assets" / "ssa" / "pdks" / canon_id / "config.json",
        ]
        for cand in cands:
            if cand.is_file():
                try:
                    data = json.loads(cand.read_text())
                    if isinstance(data, dict):
                        return data.get("ssa", data)
                except Exception:
                    continue
        return {}

    @classmethod
    def get_interconnect(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns normalized routing and PDN metal layer names for the PDK."""
        cls._ensure_initialized()
        family = cls.resolve_pdk_key(pdk_name)
        cfg = cls._CONFIGS.get(family, {})
        ic = dict(cfg.get("interconnect", {}))
        alias_ic = cls._get_raw_alias_dict(pdk_name).get("interconnect", {})
        if isinstance(alias_ic, dict):
            for k, v in alias_ic.items():
                ic.setdefault(k, v)
        min_l = ic.get("min_layer") or ic.get("signal_min_layer") or cls.get(pdk_name, "min_layer", default="M1")
        max_l = ic.get("max_layer") or ic.get("signal_max_layer") or cls.get(pdk_name, "max_layer", default="M5")
        return {
            "min_layer": min_l,
            "max_layer": max_l,
            "rail_layer": ic.get("rail_layer", min_l),
            "rail_width": ic.get("rail_width", 0.48),
            "v_stripe_layer": ic.get("v_stripe_layer", ic.get("trunk_layer", "M4" if min_l == "M1" else min_l)),
            "h_stripe_layer": ic.get("h_stripe_layer", max_l),
            "ring_v_layer": ic.get("ring_v_layer", ic.get("trunk_layer", "M4" if min_l == "M1" else min_l)),
            "ring_h_layer": ic.get("ring_h_layer", max_l),
            "trunk_layer": ic.get("trunk_layer", "M4" if min_l == "M1" else min_l),
            "top_mesh_layer": ic.get("top_mesh_layer", max_l),
            "pin_hor_layer": ic.get("pin_hor_layer", "M3" if min_l == "M1" else min_l),
            "pin_ver_layer": ic.get("pin_ver_layer", "M2" if min_l == "M1" else min_l),
            "pad_pin_hor_layer": ic.get("pad_pin_hor_layer", "M2" if min_l == "M1" else min_l),
            "pad_pin_ver_layer": ic.get("pad_pin_ver_layer", "M3" if min_l == "M1" else min_l),
            "signal_min_layer": ic.get("signal_min_layer", min_l),
            "signal_max_layer": ic.get("signal_max_layer", max_l),
            "clock_min_layer": ic.get("clock_min_layer", "M3" if min_l == "M1" else min_l),
            "clock_max_layer": ic.get("clock_max_layer", max_l),
            "rc_layer": ic.get("rc_layer", "M3" if min_l == "M1" else min_l),
            "default_layer_adjustments": ic.get("default_layer_adjustments", {}),
        }

    @classmethod
    def get_metal_stack(cls, pdk_name: Optional[str] = None) -> list:
        """Returns ordered bottom-to-top metal stack definitions for the PDK."""
        cls._ensure_initialized()
        stack = cls._get_raw_alias_dict(pdk_name).get("metal_stack")
        if isinstance(stack, list) and stack:
            return [dict(item) for item in stack]
        ic = cls.get_interconnect(pdk_name)
        return [
            {"name": ic["rail_layer"], "direction": "H", "pitch_um": 0.34, "min_width_um": 0.14},
            {"name": ic["pin_ver_layer"], "direction": "V", "pitch_um": 0.46, "min_width_um": 0.14},
            {"name": ic["pin_hor_layer"], "direction": "H", "pitch_um": 0.68, "min_width_um": 0.30},
            {"name": ic["trunk_layer"], "direction": "V", "pitch_um": 0.92, "min_width_um": 0.30},
            {"name": ic["top_mesh_layer"], "direction": "H", "pitch_um": 3.40, "min_width_um": 1.60},
        ]

    @classmethod
    def get_layer_range(cls, pdk_name: Optional[str], low_layer: str, high_layer: str) -> list:
        """Returns ordered list of layer names from low_layer to high_layer inclusive."""
        stack = cls.get_metal_stack(pdk_name)
        names = [l["name"] for l in stack]
        if low_layer not in names or high_layer not in names:
            raise ValueError(f"Invalid layer range '{low_layer}'..'{high_layer}' for PDK '{pdk_name}'. Valid: {names}")
        i1, i2 = names.index(low_layer), names.index(high_layer)
        if i1 > i2:
            raise ValueError(f"Layer '{low_layer}' is above '{high_layer}' in PDK '{pdk_name}'.")
        return names[i1 : i2 + 1]

    @classmethod
    def validate_layer(cls, pdk_name: Optional[str], layer_name: str, expected_dir: Optional[str] = None) -> dict:
        """Validates layer existence and optional H/V preferred direction against PDK metal_stack."""
        stack = cls.get_metal_stack(pdk_name)
        by_name = {l["name"]: l for l in stack}
        if layer_name not in by_name:
            raise ValueError(f"Unknown metal layer '{layer_name}' for PDK '{pdk_name}'. Valid: {list(by_name.keys())}")
        info = by_name[layer_name]
        if expected_dir and info.get("direction") and info["direction"].upper() != expected_dir.upper():
            raise ValueError(
                f"Layer '{layer_name}' has direction '{info['direction']}' in PDK '{pdk_name}', expected '{expected_dir}'."
            )
        return dict(info)

    @classmethod
    def get_site_config(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns standard-cell site geometry and manufacturing grid for the PDK."""
        cls._ensure_initialized()
        sc = cls._get_raw_alias_dict(pdk_name).get("site_config")
        if isinstance(sc, dict) and sc:
            out = dict(sc)
            if "height" not in out and ("height_um" in out or "row_height" in out):
                out["height"] = out.get("height_um") if out.get("height_um") is not None else out.get("row_height")
            if "width" not in out and ("width_um" in out or "site_width" in out):
                out["width"] = out.get("width_um") if out.get("width_um") is not None else out.get("site_width")
            return out
        return {
            "name": cls.get(pdk_name, "site", default="unithd"),
            "double_height_site": cls.get(pdk_name, "site_double", default="unithddbl"),
            "width": 0.460,
            "height": 2.720,
            "double_height": 5.440,
            "mfg_grid": 0.005,
            "dbu": 1000,
        }

    @classmethod
    def get_pdn_defaults(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns declarative PDN defaults (ring, followpins, stripes, connections, tap_distance) for the PDK."""
        cls._ensure_initialized()
        raw = cls._get_raw_alias_dict(pdk_name)
        pdn_def = dict(raw.get("pdn_defaults") or {})
        ic = cls.get_interconnect(pdk_name)
        pdn_def.setdefault("ring_v_layer", ic.get("ring_v_layer"))
        pdn_def.setdefault("ring_h_layer", ic.get("ring_h_layer"))
        pdn_def.setdefault("rail_layer", ic.get("rail_layer"))
        pdn_def.setdefault("rail_width", ic.get("rail_width", 0.48))
        pdn_def.setdefault("v_layer", ic.get("v_stripe_layer"))
        pdn_def.setdefault("h_layer", ic.get("h_stripe_layer"))
        pdn_def.setdefault("trunk_layer", ic.get("trunk_layer"))
        pdn_def.setdefault("ring_width", 5.0)
        pdn_def.setdefault("ring_v_width", pdn_def["ring_width"])
        pdn_def.setdefault("ring_h_width", pdn_def["ring_width"])
        pdn_def.setdefault("ring_spacing", 2.0)
        pdn_def.setdefault("ring_core_offset", 5.0)
        pdn_def.setdefault("v_width", 1.6)
        pdn_def.setdefault("v_pitch", 27.2)
        pdn_def.setdefault("h_width", 1.6)
        pdn_def.setdefault("h_pitch", 54.4)
        pdn_def.setdefault("trunk_width", 3.2)
        if "tap_distance" not in pdn_def:
            site = raw.get("site") or raw.get("site_config") or {}
            pdn_def["tap_distance"] = float(site.get("tap_dist") or cls.get(pdk_name, "tap_dist", default=14.0) or 14.0)
        return pdn_def

    @classmethod
    def get_io_pad_config(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns IO bond-pad masters, dimensions, and pin patterns for the PDK."""
        cls._ensure_initialized()
        io_cfg = cls._get_raw_alias_dict(pdk_name).get("io_pads")
        if isinstance(io_cfg, dict) and io_cfg:
            return dict(io_cfg)
        return {}

    @classmethod
    def get_power_cell_config(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns power switch, level shifter, and isolation cell metadata for the PDK."""
        cls._ensure_initialized()
        pc = cls._get_raw_alias_dict(pdk_name).get("power_cells")
        if isinstance(pc, dict) and pc:
            return dict(pc)
        return {
            "power_switch": {"master": cls.get(pdk_name, "power_switch", default="POWER_SWITCH")},
            "level_shifters": {"default": cls.get(pdk_name, "level_shifter", default=""), "fallbacks": []},
            "isolation_cells": {"default": ""},
        }

    @classmethod
    def get_pdk_lef_paths(cls, pdk_name: Optional[str] = None, pdk_root: Optional[str] = None) -> dict:
        """Returns resolved tech/stdcell/io/power_switch LEF paths for the PDK."""
        paths = cls.get_pdk_paths(pdk_name, pdk_base=pdk_root)
        return dict(paths) if isinstance(paths, dict) else {}

    @classmethod
    def get_exempt_cell_keywords(cls, pdk_name: Optional[str] = None) -> tuple:
        """Returns physical-only/timing cell masters and prefixes from SSAForge for LVS filtering."""
        cls._ensure_initialized()
        family = cls.resolve_pdk_key(pdk_name)
        cfg = cls._CONFIGS.get(family, {})
        cells = cfg.get("cells", {})
        kws = []
        for cat in ("power_switches", "multi_voltage", "io", "tapcells", "decaps", "fillers", "ties", "antenna", "clock_tree"):
            cat_dict = cells.get(cat, {})
            if isinstance(cat_dict, dict):
                for val in cat_dict.values():
                    if isinstance(val, str) and val.strip():
                        kws.append(val.strip().lower())
        return tuple(dict.fromkeys(kws))

    @classmethod
    def get_pdk_paths(cls, pdk_name: Optional[str] = None, pdk_base: Optional[str] = None) -> dict:
        """
        Returns resolved absolute file paths for tech_lef, std_cell_lef, liberty, extra_lefs,
        magic_tech, netgen_setup, gds_files, verilog_models, and corners.
        Expands environment variables, user tilde, and glob patterns deterministically.
        """
        cls._ensure_initialized()
        import glob
        req_lower = str(pdk_name or "").strip().lower()
        family = cls.resolve_pdk_key(pdk_name)
        cfg = cls._CONFIGS.get(family, {})
        paths_cfg = cfg.get("paths", {})

        # Base directory resolution (preserve sky130B if explicitly requested)
        cfg_id = str(cfg.get("id") or family)
        variant_dir = "sky130B" if "sky130b" in req_lower else ("sky130A" if str(family).lower() in ("sky130a", "stdcell_lib") else cfg_id)
        cfg_root = paths_cfg.get("pdk_root", "")
        if "sky130b" in req_lower:
            cand_b = os.path.expanduser("~/.silis/pdks/sky130B")
            if os.path.isdir(cand_b):
                cfg_root = cand_b
        if cfg_root:
            cfg_root = os.path.expanduser(os.path.expandvars(cfg_root))
        if pdk_base and os.path.isdir(pdk_base):
            base_leaf = os.path.basename(os.path.normpath(pdk_base)).lower()
            if os.path.isdir(os.path.join(pdk_base, "libs.ref")) or base_leaf in (variant_dir.lower(), str(family).lower()):
                cfg_root = pdk_base
            else:
                for sub in (variant_dir, str(family), "sky130A", "sky130B"):
                    cand_sub = os.path.join(pdk_base, sub)
                    if sub and os.path.isdir(os.path.join(cand_sub, "libs.ref")):
                        cfg_root = cand_sub
                        break
                else:
                    cfg_root = pdk_base
        elif not cfg_root or not os.path.isdir(cfg_root):
            for base_cand in [
                os.path.expanduser(f"~/.silis/pdks/{variant_dir}"),
                os.path.expanduser(f"~/.silis/pdks/{family}"),
            ]:
                if os.path.isdir(base_cand):
                    cfg_root = base_cand
                    break
            else:
                cfg_root = os.path.expanduser("~/.silis/pdks")

        def _resolve_path(rel_or_abs):
            if not rel_or_abs:
                return ""
            s = str(rel_or_abs)
            if "${PDK_ROOT}" in s or "$PDK_ROOT" in s:
                s = s.replace("${PDK_ROOT}", cfg_root).replace("$PDK_ROOT", cfg_root)
            p = os.path.expanduser(os.path.expandvars(s))
            if os.path.isabs(p):
                return p
            return os.path.normpath(os.path.join(cfg_root, p))

        def _expand_patterns(entries, ext_filter=None):
            out = []
            for pat in entries or []:
                full_pat = _resolve_path(pat)
                if any(ch in full_pat for ch in ["*", "?", "["]):
                    for m in sorted(glob.glob(full_pat)):
                        if os.path.isfile(m) and m not in out:
                            out.append(m)
                elif os.path.isdir(full_pat):
                    if ext_filter:
                        for m in sorted(glob.glob(os.path.join(full_pat, f"*{ext_filter}"))):
                            if os.path.isfile(m) and m not in out:
                                out.append(m)
                elif os.path.isfile(full_pat) and full_pat not in out:
                    out.append(full_pat)
            return out

        tech_lef = _resolve_path(paths_cfg.get("tech_lef", ""))
        std_cell_lef = _resolve_path(paths_cfg.get("std_cell_lef", ""))
        liberty = _resolve_path(paths_cfg.get("liberty", ""))
        magic_tech = _resolve_path(paths_cfg.get("magic_tech", ""))
        netgen_setup = _resolve_path(paths_cfg.get("netgen_setup", ""))

        # Infer variant-matched magic_tech / netgen_setup if config was for sky130a while sky130B was requested
        if "sky130b" in req_lower and magic_tech and not os.path.isfile(magic_tech):
            alt_mt = _resolve_path("libs.tech/magic/sky130B.tech")
            if os.path.isfile(alt_mt):
                magic_tech = alt_mt
        if "sky130b" in req_lower and netgen_setup and not os.path.isfile(netgen_setup):
            alt_ng = _resolve_path("libs.tech/netgen/sky130B_setup.tcl")
            if os.path.isfile(alt_ng):
                netgen_setup = alt_ng

        extra_lefs = _expand_patterns(paths_cfg.get("extra_lefs", []))
        gds_dirs = []
        for gd in paths_cfg.get("gds_dirs", []):
            rp = _resolve_path(gd)
            if rp and os.path.isdir(rp) and rp not in gds_dirs:
                gds_dirs.append(rp)
        gds_files = _expand_patterns(paths_cfg.get("gds_dirs", []), ext_filter=".gds")
        std_cell_gds = ""
        std_cell_stem = os.path.splitext(os.path.basename(std_cell_lef))[0] if std_cell_lef else ""
        for gf in gds_files:
            if std_cell_stem and os.path.splitext(os.path.basename(gf))[0] == std_cell_stem:
                std_cell_gds = gf
                break
        if not std_cell_gds and gds_files:
            std_cell_gds = gds_files[0]

        verilog_models = _expand_patterns(paths_cfg.get("verilog_models", []))

        corners = {}
        for c_key, c_rel in (paths_cfg.get("corners", {}) or {}).items():
            c_abs = _resolve_path(c_rel)
            if c_abs and os.path.isfile(c_abs):
                corners[c_key] = c_abs
        if liberty and os.path.isfile(liberty) and "nominal" not in corners:
            corners["nominal"] = liberty

        return {
            "family": family,
            "pdk_root": cfg_root,
            "tech_lef": tech_lef if os.path.isfile(tech_lef) else "",
            "std_cell_lef": std_cell_lef if os.path.isfile(std_cell_lef) else "",
            "liberty": liberty if os.path.isfile(liberty) else "",
            "extra_lefs": extra_lefs,
            "magic_tech": magic_tech if os.path.isfile(magic_tech) else "",
            "netgen_setup": netgen_setup if os.path.isfile(netgen_setup) else "",
            "gds_dirs": gds_dirs,
            "gds_files": gds_files,
            "std_cell_gds": std_cell_gds,
            "verilog_models": verilog_models,
            "corners": corners,
        }

    @staticmethod
    def get_tap_cmd(pdk_name, lib_path=None):
        raw = SSAForge._get_raw_alias_dict(pdk_name) or {}
        ssa_d = raw.get("ssa", raw) if isinstance(raw.get("ssa"), dict) else raw
        cell = ssa_d.get("tap_cell") or (ssa_d.get("cells", {}).get("tapcells", {}) or {}).get("default") or SSAForge.get(pdk_name, "tap_cell", lib_path)
        dist = ssa_d.get("tap_dist") or SSAForge.get(pdk_name, "tap_dist", lib_path)
        if not cell: return "# [SSA ERROR] No TAP cell defined in aliases"
        paths = SSAForge.get(pdk_name, "paths", default={}) or {}
        if paths.get("make_tracks_tcl"):
            return f"tapcell -distance {dist} -tapcell_master {cell}"
        return f"tapcell -distance {dist} -tapcell_master {cell}; catch {{ make_tracks }}"

    @staticmethod
    def get_cts_cmd(pdk_name, lib_path=None):
        root = SSAForge.get(pdk_name, "cts_root", lib_path)
        leaf = SSAForge.get(pdk_name, "cts_leaf", lib_path)
        if not root: return "clock_tree_synthesis; detailed_placement"
        return f"clock_tree_synthesis -root_buf {root} -buf_list {leaf}; detailed_placement"



class PDKManager:
    """
    Manages PDK discoveries, hierarchical master catalog resolution,
    and multi-corner PVT characterization settings.
    """
    def __init__(self):
        self.cache_file = os.path.expanduser("~/.silis_pdk_cache.json")
        self.configs = []
        self.catalog = {}
        self.master_catalog_path = None
        
        # Priority 1: Fast load from master JSON catalog (zero filesystem traversal)
        loaded = self.load_master_catalog()
        if not loaded or not self.configs:
            self.load_cache()
            self.crawl_volare()
        self.load_ssa_configs()

    def load_ssa_configs(self):
        """Discovers and registers SSA configurations (e.g. ~/.silis/ssa/*/config.json, assets/ssa)."""
        ssa_dirs = [
            os.path.expanduser("~/.silis/ssa"),
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "assets", "ssa")),
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "third-party", "pdks", "ssa"))
        ]
        appdir = os.environ.get("APPDIR")
        if appdir:
            ssa_dirs.append(os.path.join(appdir, "assets", "ssa"))
        for sdir in ssa_dirs:
            if not os.path.isdir(sdir):
                continue
            for item in os.listdir(sdir):
                cfg_path = os.path.join(sdir, item, "config.json")
                if os.path.isfile(cfg_path):
                    try:
                        with open(cfg_path, 'r') as f:
                            data = json.load(f)
                        pdk_key = data.get("pdk") or item
                        pdk_paths = SSAForge.get_pdk_paths(pdk_key)
                        tlef = pdk_paths.get("tech_lef", "")
                        lef = pdk_paths.get("std_cell_lef", "")
                        lib = pdk_paths.get("liberty", "")
                        corners_map = dict(pdk_paths.get("corners", {}))
                        if not corners_map and lib:
                            corners_map = {"tt": lib}
                        entry = {
                            "name": pdk_key,
                            "root": pdk_paths.get("pdk_root", ""),
                            "display_name": data.get("display_name", pdk_key),
                            "family": pdk_key,
                            "tlef": tlef,
                            "lef": lef,
                            "lib": lib,
                            "extra_lefs": pdk_paths.get("extra_lefs", []),
                            "gds": pdk_paths.get("std_cell_gds", ""),
                            "gds_files": pdk_paths.get("gds_files", []),
                            "tech": pdk_paths.get("magic_tech", ""),
                            "netgen_setup": pdk_paths.get("netgen_setup", ""),
                            "verilog_models": pdk_paths.get("verilog_models", []),
                            "corners": corners_map,
                            "rc_corners": {"nom": "default"}
                        }
                        existing = next((c for c in self.configs if c.get("name", "").lower() == pdk_key.lower()), None)
                        if existing is None:
                            self.configs.append(entry)
                        else:
                            for k_fill in ("root", "extra_lefs", "gds", "gds_files", "tech", "netgen_setup", "verilog_models"):
                                if not existing.get(k_fill) and entry.get(k_fill):
                                    existing[k_fill] = entry[k_fill]
                    except Exception:
                        pass

    def get_tap_cmd(self, pdk_name, lib_path=None):
        return SSAForge.get_tap_cmd(pdk_name, lib_path)

    def get_cts_cmd(self, pdk_name, lib_path=None):
        return SSAForge.get_cts_cmd(pdk_name, lib_path)

    def _resolve_pdk_file(self, base_dir: str, rel_path: str) -> str:
        """Deterministically resolves PDK asset paths across AppImage bundles, user cache, and source tree."""
        if not rel_path:
            return ""
        if os.path.isabs(rel_path) and os.path.exists(rel_path):
            return os.path.normpath(rel_path)

        cleaned = rel_path
        for pfx in ("third-party/pdks/", "assets/pdk/", "third-party/", "assets/"):
            if cleaned.startswith(pfx):
                cleaned = cleaned[len(pfx):]

        appdir = os.environ.get("APPDIR", "")
        pdk_root = os.environ.get("PDK_ROOT", "")
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

        candidates = [
            os.path.normpath(os.path.join(base_dir, rel_path)),
            os.path.normpath(os.path.join(base_dir, cleaned)),
            os.path.normpath(os.path.join(appdir, "assets", "pdk", cleaned)) if appdir else "",
            os.path.normpath(os.path.join(appdir, "assets", "pdk", rel_path)) if appdir else "",
            os.path.normpath(os.path.join(appdir, "third-party", "pdks", cleaned)) if appdir else "",
            os.path.normpath(os.path.join(pdk_root, cleaned)) if pdk_root else "",
            os.path.normpath(os.path.join(pdk_root, rel_path)) if pdk_root else "",
            os.path.expanduser(f"~/.silis/pdks/{cleaned}"),
            os.path.expanduser(f"~/.silis/pdks/{rel_path}"),
            os.path.normpath(os.path.join(repo_root, "assets", "pdk", cleaned)),
            os.path.normpath(os.path.join(repo_root, "third-party", "pdks", cleaned)),
            os.path.normpath(os.path.join(repo_root, "third-party", "pdks", rel_path)),
        ]

        for cand in candidates:
            if cand and os.path.exists(cand):
                return cand

        if any(kw in base_dir.lower() for kw in ("assets/pdk", ".silis/pdks", "pdks")):
            return os.path.normpath(os.path.join(base_dir, cleaned))
        return os.path.normpath(os.path.join(base_dir, rel_path))

    def load_master_catalog(self):
        """Loads PDK master JSON catalog mapping relative paths to absolute repo paths."""
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        master_path = os.path.join(repo_root, "third-party", "pdks", "pdk_master.json")
        base_dir = repo_root
        if not os.path.exists(master_path):
            appdir = os.environ.get("APPDIR", "")
            appdir_master = os.path.join(appdir, "assets", "pdk", "pdk_master.json") if appdir else ""
            user_master = os.path.expanduser("~/.silis/pdks/pdk_master.json")
            if appdir_master and os.path.exists(appdir_master):
                master_path = appdir_master
                base_dir = os.path.join(appdir, "assets", "pdk")
            elif os.path.exists(user_master):
                master_path = user_master
                base_dir = os.path.expanduser("~/.silis/pdks")
            else:
                return False

        try:
            with open(master_path, 'r') as f:
                self.catalog = json.load(f)
            self.master_catalog_path = master_path
        except Exception as e:
            print(f"[PDKManager] Error loading master catalog: {e}")
            return False

        families = self.catalog.get("families", {})
        parsed_configs = []

        for fam_key, fam_info in families.items():
            fam_disp = fam_info.get("display_name", fam_key)
            variants = fam_info.get("variants", {})
            for var_key, var_info in variants.items():
                var_name = var_info.get("name", var_key)

                tlef = self._resolve_pdk_file(base_dir, var_info.get("tech_lef", ""))
                lef = self._resolve_pdk_file(base_dir, var_info.get("std_cell_lef", ""))
                gds = self._resolve_pdk_file(base_dir, var_info.get("gds", ""))
                tech = self._resolve_pdk_file(base_dir, var_info.get("magic_tech", ""))

                corner_groups = var_info.get("corners", {})
                all_corners = {}
                resolved_corner_groups = {}
                default_corner_name = var_info.get("default_corner", "")
                default_lib = ""

                for grp_key, grp_corners in corner_groups.items():
                    resolved_corner_groups[grp_key] = {}
                    for c_name, c_data in grp_corners.items():
                        c_lib = self._resolve_pdk_file(base_dir, c_data.get("lib", ""))
                        all_corners[c_name] = c_lib
                        resolved_corner_groups[grp_key][c_name] = {
                            "lib": c_lib,
                            "temp": c_data.get("temp", 25),
                            "volt": c_data.get("volt", 1.8)
                        }
                        if c_name == default_corner_name or not default_lib:
                            default_lib = c_lib

                ss_corners = resolved_corner_groups.get("ss", {})
                ff_corners = resolved_corner_groups.get("ff", {})
                tt_corners = resolved_corner_groups.get("tt", {})

                ss_def_key = "ss_100C_1v60" if "ss_100C_1v60" in ss_corners else (list(ss_corners.keys())[0] if ss_corners else default_corner_name)
                ff_def_key = "ff_n40C_1v95" if "ff_n40C_1v95" in ff_corners else (list(ff_corners.keys())[0] if ff_corners else default_corner_name)
                tt_def_key = default_corner_name if default_corner_name in tt_corners else (list(tt_corners.keys())[0] if tt_corners else default_corner_name)

                ss_lib = all_corners.get(ss_def_key, default_lib)
                if not os.path.isfile(ss_lib) and os.path.isfile(default_lib):
                    ss_lib = default_lib

                ff_lib = all_corners.get(ff_def_key, default_lib)
                if not os.path.isfile(ff_lib) and os.path.isfile(default_lib):
                    ff_lib = default_lib

                tt_lib = all_corners.get(tt_def_key, default_lib)
                if not os.path.isfile(tt_lib) and os.path.isfile(default_lib):
                    tt_lib = default_lib

                cfg = {
                    "name": f"{var_key}_{default_corner_name}" if default_corner_name else var_key,
                    "family": fam_key,
                    "family_display": fam_disp,
                    "variant": var_key,
                    "variant_name": var_name,
                    "tlef": tlef,
                    "lef": lef,
                    "gds": gds,
                    "tech": tech,
                    "lib": default_lib,
                    "default_corner": default_corner_name,
                    "corners": all_corners,
                    "corner_groups": resolved_corner_groups,
                    "multi_corner": {
                        "enabled": True,
                        "setup_ss": {"name": ss_def_key, "lib": ss_lib},
                        "nominal_tt": {"name": tt_def_key, "lib": tt_lib},
                        "hold_ff": {"name": ff_def_key, "lib": ff_lib},
                        "power_sweep": True
                    },
                    "rc_corners": {"nom": "default"}
                }
                parsed_configs.append(cfg)

        self.configs = parsed_configs

        # Append any user custom configs
        if os.path.exists(self.cache_file):
            try:
                with open(self.cache_file, 'r') as f:
                    cached = json.load(f)
                    for c in cached:
                        if c.get("corner") == "Manual" and not any(x['name'] == c['name'] for x in self.configs):
                            self.configs.append(c)
            except Exception:
                pass
        return len(self.configs) > 0

    def load_cache(self):
        if os.path.exists(self.cache_file):
            try:
                with open(self.cache_file, 'r') as f:
                    configs = json.load(f)
                    self.configs = [c for c in configs if os.path.exists(c.get('lib', ''))]
            except Exception:
                self.configs = []

    def save_cache(self):
        with open(self.cache_file, 'w') as f:
            json.dump(self.configs, f, indent=2)

    def update_config(self, config_data):
        self.configs = [c for c in self.configs if c['name'] != config_data['name']]
        self.configs.insert(0, config_data)
        self.save_cache()

    def delete_config(self, name):
        self.configs = [c for c in self.configs if c['name'] != name]
        self.save_cache()

    def add_manual_config(self, name, tlef, lef, lib, gds, tech=""):
        entry = {
            "name": name,
            "tlef": tlef,
            "lef": lef,
            "lib": lib,
            "gds": gds,
            "tech": tech,
            "corner": "Manual",
            "corners": {"Manual": lib},
            "corner_groups": {"manual": {"Manual": {"lib": lib, "temp": 25, "volt": 1.8}}}
        }
        self.configs = [c for c in self.configs if c['name'] != name]
        self.configs.insert(0, entry)
        self.save_cache()

    def _discover_pdk_path(self, pdk_path, name_prefix):
        """Scans a standard open_pdks/volare PDK directory for LEF, LIB, and TECH."""
        if not os.path.isdir(pdk_path):
            return None

        _ssa_pp = SSAForge.get_pdk_paths(os.path.basename(os.path.normpath(pdk_path)), pdk_base=pdk_path)
        _ssa_tlef = _ssa_pp.get("tech_lef")
        _ssa_lef = _ssa_pp.get("std_cell_lef")

        if _ssa_tlef and os.path.isfile(_ssa_tlef):
            tlef = [_ssa_tlef]
        else:
            tlef_candidates = glob.glob(os.path.join(pdk_path, "libs.ref", "*", "techlef", "*.tlef"))
            tlef_candidates += glob.glob(os.path.join(pdk_path, "*.tlef"))
            tlef_candidates += glob.glob(os.path.join(pdk_path, "*tech*.lef"))
            tlef_candidates += glob.glob(os.path.join(pdk_path, "lef", "*tech*.lef"))
            tlef_candidates += glob.glob(os.path.join(pdk_path, "libs.ref", "*", "techlef", "*tech*.lef"))
            tlef_candidates.sort(key=lambda x: (
                0 if ("nom" in x and "rram" not in x) else
                1 if "tech" in os.path.basename(x).lower() else
                2 if "rram" not in x else 3
            ))
            tlef = [tlef_candidates[0]] if tlef_candidates else []

        if _ssa_lef and os.path.isfile(_ssa_lef):
            lef = [_ssa_lef]
        else:
            lef_candidates = glob.glob(os.path.join(pdk_path, "libs.ref", "stdcell_lib", "lef", "*.lef"))
            if not lef_candidates:
                lef_candidates = glob.glob(os.path.join(pdk_path, "libs.ref", "*sc*", "lef", "*.lef"))
            if not lef_candidates:
                lef_candidates = glob.glob(os.path.join(pdk_path, "libs.ref", "*", "lef", "*.lef"))
            if not lef_candidates:
                lef_candidates = glob.glob(os.path.join(pdk_path, "lef", "*.lef"))
            lef_candidates += glob.glob(os.path.join(pdk_path, "*.lef"))

            lef_candidates = [l for l in lef_candidates if not l.endswith(".tlef") and "tech" not in os.path.basename(l).lower()]
            lef_candidates.sort(key=lambda x: (
                0 if ("stdcell_lib.lef" in os.path.basename(x) or "_fd_sc_" in os.path.basename(x)) and "power_switch" not in x and "ef_" not in x and "pr" not in x else
                1 if "sc" in x and "pr" not in x and "power_switch" not in x else 2
            ))
            lef = [lef_candidates[0]] if lef_candidates else []

        gds = glob.glob(os.path.join(pdk_path, "libs.ref", "*", "gds", "*.gds"))
        if not gds:
            gds = glob.glob(os.path.join(pdk_path, "*.gds"))
        tech = glob.glob(os.path.join(pdk_path, "libs.tech", "magic", "*.tech"))
        if not tech:
            tech = glob.glob(os.path.join(pdk_path, "*.tech"))

        # Identify primary standard cell library directory matching the selected LEF to restrict corners to standard cells
        primary_lib_dir = None
        if lef:
            # e.g., sky130_fd_sc_hd
            lef_dir_name = os.path.basename(os.path.dirname(os.path.dirname(lef[0])))
            cand_lib_dir = os.path.join(pdk_path, "libs.ref", lef_dir_name, "lib")
            if os.path.isdir(cand_lib_dir):
                primary_lib_dir = cand_lib_dir

        if primary_lib_dir:
            libs = glob.glob(os.path.join(primary_lib_dir, "*.lib"))
        else:
            libs = glob.glob(os.path.join(pdk_path, "libs.ref", "*sc*", "lib", "*.lib"))
            if not libs:
                libs = glob.glob(os.path.join(pdk_path, "libs.ref", "*", "lib", "*.lib"))
        if not libs:
            libs = glob.glob(os.path.join(pdk_path, "lib", "*merged*.lib")) or glob.glob(os.path.join(pdk_path, "lib", "*.lib"))
        if not libs:
            libs = glob.glob(os.path.join(pdk_path, "*.lib"))

        if not libs or not lef:
            return None

        corners = {}
        for l in libs:
            bn = os.path.basename(l).replace('.lib', '')
            if "ccsnoise" in bn or "sram" in bn.lower() or "_io" in bn.lower(): continue
            parts = bn.split("__")
            if len(parts) > 1:
                corners[parts[1]] = l
            else:
                corners[bn] = l

        default_lib = ""
        for k in ["tt_025C_1v80", "tt_025C_5v00", "tt_100C_1v80", "tt_100C_5v00", "asap7sc7p5t_RVT_TT_merged"]:
            if k in corners:
                default_lib = corners[k]
                break
        if not default_lib and libs:
            default_lib = libs[0]

        return {
            "name": name_prefix,
            "tlef": tlef[0] if tlef else "",
            "lef": lef[0] if lef else "",
            "gds": gds[0] if gds else "",
            "tech": tech[0] if tech else "",
            "lib": default_lib,
            "corners": corners,
            "rc_corners": {"nom": "default"}
        }

    def crawl_volare(self):
        found_any = False
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

        pdk_roots_to_scan = []
        if os.environ.get("PDK_ROOT") and os.path.isdir(os.environ["PDK_ROOT"]):
            pdk_roots_to_scan.append(os.environ["PDK_ROOT"])
        silis_pdks = os.path.expanduser("~/.silis/pdks")
        if os.path.isdir(silis_pdks) and silis_pdks not in pdk_roots_to_scan:
            pdk_roots_to_scan.append(silis_pdks)
        bundled_pdks = os.path.join(repo_root, "third-party", "pdks")
        if os.path.isdir(bundled_pdks) and bundled_pdks not in pdk_roots_to_scan:
            pdk_roots_to_scan.append(bundled_pdks)

        for pdk_root in pdk_roots_to_scan:
            if os.path.isdir(pdk_root):
                for item in os.listdir(pdk_root):
                    if item == "volare" or item == "pdk_master.json": continue
                    item_path = os.path.join(pdk_root, item)
                    if os.path.isdir(item_path):
                        if os.path.isdir(os.path.join(item_path, "libs.ref")) or os.path.isdir(os.path.join(item_path, "lef")):
                            cfg = self._discover_pdk_path(item_path, f"Bundled_{item}")
                            if cfg:
                                self.update_config(cfg)
                                found_any = True

                local_volare = os.path.join(pdk_root, "volare")
                if os.path.isdir(local_volare):
                    for family in sorted(os.listdir(local_volare)):
                        fam_dir = os.path.join(local_volare, family, "versions")
                        if os.path.isdir(fam_dir) and os.listdir(fam_dir):
                            versions = os.listdir(fam_dir)
                            versions.sort(key=lambda v: os.path.getmtime(os.path.join(fam_dir, v)), reverse=True)
                            latest = versions[0]
                            ver_dir = os.path.join(fam_dir, latest)
                            for variant_name in sorted(os.listdir(ver_dir)):
                                pdk_path = os.path.join(ver_dir, variant_name)
                                if os.path.isdir(pdk_path):
                                    cfg = self._discover_pdk_path(pdk_path, f"Local_{family}_{latest[:8]}")
                                    if cfg:
                                        self.update_config(cfg)
                                        found_any = True

        user_volare = os.path.expanduser("~/.volare/volare")
        if os.path.isdir(user_volare):
            for family in sorted(os.listdir(user_volare)):
                fam_dir = os.path.join(user_volare, family, "versions")
                if os.path.isdir(fam_dir) and os.listdir(fam_dir):
                    versions = os.listdir(fam_dir)
                    versions.sort(key=lambda v: os.path.getmtime(os.path.join(fam_dir, v)), reverse=True)
                    latest = versions[0]
                    ver_dir = os.path.join(fam_dir, latest)
                    for variant_name in sorted(os.listdir(ver_dir)):
                        pdk_path = os.path.join(ver_dir, variant_name)
                        if os.path.isdir(pdk_path):
                            cfg = self._discover_pdk_path(pdk_path, f"Volare_{family}_{latest[:8]}")
                            if cfg:
                                self.update_config(cfg)
                                found_any = True

        if not found_any:
            bundled_sky130 = os.path.join(repo_root, "third-party", "OpenROAD", "test", "sky130hd")
            if os.path.isdir(bundled_sky130):
                cfg = self._discover_pdk_path(bundled_sky130, "Sky130_Bundled_HD")
                if cfg:
                    self.update_config(cfg)
                    found_any = True

        return found_any


class ManualPDKDialog(QDialog):
    def __init__(self, parent=None, config=None):
        super().__init__(parent)
        self.setWindowTitle("Custom PDK Configuration Editor")
        self.resize(750, 480)
        self.layout = QFormLayout(self)

        self.e_name = QLineEdit(config['name'] if config else "Custom_PDK")
        self.layout.addRow("<b>Configuration Name:</b>", self.e_name)

        self.e_tlef = QLineEdit(config.get('tlef', '') if config else '')
        b_tlef = QPushButton("Browse Tech LEF (.tlef)"); b_tlef.clicked.connect(lambda: self.browse(self.e_tlef, "Tech LEF (*.tlef *.lef)"))
        self.layout.addRow(b_tlef, self.e_tlef)

        self.e_lef = QLineEdit(config.get('lef', '') if config else '')
        b_lef = QPushButton("Browse Macro LEF (.lef)"); b_lef.clicked.connect(lambda: self.browse(self.e_lef, "Macro LEF (*.lef)"))
        self.layout.addRow(b_lef, self.e_lef)

        self.e_lib = QLineEdit(config.get('lib', '') if config else '')
        b_lib = QPushButton("Browse Timing (.lib)"); b_lib.clicked.connect(lambda: self.browse(self.e_lib, "Liberty (*.lib)"))
        self.layout.addRow(b_lib, self.e_lib)

        self.e_gds = QLineEdit(config.get('gds', '') if config else '')
        b_gds = QPushButton("Browse Std Cell GDS (.gds)"); b_gds.clicked.connect(lambda: self.browse(self.e_gds, "GDSII (*.gds)"))
        self.layout.addRow(b_gds, self.e_gds)

        self.e_tech = QLineEdit(config.get('tech', '') if config else '')
        b_tech = QPushButton("Browse Magic Tech (.tech)"); b_tech.clicked.connect(lambda: self.browse(self.e_tech, "Magic Tech (*.tech)"))
        self.layout.addRow(b_tech, self.e_tech)

        btn_save = QPushButton("Save PDK Configuration")
        btn_save.setStyleSheet("background: #238636; color: white; font-weight: bold; padding: 10px; border-radius: 4px;")
        btn_save.clicked.connect(self.validate_and_accept)
        self.layout.addRow(btn_save)

    def browse(self, line_edit, filter_str):
        f, _ = QFileDialog.getOpenFileName(self, "Select File", "", filter_str)
        if f: line_edit.setText(f)

    def validate_and_accept(self):
        if not all([self.e_tlef.text(), self.e_lef.text(), self.e_lib.text(), self.e_gds.text(), self.e_tech.text()]):
            QMessageBox.warning(self, "Incomplete", "All 5 core files (TLEF, LEF, LIB, GDS, TECH) are required for full backend signoff.")
            return
        self.accept()

    def get_data(self):
        return {
            "name": self.e_name.text(),
            "tlef": self.e_tlef.text(),
            "lef": self.e_lef.text(),
            "lib": self.e_lib.text(),
            "gds": self.e_gds.text(),
            "tech": self.e_tech.text(),
            "corner": "Manual",
            "corners": {"Manual": self.e_lib.text()},
            "corner_groups": {"manual": {"Manual": {"lib": self.e_lib.text(), "temp": 25, "volt": 1.8}}}
        }


class PDKSelector(QDialog):
    """
    Professional EDA PDK & Multi-Corner PVT Configuration Selector.
    Hierarchy: PDK Family -> Library Variant -> Process Corner Group -> PVT Operating Case.
    """
    def __init__(self, pdk_manager, parent=None):
        super().__init__(parent)
        self.setWindowTitle("PDK & Timing Sign-Off Configuration")
        self.resize(960, 560)
        self.mgr = pdk_manager
        self.selected_config = None
        self.current_variant_cfg = None

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(12, 12, 12, 12)
        main_layout.setSpacing(10)

        # 1. Search Bar
        search_lay = QHBoxLayout()
        lbl_search = QLabel("Filter:")
        lbl_search.setStyleSheet("font-weight: bold;")
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter libraries, process corners, or operating conditions...")
        self.search.setStyleSheet("padding: 5px 8px; font-size: 11px;")
        self.search.textChanged.connect(self.filter_tree)
        search_lay.addWidget(lbl_search)
        search_lay.addWidget(self.search)
        main_layout.addLayout(search_lay)

        # 2. Main Splitter
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left Panel: Tree
        tree_panel = QWidget()
        tree_layout = QVBoxLayout(tree_panel)
        tree_layout.setContentsMargins(0, 0, 0, 0)
        tree_layout.setSpacing(6)

        lbl_tree = QLabel("<b>PDK Library & Corner Hierarchy</b>")
        lbl_tree.setStyleSheet("font-size: 12px;")
        tree_layout.addWidget(lbl_tree)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["Library / Corner", "PVT Condition"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.itemSelectionChanged.connect(self.on_tree_selection_changed)
        self.tree.itemDoubleClicked.connect(self.accept_selection)
        self.tree.setStyleSheet("""
            QTreeWidget {
                font-size: 11px;
            }
            QTreeWidget::item {
                padding: 4px;
            }
        """)
        tree_layout.addWidget(self.tree)
        splitter.addWidget(tree_panel)

        # Right Panel: Selected PDK & Sign-Off Configuration
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(8, 0, 0, 0)
        right_layout.setSpacing(10)

        # Group A: Active PDK Summary & Core Files
        grp_details = QGroupBox("Selected PDK Assets")
        det_layout = QFormLayout(grp_details)
        det_layout.setSpacing(6)

        self.lbl_selected_title = QLabel("No Selection")
        self.lbl_selected_title.setStyleSheet("font-size: 12px; font-weight: bold;")
        det_layout.addRow("Configuration:", self.lbl_selected_title)

        self.lbl_tlef = QLineEdit(); self.lbl_tlef.setReadOnly(True)
        self.lbl_lef = QLineEdit(); self.lbl_lef.setReadOnly(True)
        self.lbl_lib = QLineEdit(); self.lbl_lib.setReadOnly(True)
        self.lbl_gds = QLineEdit(); self.lbl_gds.setReadOnly(True)
        self.lbl_tech = QLineEdit(); self.lbl_tech.setReadOnly(True)
        for w in [self.lbl_tlef, self.lbl_lef, self.lbl_lib, self.lbl_gds, self.lbl_tech]:
            w.setStyleSheet("padding: 3px 6px; font-family: monospace; font-size: 11px;")

        det_layout.addRow("Tech LEF:", self.lbl_tlef)
        det_layout.addRow("Cell LEF:", self.lbl_lef)
        det_layout.addRow("Liberty:", self.lbl_lib)
        det_layout.addRow("GDSII:", self.lbl_gds)
        det_layout.addRow("Magic Tech:", self.lbl_tech)
        right_layout.addWidget(grp_details)

        # Group B: Multi-Corner Multi-Mode (MCMM) Scenario Decision Tree
        grp_mcmm = QGroupBox("Timing Sign-Off & Characterization (MCMM)")
        mcmm_layout = QVBoxLayout(grp_mcmm)
        mcmm_layout.setSpacing(6)

        mcmm_top_bar = QHBoxLayout()
        self.chk_mcmm = QCheckBox("Enable Multi-Corner Sign-Off")
        self.chk_mcmm.setChecked(True)
        self.chk_mcmm.setStyleSheet("font-weight: bold;")
        mcmm_top_bar.addWidget(self.chk_mcmm)
        mcmm_top_bar.addStretch()

        self.btn_preset_all = QPushButton("Run All Standard (SS / TT / FF)")
        self.btn_preset_nom = QPushButton("Single Nominal (TT)")
        mcmm_top_bar.addWidget(self.btn_preset_all)
        mcmm_top_bar.addWidget(self.btn_preset_nom)
        mcmm_layout.addLayout(mcmm_top_bar)

        # Interactive Decision Tree Widget for MCMM Scenarios
        self.tree_mcmm = QTreeWidget()
        self.tree_mcmm.setHeaderLabels(["Scenario / PVT Condition", "Role / Target Mode", "Library Specification"])
        self.tree_mcmm.setStyleSheet("""
            QTreeWidget {
                font-family: monospace;
                font-size: 11px;
            }
            QTreeWidget::item {
                padding: 4px;
            }
        """)
        self.tree_mcmm.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.tree_mcmm.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree_mcmm.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.tree_mcmm.itemChanged.connect(self.on_mcmm_item_changed)
        mcmm_layout.addWidget(self.tree_mcmm)

        # Dynamic OpenSTA TCL Command Preview
        self.txt_mcmm_tcl = QPlainTextEdit()
        self.txt_mcmm_tcl.setReadOnly(True)
        self.txt_mcmm_tcl.setMaximumHeight(75)
        self.txt_mcmm_tcl.setStyleSheet("background-color: #161b22; color: #7ee787; font-family: monospace; font-size: 10px; border: 1px solid #30363d;")
        mcmm_layout.addWidget(QLabel("Live OpenSTA Constraint Preview:"))
        mcmm_layout.addWidget(self.txt_mcmm_tcl)

        self.btn_preset_all.clicked.connect(self.preset_mcmm_all)
        self.btn_preset_nom.clicked.connect(self.preset_mcmm_nominal)
        self.chk_mcmm.toggled.connect(self.on_mcmm_toggled)

        right_layout.addWidget(grp_mcmm)
        right_layout.addStretch()
        splitter.addWidget(right_panel)

        splitter.setStretchFactor(0, 5)
        splitter.setStretchFactor(1, 5)
        main_layout.addWidget(splitter)

        # 3. Action Toolbar
        btn_bar = QHBoxLayout()
        btn_add = QPushButton("Add Custom PDK...")
        btn_add.clicked.connect(self.trigger_add)

        btn_crawl = QPushButton("Rescan PDKs")
        btn_crawl.clicked.connect(self.trigger_crawl)

        btn_del = QPushButton("Delete Custom")
        btn_del.setStyleSheet("color: #f85149;")
        btn_del.clicked.connect(self.trigger_delete)

        btn_bar.addWidget(btn_add)
        btn_bar.addWidget(btn_crawl)
        btn_bar.addWidget(btn_del)
        btn_bar.addStretch()

        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_bar.addWidget(btn_cancel)

        self.btn_select = QPushButton("Select PDK")
        self.btn_select.setStyleSheet("background-color: #238636; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")
        self.btn_select.setDefault(True)
        self.btn_select.clicked.connect(self.accept_selection)
        btn_bar.addWidget(self.btn_select)

        main_layout.addLayout(btn_bar)

        self.populate_tree()

    def populate_tree(self):
        """Builds clean, professional tree without emojis."""
        self.tree.clear()

        fam_buckets = {}
        for cfg in self.mgr.configs:
            fam_key = cfg.get("family", "custom")
            if fam_key not in fam_buckets:
                fam_buckets[fam_key] = []
            fam_buckets[fam_key].append(cfg)

        fam_display_map = {
            "sky130A": "SkyWater 130nm Commercial PDK (sky130A)",
            "gf180mcu": "GlobalFoundries 180nm MCU (gf180mcu)",
            "custom": "Custom ASIC PDKs"
        }

        first_corner_item = None

        for fam_key, configs in fam_buckets.items():
            fam_title = fam_display_map.get(fam_key, f"{fam_key.upper()} PDK")
            fam_node = QTreeWidgetItem(self.tree, [fam_title, ""])
            fam_node.setExpanded(True)
            fam_node.setFont(0, QFont("", 10, QFont.Weight.Bold))

            for cfg in configs:
                var_name = cfg.get("variant_name", cfg.get("name", "Unknown"))
                var_key = cfg.get("variant", cfg.get("name"))
                var_node = QTreeWidgetItem(fam_node, [var_name, f"[{var_key}]"])
                var_node.setData(0, Qt.ItemDataRole.UserRole, cfg)
                var_node.setExpanded(True)

                corner_groups = cfg.get("corner_groups", {})
                if not corner_groups:
                    corners = cfg.get("corners", {})
                    grp_node = QTreeWidgetItem(var_node, ["Standard [TT]", ""])
                    grp_node.setExpanded(True)
                    for c_name, c_lib in corners.items():
                        c_item = QTreeWidgetItem(grp_node, [c_name, "Nominal"])
                        c_item.setData(0, Qt.ItemDataRole.UserRole, (cfg, c_name, c_lib))
                        if not first_corner_item: first_corner_item = c_item
                else:
                    group_meta = [
                        ("tt", "Typical-Typical [TT]", "Nominal Reference"),
                        ("ss", "Slow-Slow [SS]", "Worst-Case Setup"),
                        ("ff", "Fast-Fast [FF]", "Best-Case Hold"),
                        ("manual", "Manual Corner", "")
                    ]
                    for grp_id, grp_title, grp_role in group_meta:
                        if grp_id in corner_groups and corner_groups[grp_id]:
                            grp_node = QTreeWidgetItem(var_node, [grp_title, grp_role])
                            grp_node.setExpanded(grp_id in ["tt", "ss"])

                            for c_name, c_data in corner_groups[grp_id].items():
                                temp = c_data.get("temp", 25)
                                volt = c_data.get("volt", 1.8)
                                is_def = (c_name == cfg.get("default_corner", ""))
                                label = f"{c_name} [Default]" if is_def else c_name
                                pvt_str = f"{temp}°C, {volt}V"
                                c_item = QTreeWidgetItem(grp_node, [label, pvt_str])
                                c_item.setData(0, Qt.ItemDataRole.UserRole, (cfg, c_name, c_data.get("lib", cfg.get("lib", ""))))
                                if is_def and not first_corner_item:
                                    first_corner_item = c_item
                                elif not first_corner_item:
                                    first_corner_item = c_item

        if first_corner_item:
            self.tree.setCurrentItem(first_corner_item)

    def filter_tree(self, text):
        query = text.strip().lower()

        def filter_node(item):
            match = query in item.text(0).lower() or query in item.text(1).lower()
            child_matches = False
            for i in range(item.childCount()):
                child = item.child(i)
                if filter_node(child):
                    child_matches = True
            visible = match or child_matches
            item.setHidden(not visible)
            if visible and query:
                item.setExpanded(True)
            return visible

        for i in range(self.tree.topLevelItemCount()):
            filter_node(self.tree.topLevelItem(i))

    def on_tree_selection_changed(self):
        item = self.tree.currentItem()
        if not item: return

        data = item.data(0, Qt.ItemDataRole.UserRole)
        cfg = None
        selected_corner_name = None
        selected_corner_lib = None

        if isinstance(data, tuple):
            cfg, selected_corner_name, selected_corner_lib = data
        elif isinstance(data, dict):
            cfg = data
            selected_corner_name = cfg.get("default_corner", cfg.get("corner", "default"))
            selected_corner_lib = cfg.get("lib", "")
        else:
            return

        self.current_variant_cfg = cfg
        clean_corner = selected_corner_name.replace(" [Default]", "")
        self.lbl_selected_title.setText(f"{cfg.get('variant_name', cfg.get('name'))}  —  {clean_corner}")
        self.lbl_tlef.setText(cfg.get('tlef', ''))
        self.lbl_lef.setText(cfg.get('lef', ''))
        self.lbl_lib.setText(selected_corner_lib or cfg.get('lib', ''))
        self.lbl_gds.setText(cfg.get('gds', ''))
        self.lbl_tech.setText(cfg.get('tech', ''))

        fam = cfg.get("family", "")
        self.populate_mcmm_tree(cfg, clean_corner)

    def populate_mcmm_tree(self, cfg, clean_corner):
        self.tree_mcmm.blockSignals(True)
        self.tree_mcmm.clear()
        
        all_corners = cfg.get("corners", {})
        if not all_corners:
            all_corners = {clean_corner: cfg.get("lib", "")}

        # Root: Family / Variant
        root_name = f"{cfg.get('family', 'PDK')} — {cfg.get('variant_name', cfg.get('name'))}"
        root_item = QTreeWidgetItem(self.tree_mcmm, [root_name, "Active Stack", cfg.get("tlef", "")])
        root_item.setExpanded(True)
        root_item.setForeground(0, QBrush(QColor("#58a6ff")))

        # Classify available corners
        scenarios = []
        for c_name, c_lib in all_corners.items():
            name_lower = c_name.lower()
            role = "Nominal / Reference"
            mode = "func"
            temp = "25C"
            volt = "1.80V"
            is_checked = True

            if "ss" in name_lower:
                role = "Setup (Worst Late)"
                temp = "100C" if "100" in name_lower else ("125C" if "125" in name_lower else "85C")
                volt = "1.60V"
            elif "ff" in name_lower:
                role = "Hold (Best Early)"
                temp = "-40C" if "n40" in name_lower or "m40" in name_lower else "0C"
                volt = "1.95V"
            elif "tt" in name_lower or clean_corner in c_name:
                role = "Nominal (Reference)"
                temp = "25C"
                volt = "1.80V"
            else:
                role = "PVT Skew"
                is_checked = False

            scenarios.append({
                "name": c_name,
                "role": role,
                "temp": temp,
                "volt": volt,
                "mode": mode,
                "lib": c_lib,
                "checked": is_checked
            })

        for s in scenarios:
            node = QTreeWidgetItem(root_item, [
                f"{s['name']} ({s['temp']}, {s['volt']})",
                s['role'],
                os.path.basename(s['lib']) if s['lib'] else "builtin"
            ])
            node.setFlags(node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            node.setCheckState(0, Qt.CheckState.Checked if s['checked'] else Qt.CheckState.Unchecked)
            node.setData(0, Qt.ItemDataRole.UserRole, s)
            if "Setup" in s['role']:
                node.setForeground(1, QBrush(QColor("#f85149")))
            elif "Hold" in s['role']:
                node.setForeground(1, QBrush(QColor("#3fb950")))
            else:
                node.setForeground(1, QBrush(QColor("#d29922")))

        self.tree_mcmm.expandAll()
        self.tree_mcmm.blockSignals(False)
        self.update_mcmm_tcl_preview()

    def on_mcmm_toggled(self, checked):
        self.tree_mcmm.setEnabled(checked)
        self.btn_preset_all.setEnabled(checked)
        self.btn_preset_nom.setEnabled(checked)
        self.update_mcmm_tcl_preview()

    def on_mcmm_item_changed(self, item, column):
        self.update_mcmm_tcl_preview()

    def preset_mcmm_all(self):
        self.tree_mcmm.blockSignals(True)
        root = self.tree_mcmm.topLevelItem(0)
        if root:
            for i in range(root.childCount()):
                child = root.child(i)
                child.setCheckState(0, Qt.CheckState.Checked)
        self.tree_mcmm.blockSignals(False)
        self.update_mcmm_tcl_preview()

    def preset_mcmm_nominal(self):
        self.tree_mcmm.blockSignals(True)
        root = self.tree_mcmm.topLevelItem(0)
        if root:
            for i in range(root.childCount()):
                child = root.child(i)
                s = child.data(0, Qt.ItemDataRole.UserRole) or {}
                if "Nominal" in s.get("role", "") or "tt" in s.get("name", "").lower():
                    child.setCheckState(0, Qt.CheckState.Checked)
                else:
                    child.setCheckState(0, Qt.CheckState.Unchecked)
        self.tree_mcmm.blockSignals(False)
        self.update_mcmm_tcl_preview()

    def get_selected_mcmm_corners(self):
        selected = {}
        if not self.chk_mcmm.isChecked():
            return selected
        root = self.tree_mcmm.topLevelItem(0)
        if root:
            for i in range(root.childCount()):
                child = root.child(i)
                if child.checkState(0) == Qt.CheckState.Checked:
                    s = child.data(0, Qt.ItemDataRole.UserRole)
                    if s:
                        selected[s['name']] = s
        return selected

    def update_mcmm_tcl_preview(self):
        corners = self.get_selected_mcmm_corners()
        if not corners:
            self.txt_mcmm_tcl.setPlainText("# Single-Corner Default Timing Mode (MCMM disabled)")
            return
        lines = [
            f"# Multi-Corner Multi-Mode (MCMM) Timing Definition ({len(corners)} corners active)",
            "define_corners " + " ".join(corners.keys())
        ]
        for name, info in corners.items():
            lib_base = os.path.basename(info['lib']) if info.get('lib') else f"{name}.lib"
            lines.append(f'read_liberty -corner {name} "{lib_base}"')
        self.txt_mcmm_tcl.setPlainText("\n".join(lines))

    def trigger_crawl(self):
        if self.mgr.crawl_volare() or self.mgr.load_master_catalog():
            QMessageBox.information(self, "Success", "Refreshed and discovered PDKs successfully.")
            self.populate_tree()
        else:
            QMessageBox.warning(self, "Notice", "No additional PDKs discovered.")

    def trigger_add(self):
        d = ManualPDKDialog(self)
        if d.exec() == QDialog.DialogCode.Accepted:
            self.mgr.update_config(d.get_data())
            self.populate_tree()

    def trigger_delete(self):
        if not self.current_variant_cfg or self.current_variant_cfg.get("corner") != "Manual":
            QMessageBox.information(self, "Notice", "Only custom user-defined PDKs can be deleted.")
            return
        res = QMessageBox.question(self, "Delete", f"Delete configuration '{self.current_variant_cfg['name']}'?",
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if res == QMessageBox.StandardButton.Yes:
            self.mgr.delete_config(self.current_variant_cfg['name'])
            self.populate_tree()

    def accept_selection(self):
        item = self.tree.currentItem()
        if not item and self.tree.topLevelItemCount() > 0:
            item = self.tree.topLevelItem(0)

        data = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        cfg = None
        corner_name = None
        corner_lib = None

        if isinstance(data, tuple):
            cfg, corner_name, corner_lib = data
        elif isinstance(data, dict):
            cfg = data
            corner_name = cfg.get("default_corner", cfg.get("corner", "default"))
            corner_lib = cfg.get("lib", "")
        elif self.current_variant_cfg:
            cfg = self.current_variant_cfg
            corner_name = cfg.get("default_corner", cfg.get("corner", "default"))
            corner_lib = cfg.get("lib", "")
        else:
            return

        corner_name = corner_name.replace(" [Default]", "")
        all_corners = cfg.get("corners", {corner_name: corner_lib})

        # Retrieve explicitly configured scenarios from tree
        active_mcmm = self.get_selected_mcmm_corners()
        mcmm_enabled = self.chk_mcmm.isChecked() and len(active_mcmm) > 0

        target_corners_dict = {}
        for c_k, c_v in active_mcmm.items():
            target_corners_dict[c_k] = c_v.get("lib", all_corners.get(c_k, corner_lib))
        if not target_corners_dict:
            target_corners_dict = all_corners

        # Multi-corner automatic golden mapping
        ss_name = "ss_100C_1v60" if "ss_100C_1v60" in target_corners_dict else corner_name
        tt_name = "tt_025C_1v80" if "tt_025C_1v80" in target_corners_dict else corner_name
        ff_name = "ff_n40C_1v95" if "ff_n40C_1v95" in target_corners_dict else corner_name

        self.selected_config = {
            "name": f"{cfg.get('variant', cfg.get('name'))}_{corner_name}",
            "family": cfg.get("family", "sky130A"),
            "variant": cfg.get("variant", cfg.get("name")),
            "variant_name": cfg.get("variant_name", cfg.get("name")),
            "corner": corner_name,
            "tlef": cfg.get("tlef", ""),
            "lef": cfg.get("lef", ""),
            "gds": cfg.get("gds", ""),
            "tech": cfg.get("tech", ""),
            "lib": corner_lib or cfg.get("lib", ""),
            "corners": target_corners_dict,
            "corner_groups": cfg.get("corner_groups", {}),
            "multi_corner": {
                "enabled": mcmm_enabled,
                "setup_ss": {"name": ss_name, "lib": target_corners_dict.get(ss_name, corner_lib)},
                "nominal_tt": {"name": tt_name, "lib": target_corners_dict.get(tt_name, corner_lib)},
                "hold_ff": {"name": ff_name, "lib": target_corners_dict.get(ff_name, corner_lib)},
                "power_sweep": True
            },
            "rc_corners": {"nom": "default"}
        }
        self.accept()

    def keyPressEvent(self, event):
        if event.key() in [Qt.Key.Key_Enter, Qt.Key.Key_Return]:
            self.accept_selection()
            event.accept()
        else:
            super().keyPressEvent(event)
