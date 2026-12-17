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
    from PyQt6.QtCore import Qt, QThread, pyqtSignal
    from PyQt6.QtGui import QFont, QColor, QBrush
except ImportError:
    QDialog = QWidget = QThread = object
    def pyqtSignal(*args, **kwargs):
        return None


class PDKConfigError(ValueError):
    """Raised when a PDK manifest is missing or lacks a required SSA configuration key."""


class PDKCapabilityError(RuntimeError):
    """Raised when an operation requires an optional PDK capability not supported by the target PDK."""


class SSAForge:
    """
    Silis Standard Aliases (SSA) - The Forge
    Decouples the IDE from specific PDK naming conventions.
    Supports drop-in configurations from ~/.silis/ssa/pdks/<id>/config.json and ./.silis_ssa.json.
    """
    DEFAULT_PDK = "sky130A"
    _CONFIGS = {}
    _INITIALIZED = False

    ALIASES = {}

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
            pdn_info = data.get("pdn_defaults") or {}
            legacy_entry = {
                "desc": data.get("display_name", pdk_name),
                "site": site_info.get("name", ""),
                "site_double": site_info.get("double_height_site", ""),
                "tap_cell": cells.get("tapcells", {}).get("default", ""),
                "tap_dist": pdn_info.get("tap_distance", site_info.get("tap_dist", "")),
                "cts_root": cells.get("clock_tree", {}).get("root", ""),
                "cts_leaf": cells.get("clock_tree", {}).get("leaf", ""),
                "tie_hi": cells.get("ties", {}).get("tie_hi", ""),
                "tie_lo": cells.get("ties", {}).get("tie_lo", ""),
                "min_layer": interconnect.get("min_layer", ""),
                "max_layer": interconnect.get("max_layer", ""),
                "driver": cells.get("clock_tree", {}).get("leaf", ""),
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

        return cls.DEFAULT_PDK.lower()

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
        raw = cfg.get("cells", {}).get(category, {})
        if isinstance(raw, dict):
            return dict(raw)
        if isinstance(raw, (list, tuple)):
            return {f"cell_{i}": str(v) for i, v in enumerate(raw) if v}
        return {}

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
    def _require_pdk_ssa(cls, pdk_name: Optional[str] = None) -> tuple:
        """Resolves PDK manifest and returns (pdk_id, ssa_dict), raising PDKConfigError if missing."""
        cls._ensure_initialized()
        req = str(pdk_name).strip() if pdk_name else cls.DEFAULT_PDK
        req_lower = req.lower()
        cfg = cls._CONFIGS.get(req_lower)
        if not isinstance(cfg, dict):
            # Try substring/alias resolution only when exact key wasn't found
            resolved = cls.resolve_pdk_key(req)
            if req_lower in cls._CONFIGS:
                cfg = cls._CONFIGS[req_lower]
            elif resolved in cls._CONFIGS and (
                not pdk_name or resolved == req_lower or resolved in req_lower
                or any(str(a).lower() == req_lower for a in cls._CONFIGS[resolved].get("aliases", []))
            ):
                cfg = cls._CONFIGS[resolved]
        if not isinstance(cfg, dict):
            raw = cls._get_raw_alias_dict(req)
            if isinstance(raw, dict) and raw:
                return req, raw
            raise PDKConfigError(f"Unknown or unloaded PDK '{req}'.")
        ssa = cfg.get("ssa") if isinstance(cfg.get("ssa"), dict) else cfg
        pdk_id = str(cfg.get("id") or req)
        return pdk_id, ssa

    @classmethod
    def _get_raw_alias_dict(cls, pdk_name: Optional[str] = None) -> dict:
        import json
        from pathlib import Path
        cls._ensure_initialized()
        raw_key = str(pdk_name or cls.DEFAULT_PDK).strip()
        cfg_hit = cls._CONFIGS.get(raw_key.lower())
        if isinstance(cfg_hit, dict):
            ssa = cfg_hit.get("ssa")
            return dict(ssa) if isinstance(ssa, dict) else dict(cfg_hit)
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
    def get_grid_config(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns manufacturing grid and DBU resolution for the PDK."""
        pdk_id, ssa = cls._require_pdk_ssa(pdk_name)
        grid = ssa.get("grid")
        if not isinstance(grid, dict):
            raise PDKConfigError(f"PDK '{pdk_id}' is missing required 'ssa.grid' block.")
        dbu = grid.get("dbu_per_micron")
        mfg = grid.get("manufacturing_grid_um")
        if dbu is None or mfg is None:
            raise PDKConfigError(
                f"PDK '{pdk_id}' 'ssa.grid' must define 'dbu_per_micron' and 'manufacturing_grid_um'."
            )
        return {
            "dbu_per_micron": int(dbu),
            "manufacturing_grid_um": float(mfg),
        }

    @classmethod
    def get_interconnect(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns normalized routing and PDN metal layer names for the PDK."""
        pdk_id, ssa = cls._require_pdk_ssa(pdk_name)
        ic = ssa.get("interconnect")
        if not isinstance(ic, dict) or not ic:
            raise PDKConfigError(f"PDK '{pdk_id}' is missing required 'ssa.interconnect' block.")
        ic = dict(ic)
        if not ic.get("min_layer") and ic.get("signal_min_layer"):
            ic["min_layer"] = ic["signal_min_layer"]
        if not ic.get("max_layer") and ic.get("signal_max_layer"):
            ic["max_layer"] = ic["signal_max_layer"]
        if not ic.get("top_mesh_layer") and ic.get("h_stripe_layer"):
            ic["top_mesh_layer"] = ic["h_stripe_layer"]
        required_keys = (
            "min_layer", "max_layer", "rail_layer", "rail_width",
            "v_stripe_layer", "h_stripe_layer", "ring_v_layer", "ring_h_layer",
            "trunk_layer", "top_mesh_layer", "pin_hor_layer", "pin_ver_layer",
            "signal_min_layer", "signal_max_layer", "clock_min_layer", "clock_max_layer",
            "rc_layer",
        )
        missing = [k for k in required_keys if ic.get(k) is None or ic.get(k) == ""]
        if missing:
            raise PDKConfigError(f"PDK '{pdk_id}' 'ssa.interconnect' missing required keys: {missing}")
        out = ic
        out.setdefault("pad_pin_hor_layer", ic["pin_hor_layer"])
        out.setdefault("pad_pin_ver_layer", ic["pin_ver_layer"])
        out.setdefault("default_layer_adjustments", {})
        return out

    @classmethod
    def get_metal_stack(cls, pdk_name: Optional[str] = None) -> list:
        """Returns ordered bottom-to-top metal stack definitions for the PDK."""
        pdk_id, ssa = cls._require_pdk_ssa(pdk_name)
        stack = ssa.get("metal_stack")
        if not isinstance(stack, list) or not stack:
            raise PDKConfigError(f"PDK '{pdk_id}' is missing required non-empty 'ssa.metal_stack'.")
        return [dict(item) for item in stack]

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
        pdk_id, ssa = cls._require_pdk_ssa(pdk_name)
        sc = ssa.get("site_config")
        if not isinstance(sc, dict) or not sc:
            raise PDKConfigError(f"PDK '{pdk_id}' is missing required 'ssa.site_config' block.")
        out = dict(sc)
        name = out.get("name") or out.get("site_name") or out.get("site")
        width = out.get("width") if out.get("width") is not None else out.get("width_um")
        height = out.get("height") if out.get("height") is not None else out.get("height_um")
        if not name or width is None or height is None:
            raise PDKConfigError(
                f"PDK '{pdk_id}' 'ssa.site_config' must define 'name', 'width', and 'height'."
            )
        out["name"] = str(name)
        out["width"] = float(width)
        out["width_um"] = float(width)
        out["height"] = float(height)
        out["height_um"] = float(height)
        grid = ssa.get("grid") if isinstance(ssa.get("grid"), dict) else {}
        if "mfg_grid" not in out and "manufacturing_grid_um" in grid:
            out["mfg_grid"] = float(grid["manufacturing_grid_um"])
        if "dbu" not in out and "dbu_per_micron" in grid:
            out["dbu"] = int(grid["dbu_per_micron"])
        return out

    @classmethod
    def get_power_pin_rules(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns PG pin regex rules for standard cells, wells, and macros."""
        pdk_id, ssa = cls._require_pdk_ssa(pdk_name)
        pp = ssa.get("power_pins")
        if not isinstance(pp, dict) or not pp:
            raise PDKConfigError(f"PDK '{pdk_id}' is missing required 'ssa.power_pins' block.")
        required_keys = (
            "std_power_regex", "std_ground_regex",
            "well_power_regex", "well_ground_regex",
            "macro_pg_power_regex", "macro_pg_ground_regex",
        )
        missing = [k for k in required_keys if not pp.get(k)]
        if missing:
            raise PDKConfigError(f"PDK '{pdk_id}' 'ssa.power_pins' missing required keys: {missing}")
        return dict(pp)

    @classmethod
    def get_pdn_defaults(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns declarative PDN defaults (ring, followpins, stripes, connections, tap_distance) for the PDK."""
        pdk_id, ssa = cls._require_pdk_ssa(pdk_name)
        pdn_def = ssa.get("pdn_defaults")
        if not isinstance(pdn_def, dict) or not pdn_def:
            raise PDKConfigError(f"PDK '{pdk_id}' is missing required 'ssa.pdn_defaults' block.")
        ic = cls.get_interconnect(pdk_name)
        out = dict(pdn_def)
        out.setdefault("ring_v_layer", ic["ring_v_layer"])
        out.setdefault("ring_h_layer", ic["ring_h_layer"])
        out.setdefault("rail_layer", ic["rail_layer"])
        out.setdefault("rail_width", ic["rail_width"])
        out.setdefault("v_layer", ic["v_stripe_layer"])
        out.setdefault("h_layer", ic["h_stripe_layer"])
        out.setdefault("trunk_layer", ic["trunk_layer"])
        if "ring_width" in out:
            out.setdefault("ring_v_width", out["ring_width"])
            out.setdefault("ring_h_width", out["ring_width"])
        if "tap_distance" not in out:
            site = ssa.get("site") or ssa.get("site_config") or {}
            td = site.get("tap_dist") or ssa.get("tap_dist")
            if td is not None:
                out["tap_distance"] = float(td)
        required_keys = (
            "ring_v_layer", "ring_h_layer", "rail_layer", "rail_width",
            "v_layer", "h_layer", "trunk_layer",
            "ring_width", "ring_v_width", "ring_h_width",
            "ring_spacing", "ring_core_offset",
            "v_width", "v_pitch", "h_width", "h_pitch",
            "trunk_width",
        )
        missing = [k for k in required_keys if out.get(k) is None or out.get(k) == ""]
        if missing:
            raise PDKConfigError(f"PDK '{pdk_id}' 'ssa.pdn_defaults' missing required keys: {missing}")
        return out

    @classmethod
    def get_padring_config(cls, pdk_name: Optional[str] = None) -> Optional[dict]:
        """Returns optional IO padring capability dict for the PDK, or None if unsupported."""
        _, ssa = cls._require_pdk_ssa(pdk_name)
        pr = ssa.get("padring")
        return dict(pr) if isinstance(pr, dict) and pr else None

    @classmethod
    def get_power_switch_config(cls, pdk_name: Optional[str] = None) -> Optional[dict]:
        """Returns optional UPF power-switch capability dict for the PDK, or None if unsupported."""
        _, ssa = cls._require_pdk_ssa(pdk_name)
        ps = ssa.get("power_switches")
        return dict(ps) if isinstance(ps, dict) and ps else None

    @classmethod
    def get_level_shifter_config(cls, pdk_name: Optional[str] = None) -> Optional[dict]:
        """Returns optional UPF level-shifter capability dict for the PDK, or None if unsupported."""
        _, ssa = cls._require_pdk_ssa(pdk_name)
        ls = ssa.get("level_shifters")
        return dict(ls) if isinstance(ls, dict) and ls else None

    @classmethod
    def has_capability(cls, capability: str, pdk_name: Optional[str] = None) -> bool:
        """Returns True if the PDK manifest defines the given optional capability block."""
        _, ssa = cls._require_pdk_ssa(pdk_name)
        val = ssa.get(capability)
        return isinstance(val, dict) and bool(val)

    @classmethod
    def require_capability(cls, capability: str, pdk_name: Optional[str] = None) -> dict:
        """Returns the optional capability dict or raises PDKCapabilityError if unsupported."""
        pdk_id, ssa = cls._require_pdk_ssa(pdk_name)
        val = ssa.get(capability)
        if not isinstance(val, dict) or not val:
            raise PDKCapabilityError(
                f"PDK '{pdk_id}' does not support capability '{capability}'."
            )
        return dict(val)

    @classmethod
    def get_io_pad_config(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns IO bond-pad masters, dimensions, and pin patterns for the PDK."""
        _, ssa = cls._require_pdk_ssa(pdk_name)
        io_cfg = ssa.get("io_pads")
        if isinstance(io_cfg, dict) and io_cfg:
            return dict(io_cfg)
        pr = ssa.get("padring")
        if isinstance(pr, dict) and pr:
            masters = pr.get("masters") or {}
            out = dict(pr)
            out.setdefault("corner", masters.get("corner", ""))
            out.setdefault("gpio", masters.get("sig_bi") or masters.get("sig_in", ""))
            out.setdefault("vdd_core", masters.get("pwr_core", ""))
            out.setdefault("vss_core", masters.get("gnd_core", ""))
            out.setdefault("vdd_io", masters.get("pwr_io", ""))
            out.setdefault("vss_io", masters.get("gnd_io", ""))
            out.setdefault("fillers", masters.get("fillers", []))
            return out
        return {}

    @classmethod
    def get_power_cell_config(cls, pdk_name: Optional[str] = None) -> dict:
        """Returns power switch, level shifter, and isolation cell metadata for the PDK."""
        _, ssa = cls._require_pdk_ssa(pdk_name)
        pc = ssa.get("power_cells")
        if isinstance(pc, dict) and pc:
            return dict(pc)
        cells = ssa.get("cells") or {}
        ps = ssa.get("power_switches") or {}
        return {
            "power_switch": {"master": ps.get("master", "")},
            "level_shifters": dict(cells.get("level_shifters") or {}),
            "isolation_cells": dict(cells.get("isolation_cells") or {}),
        }

    @staticmethod
    def _pick_variant_file(files: List[str], variant_tags: List[str], exclude_suffix: str = "") -> str:
        """Pick exact case-sensitive, then case-insensitive variant match from candidate files."""
        if not files:
            return ""
        for tag in variant_tags:
            if not tag:
                continue
            for p in files:
                stem = os.path.splitext(os.path.basename(p))[0]
                if stem == tag:
                    return p
        for tag in variant_tags:
            if not tag:
                continue
            tl = tag.lower()
            for p in files:
                stem = os.path.splitext(os.path.basename(p))[0].lower()
                if stem == tl:
                    return p
        if exclude_suffix:
            non_excl = [p for p in files if not os.path.basename(p).endswith(exclude_suffix)]
            if non_excl:
                return non_excl[0]
        return files[0]

    @classmethod
    def resolve_magic_tech_file(
        cls,
        tech_cand: Optional[str],
        pdk_name: Optional[str] = None,
        pdk_root: Optional[str] = None,
        allow_pdk_lookup: bool = True,
    ) -> str:
        """Resolve a Magic .tech file path even when given a libs.tech or magic directory."""
        import glob
        cand = os.path.expanduser(str(tech_cand or "").strip())
        if cand and os.path.isfile(cand):
            return cand

        variant_tags: List[str] = []
        if pdk_root:
            bn = os.path.basename(os.path.expanduser(str(pdk_root).strip()).rstrip("/\\"))
            if bn:
                variant_tags.append(bn)
        if pdk_name and str(pdk_name).strip() not in variant_tags:
            variant_tags.append(str(pdk_name).strip())

        search_dirs: List[str] = []
        if cand and os.path.isdir(cand):
            search_dirs.append(cand)
        if pdk_root:
            pr = os.path.expanduser(str(pdk_root).strip())
            if os.path.isdir(pr):
                search_dirs.append(os.path.join(pr, "libs.tech"))
                search_dirs.append(pr)

        for base_dir in search_dirs:
            magic_sub = base_dir if os.path.basename(base_dir.rstrip("/\\")) == "magic" else os.path.join(base_dir, "magic")
            if os.path.isdir(magic_sub):
                direct_techs = sorted(
                    p for p in glob.glob(os.path.join(magic_sub, "*.tech")) if os.path.isfile(p)
                )
                if direct_techs:
                    return cls._pick_variant_file(direct_techs, variant_tags, exclude_suffix="-GDS.tech")
            direct_here = sorted(
                p for p in glob.glob(os.path.join(base_dir, "*.tech")) if os.path.isfile(p)
            )
            if direct_here:
                return cls._pick_variant_file(direct_here, variant_tags, exclude_suffix="-GDS.tech")
            rec_techs = sorted(
                p for p in glob.glob(os.path.join(base_dir, "**", "*.tech"), recursive=True) if os.path.isfile(p)
            )
            if rec_techs:
                return cls._pick_variant_file(rec_techs, variant_tags, exclude_suffix="-GDS.tech")

        if allow_pdk_lookup and pdk_name:
            try:
                resolved = cls.get_pdk_paths(pdk_name).get("magic_tech", "")
                if resolved and os.path.isfile(resolved):
                    return resolved
            except Exception:
                pass
        return cand if (cand and os.path.isfile(cand)) else ""

    @classmethod
    def resolve_magic_rcfile(
        cls,
        tech_or_rc: Optional[str],
        pdk_name: Optional[str] = None,
        pdk_root: Optional[str] = None,
    ) -> str:
        """Resolve a Magic .magicrc startup file alongside the PDK .tech file, or '' if none."""
        import glob
        cand = os.path.expanduser(str(tech_or_rc or "").strip())
        if cand and os.path.isfile(cand) and cand.endswith(".magicrc"):
            return cand
        variant_tags: List[str] = []
        if pdk_root:
            bn = os.path.basename(os.path.expanduser(str(pdk_root).strip()).rstrip("/\\"))
            if bn:
                variant_tags.append(bn)
        if pdk_name and str(pdk_name).strip() not in variant_tags:
            variant_tags.append(str(pdk_name).strip())

        search_dirs: List[str] = []
        if cand and os.path.isfile(cand):
            search_dirs.append(os.path.dirname(cand))
        elif cand and os.path.isdir(cand):
            search_dirs.append(cand)
            search_dirs.append(os.path.join(cand, "magic"))
        if pdk_root:
            pr = os.path.expanduser(str(pdk_root).strip())
            if os.path.isdir(pr):
                search_dirs.append(os.path.join(pr, "libs.tech", "magic"))
                search_dirs.append(pr)
        for d in search_dirs:
            if not os.path.isdir(d):
                continue
            rcs = sorted(p for p in glob.glob(os.path.join(d, "*.magicrc")) if os.path.isfile(p))
            if rcs:
                return cls._pick_variant_file(rcs, variant_tags)
        return ""

    @classmethod
    def get_pdk_context(cls, pdk_name: Optional[str] = None) -> str:
        """Return SSA-managed agent_context.md guidance text for the given PDK, or '' if absent."""
        cls._ensure_initialized()
        req = str(pdk_name or cls.DEFAULT_PDK).strip()
        if not req:
            return ""
        cfg = cls._CONFIGS.get(req.lower())
        if cfg is None:
            resolved = cls.resolve_pdk_key(req)
            cfg = cls._CONFIGS.get(resolved)
        candidates: List[str] = []
        if isinstance(cfg, dict):
            cfg_dir = cfg.get("_cfg_dir")
            if cfg_dir:
                candidates.append(os.path.join(cfg_dir, "agent_context.md"))
            canon_id = str(cfg.get("id") or req).strip()
        else:
            canon_id = req
        silis_home = os.path.abspath(os.path.expanduser(os.environ.get("SILIS_HOME") or "~/.silis"))
        candidates.append(os.path.join(silis_home, "ssa", "pdks", canon_id, "agent_context.md"))
        if canon_id != req:
            candidates.append(os.path.join(silis_home, "ssa", "pdks", req, "agent_context.md"))
        for cand in candidates:
            if cand and os.path.isfile(cand):
                try:
                    with open(cand, "r", encoding="utf-8", errors="ignore") as f:
                        return f.read().strip()
                except Exception:
                    pass
        return ""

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
        silis_home = os.path.abspath(os.path.expanduser(os.environ.get("SILIS_HOME") or "~/.silis"))
        if "sky130b" in req_lower:
            cand_b = os.path.join(silis_home, "pdks", "sky130B")
            if os.path.isdir(cand_b):
                cfg_root = cand_b
        if cfg_root:
            cfg_root = os.path.expanduser(os.path.expandvars(cfg_root))
        if pdk_base and os.path.isdir(pdk_base):
            base_leaf = os.path.basename(os.path.normpath(pdk_base)).lower()
            if base_leaf in (variant_dir.lower(), str(family).lower()) or os.path.isdir(os.path.join(pdk_base, "lef")):
                cfg_root = pdk_base
            else:
                for sub in (variant_dir, str(family), "sky130A", "sky130B"):
                    cand_sub = os.path.join(pdk_base, sub)
                    if sub and os.path.isdir(cand_sub) and any(os.scandir(cand_sub)):
                        cfg_root = cand_sub
                        break
                else:
                    cfg_root = pdk_base
        elif not cfg_root or not os.path.isdir(cfg_root):
            for base_cand in [
                os.path.join(silis_home, "pdks", variant_dir),
                os.path.join(silis_home, "pdks", str(family)),
            ]:
                if os.path.isdir(base_cand):
                    cfg_root = base_cand
                    break
            else:
                cfg_root = os.path.join(silis_home, "pdks")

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
        if not magic_tech or os.path.isdir(magic_tech) or not os.path.isfile(magic_tech):
            magic_tech = cls.resolve_magic_tech_file(magic_tech, pdk_name=variant_dir, pdk_root=cfg_root, allow_pdk_lookup=False)
        if "sky130b" in req_lower and netgen_setup and not os.path.isfile(netgen_setup):
            alt_ng = _resolve_path("libs.tech/netgen/sky130B_setup.tcl")
            if os.path.isfile(alt_ng):
                netgen_setup = alt_ng

        extra_lefs = _expand_patterns(paths_cfg.get("extra_lefs", []))
        macro_lefs = _expand_patterns(paths_cfg.get("macro_lefs", []))
        gds_dirs = []
        for gd in paths_cfg.get("gds_dirs", []):
            rp = _resolve_path(gd)
            if rp and os.path.isdir(rp) and rp not in gds_dirs:
                gds_dirs.append(rp)
        gds_files = _expand_patterns(paths_cfg.get("gds_dirs", []), ext_filter=".gds")
        if not gds_files and cfg_root and os.path.isdir(os.path.join(cfg_root, "libs.ref")):
            for gf in sorted(glob.glob(os.path.join(cfg_root, "libs.ref", "*", "gds", "*.gds"))):
                if os.path.isfile(gf) and gf not in gds_files:
                    gds_files.append(gf)
            for gd_cand in sorted(glob.glob(os.path.join(cfg_root, "libs.ref", "*", "gds"))):
                if os.path.isdir(gd_cand) and gd_cand not in gds_dirs:
                    gds_dirs.append(gd_cand)

        std_cell_gds = ""
        std_cell_stem = os.path.splitext(os.path.basename(std_cell_lef))[0] if std_cell_lef else ""
        # Derive library name from libs.ref/<lib>/lef/... or track hint (e.g. 9t -> mcu9t5v0)
        std_lib_hint = ""
        if std_cell_lef:
            parts = std_cell_lef.replace("\\", "/").split("/")
            if "libs.ref" in parts:
                li = parts.index("libs.ref")
                if li + 1 < len(parts):
                    std_lib_hint = parts[li + 1]
        track_hint = "9t" if "9t" in std_cell_stem.lower() else ("7t" if "7t" in std_cell_stem.lower() else "")

        def _is_non_stdcell_gds(p: str) -> bool:
            pl = p.replace("\\", "/").lower()
            return any(tok in pl for tok in ("_ip_sram", "sram_macros", "_sram", "_fd_io", "_ef_io", "_fd_pr"))

        for gf in gds_files:
            stem = os.path.splitext(os.path.basename(gf))[0]
            if std_cell_stem and stem == std_cell_stem:
                std_cell_gds = gf
                break
            if std_lib_hint and stem == std_lib_hint:
                std_cell_gds = gf
                break
        if not std_cell_gds:
            sc_cands = [gf for gf in gds_files if not _is_non_stdcell_gds(gf)]
            if track_hint:
                t_cands = [gf for gf in sc_cands if track_hint in os.path.basename(gf).lower()]
                if t_cands:
                    std_cell_gds = t_cands[0]
            if not std_cell_gds and sc_cands:
                hd_cands = [gf for gf in sc_cands if "_sc_" in os.path.basename(gf).lower() and "hvl" not in os.path.basename(gf).lower()]
                std_cell_gds = hd_cands[0] if hd_cands else sc_cands[0]
        if not std_cell_gds and gds_files:
            std_cell_gds = gds_files[0]

        verilog_models = _expand_patterns(paths_cfg.get("verilog_models", []))
        if not verilog_models and cfg_root and os.path.isdir(os.path.join(cfg_root, "libs.ref")):
            v_dirs = sorted(glob.glob(os.path.join(cfg_root, "libs.ref", "*", "verilog")))
            sc_v_dirs = [
                vd for vd in v_dirs
                if "_sc_" in vd.replace("\\", "/").lower() and "hvl" not in vd.replace("\\", "/").lower()
            ]
            if track_hint:
                t_v = [vd for vd in sc_v_dirs if track_hint in vd.lower()]
                if t_v:
                    sc_v_dirs = t_v
            target_v_dir = sc_v_dirs[0] if sc_v_dirs else (v_dirs[0] if v_dirs else "")
            if target_v_dir and os.path.isdir(target_v_dir):
                prim_v = os.path.join(target_v_dir, "primitives.v")
                if os.path.isfile(prim_v):
                    verilog_models.append(prim_v)
                lib_name = os.path.basename(os.path.dirname(target_v_dir))
                lib_v = os.path.join(target_v_dir, f"{lib_name}.v")
                if os.path.isfile(lib_v) and lib_v not in verilog_models:
                    verilog_models.append(lib_v)
                if not verilog_models:
                    for vf in sorted(glob.glob(os.path.join(target_v_dir, "*.v"))):
                        if os.path.isfile(vf) and vf not in verilog_models:
                            verilog_models.append(vf)

        corners = {}
        raw_corners = cfg.get("corners") or paths_cfg.get("corners") or {}
        for c_key, c_val in raw_corners.items():
            c_rel = c_val.get("lib", "") if isinstance(c_val, dict) else c_val
            c_abs = _resolve_path(c_rel)
            if c_abs and os.path.isfile(c_abs):
                corners[c_key] = c_abs
        if not liberty or not os.path.isfile(liberty):
            def_corner = cfg.get("default_corner", "")
            if def_corner and def_corner in corners:
                liberty = corners[def_corner]
            elif corners:
                liberty = next(iter(corners.values()))
        if liberty and os.path.isfile(liberty) and "nominal" not in corners:
            corners["nominal"] = liberty

        return {
            "family": family,
            "pdk_root": cfg_root,
            "tech_lef": tech_lef if os.path.isfile(tech_lef) else "",
            "std_cell_lef": std_cell_lef if os.path.isfile(std_cell_lef) else "",
            "liberty": liberty if os.path.isfile(liberty) else "",
            "extra_lefs": extra_lefs,
            "macro_lefs": macro_lefs,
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
        if not root: return "clock_tree_synthesis; if {[catch {detailed_placement}]} { catch {detailed_placement -max_displacement {500 100}} }"
        return f"clock_tree_synthesis -root_buf {root} -buf_list {leaf}; if {{[catch {{detailed_placement}}]}} {{ catch {{detailed_placement -max_displacement {{500 100}}}} }}"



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
            self.discover_ssa_pdks()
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
            _sh = os.path.abspath(os.path.expanduser(os.environ.get("SILIS_HOME") or "~/.silis"))
            user_master = os.path.join(_sh, "pdks", "pdk_master.json")
            if appdir_master and os.path.exists(appdir_master):
                master_path = appdir_master
                base_dir = os.path.join(appdir, "assets", "pdk")
            elif os.path.exists(user_master):
                master_path = user_master
                base_dir = os.path.join(_sh, "pdks")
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
        """Scans an SSA PDK directory for LEF, LIB, GDS, and TECH."""
        if not os.path.isdir(pdk_path):
            return None

        _ssa_pp = SSAForge.get_pdk_paths(os.path.basename(os.path.normpath(pdk_path)), pdk_base=pdk_path)
        _ssa_tlef = _ssa_pp.get("tech_lef")
        _ssa_lef = _ssa_pp.get("std_cell_lef")

        if _ssa_tlef and os.path.isfile(_ssa_tlef):
            tlef = [_ssa_tlef]
        else:
            tlef_candidates = glob.glob(os.path.join(pdk_path, "**", "*.tlef"), recursive=True)
            tlef_candidates += glob.glob(os.path.join(pdk_path, "**", "*tech*.lef"), recursive=True)
            tlef_candidates.sort(key=lambda x: (
                0 if ("nom" in x and "rram" not in x) else
                1 if "tech" in os.path.basename(x).lower() else
                2 if "rram" not in x else 3
            ))
            tlef = [tlef_candidates[0]] if tlef_candidates else []

        if _ssa_lef and os.path.isfile(_ssa_lef):
            lef = [_ssa_lef]
        else:
            lef_candidates = glob.glob(os.path.join(pdk_path, "**", "*.lef"), recursive=True)
            lef_candidates = [l for l in lef_candidates if not l.endswith(".tlef") and "tech" not in os.path.basename(l).lower()]
            lef_candidates.sort(key=lambda x: (
                0 if ("stdcell_lib.lef" in os.path.basename(x) or "_fd_sc_" in os.path.basename(x)) and "power_switch" not in x and "ef_" not in x and "pr" not in x else
                1 if "sc" in x and "pr" not in x and "power_switch" not in x else 2
            ))
            lef = [lef_candidates[0]] if lef_candidates else []

        gds = list(_ssa_pp.get("gds_files") or [])
        if not gds:
            gds = glob.glob(os.path.join(pdk_path, "**", "*.gds"), recursive=True)
        _ssa_tech = _ssa_pp.get("magic_tech")
        tech = [_ssa_tech] if (_ssa_tech and os.path.isfile(_ssa_tech)) else glob.glob(os.path.join(pdk_path, "**", "*.tech"), recursive=True)

        _ssa_corners = _ssa_pp.get("corners") or {}
        libs = [p for p in _ssa_corners.values() if p and os.path.isfile(p)]
        if not libs and _ssa_pp.get("liberty") and os.path.isfile(_ssa_pp["liberty"]):
            libs = [_ssa_pp["liberty"]]
        if not libs and lef:
            sibling_lib_dir = os.path.join(os.path.dirname(os.path.dirname(lef[0])), "lib")
            if os.path.isdir(sibling_lib_dir):
                libs = glob.glob(os.path.join(sibling_lib_dir, "*merged*.lib")) or glob.glob(os.path.join(sibling_lib_dir, "*.lib"))
        if not libs:
            libs = glob.glob(os.path.join(pdk_path, "**", "*.lib"), recursive=True)

        if not libs or not lef:
            return None

        corners = {}
        for l in libs:
            bn = os.path.basename(l).replace('.lib', '')
            if "ccsnoise" in bn or "sram" in bn.lower() or "_io" in bn.lower() or "fakeram" in bn.lower() or "fakeregfile" in bn.lower(): continue
            parts = bn.split("__")
            if len(parts) > 1:
                corners[parts[1]] = l
            else:
                corners[bn] = l

        default_lib = ""
        tt_cands = []
        SSAForge._ensure_initialized()
        for cfg in SSAForge._CONFIGS.values():
            for cname, cinfo in (cfg.get("corners") or {}).items():
                if isinstance(cinfo, dict) and cinfo.get("role") == "tt" and cname not in tt_cands:
                    tt_cands.append(cname)
        for k in tt_cands:
            if k in corners:
                default_lib = corners[k]
                break
        if not default_lib:
            default_lib = next((v for k, v in corners.items() if "tt_" in k.lower() or "_tt" in k.lower()), "")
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

    def discover_ssa_pdks(self):
        """Discovers installed SSA PDKs under PDK_ROOT and ~/.silis/pdks."""
        found_any = False
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

        pdk_roots_to_scan = []
        if os.environ.get("PDK_ROOT") and os.path.isdir(os.environ["PDK_ROOT"]):
            pdk_roots_to_scan.append(os.environ["PDK_ROOT"])
        _sh = os.path.abspath(os.path.expanduser(os.environ.get("SILIS_HOME") or "~/.silis"))
        silis_pdks = os.path.join(_sh, "pdks")
        if os.path.isdir(silis_pdks) and silis_pdks not in pdk_roots_to_scan:
            pdk_roots_to_scan.append(silis_pdks)
        bundled_pdks = os.path.join(repo_root, "assets", "pdk")
        if os.path.isdir(bundled_pdks) and bundled_pdks not in pdk_roots_to_scan:
            pdk_roots_to_scan.append(bundled_pdks)

        for pdk_root in pdk_roots_to_scan:
            if not os.path.isdir(pdk_root):
                continue
            for item in sorted(os.listdir(pdk_root)):
                if item in ("pdk_master.json", "pdk_aliases.json", "third-party"):
                    continue
                item_path = os.path.join(pdk_root, item)
                if os.path.isdir(item_path) and any(os.scandir(item_path)):
                    cfg = self._discover_pdk_path(item_path, f"SSA_{item}")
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


class PDKAgentWorker(QThread):
    """Non-blocking background worker for SSA PDKSync / Install / Verify actions."""

    finished_op = pyqtSignal(bool, str, object)

    def __init__(self, action: str, pdk_id: str = "", parent=None):
        super().__init__(parent)
        self.action = action
        self.pdk_id = pdk_id

    def run(self):
        try:
            from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent
            agent = PDKSetupAgent()
            if self.action == "sync":
                synced = agent.sync()
                self.finished_op.emit(True, f"Synced SSA catalog ({len(synced)} PDK manifests).", synced)
            elif self.action == "install":
                res = agent.install(self.pdk_id)
                self.finished_op.emit(True, f"Installed SSA PDK '{self.pdk_id}' cleanly.", res)
            elif self.action == "verify":
                res = agent.verify(self.pdk_id, deep=True)
                ok = bool(res.get("ok", False))
                msg = f"Verify '{self.pdk_id}': {'PASS' if ok else 'FAIL'} ({res.get('status', 'done')})"
                self.finished_op.emit(ok, msg, res)
            else:
                self.finished_op.emit(False, f"Unknown SSA action '{self.action}'.", None)
        except Exception as e:
            self.finished_op.emit(False, f"{self.action} error: {e}", None)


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

        # 3. Action Toolbar & SSA Status
        self.lbl_ssa_status = QLabel("SSA Catalog Ready")
        self.lbl_ssa_status.setStyleSheet("font-family: monospace; font-size: 11px;")
        main_layout.addWidget(self.lbl_ssa_status)

        btn_bar = QHBoxLayout()
        self.btn_add = QPushButton("Add Custom PDK...")
        self.btn_add.clicked.connect(self.trigger_add)

        self.btn_crawl = QPushButton("Rescan PDKs")
        self.btn_crawl.clicked.connect(self.trigger_crawl)

        self.btn_sync_catalog = QPushButton("Sync Catalog")
        self.btn_sync_catalog.clicked.connect(self.trigger_sync_catalog)

        self.btn_install_pdk = QPushButton("Install Selected PDK")
        self.btn_install_pdk.clicked.connect(self.trigger_install_pdk)

        self.btn_verify_pdk = QPushButton("Verify PDK")
        self.btn_verify_pdk.clicked.connect(self.trigger_verify_pdk)

        self.btn_del = QPushButton("Delete Custom")
        self.btn_del.setStyleSheet("color: #f85149;")
        self.btn_del.clicked.connect(self.trigger_delete)

        btn_bar.addWidget(self.btn_add)
        btn_bar.addWidget(self.btn_crawl)
        btn_bar.addWidget(self.btn_sync_catalog)
        btn_bar.addWidget(self.btn_install_pdk)
        btn_bar.addWidget(self.btn_verify_pdk)
        btn_bar.addWidget(self.btn_del)
        btn_bar.addStretch()

        self._ssa_worker = None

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

    def _selected_pdk_id(self) -> str:
        if self.current_variant_cfg:
            cand = self.current_variant_cfg.get("variant") or self.current_variant_cfg.get("name") or ""
            canon = SSAForge.resolve_pdk_key(cand)
            if canon:
                return canon
            if cand:
                return str(cand)
        return SSAForge.DEFAULT_PDK

    def _set_ssa_busy(self, busy: bool, status_msg: str = "") -> None:
        for b in (self.btn_add, self.btn_crawl, self.btn_sync_catalog, self.btn_install_pdk, self.btn_verify_pdk, self.btn_del):
            b.setEnabled(not busy)
        if status_msg:
            self.lbl_ssa_status.setText(status_msg)

    def _start_ssa_worker(self, action: str, pdk_id: str = "") -> None:
        if self._ssa_worker is not None and self._ssa_worker.isRunning():
            return
        self._set_ssa_busy(True, f"Running SSA {action}{f' ({pdk_id})' if pdk_id else ''}...")
        self._ssa_worker = PDKAgentWorker(action=action, pdk_id=pdk_id, parent=self)
        self._ssa_worker.finished_op.connect(self._on_ssa_worker_done)
        self._ssa_worker.start()

    def _on_ssa_worker_done(self, ok: bool, msg: str, _payload: object) -> None:
        self._set_ssa_busy(False, msg)
        self.mgr.discover_ssa_pdks()
        self.mgr.load_ssa_configs()
        self.populate_tree()

    def trigger_sync_catalog(self):
        self._start_ssa_worker("sync")

    def trigger_install_pdk(self):
        self._start_ssa_worker("install", self._selected_pdk_id())

    def trigger_verify_pdk(self):
        self._start_ssa_worker("verify", self._selected_pdk_id())

    def trigger_crawl(self):
        self.mgr.discover_ssa_pdks()
        self.mgr.load_ssa_configs()
        if self.mgr.configs:
            self.lbl_ssa_status.setText("Refreshed SSA PDKs successfully.")
            self.populate_tree()
        else:
            self.lbl_ssa_status.setText("No SSA PDKs discovered.")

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
