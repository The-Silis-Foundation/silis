"""
silis/core/backendflow/flow/tcl_completer.py
Pure-Python OpenROAD/OpenSTA/OpenDB Tcl completion engine, persistent history manager,
and multi-line Tcl paste splitter for the Backend OpenROAD console.
"""

import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

OPENROAD_TCL_CATALOG: Dict[str, Dict[str, Any]] = {
    "read_lef": {
        "hint": "Load technology or macro LEF file",
        "flags": {"-tech": "Read technology LEF", "-library": "Read cell/macro LEF"},
    },
    "read_def": {
        "hint": "Load physical DEF layout",
        "flags": {"-floorplan_initialize": "Init floorplan from DEF", "-continue_on_errors": "Ignore non-fatal DEF errors"},
    },
    "read_verilog": {
        "hint": "Load synthesized gate-level Verilog netlist",
        "flags": {},
    },
    "read_liberty": {
        "hint": "Load Liberty (.lib) timing/power library",
        "flags": {"-corner": "Target analysis corner", "-min": "Min/hold corner", "-max": "Max/setup corner"},
    },
    "read_sdc": {
        "hint": "Load IEEE 1497 SDC timing constraints",
        "flags": {"-echo": "Echo parsed constraints"},
    },
    "read_db": {
        "hint": "Load OpenDB binary database (.odb)",
        "flags": {},
    },
    "write_def": {
        "hint": "Export physical layout to DEF",
        "flags": {"-version": "DEF version (e.g. 5.8)"},
    },
    "write_verilog": {
        "hint": "Export netlist to Verilog",
        "flags": {"-include_pwr_gnd": "Include VDD/VSS connections", "-remove_cells": "Exclude filler/decap cells"},
    },
    "write_db": {
        "hint": "Save OpenDB binary database (.odb)",
        "flags": {},
    },
    "initialize_floorplan": {
        "hint": "Create die/core boundary and standard-cell rows",
        "flags": {
            "-die_area": "{x1 y1 x2 y2} in microns",
            "-core_area": "{x1 y1 x2 y2} in microns",
            "-utilization": "Target core utilization (%)",
            "-aspect_ratio": "Core height/width ratio",
            "-core_space": "Core-to-die margin",
            "-site": "Standard-cell site name",
        },
    },
    "make_tracks": {
        "hint": "Generate routing tracks for metal layers",
        "flags": {"-x_offset": "X track offset", "-y_offset": "Y track offset", "-x_pitch": "X pitch", "-y_pitch": "Y pitch"},
    },
    "place_pins": {
        "hint": "Place top-level I/O pins on die boundary",
        "flags": {
            "-hor_layers": "Horizontal metal layers",
            "-ver_layers": "Vertical metal layers",
            "-min_distance": "Minimum pin spacing",
            "-corner_avoidance": "Keepout from die corners",
            "-random": "Randomize pin order",
        },
    },
    "tapcell": {
        "hint": "Insert well-tap and endcap cells",
        "flags": {"-distance": "Max tapcell spacing (um)", "-tapcell_master": "Tapcell master", "-endcap_master": "Endcap master"},
    },
    "pdngen": {
        "hint": "Synthesize power distribution network mesh",
        "flags": {"-failed_via_report": "Write failed via report", "-skip_trim": "Skip metal trimming"},
    },
    "add_pdn_stripe": {
        "hint": "Add PDN power/ground metal stripes",
        "flags": {
            "-grid": "Target PDN grid",
            "-layer": "Metal layer",
            "-width": "Stripe width (um)",
            "-pitch": "Stripe pitch (um)",
            "-offset": "Start offset (um)",
            "-extend_to_boundary": "Extend stripes to domain/core boundary",
            "-nets": "Supply nets",
        },
    },
    "add_pdn_ring": {
        "hint": "Add PDN power/ground ring",
        "flags": {
            "-grid": "Target PDN grid",
            "-layers": "Horizontal and vertical ring layers",
            "-widths": "Ring widths",
            "-spacings": "Ring spacings",
            "-core_offsets": "Offset from core boundary",
        },
    },
    "add_pdn_connect": {
        "hint": "Connect PDN metal layers with vias",
        "flags": {"-grid": "Target PDN grid", "-layers": "Two metal layers to connect"},
    },
    "global_placement": {
        "hint": "Run RePlAce analytical global placement",
        "flags": {
            "-density": "Target placement density (0..1)",
            "-timing_driven": "Enable timing-driven placement",
            "-routability_driven": "Enable routability-driven placement",
            "-pad_left": "Cell left padding (sites)",
            "-pad_right": "Cell right padding (sites)",
        },
    },
    "detailed_placement": {
        "hint": "Legalize standard cells onto site rows",
        "flags": {"-max_displacement": "Max displacement limit"},
    },
    "check_placement": {
        "hint": "Verify legal placement without overlaps",
        "flags": {"-verbose": "Print detailed violations"},
    },
    "clock_tree_synthesis": {
        "hint": "Build H-tree / buffered clock network (TritonCTS)",
        "flags": {"-root_buf": "Root buffer master", "-buf_list": "Clock buffer list", "-sink_clustering_enable": "Enable sink clustering"},
    },
    "repair_clock_nets": {
        "hint": "Insert repeaters on long clock nets",
        "flags": {"-max_wire_length": "Max clock wire length"},
    },
    "repair_timing": {
        "hint": "Fix setup/hold timing violations via resizing & buffering",
        "flags": {"-setup": "Repair setup paths", "-hold": "Repair hold paths", "-setup_margin": "Setup margin", "-hold_margin": "Hold margin"},
    },
    "global_route": {
        "hint": "Run FastRoute global routing & congestion analysis",
        "flags": {"-congestion_iterations": "Congestion repair iterations", "-allow_congestion": "Allow overflow", "-verbose": "Verbose output"},
    },
    "detailed_route": {
        "hint": "Run TritonRoute DRC-clean detailed routing",
        "flags": {"-output_drc": "DRC marker report path", "-output_maze": "Maze log path", "-droute_end_iter": "Max optimization iterations", "-verbose": "Verbosity level"},
    },
    "filler_placement": {
        "hint": "Fill empty cell sites with filler/decap cells",
        "flags": {},
    },
    "check_antennas": {
        "hint": "Check interconnect metal-to-gate antenna ratio",
        "flags": {"-report_file": "Antenna report path", "-report_violating_nets": "List violating nets"},
    },
    "repair_antennas": {
        "hint": "Insert antenna diodes on violating nets",
        "flags": {"-iterations": "Repair iterations", "-ratio_margin": "Margin percentage"},
    },
    "report_checks": {
        "hint": "Report static timing analysis (STA) paths",
        "flags": {
            "-path_delay": "min (hold) | max (setup) | min_max",
            "-path_group": "Filter by path group",
            "-from": "Startpoint pin/port/clock",
            "-to": "Endpoint pin/port/clock",
            "-through": "Through pin/net",
            "-endpoint_count": "Number of endpoints",
            "-group_count": "Paths per group",
            "-format": "full | full_clock | summary | slack_only",
            "-fields": "Extra columns (capacitance, slew, input_pins)",
        },
    },
    "report_tns": {
        "hint": "Report Total Negative Slack",
        "flags": {"-digits": "Decimal digits", "-max": "Setup TNS", "-min": "Hold TNS"},
    },
    "report_wns": {
        "hint": "Report Worst Negative Slack",
        "flags": {"-digits": "Decimal digits", "-max": "Setup WNS", "-min": "Hold WNS"},
    },
    "report_power": {
        "hint": "Report internal, switching, and leakage power",
        "flags": {"-corner": "Target corner", "-digits": "Decimal digits"},
    },
    "report_design_area": {
        "hint": "Report total cell area and utilization",
        "flags": {},
    },
    "report_clock_skew": {
        "hint": "Report worst setup/hold clock skew",
        "flags": {"-setup": "Setup skew", "-hold": "Hold skew", "-clock": "Target clock"},
    },
    "report_floating_nets": {
        "hint": "Report undriven or loadless nets",
        "flags": {"-verbose": "Print net names"},
    },
    "set_propagated_clock": {
        "hint": "Switch clock(s) from ideal to propagated mode",
        "flags": {},
    },
    "create_clock": {
        "hint": "Define primary clock constraint",
        "flags": {"-name": "Clock name", "-period": "Clock period (ns)", "-waveform": "{rise fall}"},
    },
    "create_generated_clock": {
        "hint": "Define derived/divided clock constraint",
        "flags": {"-name": "Clock name", "-source": "Master pin/port", "-divide_by": "Divide factor", "-multiply_by": "Multiply factor"},
    },
    "get_cells": {
        "hint": "Query design cell/macro instances",
        "flags": {"-hierarchical": "Search hierarchy", "-filter": "Property filter", "-of_objects": "Connected cells"},
    },
    "get_nets": {
        "hint": "Query design nets",
        "flags": {"-hierarchical": "Search hierarchy", "-filter": "Property filter", "-of_objects": "Connected nets"},
    },
    "get_pins": {
        "hint": "Query cell/instance pins",
        "flags": {"-hierarchical": "Search hierarchy", "-filter": "Property filter", "-of_objects": "Pins of object"},
    },
    "get_ports": {
        "hint": "Query top-level I/O ports",
        "flags": {"-filter": "Direction/property filter"},
    },
    "get_clocks": {
        "hint": "Query defined clocks",
        "flags": {},
    },
    "all_clocks": {
        "hint": "Return collection of all clocks",
        "flags": {},
    },
    "source": {
        "hint": "Execute a Tcl script file",
        "flags": {"-echo": "Echo commands", "-verbose": "Verbose execution"},
    },
    "help": {
        "hint": "Display OpenROAD command help",
        "flags": {},
    },
    "ord::get_db": {
        "hint": "Return OpenDB root database handle",
        "flags": {},
    },
}

_FILE_COMMANDS = frozenset({"source", "read_lef", "read_def", "read_verilog", "read_liberty", "read_sdc", "read_db", "write_def", "write_verilog", "write_db"})
_OBJ_COMMANDS = frozenset({"get_cells", "get_nets", "get_pins", "get_ports", "get_clocks"})
_OBJ_FLAGS = frozenset({"-from", "-to", "-through", "-clock", "-of_objects"})


def load_merged_catalog(catalog_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    merged = {k: {"hint": v["hint"], "flags": dict(v.get("flags") or {})} for k, v in OPENROAD_TCL_CATALOG.items()}
    cpath = catalog_path or os.path.join(os.path.expanduser("~"), ".silis", "openroad_tcl_catalog.json")
    if cpath and os.path.isfile(cpath):
        try:
            with open(cpath, "r", encoding="utf-8") as f:
                extra = json.load(f)
            if isinstance(extra, dict):
                for cmd, info in extra.items():
                    if isinstance(info, dict):
                        entry = merged.setdefault(str(cmd), {"hint": str(info.get("hint") or "OpenROAD Tcl command"), "flags": {}})
                        if isinstance(info.get("flags"), dict):
                            entry["flags"].update(info["flags"])
                        elif isinstance(info.get("flags"), list):
                            for fl in info["flags"]:
                                entry["flags"].setdefault(str(fl), "")
        except Exception:
            pass
    return merged


def _common_prefix(strings: List[str]) -> str:
    if not strings:
        return ""
    s1 = min(strings)
    s2 = max(strings)
    for i, ch in enumerate(s1):
        if i >= len(s2) or ch != s2[i]:
            return s1[:i]
    return s1


def _find_segment_and_tokens(line_text: str, cursor_pos: int) -> Tuple[str, int, str, List[str]]:
    before = line_text[: max(0, min(len(line_text), cursor_pos))]
    # Split on command separators ; or [
    sep_idx = max(before.rfind(";"), before.rfind("["))
    seg_start = sep_idx + 1
    seg = before[seg_start:]
    # Current token being typed
    m_tok = re.search(r"([^\s\[\];]+)$", seg)
    if m_tok:
        tok = m_tok.group(1)
        replace_start = seg_start + m_tok.start(1)
    else:
        tok = ""
        replace_start = len(before)
    tokens = seg[: len(seg) - len(tok)].split()
    return tok, replace_start, tok, tokens


def complete(
    line_text: str,
    cursor_pos: Optional[int] = None,
    project_root: Optional[str] = None,
    design_objects: Optional[Dict[str, List[str]]] = None,
    catalog: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    4-mode context-aware Tcl completer:
      1. command  - first token or after ';' / '['
      2. flag     - token starts with '-' after a known command
      3. path     - after read_*/write_*/source or token containing '/'
      4. object   - after get_cells/get_nets/get_clocks/get_ports or -from/-to
    """
    if cursor_pos is None:
        cursor_pos = len(line_text)
    cat = catalog if catalog is not None else load_merged_catalog()
    _, replace_start, tok, prior_tokens = _find_segment_and_tokens(line_text, cursor_pos)
    replace_end = cursor_pos

    cmd_name = prior_tokens[0] if prior_tokens else ""
    prev_tok = prior_tokens[-1] if prior_tokens else ""

    # Mode 2: Flag completion
    if prior_tokens and tok.startswith("-") and cmd_name in cat:
        flags = cat[cmd_name].get("flags") or {}
        cands = [
            {"text": fl, "hint": flags[fl] or f"{cmd_name} flag"}
            for fl in sorted(flags.keys())
            if fl.startswith(tok)
        ]
        return {
            "mode": "flag",
            "replace_start": replace_start,
            "replace_end": replace_end,
            "common_prefix": _common_prefix([c["text"] for c in cands]),
            "candidates": cands,
        }

    # Mode 3: File path completion
    if project_root and os.path.isdir(project_root) and (
        "/" in tok or (prior_tokens and cmd_name in _FILE_COMMANDS and not tok.startswith("-"))
    ):
        root_real = os.path.realpath(project_root)
        norm_tok = tok.lstrip('"').lstrip("'")
        sub_dir = os.path.dirname(norm_tok)
        prefix = os.path.basename(norm_tok)
        search_dir = os.path.realpath(os.path.join(root_real, sub_dir)) if sub_dir else root_real
        cands: List[Dict[str, str]] = []
        if os.path.commonpath([root_real, search_dir]) == root_real and os.path.isdir(search_dir):
            try:
                for entry in sorted(os.listdir(search_dir)):
                    if entry.startswith(".") and not prefix.startswith("."):
                        continue
                    if entry.startswith(prefix):
                        full_e = os.path.join(search_dir, entry)
                        rel_e = os.path.relpath(full_e, root_real).replace("\\", "/")
                        is_d = os.path.isdir(full_e)
                        cands.append({
                            "text": rel_e + ("/" if is_d else ""),
                            "hint": "dir" if is_d else "file",
                        })
            except OSError:
                pass
        return {
            "mode": "path",
            "replace_start": replace_start,
            "replace_end": replace_end,
            "common_prefix": _common_prefix([c["text"] for c in cands]),
            "candidates": cands,
        }

    # Mode 4: Design object completion
    if prior_tokens and (cmd_name in _OBJ_COMMANDS or prev_tok in _OBJ_FLAGS):
        objs = design_objects or {}
        pool: List[Tuple[str, str]] = []
        if cmd_name == "get_clocks" or prev_tok == "-clock":
            pool = [(x, "clock") for x in (objs.get("clocks") or [])]
        elif cmd_name == "get_ports":
            pool = [(x, "port") for x in (objs.get("ports") or [])]
        elif cmd_name == "get_nets":
            pool = [(x, "net") for x in (objs.get("nets") or [])]
        else:
            for k, lbl in (("macros", "macro"), ("cells", "cell"), ("domains", "domain"), ("clocks", "clock"), ("ports", "port")):
                for x in (objs.get(k) or []):
                    pool.append((x, lbl))
        seen = set()
        cands = []
        for name, kind in pool:
            if name not in seen and name.startswith(tok):
                seen.add(name)
                cands.append({"text": name, "hint": kind})
        cands.sort(key=lambda c: c["text"])
        return {
            "mode": "object",
            "replace_start": replace_start,
            "replace_end": replace_end,
            "common_prefix": _common_prefix([c["text"] for c in cands]),
            "candidates": cands,
        }

    # Mode 1: Command completion (first token in segment)
    if not prior_tokens:
        cands = [
            {"text": cmd, "hint": cat[cmd].get("hint", "")}
            for cmd in sorted(cat.keys())
            if cmd.startswith(tok)
        ]
        return {
            "mode": "command",
            "replace_start": replace_start,
            "replace_end": replace_end,
            "common_prefix": _common_prefix([c["text"] for c in cands]),
            "candidates": cands,
        }

    return {
        "mode": "none",
        "replace_start": replace_start,
        "replace_end": replace_end,
        "common_prefix": "",
        "candidates": [],
    }


def split_multiline_tcl(text: str) -> List[str]:
    """Splits pasted multi-line Tcl blocks into sequential non-empty executable lines."""
    if not text:
        return []
    out: List[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = raw.strip()
        if stripped:
            out.append(stripped)
    return out


class TclHistoryManager:
    """Persistent deduplicated OpenROAD Tcl command history (max 500 entries)."""

    def __init__(self, history_path: Optional[str] = None, max_entries: int = 500):
        self.history_path = history_path or os.path.join(os.path.expanduser("~"), ".silis", "openroad_tcl_history")
        self.max_entries = max(1, int(max_entries))
        self.entries: List[str] = []
        self._idx: int = 0
        self._prefix: str = ""
        self._load()

    def _load(self) -> None:
        if os.path.isfile(self.history_path):
            try:
                with open(self.history_path, "r", encoding="utf-8", errors="ignore") as f:
                    lines = [ln.rstrip("\n") for ln in f if ln.strip()]
                self.entries = lines[-self.max_entries :]
            except OSError:
                self.entries = []
        self._idx = len(self.entries)

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.history_path), exist_ok=True)
            tmp = self.history_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for ln in self.entries[-self.max_entries :]:
                    f.write(ln + "\n")
            os.replace(tmp, self.history_path)
        except OSError:
            pass

    def add(self, cmd: str) -> None:
        c = (cmd or "").strip()
        if not c:
            return
        if self.entries and self.entries[-1] == c:
            self._idx = len(self.entries)
            return
        self.entries.append(c)
        if len(self.entries) > self.max_entries:
            self.entries = self.entries[-self.max_entries :]
        self._idx = len(self.entries)
        self._save()

    def reset_cursor(self) -> None:
        self._idx = len(self.entries)
        self._prefix = ""

    def prev(self, prefix: str = "") -> Optional[str]:
        if not self.entries:
            return None
        if self._idx == len(self.entries):
            self._prefix = prefix or ""
        i = self._idx - 1
        while i >= 0:
            if not self._prefix or self.entries[i].startswith(self._prefix):
                self._idx = i
                return self.entries[i]
            i -= 1
        return None

    def next(self) -> Optional[str]:
        if not self.entries:
            return None
        i = self._idx + 1
        while i < len(self.entries):
            if not self._prefix or self.entries[i].startswith(self._prefix):
                self._idx = i
                return self.entries[i]
            i += 1
        self._idx = len(self.entries)
        return self._prefix

    def ghost_suggestion(self, prefix: str) -> Optional[str]:
        p = prefix or ""
        if not p:
            return None
        for cmd in reversed(self.entries):
            if cmd.startswith(p) and cmd != p:
                return cmd
        return None
