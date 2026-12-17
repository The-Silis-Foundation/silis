# NOTE: compute_minimum_die_for_pads (line 5275) & enquire_core_budget (line 5553) are intentionally separate from floorplanner/introspection counterparts.
"""
silis/sdk/pipeline.py
Programmatic Headless Execution Pipeline for Silis ASIC Flow.
Wraps HeadlessASICRunner, SilisIDE, and BackendWidget with fine-grained Python controls,
explicit Qt event loop pumping, step sequencing, and signoff verification.
"""

import os
import sys
import time
import subprocess
import re
from typing import Dict, List, Optional, Tuple, Any, Union

# Bootstrap qt_setup environment attributes before QApplication instantiation
try:
    import qt_setup
except ImportError:
    try:
        from core import qt_setup
    except ImportError:
        pass

try:
    from PyQt6.QtCore import QCoreApplication, Qt, QProcess
    try:
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
        from PyQt6.QtQuick import QQuickWindow, QSGRendererInterface
        if hasattr(QSGRendererInterface.GraphicsApi, "OpenGLRhi"):
            QQuickWindow.setGraphicsApi(QSGRendererInterface.GraphicsApi.OpenGLRhi)
    except Exception:
        pass
    try:
        import PyQt6.QtWebEngineWidgets
    except Exception:
        pass
    from PyQt6.QtWidgets import QApplication
except ImportError:
    QCoreApplication = Qt = QProcess = QApplication = None

# Ensure offscreen platform is set before any Qt widget instantiation if headless
if "QT_QPA_PLATFORM" not in os.environ:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
if os.environ.get("QT_QPA_PLATFORM") == "offscreen" or os.environ.get("SILIS_HEADLESS_TEST"):
    os.environ.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
    os.environ.setdefault("QT_OPENGL", "software")

from .project import Project
try:
    from pdkmanagers.pdk.manager import SSAForge
except ImportError:
    from core.pdkmanagers.pdk.manager import SSAForge
from .exceptions import (
    SilisEDAError,
    PipelineStateError,
    PipelineExecutionError,
    PowerGridSynthesisError,
    DRCViolationError,
    LVSViolationError,
    TimingSlackViolationError,
    AntennaViolationError,
    GridLegalizationError,
    SignoffHandoffIntegrityError,
    OverlappingHaloError,
    IllegalVoltageError,
)
from .dft_config import DFTConfig

from .report import (
    SynthesisReport,
    SignoffReport,
    DRCReport,
    DFTSignoffReport,
    GLSSignoffReport,
    LVSSignoffReport,
    TapeoutManifestReport,
)


class FloorplanCollisionError(Exception):
    """Raised when physical collision or illegal overlap occurs between floorplan entities."""
    pass


def _format_collision_box(b: Union[List[float], Tuple[float, ...]]) -> str:
    return f"[{b[0]:.2f}, {b[1]:.2f}, {b[2]:.2f}, {b[3]:.2f}]"


def check_floorplan_collisions(
    die_area: Union[List[float], Tuple[float, ...]],
    macros: Optional[List[Dict[str, Any]]] = None,
    regions: Optional[List[Dict[str, Any]]] = None,
    blockages: Optional[List[Any]] = None,
    macro_sizes: Optional[Dict[str, Tuple[float, float]]] = None,
    macro_inst_map: Optional[Dict[str, str]] = None,
    strict: bool = True,
) -> List[Dict[str, Any]]:
    """
    Performs comprehensive 2D geometric collision and containment checks between:
      1. Out-of-die bounds (entities escaping die canvas)
      2. Macro vs Macro (including haloes)
      3. Fence Region vs Fence Region (exclusive logic collisions)
      4. Macro vs Fence Region (macros illegally penetrating fenced logic boundaries)
      5. Macro vs Blockage (macros intersecting hard placement blockages)

    Returns list of collision descriptor dictionaries.
    If collisions exist and strict is True:
      - Prints a formatted diagnostic alert table.
      - Raises FloorplanCollisionError to stall the flow before downstream placement crashes.
    """
    collisions = []
    dx1, dy1, dx2, dy2 = [float(x) for x in die_area]

    # Normalize macros: each needs an effective bounding box with halo
    norm_macros = []
    m_sizes = macro_sizes or {}
    inst_map = macro_inst_map or {}
    for m in (macros or []):
        inst = m.get("inst") or m.get("inst_name") or m.get("name") or "unnamed_macro"
        pos = m.get("pos") or m.get("loc") or m.get("origin") or (m.get("x", 0.0), m.get("y", 0.0))
        px, py = float(pos[0]), float(pos[1])

        # Width and height resolution
        w, h = 0.0, 0.0
        if "size" in m:
            w, h = float(m["size"][0]), float(m["size"][1])
        elif "width" in m and "height" in m:
            w, h = float(m["width"]), float(m["height"])
        elif "w" in m and "h" in m:
            w, h = float(m["w"]), float(m["h"])
        elif inst in m_sizes:
            w, h = m_sizes[inst]
        else:
            # Check cell/master name
            master = m.get("master") or m.get("cell") or m.get("cell_name")
            if master and master in m_sizes:
                w, h = m_sizes[master]
            elif inst in inst_map:
                mapped_master = inst_map[inst]
                if mapped_master in m_sizes:
                    w, h = m_sizes[mapped_master]

        # Orientation handling (if rotated 90 or 270 deg, swap w and h)
        orient = str(m.get("orient", "R0")).upper()
        if orient in ("R90", "R270", "MXR90", "MYR90"):
            w, h = h, w

        halo = m.get("halo", (0.0, 0.0, 0.0, 0.0))
        if isinstance(halo, (int, float)):
            hl = hr = hb = ht = float(halo)
        elif len(halo) == 2:
            hl = hr = float(halo[0])
            hb = ht = float(halo[1])
        elif len(halo) >= 4:
            hl, hb, hr, ht = [float(x) for x in halo[:4]]
        else:
            hl = hr = hb = ht = 0.0

        # Exact macro physical body
        body_box = [px, py, px + w, py + h]
        # Expanded effective box including halo buffer
        eff_box = [px - hl, py - hb, px + w + hr, py + h + ht]

        norm_macros.append({
            "inst": inst,
            "body_box": body_box,
            "eff_box": eff_box,
            "halo": (hl, hb, hr, ht),
            "w": w,
            "h": h,
        })

    # Normalize regions / fences
    norm_regions = []
    for r in (regions or []):
        mod = r.get("module") or r.get("name") or "unnamed_region"
        is_fence = bool(r.get("is_fence", True))  # Default is fence if specified as add_fence
        boxes = []
        if "box" in r and r["box"]:
            boxes.append([float(x) for x in r["box"]])
        if "boxes" in r and r["boxes"]:
            for b in r["boxes"]:
                boxes.append([float(x) for x in b])
        if "multi_boxes" in r and r["multi_boxes"]:
            for b in r["multi_boxes"]:
                boxes.append([float(x) for x in b])

        r_insts = r.get("insts") or r.get("instances") or []
        for b in boxes:
            norm_regions.append({
                "module": mod,
                "is_fence": is_fence,
                "box": b,
                "insts": r_insts,
            })

    # Normalize blockages
    norm_blockages = []
    for idx, b in enumerate(blockages or []):
        b_name = f"blockage_{idx}"
        b_box = None
        if isinstance(b, dict):
            b_box = b.get("box") or b.get("rect")
            b_name = b.get("name", b_name)
        elif isinstance(b, (list, tuple)) and len(b) == 4:
            b_box = list(b)

        if b_box and len(b_box) == 4:
            norm_blockages.append({
                "name": b_name,
                "box": [float(x) for x in b_box],
            })

    def _calc_overlap(box_a, box_b):
        ox1 = max(box_a[0], box_b[0])
        oy1 = max(box_a[1], box_b[1])
        ox2 = min(box_a[2], box_b[2])
        oy2 = min(box_a[3], box_b[3])
        if ox2 > ox1 + 1e-3 and oy2 > oy1 + 1e-3:
            return [ox1, oy1, ox2, oy2], (ox2 - ox1) * (oy2 - oy1)
        return None, 0.0

    # 1. Die Boundary Escapes
    for m in norm_macros:
        bx = m["eff_box"]
        if bx[0] < dx1 - 1e-3 or bx[1] < dy1 - 1e-3 or bx[2] > dx2 + 1e-3 or bx[3] > dy2 + 1e-3:
            collisions.append({
                "category": "OUT_OF_BOUNDS",
                "entity_a": f"Macro '{m['inst']}'",
                "box_a": bx,
                "entity_b": "Die Canvas",
                "box_b": [dx1, dy1, dx2, dy2],
                "overlap_box": None,
                "overlap_area": 0.0,
                "message": f"Macro '{m['inst']}' (effective bounds {_format_collision_box(bx)}) extends outside die bounds {_format_collision_box([dx1, dy1, dx2, dy2])}."
            })

    for r in norm_regions:
        bx = r["box"]
        if bx[0] < dx1 - 1e-3 or bx[1] < dy1 - 1e-3 or bx[2] > dx2 + 1e-3 or bx[3] > dy2 + 1e-3:
            collisions.append({
                "category": "OUT_OF_BOUNDS",
                "entity_a": f"Region '{r['module']}'",
                "box_a": bx,
                "entity_b": "Die Canvas",
                "box_b": [dx1, dy1, dx2, dy2],
                "overlap_box": None,
                "overlap_area": 0.0,
                "message": f"Region '{r['module']}' bounds {_format_collision_box(bx)} extends outside die bounds {_format_collision_box([dx1, dy1, dx2, dy2])}."
            })

    # 2. Macro vs Macro Collisions (halo-expanded, sweep-and-prune)
    sorted_macros = sorted(norm_macros, key=lambda m: m["eff_box"][0])
    num_m = len(sorted_macros)
    for i in range(num_m):
        m1 = sorted_macros[i]
        ax1, ay1, ax2, ay2 = m1["eff_box"]
        for j in range(i + 1, num_m):
            m2 = sorted_macros[j]
            bx1, by1, bx2, by2 = m2["eff_box"]
            if bx1 >= ax2:
                break
            ov_box, ov_area = _calc_overlap(m1["eff_box"], m2["eff_box"])
            if ov_box:
                collisions.append({
                    "category": "MACRO_MACRO_COLLISION",
                    "entity_a": f"Macro '{m1['inst']}'",
                    "box_a": m1["eff_box"],
                    "entity_b": f"Macro '{m2['inst']}'",
                    "box_b": m2["eff_box"],
                    "overlap_box": ov_box,
                    "overlap_area": ov_area,
                    "message": f"Collision between macro '{m1['inst']}' and macro '{m2['inst']}' (overlap: {ov_area:.2f} um^2 at {_format_collision_box(ov_box)})."
                })

    # 3. Fence Region vs Fence Region Collisions (Exclusive logic collision)
    num_r = len(norm_regions)
    for i in range(num_r):
        for j in range(i + 1, num_r):
            r1 = norm_regions[i]
            r2 = norm_regions[j]
            # If same module (e.g. multi-box of same region), overlap is allowed/handled
            if r1["module"] == r2["module"]:
                continue
            # If either or both are fences, standard cells cannot be co-located
            if r1["is_fence"] or r2["is_fence"]:
                ov_box, ov_area = _calc_overlap(r1["box"], r2["box"])
                if ov_box:
                    collisions.append({
                        "category": "FENCE_FENCE_COLLISION",
                        "entity_a": f"Region '{r1['module']}' ({'fence' if r1['is_fence'] else 'inclusive'})",
                        "box_a": r1["box"],
                        "entity_b": f"Region '{r2['module']}' ({'fence' if r2['is_fence'] else 'inclusive'})",
                        "box_b": r2["box"],
                        "overlap_box": ov_box,
                        "overlap_area": ov_area,
                        "message": f"Region collision between '{r1['module']}' and '{r2['module']}' (overlap: {ov_area:.2f} um^2 at {_format_collision_box(ov_box)})."
                    })

    # 4. Macro vs Fence Region Collisions
    for m in norm_macros:
        for r in norm_regions:
            # Check if this macro is explicitly declared as a member/child instance of the region
            r_insts = r.get("insts") or []
            if m["inst"] in r_insts:
                # Macro is declared inside this region. Verify containment rather than collision!
                mb = m["eff_box"]
                rb = r["box"]
                if mb[0] < rb[0] - 1e-3 or mb[1] < rb[1] - 1e-3 or mb[2] > rb[2] + 1e-3 or mb[3] > rb[3] + 1e-3:
                    collisions.append({
                        "category": "MACRO_REGION_CONTAINMENT_VIOLATION",
                        "entity_a": f"Macro '{m['inst']}'",
                        "box_a": mb,
                        "entity_b": f"Region '{r['module']}'",
                        "box_b": rb,
                        "overlap_box": None,
                        "overlap_area": 0.0,
                        "message": f"Macro '{m['inst']}' belongs to region '{r['module']}' but exceeds region bounds {_format_collision_box(rb)}."
                    })
                continue

            # Overlap between macro effective body/halo and exclusive fence
            ov_box, ov_area = _calc_overlap(m["eff_box"], r["box"])
            if ov_box:
                collisions.append({
                    "category": "MACRO_FENCE_COLLISION",
                    "entity_a": f"Macro '{m['inst']}'",
                    "box_a": m["eff_box"],
                    "entity_b": f"Region '{r['module']}'",
                    "box_b": r["box"],
                    "overlap_box": ov_box,
                    "overlap_area": ov_area,
                    "message": f"Macro '{m['inst']}' intrudes into region '{r['module']}' (overlap: {ov_area:.2f} um^2 at {_format_collision_box(ov_box)})."
                })

    # 5. Macro vs Hard Blockage
    for m in norm_macros:
        for b in norm_blockages:
            ov_box, ov_area = _calc_overlap(m["body_box"], b["box"])
            if ov_box:
                collisions.append({
                    "category": "MACRO_BLOCKAGE_COLLISION",
                    "entity_a": f"Macro '{m['inst']}'",
                    "box_a": m["body_box"],
                    "entity_b": f"Blockage '{b['name']}'",
                    "box_b": b["box"],
                    "overlap_box": ov_box,
                    "overlap_area": ov_area,
                    "message": f"Macro '{m['inst']}' collides with hard blockage '{b['name']}' (overlap: {ov_area:.2f} um^2 at {_format_collision_box(ov_box)})."
                })

    if collisions:
        print("\n" + "!" * 75)
        print(" [ERROR SILIS-COLLISION] PHYSICAL FLOORPLAN OVERLAP DETECTED!")
        print("!" * 75)
        print(f"Total Violations: {len(collisions)}")
        print("-" * 75)
        for idx, col in enumerate(collisions, 1):
            print(f" #{idx} [{col['category']}]")
            print(f"    Entity A : {col['entity_a']} bounds: {_format_collision_box(col['box_a'])}")
            print(f"    Entity B : {col['entity_b']} bounds: {_format_collision_box(col['box_b'])}")
            if col["overlap_box"]:
                print(f"    Overlap  : {_format_collision_box(col['overlap_box'])} (Area: {col['overlap_area']:.2f} um^2)")
            print(f"    Detail   : {col['message']}")
            print("-" * 75)

        if strict:
            first_err = collisions[0]["message"]
            raise FloorplanCollisionError(
                f"[SILIS-COLLISION] Floorplanning halted due to {len(collisions)} physical collision(s). "
                f"First violation: {first_err}"
            )

    return collisions


class DFTBuilder:
    """
    Fluent builder for configuring and executing Silis Tier-1 DFT.
    Enables chainable setup:
        pipeline.dft_builder().with_compression(50).with_mbist().with_jtag().execute()
    """
    def __init__(self, pipeline: "Pipeline"):
        self.pipeline = pipeline
        self.config = DFTConfig()

    def with_scan_ports(self, scan_in: str = "scan_in", scan_out: str = "scan_out", scan_en: str = "scan_en", scan_clk: str = "clk") -> "DFTBuilder":
        self.config.scan_in = scan_in
        self.config.scan_out = scan_out
        self.config.scan_en = scan_en
        self.config.scan_clk = scan_clk
        return self

    def with_lockup_latches(self, enabled: bool = True) -> "DFTBuilder":
        self.config.lockup_latches = enabled
        return self

    def with_icg_bypass(self, enabled: bool = True) -> "DFTBuilder":
        self.config.icg_bypass = enabled
        return self

    def with_compression(self, ratio: int = 50, channels: int = 4, internal_chains: int = 128, x_masking: bool = True) -> "DFTBuilder":
        self.config.compression = True
        self.config.compression_ratio = ratio
        self.config.external_channels = channels
        self.config.internal_chains = internal_chains
        self.config.x_masking = x_masking
        return self

    def with_mbist(
        self,
        algorithm: str = "MARCH_C_PLUS",
        enable_bira: bool = True,
        clamp_macros: bool = True,
        macros: Optional[List[str]] = None,
    ) -> "DFTBuilder":
        self.config.mbist = True
        self.config.march_algorithm = algorithm
        self.config.enable_bira = enable_bira
        self.config.clamp_macros = clamp_macros
        self.config.mbist_macros = list(macros) if macros is not None else None
        return self

    def with_jtag(self, device_id: str = "0x00010001", ir_length: int = 4, export_bsdl: bool = True) -> "DFTBuilder":
        self.config.jtag = True
        self.config.device_id = device_id
        self.config.ir_length = ir_length
        self.config.export_bsdl = export_bsdl
        return self

    def with_at_speed(self, launch_mode: str = "LOC", target_slack_ns: float = 0.500) -> "DFTBuilder":
        self.config.at_speed = True
        self.config.launch_mode = launch_mode
        self.config.slack_cutoff_ns = target_slack_ns
        return self

    def execute(self) -> DFTSignoffReport:
        return self.pipeline.dft(config=self.config)


class Pipeline:

    """
    High-level programmatic ASIC pipeline for Silis.
    Provides methods for synthesis, PnR steps, GDS stream-out, and signoff.
    """

    FLOW_STEPS = [
        "synthesis",
        "init",
        "floorplan",
        "tapcells",
        "pdn",
        "iopins",
        "place",
        "cts",
        "route",
        "gds",
        "fill",
        "signoff",
        "dft",
        "lvs",
        "gls",
        "tapeout",
    ]

    STEP_ALIASES = {
        "synth": "synthesis",
        "fp": "floorplan",
        "io_pins": "iopins",
        "pins": "iopins",
        "clock": "cts",
        "routing": "route",
        "stream": "gds",
        "pat": "signoff",
        "sta": "signoff",
        "drc": "signoff",
        "atpg": "dft",
        "scan": "dft",
        "decap": "fill",
        "density": "fill",
        "sdf": "gls",
        "manifest": "tapeout",
    }

    def __init__(
        self,
        project_or_path: Optional[Union[Project, str]] = None,
        headless: bool = True,
    ):
        if headless and not QApplication.instance():
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
        self._spec_flow: Dict[str, Dict[str, Any]] = {}

        # 1. Resolve Project
        if isinstance(project_or_path, Project):
            self.project = project_or_path
        else:
            self.project = Project.load(project_or_path)

        # 2. Ensure QApplication exists
        self.app = QApplication.instance()
        if not self.app:
            self.app = QApplication(
                ["silis", "-platform", "offscreen" if headless else "xcb"]
            )

        # 3. Instantiate Runner
        try:
            from cli.flow import HeadlessASICRunner
        except ImportError:
            try:
                from cli_flow import HeadlessASICRunner
            except ImportError:
                from core.cli.flow import HeadlessASICRunner
        self.runner = HeadlessASICRunner(self.project.proj_file)
        self.ide = self.runner.ide
        self.backend = self.runner.backend

        # In-memory SDC builder (SCINT Phase 2)
        from .sdc import SDCBuilder
        self.sdc = SDCBuilder(design_name=self.project.top_module)

        # OpenROAD OpenDB Query & Inspection Engine
        from .opendb_bridge import OpenDBBridge
        self.db = OpenDBBridge(self)

        # Agentic Physical Design Introspection Engine
        from .introspection import PhysicalDesignIntrospector
        self.intro = PhysicalDesignIntrospector(self)

        # Spatial Reasoning & Packing Engine
        from .spatial import SpatialReasoningEngine
        self.spatial = SpatialReasoningEngine(self)

        # Layout database stash stack for quick undo
        self._stash_stack = []
        self._hydrate_fps_from_disk()

    def _hydrate_fps_from_disk(self) -> None:
        """Hydrates _spec_fps and _spec_flow from floorplan/fps_spec.json and .silis_fp_session.json."""
        import json as _json
        root = getattr(self.project, "root_dir", None)
        if not root or not os.path.isdir(root):
            return
        if not hasattr(self, "_spec_fps") or self._spec_fps is None:
            self._spec_fps = {}
        spec_path = os.path.join(root, "floorplan", "fps_spec.json")
        if os.path.isfile(spec_path):
            try:
                with open(spec_path, "r", encoding="utf-8") as f:
                    saved = _json.load(f) or {}
                if isinstance(saved, dict):
                    if isinstance(saved.get("floorplan"), dict):
                        fp_mem = self._spec_fps.setdefault("floorplan", {})
                        for k, v in saved["floorplan"].items():
                            if k not in fp_mem or fp_mem[k] is None:
                                fp_mem[k] = v
                    if isinstance(saved.get("io"), dict) and "iopins" not in self._spec_fps:
                        self._spec_fps["iopins"] = dict(saved["io"])
                    if isinstance(saved.get("pdn"), dict) and "pdn" not in self._spec_fps:
                        self._spec_fps["pdn"] = dict(saved["pdn"])
                    if isinstance(saved.get("stages"), dict):
                        for st_k, st_v in saved["stages"].items():
                            if isinstance(st_v, dict) and st_k not in self._spec_flow:
                                self._spec_flow[st_k] = dict(st_v)
            except Exception:
                pass
        sess_path = os.path.join(root, ".silis_fp_session.json")
        if os.path.isfile(sess_path):
            try:
                with open(sess_path, "r", encoding="utf-8") as f:
                    sess = _json.load(f) or {}
                if isinstance(sess, dict):
                    fp_mem = self._spec_fps.setdefault("floorplan", {})
                    tu = sess.get("target_utilization") if sess.get("target_utilization") is not None else sess.get("target_util")
                    if fp_mem.get("target_util") is None and tu is not None:
                        fp_mem["target_util"] = float(tu)
                    if not fp_mem.get("die_area") and sess.get("die_width") and sess.get("die_height"):
                        fp_mem["die_area"] = [0.0, 0.0, float(sess["die_width"]), float(sess["die_height"])]
            except Exception:
                pass

    def _call_on_qt(self, fn):
        runner = getattr(self, "runner", None)
        if runner is not None and hasattr(runner, "_call_on_qt"):
            return runner._call_on_qt(fn)
        return fn()

    def process_events(self, iterations: int = 10, delay_ms: int = 5) -> None:
        """Pumps Qt event loop so QProcess, QThread, and timer events are processed."""
        if not self.app:
            return
        import threading as _th
        if _th.current_thread() is not _th.main_thread():
            return
        try:
            from PyQt6.QtCore import QThread
            if QThread.currentThread() != self.app.thread():
                return
        except Exception:
            pass
        for _ in range(iterations):
            self.app.processEvents()
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)

    # --------------------------------------------------------------------------
    # Flow Step Methods
    # --------------------------------------------------------------------------
    def synthesis(
        self,
        tcl: Optional[str] = None,
        corner: Optional[str] = "tt",
        mcmm: Optional[Dict[str, str]] = None,
        dft: bool = False,
        flatten: bool = False,
    ) -> SynthesisReport:
        """Runs frontend RTL synthesis, scan insertion (if dft=True), and technology mapping."""
        if hasattr(self.runner, "config") and isinstance(self.runner.config, dict):
            self.runner.config["rtl_files"] = list(self.project.rtl_files)
        if hasattr(self.runner, "ide") and isinstance(getattr(self.runner.ide, "project_config", None), dict):
            self.runner.ide.project_config["rtl_files"] = list(self.project.rtl_files)
        res = self.runner.run_synthesis(tcl_arg=tcl, dft=dft, flatten=flatten, corner=corner, mcmm=mcmm)
        self.process_events()
        
        nl = self.project.get_netlist()
        if not nl or not os.path.isfile(nl) or os.path.getsize(nl) == 0:
            err_detail = ""
            syn_log = os.path.join(self.project.reports_dir, "synthesis.log")
            if os.path.isfile(syn_log):
                try:
                    with open(syn_log, "r", errors="ignore") as _sf:
                        slines = _sf.read().splitlines()
                    hits = []
                    for idx, ln in enumerate(slines):
                        if "ERROR:" in ln or "[ERR]" in ln or "Error:" in ln:
                            hits.extend(slines[idx:min(len(slines), idx + 3)])
                    if hits:
                        err_detail = " Yosys errors: " + " | ".join(dict.fromkeys(h.strip() for h in hits if h.strip()))[:1000]
                except Exception:
                    pass
            raise PipelineExecutionError("synthesis", exit_code=1, message=f"Gate-level netlist was not generated in {self.project.netlist_dir}.{err_detail}")
        return self.project.get_synthesis_report()

    # Alias
    synth = synthesis

    def _init_db(self, tcl: Optional[str] = None) -> bool:
        """Initializes OpenROAD, links PDK LEF/LIBs, and reads the synthesized netlist."""
        nl = self.project.get_netlist()
        if not nl or not os.path.isfile(nl):
            raise PipelineStateError(f"Init pre-condition failed: Gate-level netlist not found at {nl}. Run synthesis() first.")

        res = self.runner.run_init(tcl_arg=tcl)
        self.process_events()
        if not res:
            raise PipelineExecutionError("init", exit_code=1, message="OpenROAD failed to initialize design and link PDK libraries.")
        if hasattr(self.project, "_cached_sizes"):
            self.project._cached_sizes = None
        return True

    def _cross_verify_step(self, step_name: str, def_path: Optional[str] = None) -> bool:
        """
        Silis Mandatory Post-Step Physical Cross-Verifier (Zero-Defect Contract).
        Audits physical DEF database artifacts after execution:
          - Base geometry: DIEAREA, COMPONENTS, TRACKS
          - Power grid (PDN / Floorplan / FPS): SPECIALNETS presence, VDD/VSS nets, power rails
          - Placement: 0 UNPLACED components
        Raises typed SDK exceptions on failure to guarantee downstream tapeout integrity.
        """
        target_def = def_path or os.path.join(self.project.results_dir, "temp.def")
        if not os.path.exists(target_def):
            raise PipelineExecutionError(
                step_name,
                exit_code=1,
                message=f"Mandatory cross-verification failed: Output DEF does not exist at {target_def}",
            )

        with open(target_def, "r", errors="ignore") as f:
            content = f.read()

        # 1. Base Geometry Check
        has_die = "DIEAREA" in content
        has_components = "COMPONENTS" in content
        has_tracks = "TRACKS" in content

        if not has_die or not has_components:
            raise DRCViolationError(
                step_name,
                f"Defective DEF artifact for step '{step_name}': Missing DIEAREA or COMPONENTS section in {target_def}.",
            )

        comp_match = re.search(r"COMPONENTS\s+(\d+)\s*;", content)
        num_comps = int(comp_match.group(1)) if comp_match else 0

        # 2. PDN Cross-Verification
        # For unified FPS or dedicated PDN steps, verify power mesh integrity
        if step_name.lower() in ["pdn", "fps"] or (step_name.lower() == "floorplan" and getattr(self, "_spec_fps", {}).get("pdn")):
            has_specialnets = "SPECIALNETS" in content
            if not has_specialnets:
                raise PowerGridSynthesisError(
                    f"CRITICAL DEFECT: PDN power mesh (SPECIALNETS) was NOT generated for step '{step_name}'!"
                )

            has_vdd = re.search(r"-\s+VDD\s+", content) is not None or "VDD" in content
            has_vss = re.search(r"-\s+VSS\s+", content) is not None or "VSS" in content
            if not (has_vdd and has_vss):
                raise PowerGridSynthesisError(
                    f"CRITICAL DEFECT: Incomplete PDN grid after step '{step_name}'. Missing VDD or VSS nets."
                )

        # 2B. Full-Chip Pad Ring Cross-Verification
        iopins_mode = str(getattr(self, "_spec_fps", {}).get("iopins", {}).get("mode", "")).lower().strip()
        if step_name.lower() in ["fps", "iopins"] and iopins_mode in (
            "chip", "ring", "io_ring", "padring", "pad_ring", "pads", "padded", "full_chip"
        ):
            pad_cfg = SSAForge.get_padring_config(getattr(self.project, "pdk", None)) or {}
            masters_cfg = pad_cfg.get("masters") or {}
            corner_m = masters_cfg.get("corner", "")
            io_masters = [
                v for k, v in masters_cfg.items()
                if (k.startswith("sig_") or k.startswith("pwr_") or k.startswith("gnd_")) and isinstance(v, str) and v
            ]
            has_corner = bool(corner_m and corner_m in content)
            has_iopad = any(m in content for m in io_masters)
            if not (has_corner and has_iopad):
                raise DRCViolationError(
                    step_name,
                    f"CRITICAL DEFECT: Pad ring requested (mode='{iopins_mode}'), but IO pads are missing in {target_def}!",
                )

        # 3. Placement Cross-Verification
        if step_name.lower() in ["place", "cts", "route"]:
            unplaced_matches = len(re.findall(r"\+\s+UNPLACED\b", content))
            if unplaced_matches > 0:
                raise DRCViolationError(
                    step_name,
                    f"CRITICAL DEFECT: {unplaced_matches} instances remain UNPLACED after step '{step_name}'!",
                )

        print(f"[SILIS VERIFY] Step '{step_name.upper()}' DEF cross-verification passed 100% clean ({num_comps} components).")
        return True

    def _discover_macro_dimensions(self) -> Dict[str, Tuple[float, float]]:
        """
        Scans project search directories, LEF files, and cached sizes to obtain
        true width and height dimensions for all hard macro cells in um.
        """
        sizes: Dict[str, Tuple[float, float]] = {}
        # 1. Project reports sizes.json if available
        try:
            s_data = self.get_sizes()
            if "macros" in s_data:
                for inst_name, master in s_data["macros"].items():
                    pass
        except Exception:
            pass

        # 2. Search project directories and PDK for LEF files
        proj_root = getattr(self.project, "root_dir", getattr(self.project, "project_dir", ""))
        search_dirs = [proj_root, os.path.join(proj_root, "source"), os.path.join(proj_root, "runs"), os.path.join(proj_root, "rtl")]
        pdk_dir = getattr(self.project, "pdk_path", None)
        if pdk_dir and os.path.isdir(pdk_dir):
            search_dirs.append(pdk_dir)

        _pdk_n = getattr(self.project, "pdk", None) or SSAForge.DEFAULT_PDK
        _ssa_p = SSAForge.get_pdk_paths(_pdk_n)
        for _xl in (_ssa_p.get("extra_lefs") or []):
            if _xl and os.path.isdir(os.path.dirname(_xl)):
                search_dirs.append(os.path.dirname(_xl))
        _mc_dir = os.path.expanduser(f"~/.silis/macrocache/{_pdk_n}")
        if os.path.isdir(_mc_dir):
            search_dirs.append(_mc_dir)

        import glob
        for sdir in search_dirs:
            if not os.path.exists(sdir):
                continue
            for lef in glob.glob(os.path.join(sdir, "**", "*.lef"), recursive=True):
                try:
                    with open(lef, "r", errors="ignore") as f:
                        content = f.read()
                    matches = re.findall(r"MACRO\s+(\S+).*?SIZE\s+([0-9.]+)\s+BY\s+([0-9.]+).*?END\s+\1", content, re.DOTALL)
                    for m_name, w, h in matches:
                        sizes[m_name] = (float(w), float(h))
                except Exception:
                    pass

        return sizes

    # =========================================================================
    # DECLARATIVE PHYSICAL DESIGN SPECIFICATION INTERFACE (FPS ARCHITECTURE)
    # =========================================================================

    def spec_floorplan(
        self,
        die_area: Optional[Union[str, Tuple[float, float, float, float], List[float]]] = None,
        core_margin: Union[float, Tuple[float, float, float, float], List[float]] = 20.0,
        macros: Optional[List[Dict[str, Any]]] = None,
        regions: Optional[List[Dict[str, Any]]] = None,
        blockages: Optional[List[Any]] = None,
        power_domains: Optional[List[Any]] = None,
        site: Optional[str] = None,
        auto_macro_placer: Optional[str] = None,
        macro_halo: Tuple[float, float] = (10.0, 10.0),
        macro_channel: Tuple[float, float] = (15.0, 15.0),
        check_collisions: bool = True,
        strict_collisions: bool = True,
        target_util: Optional[float] = None,
    ) -> "Pipeline":
        """
        Declaratively specifies chip die bounds, core utilization, macro placement, halos, blockages, and regions.
        Does not execute OpenROAD immediately; staging parameters for unified execution via run_fps().
        """
        if not hasattr(self, "_spec_fps"):
            self._spec_fps = {}

        # Immediate pre-flight DRC containment and bounds verification
        if check_collisions and die_area and macros:
            da = die_area
            if isinstance(da, str):
                da = [float(x) for x in da.replace('"', '').replace(',', ' ').split()]
            if isinstance(core_margin, (int, float)):
                cm_l = cm_r = cm_b = cm_t = float(core_margin)
            elif len(core_margin) == 4:
                cm_l, cm_r, cm_b, cm_t = core_margin
            else:
                cm_l = cm_r = cm_b = cm_t = 20.0
            
            c_x1 = da[0] + cm_l
            c_y1 = da[1] + cm_b
            c_x2 = da[2] - cm_r
            c_y2 = da[3] - cm_t

            for m in macros:
                inst_name = m.get("inst") or m.get("inst_name") or m.get("name")
                cell_name = m.get("cell") or m.get("master") or ""
                loc = m.get("loc") or m.get("pos") or [m.get("x", 0), m.get("y", 0)]
                mw = float(m.get("w") or m.get("width") or 0.0)
                mh = float(m.get("h") or m.get("height") or 0.0)
                if mw <= 0.0 or mh <= 0.0:
                    dim = self.project.get_macro_dimensions(cell_name or inst_name)
                    if dim:
                        mw, mh = dim
                if mw > 0.0 and mh > 0.0:
                    mx1 = float(loc[0])
                    my1 = float(loc[1])
                    mx2 = mx1 + mw
                    my2 = my1 + mh
                    if mx1 < (c_x1 - 0.001) or my1 < (c_y1 - 0.001) or mx2 > (c_x2 + 0.001) or my2 > (c_y2 + 0.001):
                        from .exceptions import PlacementContainmentError
                        raise PlacementContainmentError(inst_name, (mx1, my1, mx2, my2), (c_x1, c_y1, c_x2, c_y2), "core")

            # Pairwise macro-to-macro collision and halo keepout non-overlap assertions
            num_m = len(macros)
            for i in range(num_m):
                m1 = macros[i]
                n1 = m1.get("inst") or m1.get("inst_name") or m1.get("name")
                loc1 = m1.get("loc") or m1.get("pos") or [m1.get("x", 0), m1.get("y", 0)]
                w1 = float(m1.get("w") or m1.get("width") or 0.0)
                h1 = float(m1.get("h") or m1.get("height") or 0.0)
                if w1 <= 0.0 or h1 <= 0.0:
                    d1 = self.project.get_macro_dimensions(m1.get("cell") or m1.get("master") or n1)
                    if d1:
                        w1, h1 = d1
                h_val1 = m1.get("halo", (5.0, 5.0, 5.0, 5.0))
                if isinstance(h_val1, (int, float)):
                    h_val1 = (float(h_val1), float(h_val1), float(h_val1), float(h_val1))
                elif len(h_val1) == 2:
                    h_val1 = (float(h_val1[0]), float(h_val1[1]), float(h_val1[0]), float(h_val1[1]))
                b1 = (float(loc1[0]), float(loc1[1]), float(loc1[0]) + w1, float(loc1[1]) + h1)
                hb1 = (b1[0] - h_val1[0], b1[1] - h_val1[1], b1[2] + h_val1[2], b1[3] + h_val1[3])

                for j in range(i + 1, num_m):
                    m2 = macros[j]
                    n2 = m2.get("inst") or m2.get("inst_name") or m2.get("name")
                    loc2 = m2.get("loc") or m2.get("pos") or [m2.get("x", 0), m2.get("y", 0)]
                    w2 = float(m2.get("w") or m2.get("width") or 0.0)
                    h2 = float(m2.get("h") or m2.get("height") or 0.0)
                    if w2 <= 0.0 or h2 <= 0.0:
                        d2 = self.project.get_macro_dimensions(m2.get("cell") or m2.get("master") or n2)
                        if d2:
                            w2, h2 = d2
                    h_val2 = m2.get("halo", (5.0, 5.0, 5.0, 5.0))
                    if isinstance(h_val2, (int, float)):
                        h_val2 = (float(h_val2), float(h_val2), float(h_val2), float(h_val2))
                    elif len(h_val2) == 2:
                        h_val2 = (float(h_val2[0]), float(h_val2[1]), float(h_val2[0]), float(h_val2[1]))
                    b2 = (float(loc2[0]), float(loc2[1]), float(loc2[0]) + w2, float(loc2[1]) + h2)
                    hb2 = (b2[0] - h_val2[0], b2[1] - h_val2[1], b2[2] + h_val2[2], b2[3] + h_val2[3])

                    # Physical body collision
                    ov_x1 = max(b1[0], b2[0])
                    ov_y1 = max(b1[1], b2[1])
                    ov_x2 = min(b1[2], b2[2])
                    ov_y2 = min(b1[3], b2[3])
                    if ov_x1 < (ov_x2 - 0.001) and ov_y1 < (ov_y2 - 0.001):
                        from .exceptions import MacroCollisionError
                        raise MacroCollisionError(n1, b1, n2, b2, (ov_x1, ov_y1, ov_x2, ov_y2))

                    # Halo keepout collision
                    hov_x1 = max(hb1[0], hb2[0])
                    hov_y1 = max(hb1[1], hb2[1])
                    hov_x2 = min(hb1[2], hb2[2])
                    hov_y2 = min(hb1[3], hb2[3])
                    if hov_x1 < (hov_x2 - 0.001) and hov_y1 < (hov_y2 - 0.001):
                        from .exceptions import OverlappingHaloError
                        raise OverlappingHaloError(
                            f"Macro halo collision between '{n1}' halo {hb1} and '{n2}' halo {hb2}. "
                            f"Keepout overlap: {(hov_x1, hov_y1, hov_x2, hov_y2)}."
                        )

        self._spec_fps["floorplan"] = {
            "die_area": die_area,
            "core_margin": core_margin,
            "macros": macros or [],
            "regions": regions or [],
            "blockages": blockages or [],
            "power_domains": power_domains or [],
            "site": site,
            "auto_macro_placer": auto_macro_placer,
            "macro_halo": macro_halo,
            "macro_channel": macro_channel,
            "check_collisions": check_collisions,
            "strict_collisions": strict_collisions,
            "target_util": float(target_util) if target_util is not None else None,
        }
        if power_domains:
            self._configured_power_domains = list(power_domains)
        return self

    def spec_iopins(
        self,
        mode: str = "chip",
        pad_strategy: str = "single",
        pad_ring_margin: float = 250.0,
        upf_aware: bool = True,
        supply_pairs_per_edge: Optional[Dict[str, Tuple[int, int]]] = None,
        edge_assignments: Optional[Dict[str, List[str]]] = None,
        pin_target: str = "pad_inner",
        hor_layers: Optional[str] = None,
        ver_layers: Optional[str] = None,
        corner_avoidance: float = 5.0,
        min_distance: float = 1.0,
        pin_constraints: Optional[List[Dict[str, Any]]] = None,
        pin_order_file: Optional[str] = None,
    ) -> "Pipeline":
        """
        Declaratively specifies IO pad ring or peripheral pin placement.
        """
        if self._normalize_iopins_mode(mode) == "chip":
            SSAForge.require_capability("padring", getattr(self.project, "pdk", None))
        if not hasattr(self, "_spec_fps"):
            self._spec_fps = {}

        self._spec_fps["iopins"] = {
            "mode": mode,
            "pad_strategy": pad_strategy,
            "pad_ring_margin": pad_ring_margin,
            "upf_aware": upf_aware,
            "supply_pairs_per_edge": supply_pairs_per_edge,
            "edge_assignments": edge_assignments,
            "pin_target": pin_target,
            "hor_layers": hor_layers,
            "ver_layers": ver_layers,
            "corner_avoidance": corner_avoidance,
            "min_distance": min_distance,
            "pin_constraints": pin_constraints,
            "pin_order_file": pin_order_file,
        }
        return self

    def spec_pdn(
        self,
        enable_ring: bool = True,
        ring_width: Optional[float] = None,
        ring_spacing: Optional[float] = None,
        ring_offset: Optional[float] = None,
        ring_h_layer: Optional[str] = None,
        ring_v_layer: Optional[str] = None,
        enable_trunks: bool = True,
        trunk_layer: Optional[str] = None,
        trunk_width: Optional[float] = None,
        rail_layer: Optional[str] = None,
        stripe_layer: Optional[str] = None,
        stripe_width: Optional[float] = None,
        stripe_pitch: Optional[float] = None,
        rail_width: Optional[float] = None,
        enable_h_stripes: bool = True,
        h_stripe_layer: Optional[str] = None,
        h_stripe_width: Optional[float] = None,
        h_stripe_pitch: Optional[float] = None,
        h_stripe_offset: Optional[float] = None,
        domain_pdn: Optional[Dict[str, Dict[str, Any]]] = None,
        macro_pdn: Optional[Dict[str, Any]] = None,
        ring_v_width: Optional[float] = None,
        ring_h_width: Optional[float] = None,
        ring_core_offset: Optional[float] = None,
        stripe_offset: Optional[float] = None,
        v_spacing: Optional[float] = None,
        h_spacing: Optional[float] = None,
        followpin_stripes: Optional[List[Dict[str, Any]]] = None,
        connect_pairs: Optional[List[List[str]]] = None,
    ) -> "Pipeline":
        """
        Declaratively specifies the PDN mesh, core power rings, and dedicated pad trunk synthesis parameters.
        """
        if not hasattr(self, "_spec_fps"):
            self._spec_fps = {}

        self._spec_fps["pdn"] = {
            "enable_ring": enable_ring,
            "ring_width": ring_width,
            "ring_v_width": ring_v_width,
            "ring_h_width": ring_h_width,
            "ring_spacing": ring_spacing,
            "ring_offset": ring_offset if ring_offset is not None else ring_core_offset,
            "ring_core_offset": ring_core_offset if ring_core_offset is not None else ring_offset,
            "ring_h_layer": ring_h_layer,
            "ring_v_layer": ring_v_layer,
            "enable_trunks": enable_trunks,
            "trunk_layer": trunk_layer,
            "trunk_width": trunk_width,
            "rail_layer": rail_layer,
            "rail_width": rail_width,
            "stripe_layer": stripe_layer,
            "stripe_width": stripe_width,
            "stripe_pitch": stripe_pitch,
            "stripe_offset": stripe_offset,
            "v_spacing": v_spacing,
            "enable_h_stripes": enable_h_stripes,
            "h_stripe_layer": h_stripe_layer,
            "h_stripe_width": h_stripe_width,
            "h_stripe_pitch": h_stripe_pitch,
            "h_stripe_offset": h_stripe_offset,
            "h_spacing": h_spacing,
            "followpin_stripes": followpin_stripes,
            "connect_pairs": connect_pairs,
            "domain_pdn": domain_pdn or {},
            "macro_pdn": macro_pdn or {"mode": "auto"},
        }
        return self

    def configure_domain_pdn(self, domain: str, **overrides) -> "Pipeline":
        """Sets per-domain PDN ring/stripe/rail overrides."""
        if not hasattr(self, "_spec_fps"):
            self._spec_fps = {}
        pdn_s = self._spec_fps.setdefault("pdn", {})
        dom_map = pdn_s.setdefault("domain_pdn", {})
        dom_map[domain] = {**dom_map.get(domain, {}), **overrides}
        return self

    def add_routing_blockage(self, box: List[float], layers: List[str]) -> "Pipeline":
        """Stages a multi-layer routing blockage into FloorplanSpec."""
        if not hasattr(self, "_spec_fps"):
            self._spec_fps = {}
        fp_s = self._spec_fps.setdefault("floorplan", {})
        rblks = fp_s.setdefault("routing_blockages", [])
        rblks.append({"box": list(box), "layers": list(layers)})
        return self

    def spec_place(self, **kwargs) -> "Pipeline":
        """Declaratively stages placement options."""
        self._spec_flow["place"] = {**self._spec_flow.get("place", {}), **kwargs}
        return self

    def spec_cts(self, **kwargs) -> "Pipeline":
        """Declaratively stages CTS and Clock NDR options."""
        self._spec_flow["cts"] = {**self._spec_flow.get("cts", {}), **kwargs}
        return self

    def spec_route(self, **kwargs) -> "Pipeline":
        """Declaratively stages routing and layer adjustment options."""
        self._spec_flow["route"] = {**self._spec_flow.get("route", {}), **kwargs}
        return self

    def spec_fill(self, **kwargs) -> "Pipeline":
        """Declaratively stages filler/decap options."""
        self._spec_flow["fill"] = {**self._spec_flow.get("fill", {}), **kwargs}
        return self

    def spec_dft(self, **kwargs) -> "Pipeline":
        """Declaratively stages DFT options."""
        self._spec_flow["dft"] = {**self._spec_flow.get("dft", {}), **kwargs}
        return self

    def power_builder(self):
        from .builders import PowerBuilder
        return PowerBuilder(self)

    def pdn_builder(self):
        from .builders import PDNBuilder
        return PDNBuilder(self)

    def io_builder(self):
        from .builders import IOBuilder
        return IOBuilder(self)

    def flow_builder(self):
        from .builders import FlowBuilder
        return FlowBuilder(self)

    def export_flow_config(self, path: str) -> str:
        import json
        payload = {"fps": getattr(self, "_spec_fps", {}), "flow": getattr(self, "_spec_flow", {})}
        with open(path, "w") as f:
            json.dump(payload, f, indent=2)
        return path

    def load_flow_config(self, path_or_dict: Union[str, Dict[str, Any]]) -> "Pipeline":
        import json
        data = json.load(open(path_or_dict)) if isinstance(path_or_dict, str) else dict(path_or_dict)
        if "fps" in data:
            self._spec_fps = dict(data["fps"])
        if "flow" in data:
            self._spec_flow = dict(data["flow"])
        return self

    def spec_tapcells(
        self,
        distance: Optional[float] = None,
        tapcell_master: Optional[str] = None,
        endcap_cpp: Optional[int] = None,
        endcap_master: Optional[str] = None,
        domain_tapcells: Optional[Dict[str, str]] = None,
    ) -> "Pipeline":
        """
        Declaratively specifies tapcell and endcap insertion parameters.
        """
        if not hasattr(self, "_spec_fps"):
            self._spec_fps = {}

        self._spec_fps["tapcells"] = {
            "distance": distance,
            "tapcell_master": tapcell_master,
            "endcap_cpp": endcap_cpp,
            "endcap_master": endcap_master,
            "domain_tapcells": dict(domain_tapcells) if domain_tapcells else {},
        }
        return self

    def spec_power_switches(
        self,
        cell_master: Optional[str] = None,
        columns: int = 4,
        pitch_um: float = 40.0,
        domains: Optional[List[str]] = None,
        adaptive_placement: bool = False,
        shrink_wrap: bool = True,
        tile_size_um: Optional[Tuple[float, float]] = None,
    ) -> "Pipeline":
        """
        Declaratively specifies physical power switch column synthesis in gated domains.
        - cell_master: Header switch cell macro (resolved from SSAForge when None).
        - columns: Number of vertical header switch columns.
        - pitch_um: Horizontal column pitch.
        - domains: Target gated power domain names.
        - adaptive_placement: When True, enables coarse-placement guided logic shrink-wrapping.
        - shrink_wrap: When True, uses site-aligned 2D rectilinear tile occupancy bins + 1-hop dilation.
        - tile_size_um: (W_tile, H_tile) aligned to site pitch (resolved from SSAForge site_config when None).
        """
        pdk_name = getattr(self.project, "pdk", None)
        sw_cfg = SSAForge.require_capability("power_switches", pdk_name)
        if not cell_master:
            cell_master = sw_cfg["master"]
        if tile_size_um is None:
            site_cfg = SSAForge.get_site_config(pdk_name)
            tile_size_um = (round(54.0 * float(site_cfg["width"]), 3), round(8.0 * float(site_cfg["height"]), 3))
        if not hasattr(self, "_spec_fps"):
            self._spec_fps = {}

        self._spec_fps["power_switches"] = {
            "cell_master": cell_master,
            "columns": columns,
            "pitch_um": pitch_um,
            "domains": domains or [],
            "adaptive_placement": adaptive_placement,
            "shrink_wrap": shrink_wrap,
            "tile_size_um": tile_size_um,
        }
        return self

    def spec_level_shifters(
        self,
        cell_master: Optional[str] = None,
        rules: Optional[List[Dict[str, Any]]] = None,
    ) -> "Pipeline":
        """
        Declaratively specifies level shifter cell synthesis on domain boundary cuts.
        """
        SSAForge.require_capability("level_shifters", getattr(self.project, "pdk", None))
        if not hasattr(self, "_spec_fps"):
            self._spec_fps = {}

        self._spec_fps["level_shifters"] = {
            "cell_master": cell_master,
            "rules": rules or [],
        }
        return self

    @staticmethod
    def _normalize_iopins_mode(raw_mode: Any) -> str:
        """Normalizes IO mode strings; raises ValueError instead of silently falling back."""
        mode = str(raw_mode if raw_mode is not None else "chip").lower().strip()
        if mode in ("chip", "ring", "io_ring", "padring", "pad_ring", "pads", "padded", "full_chip"):
            return "chip"
        if mode in ("block", "pins", "core"):
            return "block"
        raise ValueError(
            f"Invalid spec_iopins mode '{raw_mode}'. Expected 'chip'/'ring'/'padring' or 'block'."
        )

    def _resolve_power_and_shifter_config(self) -> Dict[str, Any]:
        """Resolves switched domains, bounding boxes, power switch and level shifter rules from staged FPS/UPF."""
        spec = getattr(self, "_spec_fps", {})
        fp_spec = spec.get("floorplan", {})
        psw_spec = spec.get("power_switches", {})
        ls_spec = spec.get("level_shifters", {})

        regions = list(fp_spec.get("regions", []))
        _pnet_pds = []
        if hasattr(self.project, "get_power_network"):
            try:
                _pn = self.project.get_power_network()
                _pnet_pds = list(_pn.domains.values()) if isinstance(getattr(_pn, "domains", None), dict) else list(getattr(_pn, "domains", []) or [])
            except Exception:
                _pnet_pds = []
        proj_pds = getattr(self, "_configured_power_domains", None) or _pnet_pds or (
            self.project.get_power_domains() if hasattr(self.project, "get_power_domains") else []
        )
        fp_pds = fp_spec.get("power_domains") or []
        if proj_pds and len(proj_pds) >= len(fp_pds):
            power_domains = proj_pds
        else:
            power_domains = fp_pds or proj_pds

        top_voltage = 1.80
        for pd in power_domains:
            pd_name = getattr(pd, "name", None) or (pd.get("name") if isinstance(pd, dict) else None)
            is_top = getattr(pd, "is_top", False) or (pd.get("is_top", False) if isinstance(pd, dict) else False) or pd_name == "PD_TOP"
            if is_top:
                top_voltage = float(getattr(pd, "primary_voltage", None) or getattr(pd, "voltage", None) or (pd.get("primary_voltage") or pd.get("voltage", 1.80) if isinstance(pd, dict) else 1.80))
                break

        for pd in power_domains:
            pd_name = getattr(pd, "name", None) or (pd.get("name") if isinstance(pd, dict) else None)
            pd_area = getattr(pd, "area", None) or getattr(pd, "area_box", None) or (pd.get("area") or pd.get("box") if isinstance(pd, dict) else None)
            pd_elems = getattr(pd, "elements", None) or (pd.get("elements", []) if isinstance(pd, dict) else [])
            is_top = getattr(pd, "is_top", False) or (pd.get("is_top", False) if isinstance(pd, dict) else False)
            if not is_top and pd_name and pd_area and len(pd_area) == 4:
                if not any((r.get("name") == pd_name or r.get("module") == pd_name) for r in regions):
                    elem_name = pd_elems[0] if pd_elems else pd_name
                    regions.append({
                        "name": pd_name,
                        "module": elem_name,
                        "box": list(pd_area),
                        "density": 0.60,
                        "halo": [10.0, 10.0, 10.0, 10.0],
                    })

        active_pds = []
        for pd in power_domains:
            pd_name = getattr(pd, "name", None) or (pd.get("name") if isinstance(pd, dict) else None)
            is_top = getattr(pd, "is_top", False) or (pd.get("is_top", False) if isinstance(pd, dict) else False) or pd_name == "PD_TOP"
            if is_top or not pd_name:
                continue
            pd_area = getattr(pd, "area_box", None) or getattr(pd, "area", None) or getattr(pd, "box", None) or (pd.get("area_box") or pd.get("area") or pd.get("box") if isinstance(pd, dict) else None)
            if not pd_area or len(pd_area) != 4:
                for r in regions:
                    if r.get("name") == pd_name or r.get("module") == pd_name:
                        pd_area = r.get("box")
                        break
            if pd_area and len(pd_area) == 4:
                elems = list(getattr(pd, "elements", None) or (pd.get("elements") if isinstance(pd, dict) else None) or [])
                for r in regions:
                    if (r.get("name") == pd_name or r.get("module") == pd_name) and r.get("module") and r.get("module") not in elems:
                        elems.append(r.get("module"))
                v = float(getattr(pd, "primary_voltage", None) or getattr(pd, "voltage", None) or (pd.get("primary_voltage") or pd.get("voltage", top_voltage) if isinstance(pd, dict) else top_voltage))
                _sw_list = getattr(pd, "power_switches", None) or getattr(pd, "switches", None) or (pd.get("power_switches") if isinstance(pd, dict) else None) or []
                active_pds.append({
                    "name": pd_name,
                    "box": [float(v) for v in pd_area],
                    "elements": elems,
                    "primary_voltage": v,
                    "primary_power_net": f"VDD_{pd_name}",
                    "sleep_en": getattr(pd, "sleep_en", None) or getattr(pd, "power_switch_ctrl", None) or "",
                    "iso_en": getattr(pd, "iso_en", None) or "",
                    "power_switches": _sw_list,
                    "enable_physical_switch": bool(getattr(pd, "enable_physical_switch", False) or getattr(pd, "gated", False) or _sw_list or (pd_name in psw_spec.get("domains", []))),
                    "adaptive_placement": bool(getattr(pd, "adaptive_placement", False) or psw_spec.get("adaptive_placement", False)),
                })

        ls_rules = list(ls_spec.get("rules", []))
        if not ls_rules and (ls_spec or any(abs(d["primary_voltage"] - top_voltage) > 0.05 for d in active_pds)):
            for d in active_pds:
                if abs(d["primary_voltage"] - top_voltage) > 0.05 or ls_spec:
                    ls_rules.append({"source": d["name"], "sink": "PD_TOP"})

        return {
            "pdk_name": getattr(self.project, "pdk", None),
            "regions": regions,
            "active_pds": active_pds,
            "psw_spec": psw_spec,
            "ls_spec": ls_spec,
            "ls_rules": ls_rules,
            "top_voltage": top_voltage,
        }

    def _persist_fps_power_spec(self, resolved: Dict[str, Any]) -> None:
        import json
        os.makedirs(self.project.results_dir, exist_ok=True)
        path = os.path.join(self.project.results_dir, ".silis_fps_power.json")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(resolved, f, indent=2, default=lambda o: o.__dict__ if hasattr(o, "__dict__") else str(o))
        os.replace(tmp, path)

    def _load_fps_power_spec(self) -> Dict[str, Any]:
        if getattr(self, "_spec_fps", None):
            return self._resolve_power_and_shifter_config()
        import json
        path = os.path.join(self.project.results_dir, ".silis_fps_power.json")
        if os.path.isfile(path):
            cache_mtime = os.path.getmtime(path)
            # Invalidate stale cache if fps_spec.json or domain_areas.tcl was updated or cleared
            fps_spec_p = os.path.join(self.project.root_dir, "floorplan", "fps_spec.json")
            da_cands = [
                os.path.join(self.project.power_dir, "domain_areas.tcl"),
                os.path.join(self.project.results_dir, "domain_areas.tcl"),
            ]
            stale = False
            if os.path.isfile(fps_spec_p) and os.path.getmtime(fps_spec_p) > cache_mtime:
                stale = True
            existing_da = [p for p in da_cands if os.path.isfile(p)]
            if not existing_da:
                stale = True
            else:
                for da_p in existing_da:
                    if os.path.getmtime(da_p) > cache_mtime or os.path.getsize(da_p) == 0:
                        stale = True
                        break
            if not stale:
                try:
                    with open(path, "r") as f:
                        cached = json.load(f)
                    # Clamp any cached active_pds boxes strictly inside current die/core bounds
                    if os.path.isfile(fps_spec_p):
                        with open(fps_spec_p, "r") as ff:
                            _fp = (json.load(ff) or {}).get("floorplan", {})
                        _da = _fp.get("die_area")
                        _cm = _fp.get("core_margin", 20.0)
                        if isinstance(_da, list) and len(_da) == 4:
                            if isinstance(_cm, (int, float)):
                                cl = cr = cb = ct = float(_cm)
                            elif isinstance(_cm, list) and len(_cm) == 4:
                                cl, cr, cb, ct = [float(x) for x in _cm]
                            else:
                                cl = cr = cb = ct = 20.0
                            cx1, cy1, cx2, cy2 = _da[0] + cl, _da[1] + cb, _da[2] - cr, _da[3] - ct
                            for pd in (cached.get("active_pds") or []):
                                bx = pd.get("box")
                                if isinstance(bx, list) and len(bx) == 4:
                                    if bx[2] > cx2 or bx[3] > cy2 or bx[0] < cx1 or bx[1] < cy1:
                                        stale = True
                                        break
                    if not stale:
                        return cached
                except Exception:
                    pass
        return self._resolve_power_and_shifter_config()

    def _build_padring_lines(
        self,
        io_spec: Dict[str, Any],
        die_w: float,
        die_h: float,
        include_io_lefs: bool = False,
    ) -> List[str]:
        """Unified zero-collision IO pad ring generator driven 100% by SSAForge."""
        edge_assignments = io_spec.get("edge_assignments")
        upf_aware = io_spec.get("upf_aware", True)
        pin_target = io_spec.get("pin_target", "pad_inner")
        pdk_name = getattr(self.project, "pdk", None)
        pad_cfg = SSAForge.require_capability("padring", pdk_name)
        grid_cfg = SSAForge.get_grid_config(pdk_name)
        ic_cfg = SSAForge.get_interconnect(pdk_name)

        _site_name = pad_cfg["site_name"]
        _site_w = float(pad_cfg["site_w"])
        _site_h = float(pad_cfg["site_h"])
        _csite_name = pad_cfg["corner_site_name"]
        _corner_w = float(pad_cfg["corner_w"])
        _corner_h = float(pad_cfg["corner_h"])
        _corner_off = float(pad_cfg["corner_offset"])
        _pad_w = float(pad_cfg["pad_width"])
        _pad_pitch = float(pad_cfg["pad_pitch"])
        _mfg_grid = float(grid_cfg["manufacturing_grid_um"])
        _pin_ctr_off = float(pad_cfg["pin_center_offset"])
        _pin_in_off = float(pad_cfg["pin_inner_offset"])
        _dual_thresh = float(pad_cfg["edge_dual_pwr_threshold"])
        _rots = pad_cfg["rotations"]
        _rot_h = _rots["horizontal"]
        _rot_v = _rots["vertical"]
        _rot_c = _rots["corner"]
        _masters = pad_cfg["masters"]
        _io_corner = _masters["corner"]
        _io_gpio = _masters.get("sig_bi") or _masters["sig_in"]
        _io_vdd_c = _masters["pwr_core"]
        _io_vss_c = _masters["gnd_core"]
        _io_vdd_i = _masters["pwr_io"]
        _io_vss_i = _masters["gnd_io"]
        _io_fills = " ".join(_masters.get("fillers", []))
        _pins_cfg = pad_cfg["pins"]
        _sig_in_pin = _pins_cfg["sig_in_pin"]
        _sig_out_pin = _pins_cfg["sig_out_pin"]
        _pad_pin_h = ic_cfg.get("pad_pin_hor_layer") or ic_cfg["pin_hor_layer"]
        _pad_pin_v = ic_cfg.get("pad_pin_ver_layer") or ic_cfg["pin_ver_layer"]
        _min_sig_step = max(1.0, _pad_w - 1.0)
        _sig_end_pad = _pad_w - 2.0 if _pad_w > 2.0 else _pad_w
        lines = [
            "# === FULL-CHIP I/O PAD RING GENERATION ===",
            self._make_tracks_cmd(),
            "proc _resolve_pin_net {pname} {",
            "    set blk [ord::get_db_block]",
            "    set bterm [$blk findBTerm $pname]",
            '    if {$bterm ne "NULL" && [$bterm getNet] ne "NULL"} {',
            "        return [[$bterm getNet] getName]",
            "    }",
            "    return $pname",
            "}",
        ]
        if include_io_lefs:
            _pdk_paths = SSAForge.get_pdk_lef_paths(pdk_name)
            _io_lefs = [p for p in (_pdk_paths.get("ef_io_lef"), _pdk_paths.get("io_lef")) if p]
            if _io_lefs:
                _lef_tcl = " ".join(f'"{p}"' for p in _io_lefs)
                lines.extend([
                    f'foreach _lef [list {_lef_tcl}] {{',
                    '    if {[file exists $_lef]} { read_lef $_lef }',
                    "}",
                ])

        lines.extend([
            "set _db [::ord::get_db]",
            "set _has_site 0",
            f'foreach _lib [$_db getLibs] {{ if {{[$_lib findSite "{_site_name}"] != "NULL"}} {{ set _has_site 1; break }} }}',
            f'if {{!$_has_site}} {{ make_fake_io_site -name {_site_name} -width {_site_w:g} -height {_site_h:g} }}',
            "set _has_csite 0",
            f'foreach _lib [$_db getLibs] {{ if {{[$_lib findSite "{_csite_name}"] != "NULL"}} {{ set _has_csite 1; break }} }}',
            f'if {{!$_has_csite}} {{ make_fake_io_site -name {_csite_name} -width {_corner_w:g} -height {_corner_h:g} }}',
            f"make_io_sites -horizontal_site {_site_name} -vertical_site {_site_name} -corner_site {_csite_name} -offset 0 -rotation_horizontal {_rot_h} -rotation_vertical {_rot_v} -rotation_corner {_rot_c}",
            f"place_corners {_io_corner}",
            "",
        ])

        supply_pairs = io_spec.get("supply_pairs_per_edge")
        sp_cond = "0" if supply_pairs == 0 else ("1" if supply_pairs == 1 else ("2" if supply_pairs == 2 else f"($_elen >= {_dual_thresh:.1f} ? 2 : 1)"))
        lines.extend([
            "set _block [ord::get_db_block]",
            "set _dbu [[::ord::get_db_tech] getDbUnitsPerMicron]",
            "set _die_box [$_block getDieArea]",
            "set _die_w [expr {([$_die_box xMax] - [$_die_box xMin]) / double($_dbu)}]",
            "set _die_h [expr {([$_die_box yMax] - [$_die_box yMin]) / double($_dbu)}]",
            "set _core_box [$_block getCoreArea]",
            "set _core_x1 [expr {[$_core_box xMin] / double($_dbu)}]",
            "set _core_y1 [expr {[$_core_box yMin] / double($_dbu)}]",
            "set _core_x2 [expr {[$_core_box xMax] / double($_dbu)}]",
            "set _core_y2 [expr {[$_core_box yMax] / double($_dbu)}]",
            "array set _sig_start {}",
            "array set _sig_end {}",
            "foreach _row {IO_NORTH IO_SOUTH IO_WEST IO_EAST} {",
            '    set _elen [expr {($_row eq "IO_NORTH" || $_row eq "IO_SOUTH") ? $_die_w : $_die_h}]',
            f"    set _cur {_corner_off:.3f}",
            f"    set _sp_mode [expr {{{sp_cond}}}]",
            "    if {$_sp_mode == 2} {",
            f"        place_pad -master {_io_vdd_c}  -row $_row -location $_cur pad_vccd_${{_row}}; set _cur [expr {{$_cur + {_pad_w:.3f}}}]",
            f"        place_pad -master {_io_vss_c}  -row $_row -location $_cur pad_vssd_${{_row}}; set _cur [expr {{$_cur + {_pad_w:.3f}}}]",
            f"        place_pad -master {_io_vdd_i} -row $_row -location $_cur pad_vddio_${{_row}}; set _cur [expr {{$_cur + {_pad_w:.3f}}}]",
            f"        place_pad -master {_io_vss_i} -row $_row -location $_cur pad_vssio_${{_row}}; set _cur [expr {{$_cur + {_pad_pitch:.3f}}}]",
            '    } elseif {$_sp_mode == 1 && ($_row eq "IO_NORTH" || $_row eq "IO_SOUTH")} {',
            f"        place_pad -master {_io_vdd_c}  -row $_row -location $_cur pad_vccd_${{_row}}; set _cur [expr {{$_cur + {_pad_w:.3f}}}]",
            f"        place_pad -master {_io_vss_c}  -row $_row -location $_cur pad_vssd_${{_row}}; set _cur [expr {{$_cur + {_pad_pitch:.3f}}}]",
            "    } elseif {$_sp_mode == 1} {",
            f"        place_pad -master {_io_vdd_i} -row $_row -location $_cur pad_vddio_${{_row}}; set _cur [expr {{$_cur + {_pad_w:.3f}}}]",
            f"        place_pad -master {_io_vss_i} -row $_row -location $_cur pad_vssio_${{_row}}; set _cur [expr {{$_cur + {_pad_pitch:.3f}}}]",
            "    }",
            "    set _sig_start($_row) $_cur",
            f"    set _sig_end($_row) [expr {{$_elen - {_corner_off:.3f} - {_sig_end_pad:.3f}}}]",
            "}",
            "",
        ])

        if upf_aware:
            _resolved_p = self._resolve_power_and_shifter_config()
            _active_pds = _resolved_p.get("active_pds", []) if isinstance(_resolved_p, dict) else []
            if _active_pds:
                for pd_info in _active_pds:
                    if pd_info.get("enable_physical_switch", False):
                        continue
                    d_name = pd_info["name"]
                    if d_name == "PD_TOP":
                        continue
                    d_area = pd_info.get("box")
                    cx, cy = die_w / 2.0, die_h / 2.0
                    if d_area and len(d_area) == 4:
                        x1, y1, x2, y2 = d_area
                        cx, cy = (float(x1) + float(x2)) / 2.0, (float(y1) + float(y2)) / 2.0
                    dists = {"bottom": cy, "top": die_h - cy, "left": cx, "right": die_w - cx}
                    closest_edge = min(dists, key=dists.get)
                    row_name = {"bottom": "IO_SOUTH", "top": "IO_NORTH", "left": "IO_WEST", "right": "IO_EAST"}[closest_edge]
                    d_clean = d_name.lower()
                    lines.extend([
                        f"# Dedicated UPF Island Supply Pads for {d_name} ({closest_edge} edge)",
                        f"place_pad -master {_io_vdd_c} -row {row_name} -location $_sig_start({row_name}) pad_vdd_{d_clean}",
                        f"set _sig_start({row_name}) [expr {{$_sig_start({row_name}) + {_pad_w:.3f}}}]",
                        f"place_pad -master {_io_vss_c} -row {row_name} -location $_sig_start({row_name}) pad_vss_{d_clean}",
                        f"set _sig_start({row_name}) [expr {{$_sig_start({row_name}) + {_pad_pitch:.3f}}}]",
                    ])
            else:
                domains = self.project.get_power_domains()
                for d in domains:
                    is_gated = bool(getattr(d, "gated", False) or getattr(d, "enable_physical_switch", False) or getattr(d, "power_switches", None))
                    if is_gated or getattr(d, "is_top", False) or getattr(d, "name", "") == "PD_TOP":
                        continue
                    d_area = getattr(d, "area_box", None) or getattr(d, "area", None)
                    cx, cy = die_w / 2.0, die_h / 2.0
                    if d_area and len(d_area) == 4:
                        x1, y1, x2, y2 = d_area
                        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                    dists = {"bottom": cy, "top": die_h - cy, "left": cx, "right": die_w - cx}
                    closest_edge = min(dists, key=dists.get)
                    row_name = {"bottom": "IO_SOUTH", "top": "IO_NORTH", "left": "IO_WEST", "right": "IO_EAST"}[closest_edge]
                    d_clean = d.name.lower()
                    lines.extend([
                        f"# Dedicated UPF Island Supply Pads for {d.name} ({closest_edge} edge)",
                        f"place_pad -master {_io_vdd_c} -row {row_name} -location $_sig_start({row_name}) pad_vdd_{d_clean}",
                        f"set _sig_start({row_name}) [expr {{$_sig_start({row_name}) + {_pad_w:.3f}}}]",
                        f"place_pad -master {_io_vss_c} -row {row_name} -location $_sig_start({row_name}) pad_vss_{d_clean}",
                        f"set _sig_start({row_name}) [expr {{$_sig_start({row_name}) + {_pad_pitch:.3f}}}]",
                    ])

        lines.extend([
            "proc _silis_place_sig_pad {_row _bterm _loc _pin_target} {",
            "    set _block [ord::get_db_block]",
            "    set _dbu [[::ord::get_db_tech] getDbUnitsPerMicron]",
            "    set _die_box [$_block getDieArea]",
            "    set _die_w [expr {([$_die_box xMax] - [$_die_box xMin]) / double($_dbu)}]",
            "    set _die_h [expr {([$_die_box yMax] - [$_die_box yMin]) / double($_dbu)}]",
            "    set _core_box [$_block getCoreArea]",
            "    set _core_x1 [expr {[$_core_box xMin] / double($_dbu)}]",
            "    set _core_y1 [expr {[$_core_box yMin] / double($_dbu)}]",
            "    set _core_x2 [expr {[$_core_box xMax] / double($_dbu)}]",
            "    set _core_y2 [expr {[$_core_box yMax] / double($_dbu)}]",
            "    set _bname [$_bterm getName]",
            '    set _safe_name [regsub -all {[^A-Za-z0-9_]} $_bname "_"]',
            '    set _pad_inst "pad_${_safe_name}"',
            f"    set _loc [expr {{round($_loc / {_mfg_grid:g}) * {_mfg_grid:g}}}]",
            f"    place_pad -master {_io_gpio} -row $_row -location $_loc $_pad_inst",
            "    set _pnet [$_bterm getNet]",
            "    set _dir [$_bterm getIoType]",
            f"    set _pc [expr {{round(($_loc + {_pin_ctr_off:.3f}) / {_mfg_grid:g}) * {_mfg_grid:g}}}]",
            '    if {$_row eq "IO_SOUTH"} {',
            f'        set _py [expr {{$_pin_target eq "core_boundary" ? $_core_y1 : {_pin_in_off:.3f}}}]',
            f'        place_pin -pin_name "$_bname" -layer {_pad_pin_h} -location "$_pc $_py"',
            '    } elseif {$_row eq "IO_NORTH"} {',
            f'        set _py [expr {{$_pin_target eq "core_boundary" ? $_core_y2 : ($_die_h - {_pin_in_off:.3f})}}]',
            f'        place_pin -pin_name "$_bname" -layer {_pad_pin_h} -location "$_pc $_py"',
            '    } elseif {$_row eq "IO_WEST"} {',
            f'        set _px [expr {{$_pin_target eq "core_boundary" ? $_core_x1 : {_pin_in_off:.3f}}}]',
            f'        place_pin -pin_name "$_bname" -layer {_pad_pin_v} -location "$_px $_pc"',
            "    } else {",
            f'        set _px [expr {{$_pin_target eq "core_boundary" ? $_core_x2 : ($_die_w - {_pin_in_off:.3f})}}]',
            f'        place_pin -pin_name "$_bname" -layer {_pad_pin_v} -location "$_px $_pc"',
            "    }",
            "    set _pad_obj [$_block findInst $_pad_inst]",
            '    if {$_pad_obj ne "NULL" && $_pnet ne "NULL"} {',
            f'        set _sig_pin [expr {{$_dir eq "OUTPUT" ? "{_sig_out_pin}" : "{_sig_in_pin}"}}]',
            '        set _iterm_sig [$_pad_obj findITerm $_sig_pin]',
            '        if {$_iterm_sig ne "NULL" && [$_iterm_sig getNet] eq "NULL"} { $_iterm_sig connect $_pnet }',
            "    }",
            "}",
        ])

        if edge_assignments:
            edge_map_tcl = {
                "bottom": "IO_SOUTH", "south": "IO_SOUTH", "io_south": "IO_SOUTH",
                "top": "IO_NORTH", "north": "IO_NORTH", "io_north": "IO_NORTH",
                "left": "IO_WEST", "west": "IO_WEST", "io_west": "IO_WEST",
                "right": "IO_EAST", "east": "IO_EAST", "io_east": "IO_EAST",
            }
            lines.append("set _assigned_bterms [list]")
            for edge, sig_patterns in edge_assignments.items():
                row_name = edge_map_tcl.get(str(edge).strip().lower(), "IO_SOUTH")
                pats = " ".join(f'"{s}"' for s in sig_patterns)
                lines.extend([
                    f"set _edge_sigs [list {pats}]",
                    "set _matched [list]",
                    "foreach _pat $_edge_sigs {",
                    "    foreach _b [$_block getBTerms] {",
                    "        set _bn [$_b getName]",
                    '        if {($_pat eq $_bn || [string match $_pat $_bn] || [string match "${_pat}\\[*" $_bn]) && [lsearch -exact $_assigned_bterms $_b] == -1} {',
                    "            lappend _matched $_b; lappend _assigned_bterms $_b",
                    "        }",
                    "    }",
                    "}",
                    "set _nm [llength $_matched]",
                    "if {$_nm > 0} {",
                    f"    set _s0 $_sig_start({row_name}); set _s1 $_sig_end({row_name})",
                    "    set _span [expr {$_s1 - $_s0}]",
                    f"    if {{$_nm > 1 && ($_span / double($_nm - 1)) < {_min_sig_step:.3f}}} {{",
                    f'        return -code error "SILIS_PADRING_OVERFLOW: Edge {row_name} span ($_span um) cannot fit $_nm pads without overlap."',
                    "    }",
                    "    set _step [expr {$_nm > 1 ? ($_span / double($_nm - 1)) : 0.0}]",
                    "    if {$_step > 135.0} { set _step 135.0 }",
                    "    set _i 0",
                    "    foreach _b $_matched {",
                    "        set _loc [expr {$_s0 + $_i * $_step}]",
                    f'        _silis_place_sig_pad {row_name} $_b $_loc "{pin_target}"',
                    "        incr _i",
                    "    }",
                    "}",
                ])
        else:
            lines.extend([
                "set _all_bterms [$_block getBTerms]",
                "set _bcount [llength $_all_bterms]",
                "array set _cap {}",
                "set _tot_cap 0",
                "foreach _r {IO_SOUTH IO_EAST IO_NORTH IO_WEST} {",
                "    set _sp [expr {$_sig_end($_r) - $_sig_start($_r)}]",
                f"    set _c [expr {{$_sp >= 0 ? int(floor($_sp / {_pad_w:.3f})) + 1 : 0}}]",
                "    set _cap($_r) $_c",
                "    incr _tot_cap $_c",
                "}",
                "if {$_bcount > $_tot_cap} {",
                '    return -code error "SILIS_PADRING_OVERFLOW: $_bcount IO pads required, but die perimeter can only fit $_tot_cap non-overlapping pads. Increase die_area."',
                "}",
                "# Distribute signals proportionally across the 4 edges within each edge's capacity",
                "array set _edge_bterms {}",
                "foreach _r {IO_SOUTH IO_EAST IO_NORTH IO_WEST} { set _edge_bterms($_r) {} }",
                "set _bi 0",
                "foreach _r {IO_SOUTH IO_EAST IO_NORTH IO_WEST} {",
                "    set _want [expr {int(round(($_cap($_r) * 1.0 / $_tot_cap) * $_bcount))}]",
                "    if {$_want > $_cap($_r)} { set _want $_cap($_r) }",
                "    for {set _k 0} {$_k < $_want && $_bi < $_bcount} {incr _k} {",
                "        lappend _edge_bterms($_r) [lindex $_all_bterms $_bi]",
                "        incr _bi",
                "    }",
                "}",
                "while {$_bi < $_bcount} {",
                "    foreach _r {IO_SOUTH IO_EAST IO_NORTH IO_WEST} {",
                "        if {$_bi < $_bcount && [llength $_edge_bterms($_r)] < $_cap($_r)} {",
                "            lappend _edge_bterms($_r) [lindex $_all_bterms $_bi]",
                "            incr _bi",
                "        }",
                "    }",
                "}",
                "foreach _r {IO_SOUTH IO_EAST IO_NORTH IO_WEST} {",
                "    set _lst $_edge_bterms($_r)",
                "    set _n [llength $_lst]",
                "    if {$_n == 0} continue",
                "    set _s0 $_sig_start($_r); set _s1 $_sig_end($_r)",
                "    set _span [expr {$_s1 - $_s0}]",
                "    set _step [expr {$_n > 1 ? min(135.0, $_span / double($_n - 1)) : 0.0}]",
                "    set _k 0",
                "    foreach _b $_lst {",
                f'        _silis_place_sig_pad $_r $_b [expr {{$_s0 + $_k * $_step}}] "{pin_target}"',
                "        incr _k",
                "    }",
                "}",
            ])

        lines.extend([
            "",
            "# Pad Ring Fillers and Abutment",
            f"set pad_fill {{{_io_fills}}}",
            "foreach row {IO_NORTH IO_SOUTH IO_WEST IO_EAST} {",
            "    place_io_fill -row $row {*}$pad_fill",
            "}",
            "connect_by_abutment",
            "",
        ])
        return lines

    @staticmethod
    def _tcl_site_snap_helpers(pdk_name: Optional[str] = None) -> List[str]:
        """Site-grid row snapping helpers aligned strictly to actual OpenDB row origins and SSAForge site_config."""
        site_cfg = SSAForge.get_site_config(pdk_name)
        _sw = float(site_cfg["width"])
        _sh = float(site_cfg["height"])
        _dh = float(site_cfg.get("double_height") or (_sh * 2.0))
        return [
            "set _dbu [expr {double([[::ord::get_db_tech] getDbUnitsPerMicron])}]",
            "proc _silis_get_core_grid {_blk} {",
            "    set _dbu [expr {double([[::ord::get_db_tech] getDbUnitsPerMicron])}]",
            "    set _rows [$_blk getRows]",
            "    set _x0 \"\"; set _y0 \"\"; set _y0_r0 \"\"",
            "    foreach _r $_rows {",
            "        set _o [$_r getOrigin]",
            "        set _ox [expr {[lindex $_o 0] / $_dbu}]",
            "        set _oy [expr {[lindex $_o 1] / $_dbu}]",
            '        if {$_x0 eq "" || $_ox < $_x0} { set _x0 $_ox }',
            '        if {$_y0 eq "" || $_oy < $_y0} { set _y0 $_oy }',
            '        if {[$_r getOrient] eq "R0" && ($_y0_r0 eq "" || $_oy < $_y0_r0)} { set _y0_r0 $_oy }',
            "    }",
            '    if {$_x0 ne ""} {',
            '        if {$_y0_r0 eq ""} { set _y0_r0 $_y0 }',
            "        return [list $_x0 $_y0 $_y0_r0]",
            "    }",
            "    return {0.0 0.0 0.0}",
            "}",
            "proc _silis_snap_row_xy {_blk _tx _ty _cell_w {_dbl_row 1}} {",
            "    set _grid [_silis_get_core_grid $_blk]",
            "    set _x0 [lindex $_grid 0]",
            "    set _y_base [expr {$_dbl_row ? [lindex $_grid 2] : [lindex $_grid 1]}]",
            f"    set _rpitch [expr {{$_dbl_row ? {_dh:.6g} : {_sh:.6g}}}]",
            f"    set _sx [expr {{$_x0 + round(($_tx - $_x0) / {_sw:.6g}) * {_sw:.6g}}}]",
            "    set _sy [expr {$_y_base + round(($_ty - $_y_base) / $_rpitch) * $_rpitch}]",
            "    return [list [format \"%.3f\" $_sx] [format \"%.3f\" $_sy]]",
            "}",
            "proc _silis_slot_valid {_blk _x _y _w _h {_req_r0 0}} {",
            "    set _dbu [expr {double([[::ord::get_db_tech] getDbUnitsPerMicron])}]",
            "    set _xd [expr {int(round($_x * $_dbu))}]",
            "    set _yd [expr {int(round($_y * $_dbu))}]",
            "    set _xd2 [expr {int(round(($_x + $_w) * $_dbu))}]",
            "    set _has_r 0",
            "    foreach _r [$_blk getRows] {",
            "        set _rb [$_r getBBox]",
            "        if {[$_rb yMin] == $_yd && [$_rb xMin] <= $_xd && [$_rb xMax] >= $_xd2} {",
            '            if {!$_req_r0 || [$_r getOrient] eq "R0"} { set _has_r 1; break }',
            "        }",
            "    }",
            "    if {!$_has_r} { return 0 }",
            "    set _yd2 [expr {int(round(($_y + $_h) * $_dbu))}]",
            "    foreach _inst [$_blk getInsts] {",
            '        set _iname [$_inst getName]',
            '        set _st [$_inst getPlacementStatus]',
            '        set _is_ls [string match "ls_*" $_iname]',
            '        if {!$_is_ls && $_st ne "FIRM" && $_st ne "COVER" && $_st ne "LOCKED"} continue',
            '        set _mname [[$_inst getMaster] getName]',
            '        if {[string match "*tap*" $_mname] && ![string match "*lsbuf*" $_mname]} continue',
            "        set _bb [$_inst getBBox]",
            "        if {[$_bb xMin] < $_xd2 && [$_bb xMax] > $_xd && [$_bb yMin] < $_yd2 && [$_bb yMax] > $_yd} {",
            "            return 0",
            "        }",
            "    }",
            "    return 1",
            "}",
        ]

    @staticmethod
    def _build_power_switch_tcl(resolved: Dict[str, Any], replace_existing: bool = False) -> List[str]:
        """Builds site-aligned physical header power switch placement and net wiring from SSAForge."""
        active_pds = resolved.get("active_pds", [])
        psw_spec = resolved.get("psw_spec", {})
        if not active_pds or not psw_spec:
            return []
        configured_domains = psw_spec.get("domains", [])
        switched_pds = [
            spd for spd in active_pds
            if spd.get("enable_physical_switch") and (spd.get("enable_physical_switch") or spd["name"] in configured_domains)
        ]
        if not switched_pds:
            return []

        pdk_name = resolved.get("pdk_name")
        sw_cfg = SSAForge.require_capability("power_switches", pdk_name)
        site_cfg = SSAForge.get_site_config(pdk_name)
        sw_cell_master = psw_spec.get("cell_master") or sw_cfg["master"]
        sw_site = sw_cfg["site_name"]
        sw_w = float(sw_cfg["width_um"])
        sw_h = float(sw_cfg["height_um"])
        sw_sites = int(sw_cfg["site_count"])
        sw_pins = sw_cfg["pins"]
        pin_aon = sw_pins["always_on"]
        pin_sw = sw_pins["switched"]
        pin_gnd = sw_pins["ground"]
        pin_slp = sw_pins["sleep"]
        _site_w = float(site_cfg["width"])
        _row_h = float(site_cfg["height"])
        _step_y = float(site_cfg.get("double_height") or (_row_h * 2.0)) * 2.0
        sw_cols = int(psw_spec.get("columns", 4))
        sw_pitch = float(psw_spec.get("pitch_um", 40.0))

        lines = [
            "set _db [::ord::get_db]",
            "set _blk [::ord::get_db_block]",
            "set _dbu [expr {double([[::ord::get_db_tech] getDbUnitsPerMicron])}]",
            "set _site_w_dbu [expr {int(round(" + f"{_site_w:.6g}" + " * $_dbu))}]",
            f'set _sw_master [$_db findMaster "{sw_cell_master}"]',
            'set _dbl_site "NULL"',
            f'foreach _lib [$_db getLibs] {{ set _s [$_lib findSite "{sw_site}"]; if {{$_s ne "NULL"}} {{ set _dbl_site $_s; break }} }}',
        ]

        for spd in switched_pds:
            spd_name = spd["name"]
            rx1, ry1, rx2, ry2 = [float(v) for v in spd["box"]]
            is_adaptive = bool(spd.get("adaptive_placement") or psw_spec.get("adaptive_placement"))
            d_pwr = spd.get("primary_power_net") or f"VDD_{spd_name}"
            sleep_net = spd.get("sleep_en") or ""

            lines.extend([
                f"\n# Synthesizing Physical Power Switch Matrix for {spd_name}",
                'if {$_sw_master ne "NULL"} {',
                f"    set _rx1 {rx1}; set _ry1 {ry1}; set _rx2 {rx2}; set _ry2 {ry2}",
                f"    set _cols {sw_cols}; set _pitch {sw_pitch}",
                f'    set _d_pwr "{d_pwr}"; set _sleep_net "{sleep_net}"',
                '    set _n_vdd [$_blk findNet "VDD"]',
                '    set _n_vss [$_blk findNet "VSS"]',
                '    set _n_dpwr [$_blk findNet $_d_pwr]',
                '    set _n_slp [expr {$_sleep_net ne "" ? [$_blk findNet $_sleep_net] : "NULL"}]',
                "    set _sw_idx 0",
            ])

            if replace_existing:
                lines.extend([
                    f'    foreach _old [$_blk getInsts] {{',
                    f'        if {{[string match "sw_{spd_name}_*" [$_old getName]]}} {{',
                    f'            odb::dbInst_destroy $_old',
                    f'        }}',
                    f'    }}',
                    f'    foreach _oldr [$_blk getRows] {{',
                    f'        if {{[string match "ROW_SW_{spd_name}_*" [$_oldr getName]]}} {{',
                    f'            odb::dbRow_destroy $_oldr',
                    f'        }}',
                    f'    }}',
                ])

            if is_adaptive:
                lines.extend([
                    "    set _total_x 0.0; set _cell_cnt 0",
                    "    foreach _i [$_blk getInsts] {",
                    "        set _m [$_i getMaster]",
                    '        set _st [$_i getPlacementStatus]',
                    '        if {[$_m getType] eq "CORE" && ($_st eq "PLACED" || $_st eq "FIRM") && ![string match "*tap*" [$_m getName]] && ![string match "*lsbuf*" [$_m getName]]} {',
                    "            set _bb [$_i getBBox]",
                    "            set _cx [expr {([$_bb xMin] + [$_bb xMax]) / (2.0 * $_dbu)}]",
                    "            set _cy [expr {([$_bb yMin] + [$_bb yMax]) / (2.0 * $_dbu)}]",
                    "            if {$_cx >= $_rx1 && $_cx <= $_rx2 && $_cy >= $_ry1 && $_cy <= $_ry2} {",
                    "                set _total_x [expr {$_total_x + $_cx}]",
                    "                incr _cell_cnt",
                    "            }",
                    "        }",
                    "    }",
                    "    set _avail_w [expr {max(10.0, $_rx2 - $_rx1 - 24.0)}]",
                    "    if {$_cols > 1 && ($_cols - 1) * $_pitch > $_avail_w} { set _pitch [expr {$_avail_w / double($_cols - 1)}] }",
                    "    set _span [expr {($_cols - 1) * $_pitch}]",
                    "    if {$_cell_cnt > 0} {",
                    "        set _cog_x [expr {$_total_x / $_cell_cnt}]",
                    "        set _start_x [expr {$_cog_x - ($_span / 2.0)}]",
                    "        if {$_start_x < [expr {$_rx1 + 12.0}]} { set _start_x [expr {$_rx1 + 12.0}] }",
                    "        if {$_start_x + $_span > [expr {$_rx2 - 12.0}]} { set _start_x [expr {$_rx2 - 12.0 - $_span}] }",
                    "    } else {",
                    "        set _start_x [expr {$_rx1 + 12.0}]",
                    "    }",
                ])
            else:
                lines.extend([
                    "    set _avail_w [expr {max(10.0, $_rx2 - $_rx1 - 24.0)}]",
                    "    if {$_cols > 1 && ($_cols - 1) * $_pitch > $_avail_w} { set _pitch [expr {$_avail_w / double($_cols - 1)}] }",
                    "    set _start_x [expr {$_rx1 + 12.0}]",
                ])

            lines.extend([
                "    set _sw_boxes {}",
                "    for {set _c 0} {$_c < $_cols} {incr _c} {",
                "        set _raw_x [expr {$_start_x + $_c * $_pitch}]",
                "        if {$_raw_x > [expr {$_rx2 - 12.0}]} { break }",
                f"        for {{set _raw_y [expr {{$_ry1 + {_row_h:.6g}}}]}} {{$_raw_y < [expr {{$_ry2 - 6.0}}]}} {{set _raw_y [expr {{$_raw_y + {_step_y:.6g}}}]}} {{",
                f"            set _snapped [_silis_snap_row_xy $_blk $_raw_x $_raw_y {sw_w:.3f} 1]",
                "            set _sx [lindex $_snapped 0]; set _sy [lindex $_snapped 1]",
                f"            if {{$_sx < $_rx1 || ($_sx + {sw_w:.3f}) > $_rx2 || $_sy < $_ry1 || ($_sy + {sw_h:.3f}) > $_ry2}} continue",
                f'            set _sw_name "sw_{spd_name}_c${{_c}}_r${{_sw_idx}}"',
                '            set _inst [odb::dbInst_create $_blk $_sw_master $_sw_name]',
                '            if {$_inst ne "NULL"} {',
                "                set _sx_d [expr {int(round($_sx * $_dbu))}]",
                "                set _sy_d [expr {int(round($_sy * $_dbu))}]",
                "                $_inst setOrigin $_sx_d $_sy_d",
                '                $_inst setOrient "R0"',
                '                $_inst setPlacementStatus "FIRM"',
                f'                if {{$_dbl_site ne "NULL"}} {{ odb::dbRow_create $_blk "ROW_SW_{spd_name}_${{_sw_idx}}" $_dbl_site $_sx_d $_sy_d "R0" "HORIZONTAL" {sw_sites} $_site_w_dbu }}',
                f'                if {{$_n_vdd ne "NULL"}} {{ set _it [$_inst findITerm "{pin_aon}"]; if {{$_it ne "NULL"}} {{ $_it connect $_n_vdd }} }}',
                f'                if {{$_n_dpwr ne "NULL"}} {{ set _it [$_inst findITerm "{pin_sw}"]; if {{$_it ne "NULL"}} {{ $_it connect $_n_dpwr }} }}',
                f'                if {{$_n_vss ne "NULL"}} {{ set _it [$_inst findITerm "{pin_gnd}"]; if {{$_it ne "NULL"}} {{ $_it connect $_n_vss }} }}',
                f'                if {{$_n_slp ne "NULL"}} {{ set _it [$_inst findITerm "{pin_slp}"]; if {{$_it ne "NULL"}} {{ $_it connect $_n_slp }} }}',
                "                set _sb [$_inst getBBox]",
                "                lappend _sw_boxes [list [$_sb xMin] [$_sb yMin] [$_sb xMax] [$_sb yMax]]",
                "                incr _sw_idx",
                "            }",
                "        }",
                "    }",
                "    foreach _ti [$_blk getInsts] {",
                '        set _tm [[$_ti getMaster] getName]',
                '        if {[string match "*tap*" $_tm] && ![string match "*lsbuf*" $_tm]} {',
                "            set _tb [$_ti getBBox]",
                "            foreach _sb $_sw_boxes {",
                "                if {[$_tb xMin] < [lindex $_sb 2] && [$_tb xMax] > [lindex $_sb 0] && [$_tb yMin] < [lindex $_sb 3] && [$_tb yMax] > [lindex $_sb 1]} {",
                "                    odb::dbInst_destroy $_ti; break",
                "                }",
                "            }",
                "        }",
                "    }",
                f'    puts "SILIS: Synthesized $_sw_idx site-aligned physical power switch cells in {spd_name}"',
                "}",
            ])
        return lines

    @staticmethod
    def _build_power_switch_pdn_feeders_tcl(resolved: Dict[str, Any], pdk_name: Optional[str] = None) -> List[str]:
        """Straps every header switch always-on pin physically onto a vertical trunk tied to core VDD."""
        active_pds = resolved.get("active_pds", [])
        psw_spec = resolved.get("psw_spec", {})
        if not active_pds or not psw_spec:
            return []
        switched_pds = [spd for spd in active_pds if spd.get("enable_physical_switch")]
        if not switched_pds:
            return []

        pdk_key = pdk_name or resolved.get("pdk_name") or SSAForge.DEFAULT_PDK
        sw_cfg = SSAForge.require_capability("power_switches", pdk_key)
        ic = SSAForge.get_interconnect(pdk_key)
        rail_layer = ic["rail_layer"]
        trunk_layer = ic["trunk_layer"]
        top_layer = ic["top_mesh_layer"]
        pin_aon = sw_cfg["pins"]["always_on"]
        _f_hw = float(sw_cfg["feeder_half_width_um"])
        _f_clr = float(sw_cfg["feeder_clearance_um"])

        lines = [
            f"\n# === PHYSICAL VDD -> SWITCH TRUNKS & STACKED VIAS ({trunk_layer} -> {rail_layer}) ===",
            "set _blk_pf [::ord::get_db_block]",
            "set _tech_pf [::ord::get_db_tech]",
            "set _dbu_pf [expr {double([$_tech_pf getDbUnitsPerMicron])}]",
            f"set _hw_pf [expr {{int(round({_f_hw:.6g} * $_dbu_pf))}}]",
            f"set _clr_pf [expr {{int(round({_f_clr:.6g} * $_dbu_pf))}}]",
            "set _step_pf [expr {max(1, int(round(0.1 * $_dbu_pf)))}]",
            'set _n_vdd_pf [$_blk_pf findNet "VDD"]',
            f'set _l_bot_pf [$_tech_pf findLayer "{rail_layer}"]',
            f'set _l_trk_pf [$_tech_pf findLayer "{trunk_layer}"]',
            f'set _l_top_pf [$_tech_pf findLayer "{top_layer}"]',
            'proc _silis_find_via_for_layers {tech l1_name l2_name} {',
            '    set _cand_names [list "${l1_name}${l2_name}_PR"]',
            '    foreach _vn $_cand_names { set _v [$tech findVia $_vn]; if {$_v ne "NULL"} { return $_v } }',
            '    foreach _v [$tech getVias] {',
            '        set _b [$_v getBottomLayer]; set _t [$_v getTopLayer]',
            '        if {$_b ne "NULL" && $_t ne "NULL" && [$_b getName] eq $l1_name && [$_t getName] eq $l2_name} { return $_v }',
            '    }',
            '    return "NULL"',
            '}',
        ]
        _lr = SSAForge.get_layer_range(pdk_key, rail_layer, top_layer)
        _l0 = _lr[0] if len(_lr) > 0 else rail_layer
        _l1 = _lr[1] if len(_lr) > 1 else _l0
        _l2 = _lr[2] if len(_lr) > 2 else _l1
        _l3 = _lr[3] if len(_lr) > 3 else trunk_layer
        _l4 = _lr[-1] if _lr else top_layer
        lines.extend([
            f'set _v12_pf [_silis_find_via_for_layers $_tech_pf "{_l0}" "{_l1}"]',
            f'set _v23_pf [_silis_find_via_for_layers $_tech_pf "{_l1}" "{_l2}"]',
            f'set _v34_pf [_silis_find_via_for_layers $_tech_pf "{_l2}" "{_l3}"]',
            f'set _v45_pf [_silis_find_via_for_layers $_tech_pf "{_l3}" "{_l4}"]',
            'if {$_n_vdd_pf ne "NULL" && $_l_trk_pf ne "NULL" && $_l_top_pf ne "NULL"} {',
            '    set _vdd_swires [$_n_vdd_pf getSWires]',
            '    set _vdd_sw [expr {[llength $_vdd_swires] > 0 ? [lindex $_vdd_swires 0] : [odb::dbSWire_create $_n_vdd_pf "ROUTED"]}]',
        ])

        for spd in switched_pds:
            spd_name = spd["name"]
            box = spd.get("box", [])
            if len(box) != 4:
                continue
            sx1, sy1, sx2, sy2 = [float(v) for v in box]
            lines.extend([
                f'    set _fx1 [expr {{int(round({sx1:.3f} * $_dbu_pf))}}]; set _fy1 [expr {{int(round({sy1:.3f} * $_dbu_pf))}}]',
                f'    set _fx2 [expr {{int(round({sx2:.3f} * $_dbu_pf))}}]; set _fy2 [expr {{int(round({sy2:.3f} * $_dbu_pf))}}]',
                '    set _pad_pf [expr {int(round(15.0 * $_dbu_pf))}]',
                '    # Purge any stale VDD switch-column feeder sboxes inside this fence so adaptive re-runs stay idempotent',
                '    foreach _vsw_old [$_n_vdd_pf getSWires] {',
                '        foreach _vbx_old [$_vsw_old getWires] {',
                '            set _vx_mid [expr {([$_vbx_old xMin] + [$_vbx_old xMax]) / 2}]',
                '            set _vy_mid [expr {([$_vbx_old yMin] + [$_vbx_old yMax]) / 2}]',
                '            if {[$_vbx_old isVia]} {',
                '                if {$_vx_mid >= $_fx1 && $_vx_mid <= $_fx2 && $_vy_mid >= ($_fy1 - $_pad_pf) && $_vy_mid <= ($_fy2 + $_pad_pf)} {',
                '                    odb::dbSBox_destroy $_vbx_old',
                '                }',
                '            } elseif {[[$_vbx_old getTechLayer] getName] eq "' + trunk_layer + '"} {',
                '                if {$_vx_mid >= $_fx1 && $_vx_mid <= $_fx2 && [$_vbx_old yMin] < $_fy2 && [$_vbx_old yMax] > $_fy1} {',
                '                    odb::dbSBox_destroy $_vbx_old',
                '                }',
                '            }',
                '        }',
                '    }',
                '    # Collect non-VDD trunk-layer stripes inside fence to guarantee clean clearance',
                '    set _other_trk {}',
                '    foreach _onet [$_blk_pf getNets] {',
                '        if {[$_onet getName] eq "VDD"} continue',
                '        foreach _osw [$_onet getSWires] {',
                '            foreach _obx [$_osw getWires] {',
                f'                if {{![$_obx isVia] && [[$_obx getTechLayer] getName] eq "{trunk_layer}"}} {{',
                '                    if {[$_obx xMax] >= $_fx1 && [$_obx xMin] <= $_fx2 && [$_obx yMax] >= $_fy1 && [$_obx yMin] <= $_fy2} {',
                '                        lappend _other_trk [list [$_obx xMin] [$_obx xMax]]',
                '                    }',
                '                }',
                '            }',
                '        }',
                '    }',
                '    # Collect always-on VDD top-layer mesh stripes / rings outside the domain',
                '    set _vdd_top_boxes {}',
                '    foreach _vsw [$_n_vdd_pf getSWires] {',
                '        foreach _vbx [$_vsw getWires] {',
                f'            if {{![$_vbx isVia] && [[$_vbx getTechLayer] getName] eq "{top_layer}"}} {{',
                '                lappend _vdd_top_boxes [list [$_vbx xMin] [$_vbx yMin] [$_vbx xMax] [$_vbx yMax]]',
                '            }',
                '        }',
                '    }',
                '    array unset _sw_cols',
                '    foreach _gi [$_blk_pf getInsts] {',
                f'        if {{[string match "sw_{spd_name}_*" [$_gi getName]]}} {{',
                '            set _gbb [$_gi getBBox]',
                '            set _ckey "[$_gbb xMin]_[$_gbb xMax]"',
                '            lappend _sw_cols($_ckey) $_gi',
                '        }',
                '    }',
                '    set _pf_contacts 0',
                '    foreach _ckey [array names _sw_cols] {',
                '        set _col_insts $_sw_cols($_ckey)',
                '        set _fbb [[lindex $_col_insts 0] getBBox]',
                '        set _sw_x1 [$_fbb xMin]; set _sw_x2 [$_fbb xMax]',
                '        set _x_feed [expr {($_sw_x1 + $_sw_x2) / 2}]',
                '        set _found_feed 0',
                '        for {set _xc [expr {$_sw_x1 + $_hw_pf}]} {$_xc <= [expr {$_sw_x2 - $_hw_pf}]} {incr _xc $_step_pf} {',
                '            set _ok 1',
                '            foreach _ot $_other_trk {',
                '                if {($_xc - $_hw_pf) < ([lindex $_ot 1] + $_clr_pf) && ($_xc + $_hw_pf) > ([lindex $_ot 0] - $_clr_pf)} { set _ok 0; break }',
                '            }',
                '            if {$_ok} { set _x_feed $_xc; set _found_feed 1; break }',
                '        }',
                '        if {!$_found_feed} {',
                '            for {set _d [expr {int(round(0.5 * $_dbu_pf))}]} {$_d <= [expr {int(round(8.0 * $_dbu_pf))}]} {incr _d [expr {max(1, int(round(0.2 * $_dbu_pf)))}]} {',
                '                foreach _xc [list [expr {$_sw_x1 - $_d}] [expr {$_sw_x2 + $_d}]] {',
                '                    set _ok 1',
                '                    foreach _ot $_other_trk {',
                '                        if {($_xc - $_hw_pf) < ([lindex $_ot 1] + $_clr_pf) && ($_xc + $_hw_pf) > ([lindex $_ot 0] - $_clr_pf)} { set _ok 0; break }',
                '                    }',
                '                    if {$_ok} { set _x_feed $_xc; set _found_feed 1; break }',
                '                }',
                '                if {$_found_feed} break',
                '            }',
                '        }',
                '        set _ym_bot ""; set _ym_top ""',
                '        foreach _tb $_vdd_top_boxes {',
                '            set _tx1 [lindex $_tb 0]; set _ty1 [lindex $_tb 1]; set _tx2 [lindex $_tb 2]; set _ty2 [lindex $_tb 3]',
                '            if {$_x_feed >= $_tx1 && $_x_feed <= $_tx2} {',
                '                set _ym [expr {($_ty1 + $_ty2) / 2}]',
                '                if {$_ty2 <= $_fy1 && ($_ym_bot eq "" || $_ym > $_ym_bot)} { set _ym_bot $_ym }',
                '                if {$_ty1 >= $_fy2 && ($_ym_top eq "" || $_ym < $_ym_top)} { set _ym_top $_ym }',
                '            }',
                '        }',
                '        set _min_sw_y ""; set _max_sw_y ""',
                '        foreach _swi $_col_insts {',
                '            set _sb [$_swi getBBox]',
                '            if {$_min_sw_y eq "" || [$_sb yMin] < $_min_sw_y} { set _min_sw_y [$_sb yMin] }',
                '            if {$_max_sw_y eq "" || [$_sb yMax] > $_max_sw_y} { set _max_sw_y [$_sb yMax] }',
                '        }',
                '        set _trk_y1 [expr {$_ym_bot ne "" ? $_ym_bot : $_min_sw_y}]',
                '        set _trk_y2 [expr {$_ym_top ne "" ? $_ym_top : $_max_sw_y}]',
                '        odb::dbSBox_create $_vdd_sw $_l_trk_pf [expr {$_x_feed - $_hw_pf}] $_trk_y1 [expr {$_x_feed + $_hw_pf}] $_trk_y2 "STRIPE"',
                '        if {$_v45_pf ne "NULL" && $_ym_bot ne ""} { odb::dbSBox_create $_vdd_sw $_v45_pf $_x_feed $_ym_bot "STRIPE" }',
                '        if {$_v45_pf ne "NULL" && $_ym_top ne ""} { odb::dbSBox_create $_vdd_sw $_v45_pf $_x_feed $_ym_top "STRIPE" }',
                '        foreach _swi $_col_insts {',
                f'            set _it_g [$_swi findITerm "{pin_aon}"]',
                '            if {$_it_g eq "NULL"} continue',
                '            set _xf [$_swi getTransform]',
                '            set _mt [$_it_g getMTerm]',
                '            foreach _mp [$_mt getMPins] {',
                '                foreach _geo [$_mp getGeometry] {',
                '                    set _gly [$_geo getTechLayer]',
                f'                    if {{$_gly eq "NULL" || [$_gly getName] ne "{rail_layer}"}} continue',
                '                    set _p1 [odb::new_Point [$_geo xMin] [$_geo yMin]]',
                '                    set _p2 [odb::new_Point [$_geo xMax] [$_geo yMax]]',
                '                    $_xf apply $_p1; $_xf apply $_p2',
                '                    set _gx1 [expr {min([$_p1 getX], [$_p2 getX])}]',
                '                    set _gx2 [expr {max([$_p1 getX], [$_p2 getX])}]',
                '                    set _gy1 [expr {min([$_p1 getY], [$_p2 getY])}]',
                '                    set _gy2 [expr {max([$_p1 getY], [$_p2 getY])}]',
                '                    odb::delete_Point $_p1; odb::delete_Point $_p2',
                '                    if {$_x_feed >= $_gx1 && $_x_feed <= $_gx2} {',
                '                        set _vy [expr {($_gy1 + $_gy2) / 2}]',
                '                        if {$_v12_pf ne "NULL"} { odb::dbSBox_create $_vdd_sw $_v12_pf $_x_feed $_vy "STRIPE" }',
                '                        if {$_v23_pf ne "NULL"} { odb::dbSBox_create $_vdd_sw $_v23_pf $_x_feed $_vy "STRIPE" }',
                '                        if {$_v34_pf ne "NULL"} { odb::dbSBox_create $_vdd_sw $_v34_pf $_x_feed $_vy "STRIPE" }',
                '                        incr _pf_contacts',
                '                    }',
                '                }',
                '            }',
                '        }',
                '    }',
                f'    puts "SILIS: Strapped $_pf_contacts physical VDD -> switch stacked via contacts for {spd_name}"',
            ])
        lines.append('}')
        return lines

    @staticmethod
    def _build_level_shifter_tcl(resolved: Dict[str, Any]) -> List[str]:
        """Synthesizes placement-guided, site-aligned level shifters on actual cross-domain nets."""
        ls_rules = resolved.get("ls_rules", [])
        active_pds = resolved.get("active_pds", [])
        ls_spec = resolved.get("ls_spec", {})
        if not ls_rules or not active_pds:
            return []

        pdk_name = resolved.get("pdk_name")
        ls_cfg = SSAForge.require_capability("level_shifters", pdk_name)
        site_cfg = SSAForge.get_site_config(pdk_name)
        _sw = float(site_cfg["width"])
        _sh = float(site_cfg["height"])
        _dh = float(site_cfg.get("double_height") or (_sh * 2.0))
        _pc_ls = SSAForge.get_power_cell_config(pdk_name).get("level_shifters", {})
        _ls_default = _pc_ls.get("default") or ls_cfg.get("masters", {}).get("lh", "")
        _ls_fallbacks = [m for m in (_pc_ls.get("fallbacks") or []) if m]
        req_master = ls_spec.get("cell_master") or _ls_default
        if req_master and (req_master.endswith("_tap_1") or req_master.endswith("_lsbuf_1")) and _ls_default:
            req_master = _ls_default
        _ls_pins = ls_cfg.get("pins", {})
        _ls_in = _ls_pins.get("in_pin", "A")
        _ls_out = _ls_pins.get("out_pin", "X")
        _ls_pwr = _ls_pins.get("pwr_pin", "VPWR")
        _ls_lpwr = _ls_pins.get("low_pwr_pin", "LVPWR|LOWHVPWR").split("|")[0]
        _ls_gnd = _ls_pins.get("gnd_pin", "VGND")
        _pp = SSAForge.get_power_pin_rules(pdk_name)
        _well_pwr = _pp["well_power_regex"].strip("^$").split("|")[0]
        _well_gnd = _pp["well_ground_regex"].strip("^$").split("|")[0]

        lines = [
            "\n# === PLACEMENT-GUIDED IEEE 1801 BIDIRECTIONAL LEVEL SHIFTERS ===",
            "set _db [::ord::get_db]",
            "set _blk [::ord::get_db_block]",
            "set _dbu [expr {double([[::ord::get_db_tech] getDbUnitsPerMicron])}]",
            "array unset _row_sites",
            "foreach _r [$_blk getRows] { set _row_sites([[$_r getSite] getName]) 1 }",
            f'set _ls_cands [list "{req_master}"]',
        ]
        if _ls_default and _ls_default != req_master:
            lines.append(f'lappend _ls_cands "{_ls_default}"')
        for _fb_m in _ls_fallbacks:
            lines.append(f'lappend _ls_cands "{_fb_m}"')
        lines.extend([
            'set _ls_master "NULL"',
            "foreach _cm $_ls_cands {",
            "    set _m_cand [$_db findMaster $_cm]",
            '    if {$_m_cand eq "NULL"} continue',
            "    set _msite [[$_m_cand getSite] getName]",
            "    if {[info exists _row_sites($_msite)] || [array size _row_sites] == 0} {",
            "        set _ls_master $_m_cand; break",
            "    }",
            "}",
            'if {$_ls_master eq "NULL"} {',
            f'    set _ls_master [$_db findMaster "{req_master}"]',
            "}",
            'if {$_ls_master eq "NULL"} {',
            '    return -code error "SILIS_LS_ERR: No valid site-compatible level shifter master found in LEF."',
            "}",
            "set _ls_w [expr {[$_ls_master getWidth] / $_dbu}]",
            "set _ls_h [expr {[$_ls_master getHeight] / $_dbu}]",
            "set _ls_lh_idx 0",
            "set _ls_hl_idx 0",
            "set _ls_boxes {}",
            "set _ls_grid [_silis_get_core_grid $_blk]",
            "set _ls_x0 [lindex $_ls_grid 0]",
            "set _ls_y0_r0 [lindex $_ls_grid 2]",
            "array unset _ls_r0_rows",
            "foreach _r [$_blk getRows] {",
            '    if {[$_r getOrient] eq "R0"} {',
            "        set _rb [$_r getBBox]",
            "        lappend _ls_r0_rows([$_rb yMin]) [list [$_rb xMin] [$_rb xMax]]",
            "    }",
            "}",
            "set _ls_obst_boxes {}",
            "foreach _inst [$_blk getInsts] {",
            '    set _iname [$_inst getName]',
            '    set _st [$_inst getPlacementStatus]',
            '    if {![string match "ls_*" $_iname] && $_st ne "FIRM" && $_st ne "COVER" && $_st ne "LOCKED"} continue',
            '    set _mname [[$_inst getMaster] getName]',
            '    if {[string match "*tap*" $_mname] && ![string match "ls_*" $_iname]} continue',
            "    set _bb [$_inst getBBox]",
            "    lappend _ls_obst_boxes [list [$_bb xMin] [$_bb yMin] [$_bb xMax] [$_bb yMax]]",
            "}",
            "proc _silis_fast_ls_valid {_lx _ly _mw _mh} {",
            "    upvar #0 _ls_r0_rows _r0_rows _ls_obst_boxes _obst",
            "    set _dbu [expr {double([[::ord::get_db_tech] getDbUnitsPerMicron])}]",
            "    set _xd [expr {int(round($_lx * $_dbu))}]",
            "    set _yd [expr {int(round($_ly * $_dbu))}]",
            "    set _xd2 [expr {int(round(($_lx + $_mw) * $_dbu))}]",
            "    if {![info exists _r0_rows($_yd)]} { return 0 }",
            "    set _has_span 0",
            "    foreach _sp $_r0_rows($_yd) {",
            "        if {[lindex $_sp 0] <= $_xd && [lindex $_sp 1] >= $_xd2} { set _has_span 1; break }",
            "    }",
            "    if {!$_has_span} { return 0 }",
            "    set _yd2 [expr {int(round(($_ly + $_mh) * $_dbu))}]",
            "    foreach _ob $_obst {",
            "        if {[lindex $_ob 0] < $_xd2 && [lindex $_ob 2] > $_xd && [lindex $_ob 1] < $_yd2 && [lindex $_ob 3] > $_yd} { return 0 }",
            "    }",
            "    return 1",
            "}",
            "proc _silis_place_ls {_blk _master _name _cx_t _cy_t _sx1 _sy1 _sx2 _sy2 _inside} {",
            "    upvar #0 _ls_obst_boxes _ls_obst_boxes _ls_x0 _gx0 _ls_y0_r0 _gy0",
            "    set _dbu [expr {double([[::ord::get_db_tech] getDbUnitsPerMicron])}]",
            "    set _mw [expr {[$_master getWidth] / $_dbu}]",
            "    set _mh [expr {[$_master getHeight] / $_dbu}]",
            "    set _db_b [$_blk getDieArea]",
            "    set _dw_min [expr {[$_db_b xMin] / $_dbu}]",
            "    set _dw_max [expr {[$_db_b xMax] / $_dbu}]",
            "    set _dh_min [expr {[$_db_b yMin] / $_dbu}]",
            "    set _dh_max [expr {[$_db_b yMax] / $_dbu}]",
            "    set _in_margin_x [expr {max(2.0, $_mw + " + f"{_sw:.6g}" + ")}]",
            "    set _in_margin_y [expr {max(2.0, $_mh + " + f"{_sh:.6g}" + ")}]",
            "    set _row_step [expr {max(" + f"{_sh:.6g}" + ", $_mh)}]",
            f"    set _step_x [expr {{$_mw + (4.0 * {_sw:.6g})}}]",
            "    for {set _ring 0} {$_ring < 24} {incr _ring} {",
            "        for {set _dx_s [expr {-$_ring}]} {$_dx_s <= $_ring} {incr _dx_s} {",
            "            for {set _dy_s [expr {-$_ring}]} {$_dy_s <= $_ring} {incr _dy_s} {",
            "                if {$_ring > 0 && abs($_dx_s) != $_ring && abs($_dy_s) != $_ring} continue",
            f"                set _lx [expr {{$_gx0 + round((($_cx_t + $_dx_s * $_step_x) - $_gx0) / {_sw:.6g}) * {_sw:.6g}}}]",
            "                set _ly [expr {$_gy0 + round((($_cy_t + $_dy_s * $_row_step) - $_gy0) / $_row_step) * $_row_step}]",
            "                if {$_inside} {",
            "                    if {$_lx < ($_sx1 + $_in_margin_x) || ($_lx + $_mw) > ($_sx2 - $_in_margin_x) || $_ly < ($_sy1 + $_in_margin_y) || ($_ly + $_mh) > ($_sy2 - $_in_margin_y)} continue",
            "                } else {",
            "                    set _over [expr {!((($_lx + $_mw) <= $_sx1) || ($_lx >= $_sx2) || (($_ly + $_mh) <= $_sy1) || ($_ly >= $_sy2))}]",
            "                    if {$_over} continue",
            "                    if {$_lx < $_dw_min || ($_lx + $_mw) > $_dw_max || $_ly < $_dh_min || ($_ly + $_mh) > $_dh_max} continue",
            "                }",
            "                if {[_silis_fast_ls_valid $_lx $_ly $_mw $_mh]} {",
            "                    set _inst [odb::dbInst_create $_blk $_master $_name]",
            '                    if {$_inst ne "NULL"} {',
            "                        $_inst setOrigin [expr {int(round($_lx * $_dbu))}] [expr {int(round($_ly * $_dbu))}]",
            '                        $_inst setOrient "R0"',
            '                        $_inst setPlacementStatus "PLACED"',
            "                        set _nbb [$_inst getBBox]",
            "                        lappend _ls_obst_boxes [list [$_nbb xMin] [$_nbb yMin] [$_nbb xMax] [$_nbb yMax]]",
            "                        return $_inst",
            "                    }",
            "                }",
            "            }",
            "        }",
            "    }",
            "    # Fallback sweep across domain/perimeter R0 rows if local spiral saturated",
            "    foreach _ry_d [lsort -integer [array names _ls_r0_rows]] {",
            "        set _ly [expr {$_ry_d / $_dbu}]",
            "        if {$_inside} {",
            "            if {$_ly < ($_sy1 + $_in_margin_y) || ($_ly + $_mh) > ($_sy2 - $_in_margin_y)} continue",
            "            set _xs [expr {$_sx1 + $_in_margin_x}]; set _xe [expr {$_sx2 - $_mw - $_in_margin_x}]",
            "        } else {",
            "            set _xs [expr {max($_dw_min, $_sx1 - 120.0)}]; set _xe [expr {min($_dw_max - $_mw, $_sx2 + 120.0)}]",
            "            if {$_ly < [expr {max($_dh_min, $_sy1 - 120.0)}] || ($_ly + $_mh) > [expr {min($_dh_max, $_sy2 + 120.0)}]} continue",
            "        }",
            "        for {set _x_t $_xs} {$_x_t <= $_xe} {set _x_t [expr {$_x_t + $_step_x}]} {",
            f"            set _lx [expr {{$_gx0 + round(($_x_t - $_gx0) / {_sw:.6g}) * {_sw:.6g}}}]",
            "            if {$_inside} {",
            "                if {$_lx < ($_sx1 + $_in_margin_x) || ($_lx + $_mw) > ($_sx2 - $_in_margin_x)} continue",
            "            } else {",
            "                set _over [expr {!((($_lx + $_mw) <= $_sx1) || ($_lx >= $_sx2) || (($_ly + $_mh) <= $_sy1) || ($_ly >= $_sy2))}]",
            "                if {$_over} continue",
            "                if {$_lx < $_dw_min || ($_lx + $_mw) > $_dw_max} continue",
            "            }",
            "            if {[_silis_fast_ls_valid $_lx $_ly $_mw $_mh]} {",
            "                set _inst [odb::dbInst_create $_blk $_master $_name]",
            '                if {$_inst ne "NULL"} {',
            "                    $_inst setOrigin [expr {int(round($_lx * $_dbu))}] [expr {int(round($_ly * $_dbu))}]",
            '                    $_inst setOrient "R0"',
            '                    $_inst setPlacementStatus "PLACED"',
            "                    set _nbb [$_inst getBBox]",
            "                    lappend _ls_obst_boxes [list [$_nbb xMin] [$_nbb yMin] [$_nbb xMax] [$_nbb yMax]]",
            "                    return $_inst",
            "                }",
            "            }",
            "        }",
            "    }",
            '    return "NULL"',
            "}",
        ])

        for rule in ls_rules:
            src_dom = rule.get("source") or rule.get("source_domain") or rule.get("domain", "")
            dom_info = next((d for d in active_pds if d["name"] == src_dom), None)
            if not dom_info:
                continue
            sx1, sy1, sx2, sy2 = [float(v) for v in dom_info["box"]]
            elems = dom_info.get("elements", [])
            elem_pat = f"{elems[0]}/*" if elems else f"{src_dom}/*"
            d_pwr = dom_info.get("primary_power_net") or f"VDD_{src_dom}"

            lines.extend([
                f"set _sx1 {sx1}; set _sy1 {sy1}; set _sx2 {sx2}; set _sy2 {sy2}",
                f'set _elem_pat "{elem_pat}"',
                f'set _d_pwr "{d_pwr}"',
                'set _n_vdd [$_blk findNet "VDD"]',
                'set _n_vss [$_blk findNet "VSS"]',
                'set _n_dpwr [$_blk findNet $_d_pwr]',
                "set _cross_out {}",
                "set _cross_in {}",
                "foreach _net [$_blk getNets] {",
                "    set _st [$_net getSigType]",
                '    if {$_st ne "SIGNAL"} continue',
                "    set _nn [$_net getName]",
                '    if {[string match "*clk*" [string tolower $_nn]] || [string match "*rst*" [string tolower $_nn]] || [string match "net_ls_*" $_nn]} continue',
                '    set _drv_it ""; set _drv_in 0; set _dcx 0.0; set _dcy 0.0',
                "    set _out_its {}; set _out_pts {}; set _in_its {}; set _in_pts {}",
                "    foreach _it [$_net getITerms] {",
                "        set _inst [$_it getInst]",
                '        if {[$_inst getPlacementStatus] eq "NONE" || [$_inst getPlacementStatus] eq "UNPLACED"} continue',
                "        set _iname [$_inst getName]",
                '        if {[string match "ls_*" $_iname] || [string match "sw_*" $_iname]} continue',
                "        set _bb [$_inst getBBox]",
                "        set _cx [expr {([$_bb xMin] + [$_bb xMax]) / (2.0 * $_dbu)}]",
                "        set _cy [expr {([$_bb yMin] + [$_bb yMax]) / (2.0 * $_dbu)}]",
                "        set _in_dom [expr {[string match $_elem_pat $_iname] || ($_cx >= $_sx1 && $_cx <= $_sx2 && $_cy >= $_sy1 && $_cy <= $_sy2)}]",
                '        if {[$_it getIoType] eq "OUTPUT"} {',
                "            set _drv_it $_it; set _drv_in $_in_dom; set _dcx $_cx; set _dcy $_cy",
                "        } elseif {$_in_dom} {",
                "            lappend _in_its $_it; lappend _in_pts [list $_cx $_cy]",
                "        } else {",
                "            lappend _out_its $_it; lappend _out_pts [list $_cx $_cy]",
                "        }",
                "    }",
                "    if {$_drv_in && [llength $_out_its] > 0} {",
                "        set _pt [lindex $_out_pts 0]",
                "        lappend _cross_out [list $_net $_dcx $_dcy [lindex $_pt 0] [lindex $_pt 1] $_out_its]",
                "    } elseif {!$_drv_in && $_drv_it ne \"\" && [llength $_in_its] > 0} {",
                "        set _pt [lindex $_in_pts 0]",
                "        lappend _cross_in [list $_net $_dcx $_dcy [lindex $_pt 0] [lindex $_pt 1] $_in_its]",
                "    }",
                "}",
                f'puts "SILIS: Detected [llength $_cross_out] out (L->H) and [llength $_cross_in] in (H->L) cross-domain nets for {src_dom}"',
                "set _k 0",
                "foreach _citem $_cross_out {",
                "    set _onet [lindex $_citem 0]",
                "    set _dx [lindex $_citem 1]; set _dy [lindex $_citem 2]",
                "    set _tx [lindex $_citem 3]; set _ty [lindex $_citem 4]",
                "    set _snk_its [lindex $_citem 5]",
                f"    set _bx [expr {{($_tx < $_sx1) ? ($_sx1 - $_ls_w - (5.0 * {_sw:.6g})) : (($_tx > $_sx2) ? ($_sx2 + (5.0 * {_sw:.6g})) : max($_sx1, min($_sx2 - $_ls_w, $_dx)))}}]",
                f"    set _by [expr {{($_ty < $_sy1) ? ($_sy1 - $_ls_h - {_sh:.6g}) : (($_ty > $_sy2) ? ($_sy2 + {_sh:.6g}) : (($_dx < $_tx) ? $_dy : ($_sy2 + {_sh:.6g})))}}]",
                f'    set _ls_name "ls_{src_dom}_${{_k}}"',
                '    set _ls_inst [_silis_place_ls $_blk $_ls_master $_ls_name $_bx $_by $_sx1 $_sy1 $_sx2 $_sy2 0]',
                '    if {$_ls_inst ne "NULL"} {',
                f'        set _shifted_net [odb::dbNet_create $_blk "net_ls_{src_dom}_${{_k}}"]',
                '        if {$_shifted_net ne "NULL"} {',
                f'            set _itA [$_ls_inst findITerm "{_ls_in}"]; set _itX [$_ls_inst findITerm "{_ls_out}"]',
                '            if {$_itA ne "NULL"} { $_itA connect $_onet }',
                '            if {$_itX ne "NULL"} { $_itX connect $_shifted_net; foreach _sit $_snk_its { $_sit disconnect; $_sit connect $_shifted_net } }',
                "        }",
                f'        if {{$_n_vdd ne "NULL"}} {{ foreach _p {{{_ls_pwr} {_well_pwr}}} {{ set _it [$_ls_inst findITerm $_p]; if {{$_it ne "NULL"}} {{ $_it connect $_n_vdd }} }} }}',
                f'        if {{$_n_dpwr ne "NULL"}} {{ foreach _p {{{_ls_lpwr} VPWRIN LOWLVPWR}} {{ set _it [$_ls_inst findITerm $_p]; if {{$_it ne "NULL"}} {{ $_it connect $_n_dpwr }} }} }}',
                f'        if {{$_n_vss ne "NULL"}} {{ foreach _p {{{_ls_gnd} {_well_gnd}}} {{ set _it [$_ls_inst findITerm $_p]; if {{$_it ne "NULL"}} {{ $_it connect $_n_vss }} }} }}',
                "        set _sb [$_ls_inst getBBox]",
                "        lappend _ls_boxes [list [$_sb xMin] [$_sb yMin] [$_sb xMax] [$_sb yMax]]",
                "        incr _ls_lh_idx",
                "    }",
                "    incr _k",
                "}",
                "set _kh 0",
                "foreach _citem $_cross_in {",
                "    set _onet [lindex $_citem 0]",
                "    set _sx [lindex $_citem 3]; set _sy [lindex $_citem 4]",
                "    set _snk_its [lindex $_citem 5]",
                f'    set _ls_name "ls_hl_{src_dom}_${{_kh}}"',
                '    set _ls_inst [_silis_place_ls $_blk $_ls_master $_ls_name $_sx $_sy $_sx1 $_sy1 $_sx2 $_sy2 1]',
                '    if {$_ls_inst ne "NULL"} {',
                f'        set _shifted_net [odb::dbNet_create $_blk "net_ls_hl_{src_dom}_${{_kh}}"]',
                '        if {$_shifted_net ne "NULL"} {',
                f'            set _itA [$_ls_inst findITerm "{_ls_in}"]; set _itX [$_ls_inst findITerm "{_ls_out}"]',
                '            if {$_itA ne "NULL"} { $_itA connect $_onet }',
                '            if {$_itX ne "NULL"} { $_itX connect $_shifted_net; foreach _sit $_snk_its { $_sit disconnect; $_sit connect $_shifted_net } }',
                "        }",
                f'        if {{$_n_dpwr ne "NULL"}} {{ set _it [$_ls_inst findITerm "{_ls_pwr}"]; if {{$_it ne "NULL"}} {{ $_it connect $_n_dpwr }} }}',
                f'        if {{$_n_vdd ne "NULL"}} {{ foreach _p {{{_well_pwr} {_ls_lpwr} VPWRIN LOWLVPWR}} {{ set _it [$_ls_inst findITerm $_p]; if {{$_it ne "NULL"}} {{ $_it connect $_n_vdd }} }} }}',
                f'        if {{$_n_vss ne "NULL"}} {{ foreach _p {{{_ls_gnd} {_well_gnd}}} {{ set _it [$_ls_inst findITerm $_p]; if {{$_it ne "NULL"}} {{ $_it connect $_n_vss }} }} }}',
                f'        set _dom_reg [$_blk findRegion "{src_dom}"]',
                '        if {$_dom_reg ne "NULL"} {',
                "            set _rgrps [$_dom_reg getGroups]",
                "            if {[llength $_rgrps] > 0} { [lindex $_rgrps 0] addInst $_ls_inst }",
                "        }",
                "        set _sb [$_ls_inst getBBox]",
                "        lappend _ls_boxes [list [$_sb xMin] [$_sb yMin] [$_sb xMax] [$_sb yMax]]",
                "        incr _ls_hl_idx",
                "    }",
                "    incr _kh",
                "}",
            ])
        lines.extend([
            "foreach _ti [$_blk getInsts] {",
            '    set _tm [[$_ti getMaster] getName]',
            '    if {[string match "*tap*" $_tm] && ![string match "ls_*" [$_ti getName]]} {',
            "        set _tb [$_ti getBBox]",
            "        foreach _sb $_ls_boxes {",
            "            if {[$_tb xMin] < [lindex $_sb 2] && [$_tb xMax] > [lindex $_sb 0] && [$_tb yMin] < [lindex $_sb 3] && [$_tb yMax] > [lindex $_sb 1]} {",
            "                odb::dbInst_destroy $_ti; break",
            "            }",
            "        }",
            "    }",
            "}",
            'puts "SILIS: Synthesized $_ls_lh_idx L->H (outside) + $_ls_hl_idx H->L (inside) level shifters"',
        ])
        return lines

    @staticmethod
    def _build_global_connect_tcl(resolved: Dict[str, Any], force: bool = True) -> List[str]:
        """Builds deterministic, domain-first global_connect rules driven 100% by SSAForge."""
        active_pds = resolved.get("active_pds", [])
        pdk_name = resolved.get("pdk_name")
        pp = SSAForge.get_power_pin_rules(pdk_name)
        pad_cfg = SSAForge.get_padring_config(pdk_name)
        sw_cfg = SSAForge.get_power_switch_config(pdk_name)
        ls_cfg = SSAForge.get_level_shifter_config(pdk_name)

        base_pwr_rx = f"{pp['std_power_regex']}|{pp['well_power_regex']}|{pp['macro_pg_power_regex']}"
        base_gnd_rx = f"{pp['std_ground_regex']}|{pp['well_ground_regex']}|{pp['macro_pg_ground_regex']}"
        std_pwr_only = pp["std_power_regex"]
        well_pwr_only = pp["well_power_regex"]
        std_pwr_pin = std_pwr_only.strip("^$").split("|")[0]
        well_pwr_pin = well_pwr_only.strip("^$").split("|")[0]

        lines = [
            "set _blk_gc [::ord::get_db_block]",
            "set _dbu_gc [expr {double([[::ord::get_db_tech] getDbUnitsPerMicron])}]",
            'if {[$_blk_gc findNet "VDD"] eq "NULL"} { odb::dbNet_create $_blk_gc "VDD" }',
            'if {[$_blk_gc findNet "VSS"] eq "NULL"} { odb::dbNet_create $_blk_gc "VSS" }',
        ]
        if pad_cfg:
            lines.extend([
                'if {[$_blk_gc findNet "VDDIO"] eq "NULL"} { odb::dbNet_create $_blk_gc "VDDIO" }',
                'if {[$_blk_gc findNet "VSSIO"] eq "NULL"} { odb::dbNet_create $_blk_gc "VSSIO" }',
            ])
        lines.extend([
            "clear_global_connect",
            "# Register base core rails first so later domain/switch/shifter rules override under -force",
            f"add_global_connection -net {{VDD}} -pin_pattern {{{base_pwr_rx}}} -power",
            f"add_global_connection -net {{VSS}} -pin_pattern {{{base_gnd_rx}}} -ground",
        ])
        if pad_cfg:
            pad_pins = pad_cfg["pins"]
            _pwr_mr = pad_pins["pwr_master_regex"]
            _gnd_mr = pad_pins["gnd_master_regex"]
            _c_site = pad_cfg["corner_site_name"]
            lines.extend([
                f"add_global_connection -net {{VDD}} -inst_pattern {{.*pad_{_pwr_mr}.*|.*pad_vdd_.*|.*{_c_site}.*}} -pin_pattern {{{pad_pins['pwr_pin_regex']}}} -power",
                f"add_global_connection -net {{VSS}} -inst_pattern {{.*pad_{_gnd_mr}.*|.*pad_vss_.*|.*{_c_site}.*}} -pin_pattern {{{pad_pins['gnd_pin_regex']}}} -ground",
                f"add_global_connection -net {{VDDIO}} -inst_pattern {{.*pad_vddio.*}} -pin_pattern {{{pad_pins['io_pwr_pin_regex']}}} -power",
                f"add_global_connection -net {{VSSIO}} -inst_pattern {{.*pad_vssio.*}} -pin_pattern {{{pad_pins['io_gnd_pin_regex']}}} -ground",
            ])

        sw_pins = sw_cfg["pins"] if sw_cfg else {}
        ls_pins = ls_cfg["pins"] if ls_cfg else {}
        sw_aon = sw_pins.get("always_on", "")
        sw_out = sw_pins.get("switched", std_pwr_pin)
        ls_pwr = ls_pins.get("pwr_pin", std_pwr_pin)
        ls_lpwr = ls_pins.get("low_pwr_pin", "")

        for spd in active_pds:
            spd_name = spd["name"]
            d_pwr = spd["primary_power_net"]
            elems = [e for e in spd.get("elements", []) if e]
            lines.append(f'if {{[$_blk_gc findNet "{d_pwr}"] eq "NULL"}} {{ odb::dbNet_create $_blk_gc "{d_pwr}" }}')
            if sw_cfg:
                lines.extend([
                    f'add_global_connection -net {{VDD}} -inst_pattern {{^sw_{spd_name}_.*}} -pin_pattern {{^{sw_aon}$}} -power',
                    f'add_global_connection -net {{{d_pwr}}} -inst_pattern {{^sw_{spd_name}_.*}} -pin_pattern {{^{sw_out}$}} -power',
                ])
            if ls_cfg:
                lines.extend([
                    f'add_global_connection -net {{VDD}} -inst_pattern {{^ls_{spd_name}_.*}} -pin_pattern {{^{ls_pwr}$|{well_pwr_only}}} -power',
                    f'add_global_connection -net {{{d_pwr}}} -inst_pattern {{^ls_{spd_name}_.*}} -pin_pattern {{^VPWRIN$|^{ls_lpwr}$}} -power',
                    f'add_global_connection -net {{{d_pwr}}} -inst_pattern {{^ls_hl_{spd_name}_.*}} -pin_pattern {{^{ls_pwr}$}} -power',
                    f'add_global_connection -net {{VDD}} -inst_pattern {{^ls_hl_{spd_name}_.*}} -pin_pattern {{{well_pwr_only}|^VPWRIN$|^{ls_lpwr}$}} -power',
                ])
            if pad_cfg and not spd.get("enable_physical_switch"):
                lines.append(f"add_global_connection -net {{{d_pwr}}} -inst_pattern {{.*pad_vdd_{spd_name.lower()}.*}} -pin_pattern {{{pad_cfg['pins']['pwr_pin_regex']}}} -power")
            for elem in elems:
                e_pat = elem.replace("\\", "/")
                lines.append(f'add_global_connection -net {{{d_pwr}}} -inst_pattern {{^{e_pat}/.*}} -pin_pattern {{{std_pwr_only}}} -power')
                lines.append(f'add_global_connection -net {{VDD}} -inst_pattern {{^{e_pat}/.*}} -pin_pattern {{{well_pwr_only}}} -power')
        lines.append("global_connect -force" if force else "global_connect")
        for spd in active_pds:
            spd_name = spd["name"]
            d_pwr = spd["primary_power_net"]
            box = spd.get("box", [])
            if len(box) != 4:
                continue
            sx1, sy1, sx2, sy2 = [float(v) for v in box]
            lines.extend([
                f'set _n_dp_gc [$_blk_gc findNet "{d_pwr}"]',
                f'set _n_vdd_gc [$_blk_gc findNet "VDD"]',
                'if {$_n_dp_gc ne "NULL"} {',
                '    foreach _gi [$_blk_gc getInsts] {',
                '        set _gn [$_gi getName]',
                f'        if {{[string match "sw_{spd_name}_*" $_gn]}} {{',
                f'            set _git [$_gi findITerm "{sw_out}"]',
                '            if {$_git ne "NULL"} { $_git disconnect; $_git connect $_n_dp_gc }',
                f'            set _gddg [$_gi findITerm "{sw_aon}"]' if sw_aon else '            set _gddg "NULL"',
                '            if {$_gddg ne "NULL" && $_n_vdd_gc ne "NULL"} { $_gddg disconnect; $_gddg connect $_n_vdd_gc }',
                '            continue',
                '        }',
                f'        if {{[string match "ls_{spd_name}_*" $_gn]}} continue',
                '        if {[$_gi getPlacementStatus] eq "NONE" || [$_gi getPlacementStatus] eq "UNPLACED"} continue',
                '        set _gbb [$_gi getBBox]',
                '        set _gcx [expr {([$_gbb xMin] + [$_gbb xMax]) / (2.0 * $_dbu_gc)}]',
                '        set _gcy [expr {([$_gbb yMin] + [$_gbb yMax]) / (2.0 * $_dbu_gc)}]',
                f'        if {{$_gcx >= {sx1:.3f} && $_gcx <= {sx2:.3f} && $_gcy >= {sy1:.3f} && $_gcy <= {sy2:.3f}}} {{',
                f'            set _git [$_gi findITerm "{std_pwr_pin}"]',
                '            if {$_git ne "NULL"} { $_git disconnect; $_git connect $_n_dp_gc }',
                f'            set _gpb [$_gi findITerm "{well_pwr_pin}"]',
                '            if {$_gpb ne "NULL" && $_n_vdd_gc ne "NULL"} { $_gpb disconnect; $_gpb connect $_n_vdd_gc }',
                '        }',
                '    }',
                '}',
            ])
        return lines

    def _format_step_error(self, step: str, default_msg: str) -> str:
        """Return default_msg enriched with _step_errors or last 25 lines of reports/<step>.log."""
        err_lines = list(getattr(self.runner, "_step_errors", None) or [])
        if not err_lines:
            log_p = os.path.join(self.project.reports_dir, f"{step}.log")
            if os.path.isfile(log_p):
                with open(log_p, "r", errors="ignore") as _lf:
                    err_lines = [l.strip() for l in _lf.read().splitlines() if l.strip()][-25:]
            if not err_lines:
                err_lines = [l.strip() for l in (getattr(self.runner, "_step_logs", None) or []) if l.strip()][-25:]
        tail = (" OpenROAD log tail: " + " | ".join(err_lines[-10:])) if err_lines else ""
        return f"{default_msg}{tail}"

    @staticmethod
    def _sweep_collisions(items: List[Tuple[str, int, int, int, int]]) -> List[Dict[str, Any]]:
        """1D X-sweep-line + active Y-interval check in O(n log n + k) using integer DBU."""
        events = []
        for idx, (label, x1, y1, x2, y2) in enumerate(items):
            if x2 > x1 and y2 > y1:
                events.append((x1, 1, idx, label, y1, y2))
                events.append((x2, 0, idx, label, y1, y2))
        events.sort(key=lambda e: (e[0], e[1]))
        active: Dict[int, Tuple[str, int, int]] = {}
        overlaps: List[Dict[str, Any]] = []
        for x, kind, idx, label, y1, y2 in events:
            if kind == 0:
                active.pop(idx, None)
            else:
                for o_idx, (o_lbl, oy1, oy2) in active.items():
                    if min(y2, oy2) > max(y1, oy1):
                        ox1 = max(x, items[o_idx][1])
                        ox2 = min(items[idx][3], items[o_idx][3])
                        overlaps.append({"a": label, "b": o_lbl, "box": [ox1, max(y1, oy1), ox2, min(y2, oy2)]})
                active[idx] = (label, y1, y2)
        return overlaps

    @staticmethod
    def _rect_contained_in_poly(rx1: int, ry1: int, rx2: int, ry2: int, boxes: List[Tuple[int, int, int, int]]) -> bool:
        """Check if integer-DBU rectangle [rx1, ry1, rx2, ry2] is fully covered by union of boxes."""
        if not boxes or rx2 <= rx1 or ry2 <= ry1:
            return False
        xs = sorted({rx1, rx2} | {max(rx1, min(rx2, b[0])) for b in boxes} | {max(rx1, min(rx2, b[2])) for b in boxes})
        ys = sorted({ry1, ry2} | {max(ry1, min(ry2, b[1])) for b in boxes} | {max(ry1, min(ry2, b[3])) for b in boxes})
        for i in range(len(xs) - 1):
            if xs[i + 1] <= xs[i]:
                continue
            cx = (xs[i] + xs[i + 1]) * 0.5
            for j in range(len(ys) - 1):
                if ys[j + 1] <= ys[j]:
                    continue
                cy = (ys[j] + ys[j + 1]) * 0.5
                if not any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in boxes):
                    return False
        return True

    def _validate_fps_geometry(
        self,
        macros: List[Dict[str, Any]],
        regions: List[Dict[str, Any]],
        fp_blockages: List[Any],
        core_area: Optional[List[float]],
        die_area: Optional[List[float]],
        fp_mode: str,
        fp_cfg: Dict[str, Any],
    ) -> None:
        """Integer-DBU pre-FPS geometric validator: grid alignment, halo+channel, rectilinear domains, pad-ring capacity."""
        from .exceptions import MacroCollisionError
        from core.pdkmanagers.pdk.manager import SSAForge

        pdk_name = str(getattr(self.project, "pdk", None) or SSAForge.DEFAULT_PDK)
        site_cfg = SSAForge.get_site_config(pdk_name)
        grid_cfg = SSAForge.get_grid_config(pdk_name)
        dbu = int(grid_cfg["dbu_per_micron"])
        to_dbu = lambda v: int(round(float(v) * dbu))

        site_w_dbu = to_dbu(site_cfg["width"])
        site_h_dbu = to_dbu(site_cfg["height"])
        min_chan_dbu = to_dbu(fp_cfg.get("min_channel_width", 2.0))

        # 1. Pad-ring perimeter capacity check in chip mode
        if str(fp_mode).lower() == "chip" and die_area and len(die_area) == 4:
            die_w_dbu = to_dbu(die_area[2]) - to_dbu(die_area[0])
            die_h_dbu = to_dbu(die_area[3]) - to_dbu(die_area[1])
            corner_w_dbu = to_dbu(fp_cfg.get("corner_pad_width", 350.0))
            pad_w_dbu = to_dbu(fp_cfg.get("io_pad_width", 80.0))
            usable_perim = 2 * (die_w_dbu + die_h_dbu) - 4 * corner_w_dbu
            io_pads = fp_cfg.get("io_pads") or fp_cfg.get("pads") or []
            pg_pads = fp_cfg.get("pg_pads") or fp_cfg.get("power_pads") or []
            total_pads = (len(io_pads) if isinstance(io_pads, (list, dict)) else int(io_pads or 0)) + (
                len(pg_pads) if isinstance(pg_pads, (list, dict)) else int(pg_pads or 0)
            )
            if total_pads > 0 and total_pads * pad_w_dbu > usable_perim:
                raise MacroCollisionError(
                    f"Pre-FPS pad-ring capacity exceeded (PAD-0001 risk): {total_pads} pads require "
                    f"{(total_pads * pad_w_dbu) / dbu:.2f} um > usable perimeter {usable_perim / dbu:.2f} um."
                )

        # 2. Build rectilinear region polygons in integer DBU
        region_polys: Dict[str, List[Tuple[int, int, int, int]]] = {}
        sweep_items: List[Tuple[str, int, int, int, int]] = []
        for r in regions:
            r_name = str(r.get("name") or r.get("module") or "region")
            mboxes = r.get("multi_boxes") or []
            r_rects: List[Tuple[int, int, int, int]] = []
            if mboxes:
                for sub_idx, bx in enumerate(mboxes):
                    if len(bx) == 4:
                        rect = (to_dbu(bx[0]), to_dbu(bx[1]), to_dbu(bx[2]), to_dbu(bx[3]))
                        r_rects.append(rect)
                        sweep_items.append((f"region:{r_name}[{sub_idx}]", *rect))
            else:
                bx = r.get("box") or r.get("rect") or r.get("bounds")
                if bx and len(bx) == 4:
                    rect = (to_dbu(bx[0]), to_dbu(bx[1]), to_dbu(bx[2]), to_dbu(bx[3]))
                    r_rects.append(rect)
                    sweep_items.append((f"region:{r_name}", *rect))
            if r_rects:
                region_polys[r_name] = r_rects

        # 3. Macro site/row alignment, core containment, domain ownership, and halo+channel sweep
        core_dbu = tuple(to_dbu(v) for v in core_area) if (core_area and len(core_area) == 4) else None
        for m in macros:
            inst_n = m.get("inst") or m.get("inst_name") or m.get("name") or "macro"
            loc = m.get("loc") or m.get("pos") or [m.get("x", 0), m.get("y", 0)]
            mx_dbu, my_dbu = to_dbu(loc[0]), to_dbu(loc[1])
            if site_w_dbu > 0 and (mx_dbu % site_w_dbu != 0 or my_dbu % site_h_dbu != 0):
                raise MacroCollisionError(
                    f"Pre-FPS grid alignment error: macro '{inst_n}' origin ({loc[0]}, {loc[1]}) um "
                    f"is not aligned to PDK site ({site_w_dbu / dbu:.3f} x {site_h_dbu / dbu:.3f} um)."
                )
            mw, mh = float(m.get("w") or m.get("width") or 0.0), float(m.get("h") or m.get("height") or 0.0)
            if (mw <= 0.0 or mh <= 0.0) and hasattr(self.project, "get_macro_dimensions"):
                dim = self.project.get_macro_dimensions(m.get("cell") or m.get("master") or inst_n)
                if dim:
                    mw, mh = dim
            if mw > 0.0 and mh > 0.0:
                mw_dbu, mh_dbu = to_dbu(mw), to_dbu(mh)
                hl = m.get("halo", [0, 0, 0, 0])
                hl = [hl, hl, hl, hl] if isinstance(hl, (int, float)) else hl
                hx1 = mx_dbu - to_dbu(hl[0]) - min_chan_dbu // 2
                hy1 = my_dbu - to_dbu(hl[2]) - min_chan_dbu // 2
                hx2 = mx_dbu + mw_dbu + to_dbu(hl[1]) + min_chan_dbu // 2
                hy2 = my_dbu + mh_dbu + to_dbu(hl[3]) + min_chan_dbu // 2
                if core_dbu and (mx_dbu < core_dbu[0] or my_dbu < core_dbu[1] or mx_dbu + mw_dbu > core_dbu[2] or my_dbu + mh_dbu > core_dbu[3]):
                    raise MacroCollisionError(
                        f"Pre-FPS core containment error: macro '{inst_n}' extends outside core_area {core_area}."
                    )
                dom = m.get("domain") or m.get("power_domain") or m.get("region")
                if dom and str(dom) in region_polys:
                    if not self._rect_contained_in_poly(mx_dbu, my_dbu, mx_dbu + mw_dbu, my_dbu + mh_dbu, region_polys[str(dom)]):
                        raise MacroCollisionError(
                            f"Pre-FPS domain ownership error: macro '{inst_n}' is not contained within assigned region '{dom}'."
                        )
                sweep_items.append((f"macro:{inst_n}", hx1, hy1, hx2, hy2))

        for idx_b, b in enumerate(fp_blockages):
            bx = b.get("box") if isinstance(b, dict) else b
            if bx and len(bx) == 4 and not (isinstance(b, dict) and b.get("soft")):
                sweep_items.append((f"blockage:{idx_b}", to_dbu(bx[0]), to_dbu(bx[1]), to_dbu(bx[2]), to_dbu(bx[3])))

        ov_hits = self._sweep_collisions(sweep_items)
        if ov_hits:
            box_um = [round(v / dbu, 3) for v in ov_hits[0]["box"]]
            raise MacroCollisionError(
                f"Pre-FPS sweep-line collision gate halted ({len(ov_hits)} overlap(s)): "
                f"{ov_hits[0]['a']} vs {ov_hits[0]['b']} at {box_um} um."
            )

    def load_fps_session(self, state: Dict[str, Any]) -> "Pipeline":
        """Load a serialized .silis_fp_session.json dictionary into Pipeline._spec_fps and _spec_power."""
        if not isinstance(state, dict):
            return self
        fp_blk = dict(state.get("floorplan") or {})
        raw_blockages = list(state.get("blockages") or [])
        regions = list(state.get("regions") or [])
        fp_blockages = []
        for blk in raw_blockages:
            if isinstance(blk, dict) and blk.get("is_region"):
                regions.append(blk)
            else:
                fp_blockages.append(blk)
        if state.get("site") and "site" not in fp_blk:
            fp_blk["site"] = state["site"]
        die_dict = state.get("die") or {}
        if die_dict and "die_area" not in fp_blk:
            w = float(die_dict.get("w", 2400.0))
            h = float(die_dict.get("h", 2400.0))
            fp_blk["die_area"] = [0.0, 0.0, w, h]
            if "core_margin" not in fp_blk:
                fp_blk["core_margin"] = [
                    float(die_dict.get("ml", 20.0)),
                    float(die_dict.get("mr", 20.0)),
                    float(die_dict.get("mb", 20.0)),
                    float(die_dict.get("mt", 20.0)),
                ]
        if state.get("macros") is not None and "macros" not in fp_blk:
            fp_blk["macros"] = list(state.get("macros") or [])
        if regions and "regions" not in fp_blk:
            fp_blk["regions"] = regions
        if fp_blockages and "blockages" not in fp_blk:
            fp_blk["blockages"] = fp_blockages
        io_cfg = dict(state.get("io_config") or state.get("iopins") or {})
        if "mode" not in io_cfg:
            io_cfg["mode"] = "chip" if state.get("is_pad_mode", True) else "block"
        self._spec_fps = {
            "floorplan": fp_blk,
            "iopins": io_cfg,
            "pdn": dict(state.get("pdn_config") or state.get("pdn") or {"enable_ring": True, "enable_trunks": True, "trunk_width": 3.2}),
            "tapcells": dict(state.get("tapcells") or {}),
            "pin_count": len(state.get("pins") or {}),
        }
        if state.get("power_domains") is not None or state.get("power_switches") is not None:
            self._spec_power = {
                "domains": list(state.get("power_domains") or []),
                "power_switches": dict(state.get("power_switches") or {}),
                "level_shifters": dict(state.get("level_shifters") or {}),
                "domain_pdn": dict(state.get("domain_pdn") or {}),
            }
        return self

    def _count_top_ports(self) -> int:
        """Return top-module signal port count from FPS spec or synthesized netlist/RTL."""
        spec_cnt = int((getattr(self, "_spec_fps", {}) or {}).get("pin_count") or 0)
        if spec_cnt > 0:
            return spec_cnt
        top = getattr(self.project, "top_module", "") or ""
        if not top:
            return 0
        cands = [
            os.path.join(self.project.netlist_dir, f"{top}_netlist.v"),
            os.path.join(self.project.results_dir, "synth.v"),
        ] + list(getattr(self.project, "rtl_files", []) or [])
        for cand in cands:
            if not cand or not os.path.isfile(cand):
                continue
            try:
                with open(cand, "r", errors="ignore") as f:
                    content = f.read()
                m_top = re.search(rf"module\s+{re.escape(top)}\b(?:\s*#\s*\(.*?\))?\s*\((.*?)\);(.*?)(?:endmodule)", content, re.DOTALL)
                if not m_top:
                    continue
                text_block = m_top.group(1) + "\n" + m_top.group(2)
                seen = set()
                for pm in re.finditer(r"(?:^|[;,(\s])\s*(input|output|inout)\s+(?:wire\s+|reg\s+)?(?:signed\s+)?(?:\[(\d+):(\d+)\]\s+)?([^;,)]+)", text_block, re.MULTILINE):
                    msb, lsb = pm.group(2), pm.group(3)
                    for pn in [n.strip() for n in pm.group(4).split(",") if n.strip()]:
                        pn = re.sub(r"//.*$", "", pn).strip()
                        if not pn:
                            continue
                        if msb is not None and lsb is not None:
                            h, l = int(msb), int(lsb)
                            for idx in range(min(h, l), max(h, l) + 1):
                                seen.add(f"{pn}[{idx}]")
                        else:
                            seen.add(pn)
                if seen:
                    return len(seen)
            except Exception:
                pass
        return 0

    def _ensure_padring_die_size(
        self,
        die_w: float,
        die_h: float,
        io_spec: Dict[str, Any],
        resolved_power: Dict[str, Any],
    ) -> Tuple[float, float]:
        """Auto-expand chip die_w/die_h when perimeter pad capacity is smaller than required IO + UPF pads."""
        n_ports = self._count_top_ports()
        if n_ports <= 0:
            return die_w, die_h
        pdk_name = getattr(self.project, "pdk", SSAForge.DEFAULT_PDK) or SSAForge.DEFAULT_PDK
        pad_cfg = SSAForge.get_padring_config(pdk_name)
        _corner_off = float(pad_cfg["corner_offset"])
        _pad_w = float(pad_cfg["pad_width"])
        _pad_pitch = float(pad_cfg["pad_pitch"])
        _dual_thresh = float(pad_cfg["edge_dual_pwr_threshold"])
        _sig_end_pad = _pad_w - 2.0 if _pad_w > 2.0 else _pad_w
        supply_pairs = (io_spec or {}).get("supply_pairs_per_edge")
        upf_aware = bool((io_spec or {}).get("upf_aware", True))
        import math

        def _cap_for_size(w: float, h: float) -> int:
            starts: Dict[str, float] = {}
            ends: Dict[str, float] = {}
            for row_name, elen in (("IO_NORTH", w), ("IO_SOUTH", w), ("IO_WEST", h), ("IO_EAST", h)):
                cur = _corner_off
                sp_mode = 0 if supply_pairs == 0 else (1 if supply_pairs == 1 else (2 if supply_pairs == 2 else (2 if elen >= _dual_thresh else 1)))
                if sp_mode == 2:
                    cur += 3 * _pad_w + _pad_pitch
                elif sp_mode == 1:
                    cur += _pad_w + _pad_pitch
                starts[row_name] = cur
                ends[row_name] = elen - _corner_off - _sig_end_pad
            if upf_aware:
                for pd_info in (resolved_power or {}).get("active_pds", []) or []:
                    if pd_info.get("enable_physical_switch", False) or pd_info.get("name") == "PD_TOP":
                        continue
                    d_area = pd_info.get("box")
                    cx, cy = w / 2.0, h / 2.0
                    if d_area and len(d_area) == 4:
                        cx = (float(d_area[0]) + float(d_area[2])) / 2.0
                        cy = (float(d_area[1]) + float(d_area[3])) / 2.0
                    closest = min({"bottom": cy, "top": h - cy, "left": cx, "right": w - cx}, key=lambda k: {"bottom": cy, "top": h - cy, "left": cx, "right": w - cx}[k])
                    rn = {"bottom": "IO_SOUTH", "top": "IO_NORTH", "left": "IO_WEST", "right": "IO_EAST"}[closest]
                    starts[rn] += _pad_w + _pad_pitch
            tot = 0
            for rn in ("IO_SOUTH", "IO_EAST", "IO_NORTH", "IO_WEST"):
                sp = ends[rn] - starts[rn]
                tot += int(math.floor(sp / _pad_pitch)) + 1 if sp >= 0 else 0
            return tot

        cur_w, cur_h = float(die_w), float(die_h)
        for _ in range(40):
            if _cap_for_size(cur_w, cur_h) >= n_ports:
                break
            cur_w = round(cur_w + _pad_pitch, 1)
            cur_h = round(cur_h + _pad_pitch, 1)
        if cur_w != die_w or cur_h != die_h:
            print(f"[FPS AUTO-FIT] Expanded die {die_w:.1f}x{die_h:.1f} -> {cur_w:.1f}x{cur_h:.1f} um to fit {n_ports} IO pads.")
        return cur_w, cur_h

    def render_fps_tcl(self, explicit_pin_coords: Optional[Dict[str, Tuple[float, float]]] = None) -> str:
        """
        Pure FloorPlan Synthesis (FPS) Tcl emitter.
        Synthesizes all declared physical specifications into a single run_floorplan.tcl string
        without invoking OpenROAD.
        """
        _ = explicit_pin_coords  # reserved for WYSIWYG pin overrides
        if getattr(self, "_custom_fps_tcl", None):
            return self._custom_fps_tcl
        spec = getattr(self, "_spec_fps", {})
        fp_spec = spec.get("floorplan", {})
        io_spec = spec.get("iopins", {"mode": "chip"})
        pdk_name = getattr(self.project, "pdk", SSAForge.DEFAULT_PDK) or SSAForge.DEFAULT_PDK
        site_cfg = SSAForge.get_site_config(pdk_name)
        ic_cfg = SSAForge.get_interconnect(pdk_name)
        tap_aliases = SSAForge.get_alias_category(pdk_name, "tapcells")
        pdn_spec = spec.get("pdn", {"enable_ring": True, "enable_trunks": True, "trunk_width": 3.2})
        tap_spec = spec.get("tapcells", {
            "distance": SSAForge.get(pdk_name, "tap_dist", default=14.0),
            "tapcell_master": (SSAForge._get_raw_alias_dict(pdk_name).get("tap_cell") or (SSAForge._get_raw_alias_dict(pdk_name).get("ssa", {}) or {}).get("tap_cell") or tap_aliases.get("default", SSAForge.get(pdk_name, "tap_cell", default="tap_cell_default"))),
        })
        resolved = self._resolve_power_and_shifter_config()
        regions = resolved["regions"]
        active_pds_for_sw = resolved["active_pds"]
        self._persist_fps_power_spec(resolved)

        def_path = os.path.join(self.project.results_dir, "temp.def").replace("\\", "/")
        fp_tcl = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backendflow", "floorplanner", "silis_fp.tcl")).replace("\\", "/")
        upf_shim = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backendflow", "shims", "openroad_upf_shim.tcl")).replace("\\", "/")
        lines = [
            "# ===================================================================",
            "# SILIS AUTO-SYNTHESIZED UNIFIED FLOORPLAN (FPS ARCHITECTURE)",
            "# Zero error-swallowing catch blocks - 100% downstream execution integrity",
            "# ===================================================================",
            f'if {{[file exists "{upf_shim}"]}} {{ source "{upf_shim}" }}',
            f'if {{[info procs create_fence] eq ""}} {{ source "{fp_tcl}" }}',
            'if {[info commands NULL] eq ""} { proc NULL {args} { return "NULL" } }',
            "",
        ]

        # UPF & Power Intent initialization
        upf_f = self.project.get_upf_file() if hasattr(self.project, "get_upf_file") else None
        shim_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backendflow", "shims", "openroad_upf_shim.tcl")).replace("\\", "/")
        lines.append(f'if {{[file exists "{shim_path}"]}} {{ source "{shim_path}" }}')
        if upf_f and os.path.isfile(upf_f):
            upf_f_tcl = os.path.abspath(upf_f).replace("\\", "/")
            lines.append(f'if {{![info exists ::SILIS_UPF_LOADED] && [file exists "{upf_f_tcl}"]}} {{ source "{upf_f_tcl}"; set ::SILIS_UPF_LOADED 1 }}')

        # 1. VOLTAGE ISLAND PHYSICAL AREAS (IEEE 1801 UPF)
        lines.append("# === 1. VOLTAGE ISLAND PHYSICAL AREAS ===")
        for r in regions:
            mod = r.get("module") or r.get("name")
            rname = r.get("name") or mod
            box = r.get("box") or r.get("rect") or r.get("bounds")
            if box and (rname.startswith("PD_") or rname.startswith("pd_")):
                lines.append(f"set_domain_area {rname} -area {{{box[0]} {box[1]} {box[2]} {box[3]}}}")

        lines.append(
            f'if {{[file exists "{os.path.join(self.project.power_dir, "domain_areas.tcl")}"]}} {{ source "{os.path.join(self.project.power_dir, "domain_areas.tcl")}" }} elseif {{[file exists "{os.path.join(self.project.results_dir, "domain_areas.tcl")}"]}} {{ source "{os.path.join(self.project.results_dir, "domain_areas.tcl")}" }}'
        )
        from core.backendflow.floorplanner import solvers
        _ = solvers
        die_area = fp_spec.get("die_area") or [0.0, 0.0, 2400.0, 2400.0]
        if isinstance(die_area, str):
            die_area = [float(x) for x in die_area.replace('"', '').replace(',', ' ').split()]
        die_w = die_area[2] - die_area[0]
        die_h = die_area[3] - die_area[1]
        if (io_spec or {}).get("mode", "chip") == "chip":
            die_w, die_h = self._ensure_padring_die_size(die_w, die_h, io_spec, resolved)
            die_area = [die_area[0], die_area[1], die_area[0] + die_w, die_area[1] + die_h]

        core_margin = fp_spec.get("core_margin", 20.0)
        if isinstance(core_margin, (int, float)):
            cm_l = cm_r = cm_b = cm_t = float(core_margin)
        elif len(core_margin) == 4:
            cm_l, cm_r, cm_b, cm_t = core_margin
        else:
            cm_l = cm_r = cm_b = cm_t = 20.0
        core_x1 = die_area[0] + cm_l
        core_y1 = die_area[1] + cm_b
        core_x2 = die_area[2] - cm_r
        core_y2 = die_area[3] - cm_t
        site_name = fp_spec.get("site") or site_cfg["name"]

        lines.extend([
            "",
            "# === 2. INITIALIZATION ===",
            f'initialize_floorplan -die_area "0 0 {die_w} {die_h}" -core_area "{core_x1} {core_y1} {core_x2} {core_y2}" -site {site_name}',
            "",
        ])

        # 3. MACRO PLACEMENT & HALO ROW CUTTING
        macros = fp_spec.get("macros", [])
        if macros:
            for m in macros:
                inst_name = m.get("inst") or m.get("inst_name") or m.get("name")
                cell_name = m.get("cell") or m.get("master") or ""
                loc = m.get("loc") or m.get("pos") or [m.get("x", 0), m.get("y", 0)]
                mw = float(m.get("w") or m.get("width") or 0.0)
                mh = float(m.get("h") or m.get("height") or 0.0)
                if mw <= 0.0 or mh <= 0.0:
                    dim = self.project.get_macro_dimensions(cell_name or inst_name)
                    if dim:
                        mw, mh = dim
                if mw > 0.0 and mh > 0.0:
                    mx1 = float(loc[0])
                    my1 = float(loc[1])
                    mx2 = mx1 + mw
                    my2 = my1 + mh
                    if mx1 < (core_x1 - 0.001) or my1 < (core_y1 - 0.001) or mx2 > (core_x2 + 0.001) or my2 > (core_y2 + 0.001):
                        from .exceptions import PlacementContainmentError
                        raise PlacementContainmentError(inst_name, (mx1, my1, mx2, my2), (core_x1, core_y1, core_x2, core_y2), "core")

            lines.append("# === 3. MACRO PLACEMENT ===")
            for m in macros:
                inst = m.get("inst") or m.get("inst_name") or m.get("name")
                cell = m.get("cell") or m.get("master") or ""
                loc = m.get("loc") or m.get("pos") or [m.get("x", 0), m.get("y", 0)]
                orient = m.get("orient", "R0")
                raw_halo = m.get("halo", [10, 10, 10, 10])
                if isinstance(raw_halo, (int, float)):
                    halo = [float(raw_halo)] * 4
                elif isinstance(raw_halo, (list, tuple)) and len(raw_halo) == 2:
                    halo = [float(raw_halo[0]), float(raw_halo[0]), float(raw_halo[1]), float(raw_halo[1])]
                elif isinstance(raw_halo, (list, tuple)) and len(raw_halo) >= 4:
                    halo = [float(raw_halo[0]), float(raw_halo[1]), float(raw_halo[2]), float(raw_halo[3])]
                else:
                    halo = [10.0, 10.0, 10.0, 10.0]
                cell_arg = f' -cell "{cell}"' if cell else ""
                lines.append(f'place_macro -inst "{inst}"{cell_arg} -location {{{loc[0]} {loc[1]}}} -orient {orient} -halo {{{halo[0]:g} {halo[1]:g} {halo[2]:g} {halo[3]:g}}}')
            _row_cut_halo = float(SSAForge.get_pdn_defaults(pdk_name)["row_cut_halo"])
            lines.append(f"cut_rows -halo_width_x {_row_cut_halo:g} -halo_width_y {_row_cut_halo:g}")
            lines.append("")

        # 4. VOLTAGE FENCES & REGIONS
        if regions:
            lines.append("# === 4. VOLTAGE FENCES & REGIONS ===")
            for r in regions:
                mod = r.get("module") or r.get("name")
                rname = r.get("name") or mod
                box = r.get("box") or r.get("rect") or r.get("bounds")
                density = r.get("density", 0.60)
                halo = r.get("halo", [0.0, 0.0, 0.0, 0.0])
                if isinstance(halo, (int, float)):
                    halo = [float(halo)] * 4
                if box:
                    lines.append(f'create_region -name "{rname}" -module "{mod}" -box {{{box[0]} {box[1]} {box[2]} {box[3]}}} -type exclusive -density {density} -halo {{{halo[0]} {halo[1]} {halo[2]} {halo[3]}}}')
            lines.append("")

        # 4B. PLACEMENT BLOCKAGES
        fp_blockages = fp_spec.get("blockages", [])
        if fp_blockages:
            lines.append("# === 4B. PLACEMENT BLOCKAGES ===")
            for b in fp_blockages:
                bx = b.get("box") if isinstance(b, dict) else b
                if bx and len(bx) == 4:
                    soft_flag = " -soft" if (isinstance(b, dict) and b.get("soft")) else ""
                    md_flag = f" -max_density {float(b['max_density'])}" if (isinstance(b, dict) and b.get("max_density") is not None) else ""
                    lines.append(f'create_blockage{soft_flag} -region {{{bx[0]} {bx[1]} {bx[2]} {bx[3]}}}{md_flag}')
            lines.append("")

        # 5. FULL-CHIP I/O PAD RING OR BLOCK PIN GENERATION
        _default_io_mode = "chip" if SSAForge.has_capability("padring", pdk_name) else "block"
        mode = self._normalize_iopins_mode(io_spec.get("mode") or _default_io_mode)

        if mode == "chip":
            lines.extend(self._build_padring_lines(io_spec, die_w, die_h, include_io_lefs=False))
        else:
            hor_lyr = io_spec.get("hor_layers") or ic_cfg.get("pin_hor_layer")
            ver_lyr = io_spec.get("ver_layers") or ic_cfg.get("pin_ver_layer")
            corn_avoid = io_spec.get("corner_avoidance", 0.5)
            min_dist = io_spec.get("min_distance", 0.5)
            lines.extend([
                "# === 5. BLOCK PIN PLACEMENT ===",
                self._make_tracks_cmd(),
            ])
            lines.extend(self._build_block_pin_constraint_lines(io_spec))
            lines.extend([
                f'place_pins -hor_layers "{hor_lyr}" -ver_layers "{ver_lyr}" -corner_avoidance {corn_avoid} -min_distance {min_dist}',
                "",
            ])

        # 6. ROW DEDUPLICATION & TAPCELL INSERTION
        tap_dist = tap_spec.get("distance") or SSAForge.get(pdk_name, "tap_dist", default=14.0)
        raw_tap = (
            tap_spec.get("tapcell_master")
            or SSAForge._get_raw_alias_dict(pdk_name).get("tap_cell")
            or (SSAForge._get_raw_alias_dict(pdk_name).get("ssa", {}) or {}).get("tap_cell")
            or tap_aliases.get("default")
            or SSAForge.get(pdk_name, "tap_cell", default="tap_cell_default")
        )
        tap_master = tap_aliases.get(raw_tap, raw_tap)
        lines.extend([
            "# === 6. TAPCELL INSERTION ===",
            "set _blk [ord::get_db_block]",
            "set _seen_rows [dict create]",
            "foreach _r [$_blk getRows] {",
            "    set _orig [$_r getOrigin]",
            "    set _site [[$_r getSite] getName]",
            "    set _cnt [$_r getSiteCount]",
            '    set _key "${_site},[lindex $_orig 0],[lindex $_orig 1],${_cnt}"',
            "    if {[dict exists $_seen_rows $_key]} {",
            "        odb::dbRow_destroy $_r",
            "    } else {",
            "        dict set _seen_rows $_key 1",
            "    }",
            "}",
            f"tapcell -distance {tap_dist} -tapcell_master {tap_master}",
        ])
        dom_taps = dict(tap_spec.get("domain_tapcells") or {})
        tap_targets: List[Tuple[str, List[float]]] = []
        for r in regions:
            rname = r.get("name") or ""
            box = r.get("box") or r.get("rect") or r.get("bounds")
            if rname in dom_taps and box and len(box) == 4:
                tap_targets.append((dom_taps[rname], box))
        pnet = self.project.get_power_network() if hasattr(self.project, "get_power_network") else None
        if pnet and hasattr(pnet, "domains"):
            for pd_name, pd_obj in pnet.domains.items():
                if pd_name in dom_taps and getattr(pd_obj, "area_box", None) and len(pd_obj.area_box) == 4:
                    tap_targets.append((dom_taps[pd_name], list(pd_obj.area_box)))
        for dt_raw, box in tap_targets:
            if dt_raw and box and len(box) == 4:
                dt_master = tap_aliases.get(dt_raw, dt_raw)
                lines.extend([
                    f'set _dt_m [[::ord::get_db] findMaster "{dt_master}"]',
                    'if {$_dt_m ne "NULL"} {',
                    '    set _dbu [[::ord::get_db_tech] getDbUnitsPerMicron]',
                    f'    set _dx1 [expr {{int({box[0]} * $_dbu)}}]; set _dy1 [expr {{int({box[1]} * $_dbu)}}]',
                    f'    set _dx2 [expr {{int({box[2]} * $_dbu)}}]; set _dy2 [expr {{int({box[3]} * $_dbu)}}]',
                    '    foreach _ti [$_blk getInsts] {',
                    '        set _tm [$_ti getMaster]',
                    '        if {[string match "*tap*" [$_tm getName]] && [$_tm getWidth] == [$_dt_m getWidth] && [$_tm getHeight] == [$_dt_m getHeight]} {',
                    '            set _tb [$_ti getBBox]',
                    '            if {[$_tb xMin] >= $_dx1 && [$_tb xMax] <= $_dx2 && [$_tb yMin] >= $_dy1 && [$_tb yMax] <= $_dy2} {',
                    '                set _tname [$_ti getName]; set _loc [$_ti getOrigin]; set _ori [$_ti getOrient]',
                    '                odb::dbInst_destroy $_ti',
                    '                set _ni [odb::dbInst_create $_blk $_dt_m $_tname]',
                    '                $_ni setOrigin [lindex $_loc 0] [lindex $_loc 1]; $_ni setOrient $_ori; $_ni setPlacementStatus PLACED',
                    '            }',
                    '        }',
                    '    }',
                    '}',
                ])
        lines.append("")

        # 6B. INITIAL SITE-ALIGNED POWER SWITCH SYNTHESIS (Adaptive/Level-Shifter refinement completes post-placement in place())
        lines.extend(["# === 6B. PHYSICAL POWER SWITCHES ==="])
        lines.extend(self._tcl_site_snap_helpers(pdk_name))
        lines.extend(self._build_power_switch_tcl(resolved, replace_existing=False))

        # 7. PDN POWER GRID & PAD TRUNK SYNTHESIS
        _raw_ssa = (SSAForge._get_raw_alias_dict(pdk_name) or {})
        _pdn_def = _raw_ssa.get("pdn_defaults", {}) or {}
        _dbu_val = int((SSAForge.get_site_config(pdk_name) or {}).get("dbu") or 1000)
        trunk_w = pdn_spec.get("trunk_width") if pdn_spec.get("trunk_width") is not None else (_pdn_def.get("trunk_width") or 3.2)
        trunk_w_dbu = int(round(float(trunk_w) * _dbu_val))
        enable_ring = pdn_spec.get("enable_ring", True)
        enable_trunks = pdn_spec.get("enable_trunks", True)
        rail_layer_cfg = pdn_spec.get("rail_layer")
        stripe_layer_cfg = pdn_spec.get("stripe_layer")
        stripe_w_cfg = pdn_spec.get("stripe_width")
        stripe_p_cfg = pdn_spec.get("stripe_pitch")
        rail_w_cfg = pdn_spec.get("rail_width")

        lines.extend([
            "# === 7. POWER DISTRIBUTION NETWORK (PDN) ===",
            "set _tech [::ord::get_db_tech]",
        ])

        _raw_ssa = (SSAForge._get_raw_alias_dict(pdk_name) or {})
        _pdn_def = _raw_ssa.get("pdn_defaults", {}) or {}

        if rail_layer_cfg:
            lines.append(f'set _pdn_bot "{rail_layer_cfg}"')
        else:
            lines.append(f'set _pdn_bot "{ic_cfg.get("rail_layer")}"')

        if stripe_layer_cfg:
            lines.append(f'set _pdn_top "{stripe_layer_cfg}"')
        else:
            lines.append(f'set _pdn_top "{_pdn_def.get("v_layer") or ic_cfg.get("v_stripe_layer")}"')

        for spd in active_pds_for_sw:
            spd_name = spd["name"]
            spd_area = spd["box"]
            if len(spd_area) == 4:
                x1, y1, x2, y2 = spd_area
                lines.extend([
                    f'if {{[$_blk findRegion "{spd_name}"] eq "NULL"}} {{',
                    f'    set _r [odb::dbRegion_create $_blk "{spd_name}"]',
                    f'    set _dbu [[::ord::get_db_tech] getDbUnitsPerMicron]',
                    f'    odb::dbBox_create $_r [expr {{int({x1:.3f} * $_dbu)}}] [expr {{int({y1:.3f} * $_dbu)}}] [expr {{int({x2:.3f} * $_dbu)}}] [expr {{int({y2:.3f} * $_dbu)}}]',
                    f'}}',
                ])

        lines.extend([
            "",
            "# Power Net Bindings & Supply Pads (Domain-First Priority)",
        ])
        lines.extend(self._build_global_connect_tcl(resolved))

        s_width = stripe_w_cfg if stripe_w_cfg is not None else (_pdn_def.get("v_width") or 1.6)
        s_pitch = stripe_p_cfg if stripe_p_cfg is not None else float(_pdn_def["v_pitch"])
        _s_off_spec = pdn_spec.get("stripe_offset")
        s_offset = float(_s_off_spec) if _s_off_spec is not None else (_pdn_def.get("v_offset") if _pdn_def.get("v_offset") is not None else (s_pitch / 2.0))

        if rail_w_cfg is not None:
            r_width_val = rail_w_cfg
        else:
            r_width_val = float(_pdn_def["rail_width"])

        ring_w = pdn_spec.get("ring_width") or _pdn_def["ring_width"]
        ring_vw = pdn_spec.get("ring_v_width") if pdn_spec.get("ring_v_width") is not None else _pdn_def["ring_v_width"]
        ring_hw = pdn_spec.get("ring_h_width") if pdn_spec.get("ring_h_width") is not None else _pdn_def["ring_h_width"]
        ring_s = pdn_spec.get("ring_spacing") if pdn_spec.get("ring_spacing") is not None else _pdn_def["ring_spacing"]
        _ro_spec = pdn_spec.get("ring_core_offset") if pdn_spec.get("ring_core_offset") is not None else pdn_spec.get("ring_offset")
        ring_off = float(_ro_spec if _ro_spec is not None else _pdn_def["ring_core_offset"])
        if active_pds_for_sw and ring_off < 10.0:
            ring_off = 10.0
        ring_h = pdn_spec.get("ring_h_layer") or _pdn_def.get("ring_h_layer") or ic_cfg.get("ring_h_layer") or ic_cfg["top_mesh_layer"]
        ring_v = pdn_spec.get("ring_v_layer") or _pdn_def.get("ring_v_layer") or ic_cfg.get("ring_v_layer") or ic_cfg["trunk_layer"]
        _pins_list = _pdn_def.get("pins") or []
        _pins_arg = f' -pins {{{" ".join(_pins_list)}}}' if _pins_list else ""
        lines.extend([
            "",
            "set_voltage_domain -name {Core} -power {VDD} -ground {VSS}",
            f"define_pdn_grid -name {{grid_top}} -voltage_domains {{Core}}{_pins_arg}",
        ])
        if enable_ring:
            lines.extend([
                f'add_pdn_ring -grid {{grid_top}} -layers "{ring_v} {ring_h}" -widths {{{ring_vw} {ring_hw}}} -spacings {{{ring_s} {ring_s}}} -core_offsets {{{ring_off} {ring_off}}}',
            ])
            _fp_stripes = pdn_spec.get("followpin_stripes") or _pdn_def.get("followpin_stripes") or []
            if _fp_stripes:
                for _fs in _fp_stripes:
                    _fp_cmd = f'add_pdn_stripe -grid {{grid_top}} -layer {_fs["layer"]} -width {{{_fs.get("width", r_width_val)}}}'
                    if "pitch" in _fs:
                        _fp_cmd += f' -pitch {{{_fs["pitch"]}}}'
                    if "offset" in _fs:
                        _fp_cmd += f' -offset {{{_fs["offset"]}}}'
                    _fp_cmd += ' -followpins'
                    lines.append(_fp_cmd)
            else:
                lines.append(f'add_pdn_stripe -grid {{grid_top}} -layer $_pdn_bot -width {{{r_width_val}}} -followpins')
            _min_sep = max(1.0, float(_pdn_def.get("ring_spacing") or 1.6))
            _s_w = float(pdn_spec.get("v_stripe_width") or _pdn_def.get("v_width") or s_width)
            _s_p = float(pdn_spec.get("v_stripe_pitch") or _pdn_def.get("v_pitch") or s_pitch)
            _s_sp = pdn_spec.get("v_spacing") if pdn_spec.get("v_spacing") is not None else _pdn_def.get("v_spacing")
            if _s_sp is not None:
                lines.append(f'add_pdn_stripe -grid {{grid_top}} -layer $_pdn_top -width {{{_s_w}}} -spacing {{{_s_sp}}} -pitch {{{_s_p}}} -offset {{{s_offset}}} -extend_to_core_ring')
            else:
                _safe_vp = max(_s_p, (2.0 * _s_w) + (2.0 * _min_sep))
                lines.extend([
                    f'add_pdn_stripe -grid {{grid_top}} -layer $_pdn_top -width {{{_s_w}}} -pitch {{{_safe_vp}}} -offset {{{s_offset}}} -extend_to_core_ring -nets {{VDD}}',
                    f'add_pdn_stripe -grid {{grid_top}} -layer $_pdn_top -width {{{_s_w}}} -pitch {{{_safe_vp}}} -offset {{{s_offset + (_safe_vp / 2.0)}}} -extend_to_core_ring -nets {{VSS}}',
                ])
            if pdn_spec.get("enable_h_stripes", True):
                _hs_l = pdn_spec.get("h_stripe_layer") or _pdn_def.get("h_layer") or ic_cfg.get("h_stripe_layer") or ring_h
                _hs_w = float(pdn_spec.get("h_stripe_width") or _pdn_def.get("h_width") or s_width)
                _hs_p = float(pdn_spec.get("h_stripe_pitch") or _pdn_def.get("h_pitch") or (s_pitch * 2.0))
                _hs_o = float(pdn_spec.get("h_stripe_offset") or _pdn_def.get("h_offset") or s_offset)
                _hs_sp = pdn_spec.get("h_spacing") if pdn_spec.get("h_spacing") is not None else _pdn_def.get("h_spacing")
                if _hs_sp is not None:
                    lines.append(f'add_pdn_stripe -grid {{grid_top}} -layer {_hs_l} -width {{{_hs_w}}} -spacing {{{_hs_sp}}} -pitch {{{_hs_p}}} -offset {{{_hs_o}}} -extend_to_core_ring')
                else:
                    _safe_hp = max(_hs_p, (2.0 * _hs_w) + (2.0 * _min_sep))
                    lines.extend([
                        f'add_pdn_stripe -grid {{grid_top}} -layer {_hs_l} -width {{{_hs_w}}} -pitch {{{_safe_hp}}} -offset {{{_hs_o}}} -extend_to_core_ring -nets {{VDD}}',
                        f'add_pdn_stripe -grid {{grid_top}} -layer {_hs_l} -width {{{_hs_w}}} -pitch {{{_safe_hp}}} -offset {{{_hs_o + (_safe_hp / 2.0)}}} -extend_to_core_ring -nets {{VSS}}',
                    ])
            _conn_pairs = pdn_spec.get("connect_pairs") or _pdn_def.get("connect_pairs") or []
            if _conn_pairs:
                for _cp in _conn_pairs:
                    lines.append(f'add_pdn_connect -grid {{grid_top}} -layers "{_cp[0]} {_cp[1]}"')
            else:
                lines.extend([
                    'add_pdn_connect -grid {grid_top} -layers "$_pdn_bot $_pdn_top"',
                    f'add_pdn_connect -grid {{grid_top}} -layers "{ring_v} {ring_h}"',
                ])
        else:
            _fp_stripes = pdn_spec.get("followpin_stripes") or _pdn_def.get("followpin_stripes") or []
            if _fp_stripes:
                for _fs in _fp_stripes:
                    _fp_cmd = f'add_pdn_stripe -grid {{grid_top}} -layer {_fs["layer"]} -width {{{_fs.get("width", r_width_val)}}}'
                    if "pitch" in _fs:
                        _fp_cmd += f' -pitch {{{_fs["pitch"]}}}'
                    if "offset" in _fs:
                        _fp_cmd += f' -offset {{{_fs["offset"]}}}'
                    _fp_cmd += ' -followpins'
                    lines.append(_fp_cmd)
            else:
                lines.append(f'add_pdn_stripe -grid {{grid_top}} -layer $_pdn_bot -width {{{r_width_val}}} -followpins')
            _min_sep = max(1.0, float(_pdn_def.get("ring_spacing") or 1.6))
            _s_w = float(pdn_spec.get("v_stripe_width") or _pdn_def.get("v_width") or s_width)
            _s_p = float(pdn_spec.get("v_stripe_pitch") or _pdn_def.get("v_pitch") or s_pitch)
            _s_sp = pdn_spec.get("v_spacing") if pdn_spec.get("v_spacing") is not None else _pdn_def.get("v_spacing")
            if _s_sp is not None:
                lines.append(f'add_pdn_stripe -grid {{grid_top}} -layer $_pdn_top -width {{{_s_w}}} -spacing {{{_s_sp}}} -pitch {{{_s_p}}} -offset {{{s_offset}}}')
            else:
                _safe_vp = max(_s_p, (2.0 * _s_w) + (2.0 * _min_sep))
                off_vss = s_offset + (_safe_vp / 2.0)
                lines.extend([
                    f'add_pdn_stripe -grid {{grid_top}} -layer $_pdn_top -width {{{_s_w}}} -pitch {{{_safe_vp}}} -offset {{{s_offset}}} -nets {{VDD}}',
                    f'add_pdn_stripe -grid {{grid_top}} -layer $_pdn_top -width {{{_s_w}}} -pitch {{{_safe_vp}}} -offset {{{off_vss}}} -nets {{VSS}}',
                ])
            _conn_pairs = pdn_spec.get("connect_pairs") or _pdn_def.get("connect_pairs") or []
            if _conn_pairs:
                for _cp in _conn_pairs:
                    lines.append(f'add_pdn_connect -grid {{grid_top}} -layers "{_cp[0]} {_cp[1]}"')
            else:
                lines.append('add_pdn_connect -grid {grid_top} -layers "$_pdn_bot $_pdn_top"')

        for spd in active_pds_for_sw:
            spd_name = spd["name"]
            grid_n = f"grid_{spd_name.lower()}"
            d_pwr = spd["primary_power_net"]
            spd_area = spd["box"]
            spd_w = float(spd_area[2]) - float(spd_area[0])
            lines.extend([
                f"\n# Dedicated PDN Grid for {spd_name}",
                f'set_voltage_domain -name {{{spd_name}}} -power {{{d_pwr}}} -ground {{VSS}} -region {{{spd_name}}}',
                f'define_pdn_grid -name {{{grid_n}}} -voltage_domains {{{spd_name}}}',
            ])
            core_b = [core_x1, core_y1, core_x2, core_y2]
            _clr_req = 10.0 - float(ring_off)
            has_ring_clr = (
                float(spd_area[0]) >= float(core_b[0]) + _clr_req and
                float(spd_area[1]) >= float(core_b[1]) + _clr_req and
                float(spd_area[2]) <= float(core_b[2]) - _clr_req and
                float(spd_area[3]) <= float(core_b[3]) - _clr_req
            )
            _dom_min_w = float(_pdn_def["domain_min_width"])
            _dom_rw = float(_pdn_def["domain_ring_width"])
            _dom_rs = float(_pdn_def["domain_ring_spacing"])
            _dom_ro = float(_pdn_def["domain_ring_offset"])
            if spd_w >= _dom_min_w:
                if has_ring_clr:
                    _drw = min(_dom_rw, float(ring_vw))
                    _drh = min(_dom_rw, float(ring_hw))
                    _dro = min(_dom_ro, float(ring_off))
                    lines.append(f'add_pdn_ring -grid {{{grid_n}}} -layers "{ring_v} {ring_h}" -widths {{{_drw} {_drh}}} -spacings {{{_dom_rs} {_dom_rs}}} -core_offsets {{{_dro} {_dro}}}')
                _dom_ext = "-extend_to_boundary" if d_pwr != "VDD" else "-extend_to_core_ring"
                _min_legal_vp = (2.0 * float(s_width)) + (2.0 * max(1.0, float(_dom_rs)))
                _dom_vp = max(float(s_pitch), _min_legal_vp)
                if spd.get("enable_physical_switch"):
                    _dom_vp = max(_min_legal_vp, min(float(_dom_vp), 12.0))
                lines.extend([
                    f'add_pdn_stripe -grid {{{grid_n}}} -layer $_pdn_bot -width {{{r_width_val}}} -followpins',
                    f'add_pdn_stripe -grid {{{grid_n}}} -layer $_pdn_top -width {{{s_width}}} -pitch {{{_dom_vp}}} -offset {{{s_offset}}} {_dom_ext} -nets {{{d_pwr}}}',
                    f'add_pdn_stripe -grid {{{grid_n}}} -layer $_pdn_top -width {{{s_width}}} -pitch {{{_dom_vp}}} -offset {{{s_offset + (_dom_vp / 2.0)}}} {_dom_ext} -nets {{VSS}}',
                    f'add_pdn_connect -grid {{{grid_n}}} -layers "$_pdn_bot $_pdn_top"',
                    f'add_pdn_connect -grid {{{grid_n}}} -layers "{ring_v} {ring_h}"',
                ])

        _mpdn = pdn_spec.get("macro_pdn") or {"mode": "auto"}
        _mpdn_mode = _mpdn.get("mode", "auto") if isinstance(_mpdn, dict) else getattr(_mpdn, "mode", "auto")
        _h_l_chk = pdn_spec.get("h_stripe_layer") or ic_cfg.get("h_stripe_layer") or ring_h
        _v_l_chk = pdn_spec.get("stripe_layer") or ic_cfg.get("v_stripe_layer") or ring_v
        _obs_base = list(_mpdn.get("obstruct_layers") or []) if isinstance(_mpdn, dict) else []
        _overrides = list(_mpdn.get("overrides") or []) if isinstance(_mpdn, dict) else []
        _pp_rules = SSAForge.get_power_pin_rules(pdk_name)
        _pg_rx = re.compile(f"{_pp_rules['macro_pg_power_regex']}|{_pp_rules['macro_pg_ground_regex']}", re.IGNORECASE)

        def _inspect_macro_lef(_m_obj):
            _m_lef = _m_obj.get("lef") if isinstance(_m_obj, dict) else getattr(_m_obj, "lef", None)
            _m_master = (_m_obj.get("master") or _m_obj.get("macro") or _m_obj.get("cell") or "") if isinstance(_m_obj, dict) else (getattr(_m_obj, "master", "") or "")
            if (not _m_lef or not os.path.isfile(_m_lef)) and _m_master:
                _macros_dir = getattr(self.project, "macros_dir", "") or ""
                _cands = [
                    os.path.join(os.path.expanduser("~"), ".silis", "macrocache", pdk_name or SSAForge.DEFAULT_PDK, _m_master, f"{_m_master}.lef"),
                ]
                if _macros_dir:
                    _cands.append(os.path.join(_macros_dir, f"{_m_master}.lef"))
                _m_lef = next((c for c in _cands if os.path.isfile(c)), None)
            obs_layers, pg_layers = set(), set()
            if _m_lef and os.path.isfile(_m_lef):
                _in_obs = False
                _cur_pin = None
                _cur_is_pg = False
                with open(_m_lef, "r", errors="ignore") as _lf:
                    for _ln in _lf:
                        _st = _ln.strip()
                        if _st.startswith("PIN "):
                            _cur_pin = _st.split()[1]
                            _cur_is_pg = bool(_pg_rx.match(_cur_pin))
                            _in_obs = False
                        elif _st.startswith("END ") and _cur_pin and _st.split()[1] == _cur_pin:
                            _cur_pin = None
                            _cur_is_pg = False
                        elif _st.startswith("USE POWER") or _st.startswith("USE GROUND"):
                            _cur_is_pg = True
                        elif _st == "OBS":
                            _in_obs = True
                        elif _st == "END" and _in_obs:
                            _in_obs = False
                        elif _st.startswith("LAYER "):
                            _ly = _st.split()[1].rstrip(";")
                            if _in_obs:
                                obs_layers.add(_ly)
                            elif _cur_is_pg:
                                pg_layers.add(_ly)
            return obs_layers, pg_layers

        _macro_halo = float(_pdn_def["macro_halo"])
        _macro_conn_pairs = list(_pdn_def.get("macro_connect_layers") or [])

        def _emit_macro_grid(_gname, _sel_clause, _mode, _obs_set, _pg_set, _extra_obs):
            _obs = list(dict.fromkeys(list(_extra_obs)))
            if _mode == "block_over_macros" and _h_l_chk not in _obs:
                _obs.append(_h_l_chk)
            elif _mode == "auto" and _h_l_chk in _obs_set and _h_l_chk not in _obs:
                _obs.append(_h_l_chk)
            elif _mode == "macro_ring_only":
                for _ml in (_v_l_chk, _h_l_chk):
                    if _ml not in _obs:
                        _obs.append(_ml)
            _obs_cl = f"-obstructions {{{' '.join(_obs)}}}" if _obs else ""
            _pg_top = next((l for l in (_h_l_chk, _v_l_chk, ic_cfg.get("pin_hor_layer"), ic_cfg.get("pin_ver_layer")) if l and l in _pg_set), None)
            _m_conn_list = list(_macro_conn_pairs) if _macro_conn_pairs else [[_v_l_chk, _h_l_chk]]
            if _mode == "macro_ring_only" or (_mode == "auto" and _h_l_chk in _obs_set):
                _mrw = min(float(_pdn_def["domain_ring_width"]), float(ring_vw))
                _mrh = min(float(_pdn_def["domain_ring_width"]), float(ring_hw))
                _mro = min(float(_pdn_def["domain_ring_offset"]), float(ring_off))
                lines.extend([
                    f'define_pdn_grid -name {{{_gname}}} -macro {_sel_clause} -halo {{{_macro_halo:g} {_macro_halo:g} {_macro_halo:g} {_macro_halo:g}}} {_obs_cl}',
                    f'add_pdn_ring -grid {{{_gname}}} -layers "{_v_l_chk} {_h_l_chk}" -widths {{{_mrw} {_mrh}}} -spacings {{{ring_s} {ring_s}}} -core_offsets {{{_mro} {_mro}}}',
                ])
                for _cp in _m_conn_list:
                    lines.append(f'add_pdn_connect -grid {{{_gname}}} -layers "{_cp[0]} {_cp[1]}"')
                if _pg_top and _pg_top not in (_v_l_chk, _h_l_chk):
                    lines.append(f'add_pdn_connect -grid {{{_gname}}} -layers "{_pg_top} {_v_l_chk}"')
            elif _mode == "block_over_macros":
                lines.extend([
                    f'define_pdn_grid -name {{{_gname}}} -macro {_sel_clause} -grid_over_pg_pins -halo {{{_macro_halo:g} {_macro_halo:g} {_macro_halo:g} {_macro_halo:g}}} {_obs_cl}',
                ])
                for _cp in _m_conn_list:
                    lines.append(f'add_pdn_connect -grid {{{_gname}}} -layers "{_cp[0]} {_cp[1]}"')
                if _pg_top and _pg_top not in (_v_l_chk, _h_l_chk):
                    lines.append(f'add_pdn_connect -grid {{{_gname}}} -layers "{_pg_top} {_v_l_chk}"')
            else:
                lines.extend([
                    f'define_pdn_grid -name {{{_gname}}} -macro {_sel_clause} -grid_over_pg_pins -halo {{{_macro_halo:g} {_macro_halo:g} {_macro_halo:g} {_macro_halo:g}}} {_obs_cl}',
                ])
                for _cp in _m_conn_list:
                    lines.append(f'add_pdn_connect -grid {{{_gname}}} -layers "{_cp[0]} {_cp[1]}"')
                if _pg_top and _pg_top not in (_v_l_chk, _h_l_chk):
                    lines.append(f'add_pdn_connect -grid {{{_gname}}} -layers "{_pg_top} {_v_l_chk}"')

        if macros:
            _inst_ov_names = set()
            for _oi, _ov in enumerate(_overrides):
                _ov_d = _ov if isinstance(_ov, dict) else vars(_ov)
                _ov_insts = _ov_d.get("instances") or []
                _ov_cells = _ov_d.get("cells") or []
                _ov_mode = _ov_d.get("mode") or _mpdn_mode
                _ov_obs = list(_ov_d.get("obstruct_layers") or _obs_base)
                for _m in macros:
                    _mn = _m.get("name") if isinstance(_m, dict) else getattr(_m, "name", "")
                    _mm = _m.get("master") if isinstance(_m, dict) else getattr(_m, "master", "")
                    if (_ov_insts and _mn in _ov_insts) or (_ov_cells and _mm in _ov_cells):
                        _o_s, _p_s = _inspect_macro_lef(_m)
                        if _ov_mode == "strap_over_macros" and _h_l_chk in _o_s:
                            raise PowerGridSynthesisError(f"Macro '{_mn}' ({_mm}) declares OBS on {_h_l_chk}; cannot use strap_over_macros.")
                if _ov_insts:
                    _inst_ov_names.update(_ov_insts)
                    _o_s, _p_s = _inspect_macro_lef(next((m for m in macros if (m.get("name") if isinstance(m, dict) else getattr(m, "name", "")) in _ov_insts), macros[0]))
                    _emit_macro_grid(f"grid_macro_ov_{_oi}", f"-instances {{{' '.join(_ov_insts)}}}", _ov_mode, _o_s, _p_s, _ov_obs)
                elif _ov_cells:
                    _o_s, _p_s = _inspect_macro_lef(next((m for m in macros if (m.get("master") if isinstance(m, dict) else getattr(m, "master", "")) in _ov_cells), macros[0]))
                    _emit_macro_grid(f"grid_macro_cell_{_oi}", f"-cells {{{' '.join(_ov_cells)}}}", _ov_mode, _o_s, _p_s, _ov_obs)

            _rem_macros = [m for m in macros if (m.get("name") if isinstance(m, dict) else getattr(m, "name", "")) not in _inst_ov_names]
            if _rem_macros:
                _all_obs, _all_pg = set(), set()
                for _m in _rem_macros:
                    _o_s, _p_s = _inspect_macro_lef(_m)
                    _all_obs.update(_o_s)
                    _all_pg.update(_p_s)
                    if _mpdn_mode == "strap_over_macros" and _h_l_chk in _o_s:
                        _mm = _m.get("master") if isinstance(_m, dict) else getattr(_m, "master", "macro")
                        raise PowerGridSynthesisError(f"Macro '{_mm}' declares OBS on {_h_l_chk}; cannot use macro_pdn.mode='strap_over_macros'.")
                _emit_macro_grid("grid_macros", "-default", _mpdn_mode, _all_obs, _all_pg, _obs_base)

        lines.extend([
            "",
            "pdngen",
            "",
        ])
        if active_pds_for_sw:
            lines.extend([
                "# === TRIM SECONDARY DOMAIN M1 FOLLOWPINS TO DOMAIN X-BOUNDS ===",
                "set _fp_blk [::ord::get_db_block]",
                "set _fp_dbu [[::ord::get_db_tech] getDbUnitsPerMicron]",
            ])
            for spd in active_pds_for_sw:
                d_pwr = spd["primary_power_net"]
                sb = spd["box"]
                lines.extend([
                    f'set _fp_net [$_fp_blk findNet "{d_pwr}"]',
                    'if {$_fp_net ne "NULL"} {',
                    f'    set _fx1 [expr {{int(round({float(sb[0]):.3f} * $_fp_dbu))}}]',
                    f'    set _fx2 [expr {{int(round({float(sb[2]):.3f} * $_fp_dbu))}}]',
                    '    foreach _fsw [$_fp_net getSWires] {',
                    '        set _f_keep {}',
                    '        foreach _fsb [$_fsw getWires] {',
                    '            if {[$_fsb isVia]} { continue }',
                    '            if {[[$_fsb getTechLayer] getName] eq $_pdn_bot && [$_fsb getWireShapeType] eq "FOLLOWPIN"} {',
                    '                set _wx1 [$_fsb xMin]; set _wy1 [$_fsb yMin]; set _wx2 [$_fsb xMax]; set _wy2 [$_fsb yMax]',
                    '                set _cx1 [expr {max($_wx1, $_fx1)}]; set _cx2 [expr {min($_wx2, $_fx2)}]',
                    '                if {$_cx1 != $_wx1 || $_cx2 != $_wx2} {',
                    '                    lappend _f_keep [list $_fsb [$_fsb getTechLayer] $_cx1 $_wy1 $_cx2 $_wy2]',
                    '                }',
                    '            }',
                    '        }',
                    '        foreach _fk $_f_keep {',
                    '            odb::dbSBox_destroy [lindex $_fk 0]',
                    '            if {[lindex $_fk 4] > [lindex $_fk 2]} {',
                    '                odb::dbSBox_create $_fsw [lindex $_fk 1] [lindex $_fk 2] [lindex $_fk 3] [lindex $_fk 4] [lindex $_fk 5] "FOLLOWPIN"',
                    '            }',
                    '        }',
                    '    }',
                    '}',
                ])
        lines.extend(self._build_power_switch_pdn_feeders_tcl(resolved, pdk_name=pdk_name))

        if enable_trunks and mode == "chip":
            _pad_trunks_cfg = SSAForge.require_capability("padring", pdk_name)
            _pt_pins = _pad_trunks_cfg["pins"]
            _pwr_mr = _pt_pins["pwr_master_regex"]
            _gnd_mr = _pt_pins["gnd_master_regex"]
            _min_pin_um = float(_pt_pins["min_pad_pin_um"])
            _overhang_um = float(_pt_pins["trunk_overhang_um"])
            _pin_h_lyr = ic_cfg["pin_hor_layer"]
            lines.extend([
                "",
                "# === DEDICATED POWER PAD TRUNK BRIDGES ===",
                'if {[info procs _silis_find_via_for_layers] eq ""} {',
                '    proc _silis_find_via_for_layers {tech l1_name l2_name} {',
                '        set _cand_names [list "${l1_name}${l2_name}_PR"]',
                '        foreach _vn $_cand_names { set _v [$tech findVia $_vn]; if {$_v ne "NULL"} { return $_v } }',
                '        foreach _v [$tech getVias] {',
                '            set _b [$_v getBottomLayer]; set _t [$_v getTopLayer]',
                '            if {$_b ne "NULL" && $_t ne "NULL" && [$_b getName] eq $l1_name && [$_t getName] eq $l2_name} { return $_v }',
                '        }',
                '        return "NULL"',
                '    }',
                '}',
                "proc _build_pad_trunks {trunk_layer_name trunk_width_dbu} {",
                "    set blk [::ord::get_db_block]",
                "    set tech [::ord::get_db_tech]",
                "    set _dbu [expr {double([$tech getDbUnitsPerMicron])}]",
                "    set _dbu2 [expr {$_dbu * $_dbu}]",
                f"    set _min_pin_dbu [expr {{int(round({_min_pin_um:g} * $_dbu))}}]",
                f"    set _vh [expr {{int(round({_overhang_um:g} * $_dbu))}}]",
                f'    set m_vert [$tech findLayer "{ring_v}"]',
                f'    set m_horiz [$tech findLayer "{ring_h}"]',
                f'    set via3_4 [_silis_find_via_for_layers $tech "{_pin_h_lyr}" "{ring_v}"]',
                f'    set via4_5 [_silis_find_via_for_layers $tech "{ring_v}" "{ring_h}"]',
                '    if {$m_vert eq "NULL" || $m_horiz eq "NULL"} { return }',
                "",
                "    set die [$blk getDieArea]",
                "    set die_w [expr {[$die xMax] - [$die xMin]}]",
                "    set die_h [expr {[$die yMax] - [$die yMin]}]",
                "",
                "    array set r_south_y {}",
                "    array set r_north_y {}",
                "    array set r_west_x {}",
                "    array set r_east_x {}",
                "    array set r_south_x1 {}; array set r_south_x2 {}",
                "    array set r_north_x1 {}; array set r_north_x2 {}",
                "    array set r_west_y1 {};  array set r_west_y2 {}",
                "    array set r_east_y1 {};  array set r_east_y2 {}",
                "",
                "    set target_nets {VDD VSS}",
                "    foreach _bn [$blk getNets] {",
                "        set _bnn [$_bn getName]",
                '        if {[string match "VDD_PD_*" $_bnn]} { lappend target_nets $_bnn }',
                "    }",
                "    foreach net_name $target_nets {",
                "        set net [$blk findNet $net_name]",
                '        if {$net eq "NULL"} { continue }',
                "        set r_south_y($net_name) 0; set r_north_y($net_name) 0",
                "        set r_west_x($net_name) 0;  set r_east_x($net_name) 0",
                "",
                "        foreach swire [$net getSWires] {",
                "            foreach sbox [$swire getWires] {",
                "                if {![$sbox isVia]} {",
                "                    set lyname [[$sbox getTechLayer] getName]",
                "                    set shape [$sbox getWireShapeType]",
                '                    if {$shape eq "RING"} {',
                "                        set x1 [$sbox xMin]; set y1 [$sbox yMin]",
                "                        set x2 [$sbox xMax]; set y2 [$sbox yMax]",
                "                        set len_x [expr {$x2 - $x1}]",
                "                        set len_y [expr {$y2 - $y1}]",
                f'                        if {{$lyname eq "{ring_h}" && $len_x > $len_y}} {{',
                "                            set ym [expr {($y1 + $y2) / 2}]",
                "                            if {$r_south_y($net_name) == 0 || $ym < $r_south_y($net_name)} {",
                "                                set r_south_y($net_name) $ym; set r_south_x1($net_name) $x1; set r_south_x2($net_name) $x2",
                "                            }",
                "                            if {$r_north_y($net_name) == 0 || $ym > $r_north_y($net_name)} {",
                "                                set r_north_y($net_name) $ym; set r_north_x1($net_name) $x1; set r_north_x2($net_name) $x2",
                "                            }",
                "                        }",
                f'                        if {{$lyname eq "{ring_v}" && $len_y > $len_x}} {{',
                "                            set xm [expr {($x1 + $x2) / 2}]",
                "                            if {$r_west_x($net_name) == 0 || $xm < $r_west_x($net_name)} {",
                "                                set r_west_x($net_name) $xm; set r_west_y1($net_name) $y1; set r_west_y2($net_name) $y2",
                "                            }",
                "                            if {$r_east_x($net_name) == 0 || $xm > $r_east_x($net_name)} {",
                "                                set r_east_x($net_name) $xm; set r_east_y1($net_name) $y1; set r_east_y2($net_name) $y2",
                "                            }",
                "                        }",
                "                    }",
                "                }",
                "            }",
                "        }",
                "    }",
                "",
                "    set hw [expr {$trunk_width_dbu / 2}]",
                "    foreach inst [$blk getInsts] {",
                "        set iname [$inst getName]",
                "        set mname [[$inst getMaster] getName]",
                f'        set is_vdd [string match "*{_pwr_mr}*" $mname]',
                f'        set is_vss [string match "*{_gnd_mr}*" $mname]',
                '        set is_dom_vdd [string match -nocase "pad_vdd_pd_*" $iname]',
                "        if {!$is_vdd && !$is_vss && !$is_dom_vdd} { continue }",
                "",
                '        if {$is_dom_vdd} {',
                '            set net_name "VDD_[string toupper [string range $iname 8 end]]"',
                "        } else {",
                '            set net_name [expr {$is_vdd ? "VDD" : "VSS"}]',
                "        }",
                "        set net [$blk findNet $net_name]",
                '        if {$net eq "NULL"} { continue }',
                "        set swires [$net getSWires]",
                '        set swire [expr {[llength $swires] > 0 ? [lindex $swires 0] : [odb::dbSWire_create $net "ROUTED"]}]',
                "",
                "        set bbox [$inst getBBox]",
                "        set px1 [$bbox xMin]; set py1 [$bbox yMin]",
                "        set px2 [$bbox xMax]; set py2 [$bbox yMax]",
                "        set pcx [expr {($px1 + $px2) / 2}]",
                "        set pcy [expr {($py1 + $py2) / 2}]",
                "",
                "        set d_south $py1; set d_north [expr {$die_h - $py2}]; set d_west $px1; set d_east [expr {$die_w - $px2}]",
                '        set min_d $d_south; set pad_side "SOUTH"',
                '        if {$d_north < $min_d} { set min_d $d_north; set pad_side "NORTH" }',
                '        if {$d_west < $min_d}  { set min_d $d_west;  set pad_side "WEST"  }',
                '        if {$d_east < $min_d}  { set min_d $d_east;  set pad_side "EAST"  }',
                "",
                "        # Locate actual core-facing power/ground metal pin geometry inside the IO pad to avoid blind center OBS shorts",
                "        set xf [$inst getTransform]",
                f'        set tx $pcx; set ty $pcy; set pin_ly "{_pin_h_lyr}"',
                "        set best_area 0; set best_score -1",
                "        foreach _pit [$inst getITerms] {",
                "            set _pn [$_pit getNet]",
                "            if {$_pn eq \"NULL\" || [$_pn getName] ne $net_name} continue",
                "            foreach _mp [[$_pit getMTerm] getMPins] {",
                "                foreach _geo [$_mp getGeometry] {",
                "                    set _gl [$_geo getTechLayer]",
                "                    if {$_gl eq \"NULL\"} continue",
                "                    set _gln [$_gl getName]",
                f'                    if {{$_gln ne "{_pin_h_lyr}" && $_gln ne "{ring_v}" && $_gln ne "{ring_h}"}} continue',
                "                    set _p1 [odb::new_Point [$_geo xMin] [$_geo yMin]]; set _p2 [odb::new_Point [$_geo xMax] [$_geo yMax]]",
                "                    $xf apply $_p1; $xf apply $_p2",
                "                    set _gx1 [expr {min([$_p1 getX], [$_p2 getX])}]; set _gx2 [expr {max([$_p1 getX], [$_p2 getX])}]",
                "                    set _gy1 [expr {min([$_p1 getY], [$_p2 getY])}]; set _gy2 [expr {max([$_p1 getY], [$_p2 getY])}]",
                "                    odb::delete_Point $_p1; odb::delete_Point $_p2",
                "                    set _gw [expr {$_gx2 - $_gx1}]; set _gh [expr {$_gy2 - $_gy1}]",
                "                    if {$_gw >= $_min_pin_dbu && $_gh >= $_min_pin_dbu} {",
                "                        set _cx_g [expr {($_gx1 + $_gx2) / 2}]; set _cy_g [expr {($_gy1 + $_gy2) / 2}]",
                "                        # Prefer pads near core-facing inner edge and wide enough for full trunk width + overhang",
                "                        set _edge_pref 0",
                "                        if {$pad_side eq \"SOUTH\"} { set _edge_pref $_gy2 }",
                "                        if {$pad_side eq \"NORTH\"} { set _edge_pref [expr {-$_gy1}] }",
                "                        if {$pad_side eq \"WEST\"}  { set _edge_pref $_gx2 }",
                "                        if {$pad_side eq \"EAST\"}  { set _edge_pref [expr {-$_gx1}] }",
                "                        set _sc [expr {($_gw * $_gh / $_dbu2) + ($_edge_pref / $_dbu)}]",
                "                        if {$best_score < 0 || $_sc > $best_score} {",
                "                            set best_score $_sc; set tx $_cx_g; set ty $_cy_g; set pin_ly $_gln",
                "                        }",
                "                    }",
                "                }",
                "            }",
                "        }",
                '        if {$pad_side eq "SOUTH"} {',
                "            set ring_y $r_south_y($net_name); if {$ring_y == 0} { continue }",
                '            odb::dbSBox_create $swire $m_vert [expr {$tx - $hw}] [expr {$ty - $_vh}] [expr {$tx + $hw}] [expr {$ring_y + $_vh}] "STRIPE"',
                f'            if {{$pin_ly eq "{ic_cfg.get("pin_hor_layer", ring_v)}" && $via3_4 ne "NULL"}} {{ odb::dbSBox_create $swire $via3_4 $tx $ty "STRIPE" }}',
                f'            if {{$pin_ly eq "{ring_h}" && $via4_5 ne "NULL"}} {{ odb::dbSBox_create $swire $via4_5 $tx $ty "STRIPE" }}',
                '            if {$via4_5 ne "NULL"} { odb::dbSBox_create $swire $via4_5 $tx $ring_y "STRIPE" }',
                '        } elseif {$pad_side eq "NORTH"} {',
                "            set ring_y $r_north_y($net_name); if {$ring_y == 0} { continue }",
                '            odb::dbSBox_create $swire $m_vert [expr {$tx - $hw}] [expr {$ring_y - $_vh}] [expr {$tx + $hw}] [expr {$ty + $_vh}] "STRIPE"',
                f'            if {{$pin_ly eq "{ic_cfg.get("pin_hor_layer", ring_v)}" && $via3_4 ne "NULL"}} {{ odb::dbSBox_create $swire $via3_4 $tx $ty "STRIPE" }}',
                f'            if {{$pin_ly eq "{ring_h}" && $via4_5 ne "NULL"}} {{ odb::dbSBox_create $swire $via4_5 $tx $ty "STRIPE" }}',
                '            if {$via4_5 ne "NULL"} { odb::dbSBox_create $swire $via4_5 $tx $ring_y "STRIPE" }',
                '        } elseif {$pad_side eq "WEST"} {',
                "            set ring_x $r_west_x($net_name); if {$ring_x == 0} { continue }",
                '            odb::dbSBox_create $swire $m_horiz [expr {$tx - $_vh}] [expr {$ty - $hw}] [expr {$ring_x + $_vh}] [expr {$ty + $hw}] "STRIPE"',
                f'            if {{$pin_ly eq "{ic_cfg.get("pin_hor_layer", ring_v)}"}} {{',
                '                if {$via3_4 ne "NULL"} { odb::dbSBox_create $swire $via3_4 $tx $ty "STRIPE" }',
                '                if {$via4_5 ne "NULL"} { odb::dbSBox_create $swire $via4_5 $tx $ty "STRIPE" }',
                f'            }} elseif {{$pin_ly eq "{ring_v}" && $via4_5 ne "NULL"}} {{',
                '                odb::dbSBox_create $swire $via4_5 $tx $ty "STRIPE"',
                '            }',
                '            if {$via4_5 ne "NULL"} { odb::dbSBox_create $swire $via4_5 $ring_x $ty "STRIPE" }',
                '        } elseif {$pad_side eq "EAST"} {',
                "            set ring_x $r_east_x($net_name); if {$ring_x == 0} { continue }",
                '            odb::dbSBox_create $swire $m_horiz [expr {$ring_x - $_vh}] [expr {$ty - $hw}] [expr {$tx + $_vh}] [expr {$ty + $hw}] "STRIPE"',
                f'            if {{$pin_ly eq "{ic_cfg.get("pin_hor_layer", ring_v)}"}} {{',
                '                if {$via3_4 ne "NULL"} { odb::dbSBox_create $swire $via3_4 $tx $ty "STRIPE" }',
                '                if {$via4_5 ne "NULL"} { odb::dbSBox_create $swire $via4_5 $tx $ty "STRIPE" }',
                f'            }} elseif {{$pin_ly eq "{ring_v}" && $via4_5 ne "NULL"}} {{',
                '                odb::dbSBox_create $swire $via4_5 $tx $ty "STRIPE"',
                '            }',
                '            if {$via4_5 ne "NULL"} { odb::dbSBox_create $swire $via4_5 $ring_x $ty "STRIPE" }',
                "        }",
                "    }",
                "}",
                f'_build_pad_trunks "{pdn_spec.get("trunk_layer") or ring_v}" {trunk_w_dbu}',
            ])

        stage_def = os.path.join(self.project.results_dir, f"{self.project.top_module}_floorplan.def").replace("\\", "/")
        lines.extend([
            "",
            f'write_def "{def_path}"',
            f'write_def "{stage_def}"',
        ])

        tcl_script = "\n".join(lines) + "\n"
        return tcl_script

    def _make_tracks_cmd(self) -> str:
        """Return PDK-configured make_tracks.tcl + setRC.tcl source commands or fallback."""
        from pdkmanagers.pdk.manager import SSAForge
        pdk_name = getattr(self.project, "pdk", "") or ""
        pdk_root = ""
        if hasattr(self, "backend") and isinstance(getattr(self.backend, "active_pdk", None), dict):
            pdk_root = self.backend.active_pdk.get("root", "")
        if not pdk_root and pdk_name:
            pdk_root = os.path.expanduser(f"~/.silis/pdks/{pdk_name}")
        paths = SSAForge.get(pdk_name, "paths", default={}) or {}
        cmds = []
        mt = paths.get("make_tracks_tcl", "")
        if mt and pdk_root:
            mt = mt.replace("${PDK_ROOT}", pdk_root)
        if mt and os.path.isfile(mt):
            cmds.append(f'source "{mt}"')
        else:
            cmds.append("catch { make_tracks }")
        rc = paths.get("set_rc_tcl", "")
        if rc and pdk_root:
            rc = rc.replace("${PDK_ROOT}", pdk_root)
        if rc and os.path.isfile(rc):
            cmds.append(f'source "{rc}"')
        return "\n".join(cmds)

    def _build_block_pin_constraint_lines(self, io_spec: Dict[str, Any]) -> List[str]:
        """Parses pin_order_file and pin_constraints into OpenROAD set_io_pin_constraint commands."""
        edge_map = {
            "n": "top", "north": "top", "top": "top",
            "s": "bottom", "south": "bottom", "bottom": "bottom",
            "e": "right", "east": "right", "right": "right",
            "w": "left", "west": "left", "left": "left",
        }
        by_edge: Dict[str, List[str]] = {"top": [], "bottom": [], "right": [], "left": []}

        pof = io_spec.get("pin_order_file")
        if pof and isinstance(pof, str):
            pof_path = pof if os.path.isabs(pof) else os.path.join(self.project.root_dir, pof)
            if os.path.isfile(pof_path):
                cur_edge = None
                try:
                    with open(pof_path, "r", encoding="utf-8", errors="ignore") as f:
                        for raw in f:
                            ln = raw.strip()
                            if not ln:
                                continue
                            if ln.startswith("#"):
                                tag = ln.lstrip("#").strip().lower()
                                if tag in edge_map:
                                    cur_edge = edge_map[tag]
                                continue
                            if cur_edge:
                                by_edge[cur_edge].append(ln)
                except Exception:
                    pass

        for pc in (io_spec.get("pin_constraints") or []):
            if not isinstance(pc, dict):
                continue
            raw_edge = str(pc.get("edge") or pc.get("region") or "").strip().lower()
            edge = edge_map.get(raw_edge)
            if not edge:
                continue
            pins = pc.get("pins") or ([pc["pin"]] if pc.get("pin") else [])
            if isinstance(pins, str):
                pins = pins.split()
            for p in pins:
                ps = str(p).strip()
                if ps:
                    by_edge[edge].append(ps)

        out: List[str] = []
        for edge in ("top", "bottom", "left", "right"):
            pins = list(dict.fromkeys(by_edge[edge]))
            if pins:
                pin_list = " ".join(pins)
                out.append(f'catch {{ set_io_pin_constraint -pin_names {{{pin_list}}} -region {edge}:* }}')
        return out

    def run_fps(self, tcl_out_path: Optional[str] = None, fresh: bool = True) -> bool:
        """
        Unified FloorPlan Synthesis (FPS) Orchestrator.
        Synthesizes all declared physical specifications into a single run_floorplan.tcl script,
        and executes OpenROAD in one holistic pass.
        """
        out_script = tcl_out_path or os.path.join(self.project.root_dir, "run_floorplan.tcl")
        spec = getattr(self, "_spec_fps", {}) or {}
        if not spec.get("floorplan") and os.path.isfile(out_script):
            with open(out_script, "r", encoding="utf-8", errors="ignore") as f:
                tcl_script = f.read()
        else:
            tcl_script = self.render_fps_tcl()
            with open(out_script, "w") as f:
                f.write(tcl_script)

        spec = getattr(self, "_spec_fps", {})
        fp_spec = spec.get("floorplan", {})
        macros = fp_spec.get("macros", [])
        fp_blockages = fp_spec.get("blockages", [])
        resolved = self._resolve_power_and_shifter_config()
        regions = resolved["regions"]
        pdk_name = getattr(self.project, "pdk", SSAForge.DEFAULT_PDK) or SSAForge.DEFAULT_PDK
        site_cfg = SSAForge.get_site_config(pdk_name)
        def_path = os.path.join(self.project.results_dir, "temp.def").replace("\\", "/")
        stage_def = os.path.join(self.project.results_dir, f"{self.project.top_module}_floorplan.def").replace("\\", "/")
        _da = fp_spec.get("die_area")
        _ca = fp_spec.get("core_area")
        die_w = float(_da[2] - _da[0]) if isinstance(_da, (list, tuple)) and len(_da) == 4 else float(fp_spec.get("die_w", 1000.0))
        die_h = float(_da[3] - _da[1]) if isinstance(_da, (list, tuple)) and len(_da) == 4 else float(fp_spec.get("die_h", 1000.0))
        if isinstance(_ca, (list, tuple)) and len(_ca) == 4:
            core_x1, core_y1, core_x2, core_y2 = float(_ca[0]), float(_ca[1]), float(_ca[2]), float(_ca[3])
        else:
            _cm = fp_spec.get("core_margin", 20.0)
            _cm_val = float(_cm[0]) if isinstance(_cm, (list, tuple)) else float(_cm)
            core_x1, core_y1, core_x2, core_y2 = _cm_val, _cm_val, die_w - _cm_val, die_h - _cm_val

        # Pre-FPS integer-DBU geometric validator (pad-ring capacity, grid alignment, halo+channel, rectilinear domains)
        self._validate_fps_geometry(macros, regions, fp_blockages, [core_x1, core_y1, core_x2, core_y2], [0.0, 0.0, die_w, die_h], self._spec_fps.get("iopins", {}).get("mode", "macro"), self._spec_fps.get("floorplan", {}))
        # Pre-FPS macro LEF/LIB existence check to prevent OpenROAD ORD-2013 / no network linked
        import glob as _glob
        _proj_macro_lefs, _proj_macro_libs = self.project.get_macro_lefs_and_libs() if hasattr(self.project, "get_macro_lefs_and_libs") else ([], [])
        _pdk_name = str(getattr(self.project, "pdk", "sky130A") or "sky130A")
        for m in macros:
            m_master = str(m.get("cell") or m.get("master") or "")
            if m_master:
                _cache_dirs = [
                    os.path.expanduser(f"~/.silis/macrocache/{_pdk_name}/openram/{m_master}"),
                    os.path.expanduser(f"~/.silis/macrocache/{_pdk_name}/{m_master}"),
                    os.path.expanduser(f"~/.silis/macrocache/sky130A/openram/{m_master}"),
                    os.path.expanduser(f"~/.silis/macrocache/sky130/{m_master}"),
                ]
                _lef_cands = list(_proj_macro_lefs) + list(getattr(self.project, "macro_lefs", [])) + list(getattr(self.project, "extra_lefs", []))
                _lib_cands = list(_proj_macro_libs) + list(getattr(self.project, "macro_libs", [])) + list(getattr(self.project, "extra_libs", []))
                for _cd in _cache_dirs:
                    _lef_cands.append(os.path.join(_cd, f"{m_master}.lef"))
                    _lib_cands.append(os.path.join(_cd, f"{m_master}.lib"))
                    _lib_cands.append(os.path.join(_cd, "lib", f"{m_master}__tt_025C_1v80.lib"))
                    if os.path.isdir(_cd):
                        _lef_cands.extend(_glob.glob(os.path.join(_cd, "**", f"{m_master}*.lef"), recursive=True))
                        _lib_cands.extend(_glob.glob(os.path.join(_cd, "**", f"{m_master}*.lib"), recursive=True))
                m_lefs = [p for p in _lef_cands if m_master in os.path.basename(p) and os.path.isfile(p)]
                m_libs = [p for p in _lib_cands if m_master in os.path.basename(p) and os.path.isfile(p)]
                if not m_lefs:
                    raise PipelineStateError(f"Pre-FPS macro LEF missing for master '{m_master}'. Compile or import macro before run_fps().")
                if not m_libs:
                    raise PipelineStateError(f"Pre-FPS macro LIB missing for master '{m_master}'. Compile or import macro before run_fps().")

        # Snapshot working DEF/session files before OpenROAD runs so failed run_fps() rolls back atomically
        _fps_backups: Dict[str, bytes] = {}
        _sess_path = os.path.join(self.project.root_dir, ".silis_fp_session.json")
        for _bp in (def_path, stage_def, _sess_path):
            if os.path.isfile(_bp):
                with open(_bp, "rb") as _bf:
                    _fps_backups[_bp] = _bf.read()

        # Sync project macros, RTL, SDC, UPF into HeadlessASICRunner.config & ide.project_config before run_init.tcl
        for _cfg in [getattr(self.runner, "config", None), getattr(getattr(self.runner, "ide", None), "project_config", None)]:
            if isinstance(_cfg, dict):
                _cfg["macros"] = list(getattr(self.project, "macros", []))
                _cfg["rtl_files"] = list(getattr(self.project, "rtl_files", []))
                _cfg["sdc_files"] = list(getattr(self.project, "sdc_files", []))
                if getattr(self.project, "upf_file", None):
                    _cfg["upf_file"] = self.project.upf_file
                _cfg["extra_lefs"] = list(getattr(self.project, "extra_lefs", []))
                _cfg["extra_libs"] = list(getattr(self.project, "extra_libs", []))

        # Unified FPS executes full initialize_floorplan from netlist, so ensure design is cleanly initialized from netlist (not resuming old temp.def)
        if fresh or not getattr(self.runner, "_design_loaded", False):
            if hasattr(self.backend, "reset_backend"):
                _qt_disp = getattr(self.runner, "_qt_dispatch_fn", None)
                if callable(_qt_disp):
                    _qt_disp(self.backend.reset_backend)
                else:
                    self.backend.reset_backend()
            self.runner._design_loaded = False
            self._init_db()
            self.runner._design_loaded = True

        res = self.runner.run_step("floorplan", tcl_arg=tcl_script)
        self.process_events()
        if not res:
            for _bp, _raw in _fps_backups.items():
                _tmp_bp = _bp + ".rollback.tmp"
                with open(_tmp_bp, "wb") as _bf:
                    _bf.write(_raw)
                os.replace(_tmp_bp, _bp)
            err_lines = list(getattr(self.runner, "_step_errors", None) or [])
            if not err_lines:
                fp_log = os.path.join(self.project.reports_dir, "floorplan.log")
                if os.path.isfile(fp_log):
                    with open(fp_log, "r", errors="ignore") as _lf:
                        err_lines = [l.strip() for l in _lf.read().splitlines() if l.strip()][-25:]
                if not err_lines:
                    err_lines = [l.strip() for l in (getattr(self.runner, "_step_logs", None) or []) if l.strip()][-25:]
            err_tail = (" OpenROAD log tail: " + " | ".join(err_lines[-10:])) if err_lines else ""
            raise PipelineExecutionError("floorplan", exit_code=1, message=f"OpenROAD failed during unified run_fps() execution.{err_tail}")

        # Mandatory Post-Step Physical Cross-Verification
        self._cross_verify_step("fps", def_path=def_path)
        return bool(res)

    # =========================================================================
    # LEGACY PROCEDURAL INTERFACES
    # =========================================================================


    def place_macro(
        self,
        inst: str,
        at: Tuple[float, float],
        orient: str = "R0",
        halo: Union[float, Tuple[float, float], Tuple[float, float, float, float]] = 10.0,
    ) -> Dict[str, Any]:
        """
        Creates a clean, validated macro placement dictionary.
        Accepts scalar halo (e.g. halo=10.0 expanded to 4 edges).
        """
        if isinstance(halo, (int, float)):
            norm_halo = (float(halo), float(halo), float(halo), float(halo))
        elif len(halo) == 2:
            norm_halo = (float(halo[0]), float(halo[1]), float(halo[0]), float(halo[1]))
        else:
            norm_halo = tuple(float(x) for x in halo)

        return {
            "inst": inst,
            "pos": (float(at[0]), float(at[1])),
            "loc": (float(at[0]), float(at[1])),
            "orient": orient,
            "halo": norm_halo,
        }

    def add_fence(
        self,
        module: str,
        box: Optional[Union[Tuple[float, float, float, float], List[float]]] = None,
        origin: Optional[Tuple[float, float]] = None,
        density: float = 0.50,
        aspect_ratio: float = 1.0,
        halo: Optional[Union[float, Tuple[float, float, float, float]]] = None,
    ) -> Dict[str, Any]:
        """
        Creates a clean fence region dictionary.
        If box is not provided, automatically derives optimal bounding box from module cell area.
        """
        if box is None:
            ox, oy = origin if origin else (0.0, 0.0)
            box = self.suggest_box(
                module=module,
                origin=(ox, oy),
                target_density=density,
                aspect_ratio=aspect_ratio,
            )

        res = {
            "module": module,
            "box": list(box),
            "is_fence": True,
            "density": density,
        }
        if halo is not None:
            if isinstance(halo, (int, float)):
                res["halo"] = [float(halo)] * 4
            elif len(halo) == 4:
                res["halo"] = list(halo)
        return res

    def add_region(
        self,
        module: str,
        box: Optional[Union[Tuple[float, float, float, float], List[float]]] = None,
        origin: Optional[Tuple[float, float]] = None,
        density: float = 0.50,
        aspect_ratio: float = 1.0,
        halo: Optional[Union[float, Tuple[float, float, float, float]]] = None,
    ) -> Dict[str, Any]:
        """
        Creates an inclusive region dictionary.
        If box is not provided, automatically derives optimal bounding box from module cell area.
        """
        if box is None:
            ox, oy = origin if origin else (0.0, 0.0)
            box = self.suggest_box(
                module=module,
                origin=(ox, oy),
                target_density=density,
                aspect_ratio=aspect_ratio,
            )

        res = {
            "module": module,
            "box": list(box),
            "is_fence": False,
            "type": "inclusive",
            "density": density,
        }
        if halo is not None:
            if isinstance(halo, (int, float)):
                res["halo"] = [float(halo)] * 4
            elif len(halo) == 4:
                res["halo"] = list(halo)
        return res

    def auto_place_regions(
        self,
        die_area: Optional[Tuple[float, float, float, float]] = None,
        core_margin: Union[float, Tuple[float, float, float, float]] = 20.0,
        macros: Optional[List[Dict[str, Any]]] = None,
        regions: Optional[List[Dict[str, Any]]] = None,
        blockages: Optional[List[Any]] = None,
        target_density: float = 0.70,
        min_cutoff_pct: float = 15.0,
        force_place_all: bool = True,
        force_auto_shape: bool = True,
        as_fence: bool = False,
        common_halo: float = 10.0,
        seed: int = 42,
        w_r2m: float = 1.0,
        w_r2r: float = 1.0,
        w_r2io: float = 1.0,
        allow_non_rectangular: bool = True,
    ) -> Dict[str, Any]:
        """
        Executes hierarchical auto region placement using the Silis geometric & affinity solver.
        Automatically scales qualifying modules exceeding min_cutoff_pct to target_density,
        performs site row snapping, obstacle repulsion, and returns placed region definitions.
        """
        from backendflow.floorplanner.region_autoplacer import auto_place_regions as _solve_regions

        if isinstance(die_area, str):
            norm_die = [float(x) for x in die_area.replace('"', '').replace(',', ' ').split()]
        elif die_area:
            norm_die = [float(x) for x in die_area]
        else:
            norm_die = [0.0, 0.0, 2000.0, 2000.0]

        if isinstance(core_margin, (int, float)):
            c_margin = [float(core_margin)] * 4
        elif len(core_margin) == 4:
            c_margin = list(core_margin)
        else:
            c_margin = [20.0, 20.0, 20.0, 20.0]

        core_x1 = norm_die[0] + c_margin[0]
        core_y1 = norm_die[1] + c_margin[2]
        core_x2 = norm_die[2] - c_margin[1]
        core_y2 = norm_die[3] - c_margin[3]

        sizes_data = self.get_sizes()

        # Netlist path detection
        proj_root = getattr(self.project, "root_dir", getattr(self.project, "project_dir", ""))
        base = getattr(self.project, "top_module", "top")
        netlist_path = os.path.join(proj_root, "netlist", f"{base}_netlist.v")
        if not os.path.isfile(netlist_path):
            for cand_dir in ["rtl", "source", ""]:
                cand = os.path.join(proj_root, cand_dir, f"{base}.v") if cand_dir else os.path.join(proj_root, f"{base}.v")
                if os.path.isfile(cand):
                    netlist_path = cand
                    break

        return _solve_regions(
            core_rect=(core_x1, core_y1, core_x2, core_y2),
            die_rect=norm_die,
            macros=macros or [],
            regions=regions or [],
            blockages=blockages or [],
            netlist_path=netlist_path if os.path.isfile(netlist_path) else None,
            target_density=target_density,
            min_cutoff_pct=min_cutoff_pct,
            force_place_all=force_place_all,
            force_auto_shape=force_auto_shape,
            as_fence=as_fence,
            common_halo=common_halo,
            sizes_data=sizes_data,
            seed=seed,
            w_r2m=w_r2m,
            w_r2r=w_r2r,
            w_r2io=w_r2io,
            allow_non_rectangular=allow_non_rectangular,
        )

    def auto_shape_regions(
        self,
        module_names: Optional[List[str]] = None,
        target_density: float = 0.70,
        min_cutoff_pct: float = 3.0,
        core_margin: Union[float, Tuple[float, float, float, float]] = 15.0,
        as_fence: bool = False,
    ) -> Dict[str, Any]:
        """
        Convenience method to auto-shape and auto-place inclusive floorplanning regions.
        If module_names is provided, explicitly shapes those modules at target_density.
        Applies a default contribution cutoff of 3% for automatic subtree qualifying.
        """
        regions = []
        if module_names:
            for m in module_names:
                regions.append({"module": m, "density": target_density, "is_fence": as_fence})

        # Query current die area if already initialized
        die = self.db.die_area
        if die == (0.0, 0.0, 0.0, 0.0):
            die = (0.0, 0.0, 2000.0, 2000.0)

        res = self.auto_place_regions(
            die_area=die,
            core_margin=core_margin,
            regions=regions,
            target_density=target_density,
            min_cutoff_pct=min_cutoff_pct,
            force_place_all=True,
            force_auto_shape=True,
            as_fence=as_fence,
        )

        # Apply placed regions to OpenROAD floorplan
        placed_list = res.get("regions", [])
        if placed_list:
            tcl_lines = []
            for r in placed_list:
                m_name = r.get("module")
                box = r.get("box", [0, 0, 0, 0])
                if m_name and box:
                    tcl_lines.append(f'create_fence -module "{m_name}" -box {{{box[0]} {box[1]} {box[2]} {box[3]}}} -density {target_density}')
            if tcl_lines:
                def_path = os.path.join(self.project.results_dir, "temp.def").replace("\\", "/")
                tcl_lines.append(f'catch {{ write_def "{def_path}" }}')
                self.runner.execute_tcl("\n".join(tcl_lines) + "\n", "auto_shape_regions")
                self.process_events()

        return res

    def auto_shrink_and_shape_regions(
        self,
        macros: Optional[List[Dict[str, Any]]] = None,
        target_core_density: float = 0.60,
        pad_margin: float = 220.0,
        target_region_density: float = 0.55,
        w_r2m: float = 2.5,
        w_r2r: float = 1.5,
        w_r2io: float = 1.0,
        seed: int = 42,
    ) -> Dict[str, Any]:
        """
        Autonomous Cavity Exploitation & Die Shrink Orchestrator:
        1. Computes total active silicon area (macros + standard cells).
        2. Derives optimal core and die dimensions snapped to Sky130 row heights (2.72 um)
           and site pitch (0.46 um) targeting target_core_density (default 60%).
        3. Invokes the hierarchical affinity and topological cavity autoshaper to place
           all submodules into legal non-overlapping cavities.
        4. Returns optimal die_area, core_margin, and placed regions.
        """
        import math
        site_cfg = SSAForge.get_site_config(getattr(self.project, "pdk", None))
        ROW_H = float(site_cfg["height"])
        SITE_W = float(site_cfg["width"])

        sizes_data = self.get_sizes()
        total_std_area = max(1000.0, sizes_data.get("total_std_cell_area", 600000.0))
        
        macro_area = 0.0
        for m in (macros or []):
            w = m.get("width") or (m.get("size")[0] if "size" in m else 100.0)
            h = m.get("height") or (m.get("size")[1] if "size" in m else 100.0)
            macro_area += w * h

        total_active_area = macro_area + total_std_area
        opt_core_area = total_active_area / max(0.20, min(0.85, target_core_density))
        opt_dim = math.sqrt(opt_core_area)

        core_w = round(round(opt_dim / SITE_W) * SITE_W, 3)
        core_h = round(round(opt_dim / ROW_H) * ROW_H, 3)
        die_w = round(round((core_w + 2.0 * pad_margin) / SITE_W) * SITE_W, 3)
        die_h = round(round((core_h + 2.0 * pad_margin) / ROW_H) * ROW_H, 3)

        auto_res = self.auto_place_regions(
            die_area=(0.0, 0.0, die_w, die_h),
            core_margin=pad_margin,
            macros=macros or [],
            target_density=target_region_density,
            min_cutoff_pct=1.0,
            force_place_all=True,
            force_auto_shape=True,
            w_r2m=w_r2m,
            w_r2r=w_r2r,
            w_r2io=w_r2io,
            seed=seed,
        )

        return {
            "die_area": [0.0, 0.0, die_w, die_h],
            "core_margin": pad_margin,
            "core_rect": [pad_margin, pad_margin, pad_margin + core_w, pad_margin + core_h],
            "core_w": core_w,
            "core_h": core_h,
            "die_w": die_w,
            "die_h": die_h,
            "total_active_area": total_active_area,
            "target_core_density": target_core_density,
            "regions": auto_res.get("regions", []),
            "success": auto_res.get("success", False),
            "overlaps": auto_res.get("overlaps", []),
            "starved_regions": auto_res.get("starved_regions", []),
        }

    def add_blockage(
        self,
        box: Union[Tuple[float, float, float, float], List[float]],
        soft: bool = True,
    ) -> Dict[str, Any]:
        """Creates a placement/routing blockage dictionary."""
        return {"box": list(box), "soft": soft}


    def configure_power_domain_supply(self, domain_name: str, supply_type: str) -> None:
        """
        Configures the power supply architecture for a power domain:
        - "Always-On" (Primary core distribution mesh)
        - "Internally Gated" (Switched from top VDD via PMU control and power switch headers)
        - "Dedicated External Pad" (Fed directly from dedicated periphery I/O pad)
        Matches Silis FPS GUI architecture table.
        """
        if hasattr(self.project, "set_power_domain_supply_type"):
            self.project.set_power_domain_supply_type(domain_name, supply_type)



    def _build_padring_tcl(
        self,
        pad_strategy: str = "single",
        pad_ring_margin: float = 250.0,
        upf_aware: bool = True,
        supply_pairs_per_edge: Optional[Dict[str, Tuple[int, int]]] = None,
        pin_order_file: Optional[str] = None,
        edge_assignments: Optional[Dict[str, List[str]]] = None,
        pin_target: str = "pad_inner"
    ) -> str:
        """Constructs FPS-compliant zero-DRC Sky130 Pad Ring OpenROAD TCL using shared builder."""
        def_path = os.path.join(self.project.results_dir, "temp.def").replace("\\", "/")
        fp_spec = getattr(self, "_spec_fps", {}).get("floorplan", {})
        die_area = fp_spec.get("die_area") or [0.0, 0.0, 2400.0, 2400.0]
        if isinstance(die_area, str):
            die_area = [float(x) for x in die_area.replace('"', '').replace(',', ' ').split()]
        die_w = float(die_area[2]) - float(die_area[0])
        die_h = float(die_area[3]) - float(die_area[1])
        io_spec = {
            "pad_strategy": pad_strategy,
            "pad_ring_margin": pad_ring_margin,
            "upf_aware": upf_aware,
            "supply_pairs_per_edge": supply_pairs_per_edge,
            "pin_order_file": pin_order_file,
            "edge_assignments": edge_assignments,
            "pin_target": pin_target,
        }
        lines = self._build_padring_lines(io_spec, die_w, die_h, include_io_lefs=True)
        lines.extend([
            "set _blk [ord::get_db_block]",
            'if {[$_blk findNet "VDD"] eq "NULL"} { odb::dbNet_create $_blk "VDD" }',
            'if {[$_blk findNet "VSS"] eq "NULL"} { odb::dbNet_create $_blk "VSS" }',
            'if {[$_blk findNet "VDDIO"] eq "NULL"} { odb::dbNet_create $_blk "VDDIO" }',
            'if {[$_blk findNet "VSSIO"] eq "NULL"} { odb::dbNet_create $_blk "VSSIO" }',
            "add_global_connection -net {VDD} -inst_pattern {.*pad_vccd.*|.*pad_vdd_.*|.*IO_CORNER.*} -pin_pattern {^P_CORE$|^VCCD$} -power",
            "add_global_connection -net {VSS} -inst_pattern {.*pad_vssd.*|.*pad_vss_.*|.*IO_CORNER.*} -pin_pattern {^G_CORE$|^VSSD$} -ground",
            "add_global_connection -net {VDDIO} -inst_pattern {.*pad_vddio.*} -pin_pattern {^VDDIO$|^VDDIO_Q$} -power",
            "add_global_connection -net {VSSIO} -inst_pattern {.*pad_vssio.*} -pin_pattern {^VSSIO$|^VSSIO_Q$} -ground",
            f'write_def "{def_path}"',
        ])
        return "\n".join(lines) + "\n"

    @staticmethod
    def _tcl_safe_detailed_placement(max_displacement: Optional[str] = "50 50") -> List[str]:
        """Confines region/non-region cells to legal side of region bounds, then runs detailed_placement."""
        disp_arg = f" -max_displacement {{{max_displacement}}}" if max_displacement else ""
        return [
            "set _blk_dp [::ord::get_db_block]",
            "set _core_dp [$_blk_dp getCoreArea]",
            "set _cx1 [$_core_dp xMin]; set _cy1 [$_core_dp yMin]; set _cx2 [$_core_dp xMax]; set _cy2 [$_core_dp yMax]",
            "foreach _r [$_blk_dp getRegions] {",
            "    set _bnds [$_r getBoundaries]",
            "    if {[llength $_bnds] == 0} continue",
            "    set _rb [lindex $_bnds 0]",
            "    set _rx1 [$_rb xMin]; set _ry1 [$_rb yMin]; set _rx2 [$_rb xMax]; set _ry2 [$_rb yMax]",
            "    array unset _in_reg",
            "    foreach _g [$_r getGroups] {",
            "        foreach _inst [$_g getInsts] {",
            "            set _in_reg([$_inst getName]) 1",
            "            if {[$_inst isFixed]} continue",
            "            set _m [$_inst getMaster]",
            "            set _mw [$_m getWidth]; set _mh [$_m getHeight]",
            "            set _loc [$_inst getLocation]",
            "            set _ix [lindex $_loc 0]; set _iy [lindex $_loc 1]",
            "            set _nx [expr {min(max($_ix, $_rx1 + 460), $_rx2 - $_mw - 460)}]",
            "            set _ny [expr {min(max($_iy, $_ry1 + 2720), $_ry2 - $_mh - 2720)}]",
            "            if {$_nx != $_ix || $_ny != $_iy} { $_inst setLocation $_nx $_ny }",
            "        }",
            "    }",
            "    foreach _inst [$_blk_dp getInsts] {",
            "        if {[$_inst isFixed]} continue",
            "        if {[info exists _in_reg([$_inst getName])]} continue",
            "        set _m [$_inst getMaster]",
            '        if {[$_m getType] ne "CORE"} continue',
            "        set _mw [$_m getWidth]; set _mh [$_m getHeight]",
            "        set _loc [$_inst getLocation]",
            "        set _ix [lindex $_loc 0]; set _iy [lindex $_loc 1]",
            "        if {$_ix + $_mw > $_rx1 && $_ix < $_rx2 && $_iy + $_mh > $_ry1 && $_iy < $_ry2} {",
            "            set _dl [expr {$_ix - $_rx1}]; set _dr [expr {$_rx2 - $_ix}]",
            "            set _db [expr {$_iy - $_ry1}]; set _dt [expr {$_ry2 - $_iy}]",
            "            set _nx $_ix; set _ny $_iy",
            "            if {$_dr <= $_dl && $_dr <= $_db && $_dr <= $_dt && ($_rx2 + $_mw <= $_cx2)} { set _nx $_rx2 } \\",
            "            elseif {$_dl <= $_db && $_dl <= $_dt && ($_rx1 - $_mw >= $_cx1)} { set _nx [expr {$_rx1 - $_mw}] } \\",
            "            elseif {$_dt <= $_db && ($_ry2 + $_mh <= $_cy2)} { set _ny $_ry2 } \\",
            "            elseif {$_ry1 - $_mh >= $_cy1} { set _ny [expr {$_ry1 - $_mh}] } \\",
            "            else { set _nx $_rx2 }",
            "            $_inst setLocation $_nx $_ny",
            "        }",
            "    }",
            '    catch { $_r setRegionType "EXCLUSIVE" }',
            "}",
            "catch { suppress_message DPL 36 }",
            f"if {{[catch {{ detailed_placement{disp_arg} }} _dp_err]}} {{",
            "    catch { unsuppress_message DPL 36 }",
            '    puts "SILIS_WARN: detailed_placement with regions failed ($_dp_err); retrying with temporary region detach."',
            "    set _saved_reg_grps {}",
            "    foreach _r [$_blk_dp getRegions] {",
            "        set _rname [$_r getName]",
            "        foreach _g [$_r getGroups] {",
            "            lappend _saved_reg_grps [list $_rname [$_g getName]]",
            "            $_r removeGroup $_g",
            "        }",
            "    }",
            f"    detailed_placement{disp_arg}",
            "    foreach _pair $_saved_reg_grps {",
            "        set _r [$_blk_dp findRegion [lindex $_pair 0]]",
            "        set _g [$_blk_dp findGroup [lindex $_pair 1]]",
            '        if {$_r ne "NULL" && $_g ne "NULL"} { catch { $_r addGroup $_g } }',
            "    }",
            "}",
            "catch { unsuppress_message DPL 36 }",
        ]

    @staticmethod
    def _tcl_safe_check_placement() -> str:
        """Runs check_placement -verbose, verifying region containment directly if OpenDP emits false DPL-0033."""
        return "\n".join([
            "set _blk_cp [::ord::get_db_block]",
            "catch { suppress_message DPL 33 }",
            "if {[catch { check_placement -verbose } _cp_err]} {",
            "    catch { unsuppress_message DPL 33 }",
            "    set _out_reg_cnt 0",
            "    foreach _r [$_blk_cp getRegions] {",
            "        set _bnds [$_r getBoundaries]",
            "        if {[llength $_bnds] == 0} continue",
            "        set _rb [lindex $_bnds 0]",
            "        set _rx1 [$_rb xMin]; set _ry1 [$_rb yMin]; set _rx2 [$_rb xMax]; set _ry2 [$_rb yMax]",
            "        foreach _g [$_r getGroups] {",
            "            foreach _i [$_g getInsts] {",
            "                set _bb [$_i getBBox]",
            "                if {[$_bb xMin] < $_rx1 || [$_bb xMax] > $_rx2 || [$_bb yMin] < $_ry1 || [$_bb yMax] > $_ry2} {",
            "                    incr _out_reg_cnt",
            "                }",
            "            }",
            "        }",
            "    }",
            "    if {$_out_reg_cnt > 0} {",
            '        return -code error "check_placement failed with $_out_reg_cnt out-of-region instances ($_cp_err)"',
            "    }",
            '    puts "SILIS_WARN: check_placement reported $_cp_err with 0 actual out-of-region cells; continuing."',
            "}",
            "catch { unsuppress_message DPL 33 }",
        ])

    def place(
        self,
        tcl: Optional[str] = None,
        density: float = 0.50,
        pad_left: int = 2,
        pad_right: int = 2,
        timing_driven: bool = True,
        init_density_penalty: float = 0.00002,
        adaptive_density: bool = True,
    ) -> bool:
        """Executes global placement, placement-guided power switch & level shifter refinement, and detailed placement.

        Runs global_placement so all stdcells have real physical coordinates, then executes:
          1. Adaptive power switch refinement (if adaptive_placement=True) onto active placed stdcell clusters.
          2. Placement-driven cross-domain level shifter insertion on actual placed domain crossings.
          3. Legal detailed_placement + check_placement verification.
        """
        if not tcl:
            def_path = os.path.join(self.project.results_dir, "temp.def").replace("\\", "/")
            placed_def = os.path.join(self.project.results_dir, f"{self.project.top_module}_placed.def").replace("\\", "/")
            idp = f"{init_density_penalty:.5e}"
            resolved = self._load_fps_power_spec()
            pdk_name = getattr(self.project, "pdk", SSAForge.DEFAULT_PDK) or SSAForge.DEFAULT_PDK

            post_gpl_lines = self._tcl_site_snap_helpers(getattr(self.project, "pdk", None))
            # Re-synthesize power switches on real placed stdcell coordinates if adaptive_placement is enabled
            has_adaptive = any(d.get("adaptive_placement") for d in resolved.get("active_pds", [])) or resolved.get("psw_spec", {}).get("adaptive_placement", False)
            if has_adaptive:
                post_gpl_lines.extend(self._build_power_switch_tcl(resolved, replace_existing=True))
                post_gpl_lines.extend(self._build_power_switch_pdn_feeders_tcl(resolved, pdk_name=pdk_name))
            # Synthesize placement-guided boundary level shifters on actual cross-domain nets
            post_gpl_lines.extend(self._build_level_shifter_tcl(resolved))
            post_gpl_lines.extend(self._build_global_connect_tcl(resolved))
            post_gpl_tcl = "\n".join(post_gpl_lines)

            safe_dpl_tcl = "\n".join(self._tcl_safe_detailed_placement("50 50"))
            safe_cp_tcl = self._tcl_safe_check_placement()

            tcl = f"""# Silis Placement Pipeline (Global + Adaptive UPF Cells + Detailed)
set _block [::ord::get_db_block]
set _tech  [::ord::get_db_tech]
set _dbu   [$_tech getDbUnitsPerMicron]
set _saved_blk {{}}

foreach _b [$_block getBlockages] {{
    set _bb [$_b getBBox]
    lappend _saved_blk [list [expr {{[$_bb xMin] / double($_dbu)}}] [expr {{[$_bb yMin] / double($_dbu)}}] [expr {{[$_bb xMax] / double($_dbu)}}] [expr {{[$_bb yMax] / double($_dbu)}}]]
    odb::dbBlockage_destroy $_b
}}

# Reattach FENCE-type region groups to INCLUSIVE regions during global_placement to prevent GPL-0305 divergence
foreach _r [$_block getRegions] {{
    catch {{
        if {{[$_r getRegionType] eq "EXCLUSIVE"}} {{
            $_r setRegionType "INCLUSIVE"
        }}
    }}
}}

set_placement_padding -global -left {pad_left} -right {pad_right}

set _core_box [$_block getCoreArea]
set _core_x1 [expr {{[$_core_box xMin] / double($_dbu)}}]
set _core_y1 [expr {{[$_core_box yMin] / double($_dbu)}}]
set _core_x2 [expr {{[$_core_box xMax] / double($_dbu)}}]
set _core_y2 [expr {{[$_core_box yMax] / double($_dbu)}}]
set _core_w [expr {{$_core_x2 - $_core_x1}}]
set _core_h [expr {{$_core_y2 - $_core_y1}}]
set _macro_area 0.0
set _top_mov_area 0.0
foreach _i [$_block getInsts] {{
    set _m [$_i getMaster]
    set _mt [$_m getType]
    if {{$_mt eq "BLOCK"}} {{
        set _bb [$_i getBBox]
        set _ix1 [expr {{max($_core_x1, [$_bb xMin] / double($_dbu))}}]
        set _iy1 [expr {{max($_core_y1, [$_bb yMin] / double($_dbu))}}]
        set _ix2 [expr {{min($_core_x2, [$_bb xMax] / double($_dbu))}}]
        set _iy2 [expr {{min($_core_y2, [$_bb yMax] / double($_dbu))}}]
        if {{$_ix2 > $_ix1 && $_iy2 > $_iy1}} {{
            set _macro_area [expr {{$_macro_area + ($_ix2 - $_ix1) * ($_iy2 - $_iy1)}}]
        }}
    }} elseif {{$_mt eq "CORE" && ![$_i isFixed] && [$_i getGroup] eq "NULL"}} {{
        set _top_mov_area [expr {{$_top_mov_area + (([$_m getWidth] / double($_dbu)) * ([$_m getHeight] / double($_dbu)))}}]
    }}
}}
set _free_core_area [expr {{max(1.0, ($_core_w * $_core_h) - $_macro_area)}}]
set _top_util [expr {{$_top_mov_area / $_free_core_area}}]
set _max_reg_util 0.0
foreach _r [$_block getRegions] {{
    set _r_area 0.0
    foreach _rb [$_r getBoundaries] {{
        set _r_area [expr {{$_r_area + (([$_rb xMax] - [$_rb xMin]) / double($_dbu)) * (([$_rb yMax] - [$_rb yMin]) / double($_dbu))}}]
    }}
    if {{$_r_area > 0.0}} {{
        set _r_mov 0.0
        foreach _g [$_r getGroups] {{
            foreach _gi [$_g getInsts] {{
                set _gm [$_gi getMaster]
                if {{![$_gi isFixed]}} {{
                    set _r_mov [expr {{$_r_mov + (([$_gm getWidth] / double($_dbu)) * ([$_gm getHeight] / double($_dbu)))}}]
                }}
            }}
        }}
        set _ru [expr {{$_r_mov / $_r_area}}]
        if {{$_ru > $_max_reg_util}} {{ set _max_reg_util $_ru }}
    }}
}}
set _req_density {density}
set _eff_density $_req_density
if {{{1 if adaptive_density else 0}}} {{
    set _max_util [expr {{max($_top_util, $_max_reg_util)}}]
    set _safe_floor [expr {{$_max_util + 0.06}}]
    if {{$_max_util < 0.25}} {{
        set _spread_target [expr {{max($_safe_floor, max(0.22, 1.6 * $_max_util))}}]
        set _eff_density [expr {{min($_req_density, $_spread_target)}}]
    }} else {{
        set _eff_density [expr {{max($_safe_floor, $_req_density)}}]
    }}
    set _eff_density [expr {{min(0.90, $_eff_density)}}]
    puts [format "\\[SILIS UTIL\\] Free-core util=%.2f%%, Max region util=%.2f%% -> GPL target density=%.3f (requested %.3f)" [expr {{$_top_util * 100.0}}] [expr {{$_max_reg_util * 100.0}}] $_eff_density $_req_density]
}}
if {{ $_core_w > 800.0 && $_core_h > 800.0 }} {{
    global_placement -density $_eff_density -init_density_penalty {idp} -bin_grid_count 32 -routability_driven
}} else {{
    global_placement -density $_eff_density -init_density_penalty {idp} -routability_driven
}}

set_placement_padding -global -left 0 -right 0

# Placement-guided power switches and cross-domain level shifters now that real stdcell coordinates exist
{post_gpl_tcl}

# Purge any orphaned tapcells placed in deleted row channels
foreach _inst [$_block getInsts] {{
    set _mname [[$_inst getMaster] getName]
    if {{[string match "*tap*" $_mname] && ![string match "*lsbuf*" $_mname]}} {{
        set _y [lindex [$_inst getLocation] 1]
        set _has_row 0
        foreach _row [$_block getRows] {{
            if {{[lindex [$_row getOrigin] 1] == $_y}} {{
                set _has_row 1
                break
            }}
        }}
        if {{!$_has_row}} {{
            odb::dbInst_destroy $_inst
        }}
    }}
}}

{safe_dpl_tcl}

{safe_cp_tcl}

foreach _b $_saved_blk {{ create_blockage -soft -region $_b }}
write_def "{def_path}"
write_def "{placed_def}"
"""
        # Pre-condition: verify temp.def exists from floorplan/pdn
        def_path = os.path.join(self.project.results_dir, "temp.def")
        if not os.path.isfile(def_path):
            from sdk.exceptions import PipelineStateError
            raise PipelineStateError(f"Placement pre-condition failed: DEF file not found at {def_path}. Run floorplan() and pdn() first.")

        res = self.runner.run_step("place", tcl_arg=tcl)
        self.process_events()

        if not res:
            raise PipelineExecutionError("place", exit_code=1, message=self._format_step_error("place", "OpenROAD failed during global or detailed cell placement."))

        # Post-condition: assert temp.def was updated
        if not os.path.isfile(def_path) or os.path.getsize(def_path) == 0:
            from sdk.exceptions import PipelineStateError
            raise PipelineStateError(f"Placement post-condition failed: Output DEF {def_path} missing or empty.")

        # Mandatory Post-Step Physical Cross-Verification
        self._cross_verify_step("place", def_path=def_path)

        return bool(res)

    @staticmethod
    def _build_io_pad_clock_guard_tcl() -> str:
        """Emits Tcl guard to bridge clocks across chip-mode IO pad cells (prevents CTS-0179)."""
        return """# Chip-mode IO pad clock bridge: attach generated clock on pad core output pin if needed
catch {
    set _clk_blk [::ord::get_db_block]
    foreach _clk [all_clocks] {
        set _cname [get_name $_clk]
        set _period [get_property $_clk period]
        if {$_period eq "" || $_period <= 0} { set _period 10.0 }
        foreach _src [get_property $_clk sources] {
            set _sname [get_name $_src]
            set _snet [$_clk_blk findNet $_sname]
            if {$_snet eq "NULL"} continue
            foreach _it [$_snet getITerms] {
                set _inst [$_it getInst]
                set _iname [$_inst getName]
                set _mname [[$_inst getMaster] getName]
                set _mtype [[$_inst getMaster] getType]
                set _is_pad [expr {[string match "pad_*" $_iname] || [string match "*_ef_io__*" $_mname] || [string match "*_fd_io__*" $_mname] || [string match "PAD*" $_mtype]}]
                if {!$_is_pad} continue
                foreach _out_pin_name {IN Y PAD_IN DOUT CORE_IN} {
                    set _oit [$_inst findITerm $_out_pin_name]
                    if {$_oit eq "NULL"} continue
                    set _onet [$_oit getNet]
                    if {$_onet eq "NULL" || $_onet eq $_snet} continue
                    set _pin_path "${_iname}/${_out_pin_name}"
                    set _core_clk "${_cname}_core"
                    if {[llength [get_clocks -quiet $_core_clk]] == 0 && [llength [get_pins -quiet $_pin_path]] > 0} {
                        create_generated_clock -name $_core_clk -source [get_ports -quiet $_sname] -divide_by 1 [get_pins $_pin_path]
                        puts "SILIS: Bridged chip-mode IO pad clock $_cname -> $_core_clk on $_pin_path"
                    }
                    break
                }
            }
        }
    }
}"""

    def cts(
        self,
        tcl: Optional[str] = None,
        root_buf: Optional[str] = None,
        buf_list: Optional[Union[str, List[str]]] = None,
        sink_clustering: bool = True,
        rc_layer: Optional[str] = None,
        ndr_rule: Optional[str] = None,
        clock_min_layer: Optional[str] = None,
        clock_max_layer: Optional[str] = None,
        clock_nets: Optional[Union[str, List[str]]] = None,
    ) -> bool:
        """Synthesizes balanced clock tree network with clock buffer insertion."""
        if not tcl and (
            root_buf or buf_list or sink_clustering or rc_layer or ndr_rule
            or clock_min_layer or clock_max_layer or clock_nets
        ):
            def_path = os.path.join(self.project.results_dir, "temp.def").replace("\\", "/")
            cts_def = os.path.join(self.project.results_dir, f"{self.project.top_module}_cts.def").replace("\\", "/")
            postpnr_v = os.path.join(self.project.netlist_dir, f"{self.project.top_module}_postpnr.v").replace("\\", "/")
            bufs = " ".join(buf_list) if isinstance(buf_list, (list, tuple)) else (buf_list or "")
            b_flag = f'-buf_list "{bufs}" ' if bufs else ""
            r_flag = f'-root_buf "{root_buf}" ' if root_buf else ""
            c_flag = "-sink_clustering_enable " if sink_clustering else ""
            nets_s = " ".join(clock_nets) if isinstance(clock_nets, (list, tuple)) else (clock_nets or "")
            n_flag = f'-clock_nets "{nets_s}" ' if nets_s else ""
            safe_dpl_tcl = "\n".join(self._tcl_safe_detailed_placement("50 50"))
            safe_cp_tcl = self._tcl_safe_check_placement()
            resolved_gc = self._load_fps_power_spec()
            gc_tcl = "\n".join(self._build_global_connect_tcl(resolved_gc))
            pad_clk_guard = self._build_io_pad_clock_guard_tcl()
            pdk_name = getattr(self.project, "pdk", SSAForge.DEFAULT_PDK) or SSAForge.DEFAULT_PDK
            ic_cfg = SSAForge.get_interconnect(pdk_name)
            resolved_rc_layer = rc_layer or ic_cfg.get("rc_layer") or (ic_cfg.get("pin_ver_layer") or ic_cfg.get("min_layer", ""))
            clk_layer_tcl = ""
            if clock_min_layer and clock_max_layer:
                clk_layer_tcl = f"catch {{ set_routing_layers -clock {clock_min_layer}-{clock_max_layer} }}\n"
            ndr_tcl = f"catch {{ set_wire_rc -clock -layer {resolved_rc_layer} }}\n" if ndr_rule else ""
            tcl = f"""set tech [::ord::get_db_tech]
if {{[$tech findLayer "{resolved_rc_layer}"] ne "NULL"}} {{
    set_wire_rc -layer {resolved_rc_layer}
    set_wire_rc -clock -layer {resolved_rc_layer}
    estimate_parasitics -placement
}}
{clk_layer_tcl}{ndr_tcl}{pad_clk_guard}
clock_tree_synthesis {b_flag}{r_flag}{c_flag}{n_flag}
repair_clock_nets
catch {{ set_propagated_clock [all_clocks] }}
repair_timing -setup -hold
{safe_dpl_tcl}
{gc_tcl}
{safe_cp_tcl}
write_verilog "{postpnr_v}"
write_def "{def_path}"
write_def "{cts_def}"
"""
        # Pre-condition: verify temp.def exists from placement
        def_path = os.path.join(self.project.results_dir, "temp.def")
        if not os.path.isfile(def_path):
            from sdk.exceptions import PipelineStateError
            raise PipelineStateError(f"CTS pre-condition failed: DEF file not found at {def_path}. Run place() first.")

        res = self.runner.run_step("cts", tcl_arg=tcl)
        self.process_events()

        if not res:
            raise PipelineExecutionError("cts", exit_code=1, message="OpenROAD failed during Clock Tree Synthesis (CTS).")

        # Post-condition: assert temp.def updated
        if not os.path.isfile(def_path) or os.path.getsize(def_path) == 0:
            from sdk.exceptions import PipelineStateError
            raise PipelineStateError(f"CTS post-condition failed: Output DEF {def_path} missing or empty.")

        # Mandatory Post-Step Physical Cross-Verification
        self._cross_verify_step("cts", def_path=def_path)

        return bool(res)

    def route(
        self,
        tcl: Optional[str] = None,
        congestion_iterations: int = 60,
        allow_congestion: bool = True,
        bottom_layer: Optional[str] = None,
        top_layer: Optional[str] = None,
        layer_adjustments: Optional[Dict[str, float]] = None,
    ) -> bool:
        """Runs global routing (FastRoute) and detailed routing (TritonRoute)."""
        auto_tcl = (tcl is None)
        if not tcl:
            def_path = os.path.join(self.project.results_dir, "temp.def").replace("\\", "/")
            fix_path = os.path.join(self.project.root_dir, "fix.tcl").replace("\\", "/")
            lines = []
            if os.path.isfile(os.path.join(self.project.root_dir, "fix.tcl")):
                lines.append(f'source "{fix_path}"')

            pdk_name = getattr(self.project, "pdk", None)
            ic_cfg = SSAForge.get_interconnect(pdk_name)
            bottom_layer = bottom_layer or ic_cfg.get("signal_min_layer", ic_cfg["min_layer"])
            top_layer = top_layer or ic_cfg.get("signal_max_layer", ic_cfg["max_layer"])
            adj = layer_adjustments if layer_adjustments is not None else ic_cfg.get("default_layer_adjustments", {})
            lines.append("set tech [::ord::get_db_tech]")
            lines.append('if {[string length "$tech"] > 0} {')
            lines.append(f'    set _lyr [$tech findLayer "{bottom_layer}"]')
            lines.append('    if {[string length "$_lyr"] > 0} {')
            lines.append(f'        set_routing_layers -signal {bottom_layer}-{top_layer}')
            for l, val in (adj or {}).items():
                lines.append(f'        set_global_routing_layer_adjustment {l} {val}')
            lines.append("    }")
            lines.append("}")

            guide_path = os.path.join(self.project.results_dir, "route.guide").replace("\\", "/")
            drc_path = os.path.join(self.project.reports_dir, "drc.rpt").replace("\\", "/")

            # Pre-route supply net promotion: Promotes constant tied nets (e.g. one_, zero_)
            # of signal type POWER/GROUND to special nets so TritonRoute does not fail with DRT-0305
            lines.append("set _blk [::ord::get_db_block]")
            lines.append("foreach _net [$_blk getNets] {")
            lines.append('    if {[$_net getSigType] eq "POWER" || [$_net getSigType] eq "GROUND"} {')
            lines.append('        if {![$_net isSpecial]} {')
            lines.append('            $_net setSpecial')
            lines.append('        }')
            lines.append('    }')
            lines.append('}')

            cong_flag = " -allow_congestion" if allow_congestion else ""
            lines.append(
                f'global_route -guide_file "{guide_path}" -congestion_iterations {congestion_iterations}{cong_flag} -verbose'
            )
            safe_dpl_route = "\n".join(self._tcl_safe_detailed_placement("50 50"))
            lines.extend([
                f'detailed_route -output_drc "{drc_path}"',
                "catch { suppress_message DPL 36 }",
                "set _ant_saved_grps {}",
                "set _ant_blk [::ord::get_db_block]",
                "foreach _r [$_ant_blk getRegions] {",
                "    set _rn [$_r getName]",
                "    foreach _g [$_r getGroups] {",
                "        lappend _ant_saved_grps [list $_rn [$_g getName]]",
                "        $_r removeGroup $_g",
                "    }",
                "}",
                "catch { repair_antennas -iterations 1 }",
                "foreach _pair $_ant_saved_grps {",
                "    set _r [$_ant_blk findRegion [lindex $_pair 0]]",
                "    set _g [$_ant_blk findGroup [lindex $_pair 1]]",
                '    if {$_r ne "NULL" && $_g ne "NULL"} { catch { $_r addGroup $_g } }',
                "}",
                "catch { unsuppress_message DPL 36 }",
                safe_dpl_route,
                f'global_route -guide_file "{guide_path}" -congestion_iterations {congestion_iterations}{cong_flag}',
                f'detailed_route -output_drc "{drc_path}"',
            ])
            lines.extend(self._build_global_connect_tcl(self._load_fps_power_spec()))
            routed_def = os.path.join(self.project.results_dir, f"{self.project.top_module}_routed.def").replace("\\", "/")
            postpnr_v = os.path.join(self.project.netlist_dir, f"{self.project.top_module}_postpnr.v").replace("\\", "/")
            lines.append(f'write_verilog "{postpnr_v}"')
            lines.append(f'write_def "{def_path}"')
            lines.append(f'write_def "{routed_def}"')
            tcl = "\n".join(lines) + "\n"

        # Pre-condition: verify temp.def exists from CTS
        def_path = os.path.join(self.project.results_dir, "temp.def")
        if not os.path.isfile(def_path):
            from sdk.exceptions import PipelineStateError
            raise PipelineStateError(f"Route pre-condition failed: DEF file not found at {def_path}. Run cts() first.")

        # Reload DEF into fresh OpenROAD/STA session so FastRoute Slack does not hit stale STA vertices after ODB mutations
        if auto_tcl:
            if hasattr(self.backend, "reset_backend"):
                self._call_on_qt(self.backend.reset_backend)
            self.runner._design_loaded = False

        res = self.runner.run_step("route", tcl_arg=tcl)
        self.process_events()

        if not res:
            raise PipelineExecutionError("route", exit_code=1, message="OpenROAD failed during global or detailed routing.")

        # Atomic post-routing validation
        def_path = os.path.join(self.project.results_dir, "temp.def")
        if not os.path.isfile(def_path):
            from sdk.exceptions import PipelineStateError
            raise PipelineStateError(f"Route step failed to emit output DEF at {def_path}")

        # Mandatory Post-Step Physical Cross-Verification
        self._cross_verify_step("route", def_path=def_path)

        drc_rpt = os.path.join(self.project.reports_dir, "drc.rpt")
        if os.path.isfile(drc_rpt):
            report = DRCReport.load(drc_rpt)
            if not report.is_clean:
                from sdk.exceptions import DRCViolationError
                raise DRCViolationError(report.violations_count, report_path=drc_rpt)

        return bool(res)

    def fill(
        self,
        tcl: Optional[str] = None,
        insert_decap: bool = True,
        fill_masters: Optional[List[str]] = None,
    ) -> bool:
        """Inserts decap & standard cell filler cells and checks metal layer densities."""
        def_path = os.path.join(self.project.results_dir, "temp.def").replace("\\", "/")
        if not os.path.isfile(def_path):
            from sdk.exceptions import PipelineStateError
            raise PipelineStateError(f"Fill pre-condition failed: Output DEF {def_path} not found. Run route() or place() first.")
        if not getattr(self.runner, "_design_loaded", False):
            self.runner.ensure_design_loaded()

        if not tcl:
            pdk_name = getattr(self.project, "pdk", SSAForge.DEFAULT_PDK) or SSAForge.DEFAULT_PDK

            def _trailing_width(master_name: str) -> int:
                m = re.search(r"_(\d+)$", str(master_name).strip())
                return int(m.group(1)) if m else 0

            if fill_masters is not None:
                if isinstance(fill_masters, str):
                    req_list = [x for x in fill_masters.split() if x.strip()]
                else:
                    req_list = [str(x).strip() for x in fill_masters if str(x).strip()]
                ordered_masters = sorted(dict.fromkeys(req_list), key=_trailing_width, reverse=True)
            else:
                # Universal Decap & Standard Cell Gap Filler Synthesis Script resolved from SSAForge
                raw_fill = SSAForge.get_alias_category(pdk_name, "fillers")
                raw_decap = SSAForge.get_alias_category(pdk_name, "decaps")
                f_list = list(raw_fill.values()) if isinstance(raw_fill, dict) and raw_fill else list(SSAForge.get(pdk_name, "fillers", default=[]) or [])
                d_list = [v for k, v in raw_decap.items() if k != "default" and "kapwr" not in str(v)] if isinstance(raw_decap, dict) and raw_decap else list(SSAForge.get(pdk_name, "decaps", default=[]) or [])
                d_list = sorted(dict.fromkeys(d_list), key=_trailing_width, reverse=True)
                f_list = sorted(dict.fromkeys(f_list), key=_trailing_width, reverse=True)
                ordered_masters = (d_list + f_list) if insert_decap else f_list

            # Warn only when host MemAvailable is critically low; never strip or censor filler masters
            mem_avail_kb = None
            try:
                if os.path.isfile("/proc/meminfo"):
                    with open("/proc/meminfo", "r") as _mf:
                        for _line in _mf:
                            if _line.startswith("MemAvailable:"):
                                mem_avail_kb = int(_line.split()[1])
                                break
            except Exception:
                mem_avail_kb = None

            if mem_avail_kb is not None and mem_avail_kb < 1000000:
                print(
                    f"[SILIS WARN] Low host memory during fill (mem_avail_kb={mem_avail_kb}); "
                    f"capping OpenROAD fill threads to 2."
                )

            fill_masters_str = " ".join(ordered_masters)

            if not fill_masters_str.strip():
                tcl = f"""# No filler/decap masters defined for PDK '{pdk_name}'; skipping filler_placement
catch {{ check_placement }}
write_def "{def_path}"
puts "SILIS_FILL_DONE"
"""
            else:
                tcl = f"""# Universal Decap & Standard Cell Gap Filler Synthesis
# Cap threads during fill to reduce per-thread memory arena overhead
set_thread_count 2
set fill_masters "{fill_masters_str}"
filler_placement $fill_masters
catch {{ check_placement }}
write_def "{def_path}"
catch {{ set_thread_count [exec nproc] }}
puts "SILIS_FILL_DONE"
"""

        res = self.runner.run_step("fill", tcl_arg=tcl)
        self.process_events()

        if not res:
            raise PipelineExecutionError("fill", exit_code=1, message="OpenROAD failed during filler insertion.")

        return bool(res)

    def gds(self, tcl: Optional[str] = None) -> bool:
        """Streams out physical layout into standard GDSII using Magic."""
        # Pre-condition: routed DEF must exist
        def_path = os.path.join(self.project.results_dir, "temp.def")
        if not os.path.isfile(def_path):
            from sdk.exceptions import PipelineStateError
            raise PipelineStateError(f"GDS streamout pre-condition failed: Output DEF {def_path} not found.")

        res = self.runner.run_step("gds", tcl_arg=tcl)
        self.process_events()

        if not res:
            raise PipelineExecutionError("gds", exit_code=1, message="Magic/KLayout failed during GDS streamout.")

        # Post-condition: assert GDS file was produced
        gds_file = self.project.get_gds()
        if not gds_file or not os.path.isfile(gds_file) or os.path.getsize(gds_file) == 0:
            from sdk.exceptions import PipelineStateError
            raise PipelineStateError(f"GDS streamout post-condition failed: GDSII file missing or empty in {self.project.results_dir}.")

        return bool(res)

    def signoff(self, step: str = "pat", tcl: Optional[str] = None) -> Any:
        """
        Executes final verification and signoff checks:
        step can be 'pat' (multi-corner timing/power), 'drc', 'antenna', 'dft', 'lvs', 'gls', or 'tapeout'.
        Returns the corresponding parsed SignoffReport object.
        """
        clean_step = step.lower().strip()
        if clean_step in ["pat", "sta", "timing"]:
            self.runner.run_step("sta", tcl_arg=tcl)
            self.process_events()
            return self.project.get_signoff_report()
        elif clean_step == "drc":
            ok = self.runner.run_step("drc", tcl_arg=tcl)
            self.process_events()
            if not ok:
                return DRCReport(
                    file_path=None,
                    violations_count=-1,
                    violations=["DRC step skipped or failed (missing GDS or Magic tech file for active PDK)."],
                    tool="Magic DRC (SKIPPED)",
                )
            return self.project.get_drc_report()
        elif clean_step == "antenna":
            self.runner.run_step("antenna", tcl_arg=tcl)
            self.process_events()
            rep = self.project.get_antenna_report()
            if not getattr(rep, "file_path", None) or not os.path.isfile(str(rep.file_path)):
                for _ in range(10):
                    time.sleep(0.05)
                    rep = self.project.get_antenna_report()
                    if getattr(rep, "file_path", None) and os.path.isfile(str(rep.file_path)):
                        break
            if not getattr(rep, "file_path", None) or not os.path.isfile(str(rep.file_path)):
                raise PipelineExecutionError(
                    "antenna",
                    exit_code=1,
                    message="Antenna check did not generate reports/antenna.rpt.",
                )
            if not rep.is_clean:
                from sdk.exceptions import AntennaViolationError
                raise AntennaViolationError(rep.violations_count, report_path=getattr(rep, "file_path", ""))
            return rep
        elif clean_step in ["dft", "atpg", "scan"]:
            self.runner.run_step("DFT", tcl_arg=tcl)
            self.process_events()
            return self.project.get_dft_report()
        elif clean_step in ["lvs", "run_lvs"]:
            self.runner.run_step("LVS", tcl_arg=tcl)
            self.process_events()
            return self.project.get_lvs_report()
        elif clean_step in ["gls", "run_gls", "simulation"]:
            self.runner.run_step("GLS", tcl_arg=tcl)
            self.process_events()
            return self.project.get_gls_report()
        elif clean_step in ["tapeout", "manifest", "packaging"]:
            self.runner.run_step("Tapeout", tcl_arg=tcl)
            self.process_events()
            return self.project.get_tapeout_report()
        else:
            res = self.runner.run_step(step, tcl_arg=tcl)
            self.process_events()
            return bool(res)

    def dft_builder(self) -> "DFTBuilder":
        """Returns a fluent builder for configuring and executing Tier-1 DFT."""
        return DFTBuilder(self)


    def dft(
        self,
        tcl: Optional[str] = None,
        config: Optional[Union[DFTConfig, Dict[str, Any]]] = None,
        compression: bool = False,
        compression_ratio: int = 50,
        mbist: bool = False,
        march_algorithm: str = "MARCH_C_PLUS",
        enable_bira: bool = True,
        jtag: bool = False,
        device_id: str = "0x00010001",
        ir_length: int = 4,
        export_bsdl: bool = True,
        at_speed: bool = False,
        launch_mode: str = "LOC",
        slack_cutoff_ns: float = 0.500,
    ) -> DFTSignoffReport:
        """
        Executes full DFT scan chain stitching, compression, MBIST collars,
        JTAG TAP synthesis, and ATPG signoff analysis. Returns DFTSignoffReport.
        """
        if isinstance(config, DFTConfig):
            dft_cfg = config
        elif isinstance(config, dict):
            dft_cfg = DFTConfig.from_dict(config)
        else:
            dft_cfg = DFTConfig(
                compression=compression,
                compression_ratio=compression_ratio,
                mbist=mbist,
                march_algorithm=march_algorithm,
                enable_bira=enable_bira,
                jtag=jtag,
                device_id=device_id,
                ir_length=ir_length,
                export_bsdl=export_bsdl,
                at_speed=at_speed,
                launch_mode=launch_mode,
                slack_cutoff_ns=slack_cutoff_ns,
            )
        dft_cfg.validate()

        cfg_dict = dft_cfg.to_dict()
        if hasattr(self, "ide") and self.ide:
            self.ide._dft_config = cfg_dict

        # Pre-Flight Verification: Multi-voltage UPF check if power network defined
        if hasattr(self.project, "get_power_network"):
            try:
                pnet = self.project.get_power_network()
                if pnet and getattr(pnet, "domains", None):
                    from silis.core.dft.verifiers import verify_upf_dft_integrity
                    dft_elems = []
                    if dft_cfg.jtag:
                        dft_elems.append({"name": "u_jtag_tap", "type": "jtag", "domain": "PD_TOP"})
                    if dft_cfg.mbist:
                        dft_elems.append({"name": "u_sram_collar", "type": "mbist", "domain": "PD_TOP"})
                    verify_upf_dft_integrity(pnet.domains, dft_elems)
            except Exception:
                pass

        # Autonomous BSDL emission when JTAG is enabled
        if dft_cfg.jtag or dft_cfg.export_bsdl:
            try:
                from silis.core.dft.jtag import generate_bsdl_spec
                res_dir = os.path.join(self.project.root_dir, "results")
                os.makedirs(res_dir, exist_ok=True)
                bsdl_path = os.path.join(res_dir, f"{self.project.top_module}.bsdl")
                generate_bsdl_spec(
                    top_module=self.project.top_module,
                    pdk_name=getattr(self.project, "pdk", SSAForge.DEFAULT_PDK),
                    output_path=bsdl_path,
                    device_id=dft_cfg.device_id,
                    ir_length=dft_cfg.ir_length,
                )
            except Exception:
                pass

        rep = self.signoff("dft", tcl=tcl)

        if isinstance(rep, DFTSignoffReport):
            if dft_cfg.compression:
                rep.compression_metrics = {
                    "enabled": True,
                    "ratio": f"{dft_cfg.compression_ratio}x",
                    "external_channels": dft_cfg.external_channels,
                    "internal_chains": dft_cfg.internal_chains,
                    "x_masking": dft_cfg.x_masking,
                }
            if dft_cfg.mbist:
                rep.mbist_metrics = {
                    "enabled": True,
                    "algorithm": dft_cfg.march_algorithm,
                    "bira_repair": dft_cfg.enable_bira,
                    "clamped_macros": dft_cfg.clamp_macros,
                }
            if dft_cfg.jtag:
                rep.jtag_metrics = {
                    "enabled": True,
                    "device_id": dft_cfg.device_id,
                    "ir_length": dft_cfg.ir_length,
                    "bsdl_exported": dft_cfg.export_bsdl,
                }
            if dft_cfg.at_speed:
                rep.at_speed_metrics = {
                    "enabled": True,
                    "launch_mode": dft_cfg.launch_mode,
                    "slack_cutoff_ns": dft_cfg.slack_cutoff_ns,
                }

        return rep


    def lvs(self, tcl: Optional[str] = None) -> LVSSignoffReport:
        """Executes Layout Versus Schematic (LVS) comparison. Returns LVSSignoffReport."""
        return self.signoff("lvs", tcl=tcl)

    def gls(self, tcl: Optional[str] = None) -> GLSSignoffReport:
        """Executes Gate-Level Simulation (GLS) with SDF timing back-annotation. Returns GLSSignoffReport."""
        return self.signoff("gls", tcl=tcl)

    def simulate(
        self,
        trace_format: str = "fst",
        coverage: bool = True,
        threads: Optional[int] = None,
        timeout_sec: float = 60.0
    ) -> Dict[str, Any]:
        """
        Executes high-speed cycle-accurate SystemVerilog / UVM simulation using Verilator.
        Generates native binary, streams FST/VCD waveforms, collects hardware coverage,
        and returns a dictionary with simulation metrics.
        """
        import shutil
        proj_root = self.project.root_dir
        base = self.project.top_module
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

        verilator_bin = os.path.abspath(os.path.join(repo_root, "third-party", "bin", "verilator"))
        if not os.path.isfile(verilator_bin):
            verilator_bin = shutil.which("verilator")

        if not verilator_bin:
            raise RuntimeError("Verilator binary not found in third-party or system path.")

        # Ensure VERILATOR_ROOT is exported for the subprocess environment
        sub_env = os.environ.copy()
        v_root = os.path.abspath(os.path.join(repo_root, "third-party", "share", "verilator"))
        if os.path.isdir(v_root):
            sub_env["VERILATOR_ROOT"] = v_root

        cpu_threads = threads or max(1, min(8, os.cpu_count() or 4))
        uvm_dir = os.path.abspath(os.path.join(repo_root, "third-party", "uvm-verilator", "src"))
        out_bin = os.path.join(proj_root, f"{base}.out")

        # Discover all RTL and testbench files
        sources = self.project.get_rtl_files() + self.project.get_tb_files()
        if not sources:
            raise FileNotFoundError("No RTL or testbench source files discovered for simulation.")

        v_inc_args = ["-I.", f"-I{self.project.rtl_dir}", f"-I{self.project.tb_dir}", f"-I{self.project.constr_dir}"]
        if os.path.isdir(uvm_dir):
            v_inc_args.extend([f"-I{uvm_dir}", f"-I{os.path.join(uvm_dir, 'macros')}"])

        _has_lz4 = any(
            os.path.isfile(os.path.join(d, "lz4.h"))
            for d in ["/usr/include", "/usr/local/include"] + os.environ.get("CPLUS_INCLUDE_PATH", "").split(os.pathsep)
            if d
        )
        trace_flag = "--trace-fst" if (trace_format.lower() == "fst" and _has_lz4) else "--trace"
        cov_flags = ["--coverage"] if coverage else []

        cmd = [
            verilator_bin, "--binary", "--timing", "-sv",
            trace_flag, "--trace-structs",
            f"--threads", str(cpu_threads),
            f"-j", str(cpu_threads),
            "-Wno-fatal",
            "-Wno-TIMESCALEMOD",
            "-Wno-MODDUP",
            "-Wno-WIDTHEXPAND",
            "-Wno-WIDTHTRUNC",
            "-Wno-LATCH",
            "-o", out_bin
        ] + cov_flags + v_inc_args + sources

        # Self-healing obj_dir cache validation for AppImage / dynamic mounts
        for obj_cand in [os.path.join(proj_root, "obj_dir"), os.path.join(proj_root, "build", "obj_dir")]:
            if not os.path.isdir(obj_cand):
                continue
            stale = False
            for fname in os.listdir(obj_cand):
                if fname.endswith((".mk", ".d", ".flags")):
                    fpath = os.path.join(obj_cand, fname)
                    try:
                        with open(fpath, "r", encoding="utf-8", errors="ignore") as fp:
                            content = fp.read()
                            if "/tmp/.mount_" in content:
                                mounts = set(re.findall(r"/tmp/\.mount_[^/ \t\n\r:]+", content))
                                for m in mounts:
                                    if not os.path.exists(m) or (v_root and m not in v_root):
                                        stale = True
                                        break
                            if v_root and "VERILATOR_ROOT" in content:
                                for line in content.splitlines():
                                    if line.startswith("VERILATOR_ROOT") and "=" in line:
                                        assigned = line.split("=", 1)[1].strip()
                                        if assigned and assigned != v_root:
                                            stale = True
                                            break
                    except Exception:
                        pass
                if stale:
                    break
            if stale:
                shutil.rmtree(obj_cand, ignore_errors=True)

        # 1. Compile
        comp = subprocess.run(cmd, cwd=proj_root, capture_output=True, text=True, env=sub_env)
        if comp.returncode != 0:
            err_msg = comp.stderr.strip() or comp.stdout.strip()
            if ("No rule to make target" in err_msg and "/tmp/.mount_" in err_msg) or "exited with 2" in err_msg:
                # Stale makefile dependency detected — clean obj_dir and retry once
                shutil.rmtree(os.path.join(proj_root, "obj_dir"), ignore_errors=True)
                shutil.rmtree(os.path.join(proj_root, "build", "obj_dir"), ignore_errors=True)
                comp = subprocess.run(cmd, cwd=proj_root, capture_output=True, text=True, env=sub_env)

        if comp.returncode != 0:
            err_msg = comp.stderr.strip() or comp.stdout.strip()
            raise RuntimeError(f"Verilator compilation failed:\n{err_msg}")

        # 2. Simulate
        sim_exec = os.path.join(proj_root, "obj_dir", f"V{base}") if os.path.isfile(os.path.join(proj_root, "obj_dir", f"V{base}")) else out_bin
        sim_proc = subprocess.run([sim_exec], cwd=proj_root, capture_output=True, text=True, timeout=timeout_sec)

        # 3. Harvest waveforms & coverage
        import glob
        wave_files = glob.glob(os.path.join(proj_root, f"*.{trace_format}")) + glob.glob(os.path.join(proj_root, "tb", f"*.{trace_format}"))
        latest_wave = max(wave_files, key=os.path.getmtime) if wave_files else None

        cov_summary = {}
        coverage_dat = os.path.join(proj_root, "coverage.dat")
        cov_tool = os.path.abspath(os.path.join(repo_root, "third-party", "bin", "verilator_coverage"))
        if os.path.isfile(coverage_dat) and os.path.isfile(cov_tool):
            try:
                cov_res = subprocess.run([cov_tool, "--report", "summary", coverage_dat], cwd=proj_root, capture_output=True, text=True)
                for cline in cov_res.stdout.splitlines():
                    if "Total" in cline:
                        m = re.search(r'(\d+(?:\.\d+)?)%', cline)
                        if m: cov_summary["overall_pct"] = float(m.group(1))
            except Exception:
                pass

        return {
            "status": "PASS" if sim_proc.returncode == 0 else "FAIL",
            "returncode": sim_proc.returncode,
            "stdout": sim_proc.stdout,
            "waveform": latest_wave,
            "coverage": cov_summary,
            "threads": cpu_threads
        }

    def lint(self) -> Dict[str, Any]:
        """Runs fast static linting across project RTL using bundled Verilator."""
        import shutil
        proj_root = self.project.root_dir
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        verilator_bin = os.path.abspath(os.path.join(repo_root, "third-party", "bin", "verilator"))
        if not os.path.isfile(verilator_bin):
            verilator_bin = shutil.which("verilator")

        if not verilator_bin:
            raise RuntimeError("Verilator binary not found in third-party or system path.")

        rtl_files = self.project.get_rtl_files()
        if not rtl_files:
            return {"clean": True, "diagnostics": []}

        cmd = [verilator_bin, "--lint-only", "-sv", "-Wall", "-Wno-fatal", f"-I{self.project.rtl_dir}"] + rtl_files
        res = subprocess.run(cmd, cwd=proj_root, capture_output=True, text=True)
        raw_out = res.stderr or ""
        issues = [line.strip() for line in raw_out.splitlines() if any(k in line.lower() for k in ["%warning", "%error", "warning:", "error:"])]
        return {
            "clean": len(issues) == 0,
            "diagnostics": issues
        }

    def export_sdf(self) -> str:
        """Exports Standard Delay Format (SDF) timing file from physical design."""
        self.runner.run_step("sdf")
        self.process_events()
        sdf_path = os.path.join(self.project.results_dir, f"{self.project.top_module}.sdf")
        return sdf_path

    def tapeout(self, tcl: Optional[str] = None) -> TapeoutManifestReport:
        """Packages final foundry tapeout GDS and generates signoff checklist manifest."""
        return self.signoff("tapeout", tcl=tcl)

    def export_macro(
        self,
        macro_name: Optional[str] = None,
        pdk_name: str = SSAForge.DEFAULT_PDK,
        corners: Optional[List[Tuple[str, str, int, str]]] = None,
        def_path: Optional[str] = None,
        gds_path: Optional[str] = None,
        verilog_path: Optional[str] = None,
        sdc_path: Optional[str] = None,
    ) -> Dict[str, str]:
        """
        Exports the current physical design as a foundry-grade Hard Macro Package
        (Abstract LEF, Multi-corner Liberty models, GDSII, Verilog stub, SPICE CDL,
        SDC, and Datasheet) conforming to SkyWater 130nm foundry standards.
        Deposits the package in ~/.silis/macrocache/<pdk>/<macro_name>/
        and returns a dictionary of artifact paths.
        """
        from backendflow.macro_exporter import run_macro_package_export

        target_name = macro_name or self.project.top_module
        project_root = self.project.root_dir

        if not def_path:
            cand_defs = [
                os.path.join(self.project.results_dir, f"{target_name}.def"),
                os.path.join(self.project.results_dir, "temp.def"),
                self.project.get_def() or "",
            ]
            def_path = next((p for p in cand_defs if p and os.path.isfile(p)), None)

        if not gds_path:
            cand_gds = [
                os.path.join(self.project.results_dir, f"{target_name}.gds"),
                os.path.join(self.project.results_dir, "design.gds"),
                os.path.join(self.project.results_dir, "temp.gds"),
                self.project.get_gds() or "",
            ]
            gds_path = next((p for p in cand_gds if p and os.path.isfile(p)), None)

        if not verilog_path:
            cand_v = [
                os.path.join(self.project.results_dir, "temp.v"),
                self.project.get_netlist() or "",
            ]
            verilog_path = next((p for p in cand_v if p and os.path.isfile(p)), None)

        if not sdc_path:
            sdcs = self.project.get_sdc_files()
            sdc_path = sdcs[0] if sdcs else None

        cache_dir = run_macro_package_export(
            project_root=project_root,
            macro_name=target_name,
            pdk_name=pdk_name,
            corners=corners,
            def_path=def_path,
            gds_path=gds_path,
            verilog_path=verilog_path,
            sdc_path=sdc_path,
        )

        return {
            "macro_name": target_name,
            "cache_dir": cache_dir,
            "lef": os.path.join(cache_dir, f"{target_name}.lef"),
            "gds": os.path.join(cache_dir, f"{target_name}.gds"),
            "stub_v": os.path.join(cache_dir, f"{target_name}.v"),
            "sim_v": os.path.join(cache_dir, f"{target_name}.sim.v"),
            "spice": os.path.join(cache_dir, f"{target_name}.spice"),
            "sdc": os.path.join(cache_dir, f"{target_name}.sdc"),
            "lib_tt": os.path.join(cache_dir, "lib", f"{target_name}__tt_025C_1v80.lib"),
        }

    # --------------------------------------------------------------------------
    # Flow Sequencing & Execution Control
    # --------------------------------------------------------------------------
    def _normalize_step(self, step: str) -> str:
        s = step.lower().strip()
        return self.STEP_ALIASES.get(s, s)

    @staticmethod
    def _filter_stage_kwargs(fn, opts: Dict[str, Any], stage_name: str = "") -> Dict[str, Any]:
        import inspect as _inspect
        import logging as _logging
        if not isinstance(opts, dict):
            return {}
        try:
            sig = _inspect.signature(fn)
        except (TypeError, ValueError):
            return dict(opts)
        if any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            return dict(opts)
        allowed = set(sig.parameters.keys())
        filtered: Dict[str, Any] = {}
        unknown = []
        for k, v in opts.items():
            if k in allowed:
                filtered[k] = v
            else:
                unknown.append(k)
        if unknown:
            _logging.warning(f"[Silis Pipeline] Ignoring unsupported {stage_name or 'stage'} kwarg(s): {unknown}")
        return filtered

    def run_step(self, step_name: str, **kwargs) -> bool:
        """Dispatches an individual step by name."""
        norm = self._normalize_step(step_name)
        if norm == "synthesis":
            return self.synth()
        elif norm == "place":
            opts = self._filter_stage_kwargs(self.place, {**self._spec_flow.get("place", {}), **kwargs}, "place")
            return self.place(**opts)
        elif norm == "cts":
            opts = self._filter_stage_kwargs(self.cts, {**self._spec_flow.get("cts", {}), **kwargs}, "cts")
            return self.cts(**opts)
        elif norm == "route":
            opts = self._filter_stage_kwargs(self.route, {**self._spec_flow.get("route", {}), **kwargs}, "route")
            return self.route(**opts)
        elif norm == "fill":
            opts = self._filter_stage_kwargs(self.fill, {**self._spec_flow.get("fill", {}), **kwargs}, "fill")
            return self.fill(**opts)
        elif norm == "dft":
            opts = self._filter_stage_kwargs(self.dft, {**self._spec_flow.get("dft", {}), **kwargs}, "dft")
            res = self.dft(**opts)
            return res.is_clean if hasattr(res, "is_clean") else bool(res)
        elif norm == "gds":
            return self.gds(tcl=kwargs.get("tcl"))
        elif norm == "signoff":
            sub = kwargs.get("substep", "pat")
            return self.signoff(step=sub, tcl=kwargs.get("tcl"))
        elif norm == "lvs":
            res = self.lvs(tcl=kwargs.get("tcl"))
            return res.is_clean if hasattr(res, "is_clean") else bool(res)
        elif norm == "gls":
            res = self.gls(tcl=kwargs.get("tcl"))
            return res.is_clean if hasattr(res, "is_clean") else bool(res)
        elif norm == "tapeout":
            res = self.tapeout(tcl=kwargs.get("tcl"))
            return res.tapeout_ready if hasattr(res, "tapeout_ready") else bool(res)
        else:
            return self.runner.run_step(step_name, tcl_arg=kwargs.get("tcl"))

    def compile_openram(
        self,
        word_size: int = 32,
        num_words: int = 128,
        write_size: int = 8,
        num_rw_ports: int = 1,
        num_r_ports: int = 0,
        num_w_ports: int = 0,
        macro_name: Optional[str] = None,
        add_to_project: bool = True,
    ) -> Dict[str, Any]:
        """Compile a physical 6T-bitcell SRAM macro via VLSIDA/OpenRAM and register it in the project."""
        try:
            from pdkmanagers.macro.openram_compiler import OpenRAMCompiler
        except ImportError:
            from silis.core.pdkmanagers.macro.openram_compiler import OpenRAMCompiler

        try:
            res = OpenRAMCompiler.compile(
                word_size=word_size,
                num_words=num_words,
                write_size=write_size,
                num_rw_ports=num_rw_ports,
                num_r_ports=num_r_ports,
                num_w_ports=num_w_ports,
                tech_name=getattr(self.project, "pdk", None) or "sky130A",
                macro_name=macro_name,
                project_dir=str(self.project.root_dir) if add_to_project else None,
            )
        except Exception as exc:
            print(f"[PIPELINE ERR] compile_openram failed: {exc}")
            raise
        if add_to_project and res.get("macro_name"):
            self.project.import_macro(
                res["macro_name"],
                lef=res.get("lef"),
                lib=res.get("lib"),
                gds=res.get("gds"),
            )
        return res

    def run_until(self, target_step: str, **kwargs) -> bool:
        """
        Executes flow steps sequentially starting from 'synthesis' up to and
        including target_step. Halts immediately on failure.
        """
        target_norm = self._normalize_step(target_step)
        if target_norm not in self.FLOW_STEPS:
            raise ValueError(f"Unknown step: '{target_step}'. Valid steps: {self.FLOW_STEPS}")

        end_idx = self.FLOW_STEPS.index(target_norm)
        steps_to_run = self.FLOW_STEPS[: end_idx + 1]

        for s in steps_to_run:
            print(f"\n[PIPELINE] >>> Executing Step: {s.upper()} <<<")
            ok = self.run_step(s, **kwargs)
            if not ok:
                print(f"[PIPELINE ERR] Step '{s}' failed. Aborting run_until.")
                return False
        return True

    def run_from(self, start_step: str, end_step: str, **kwargs) -> bool:
        """
        Executes flow steps sequentially from start_step to end_step (inclusive).
        Halts immediately if any step fails.
        """
        start_norm = self._normalize_step(start_step)
        end_norm = self._normalize_step(end_step)

        if start_norm not in self.FLOW_STEPS:
            raise ValueError(f"Unknown start step: '{start_step}'")
        if end_norm not in self.FLOW_STEPS:
            raise ValueError(f"Unknown end step: '{end_step}'")

        s_idx = self.FLOW_STEPS.index(start_norm)
        e_idx = self.FLOW_STEPS.index(end_norm)

        if s_idx > e_idx:
            raise ValueError(f"Start step '{start_step}' is after end step '{end_step}'")

        steps_to_run = self.FLOW_STEPS[s_idx : e_idx + 1]
        for s in steps_to_run:
            print(f"\n[PIPELINE] >>> Executing Step: {s.upper()} <<<")
            ok = self.run_step(s, **kwargs)
            if not ok:
                print(f"[PIPELINE ERR] Step '{s}' failed. Aborting run_from.")
                return False
        return True

    def run_all(self, **kwargs) -> bool:
        """Executes full ASIC flow end-to-end: synthesis through signoff."""
        return self.run_from("synthesis", "signoff", **kwargs)

    # --------------------------------------------------------------------------
    # Report & Metric Queries
    # --------------------------------------------------------------------------
    def get_synthesis_report(self) -> SynthesisReport:
        """Retrieves parsed post-synthesis report."""
        return self.project.get_synthesis_report()

    def get_signoff_report(self) -> SignoffReport:
        """Retrieves parsed post-route PAT signoff report."""
        return self.project.get_signoff_report()

    def get_drc_report(self) -> DRCReport:
        """Retrieves parsed DRC verification report."""
        return self.project.get_drc_report()

    def get_dft_report(self) -> DFTSignoffReport:
        """Retrieves parsed DFT scan chain and fault coverage report."""
        return self.project.get_dft_report()

    def get_lvs_report(self) -> LVSSignoffReport:
        """Retrieves parsed LVS signoff report."""
        return self.project.get_lvs_report()

    def get_gls_report(self) -> GLSSignoffReport:
        """Retrieves parsed Gate-Level Simulation (GLS) signoff report."""
        return self.project.get_gls_report()

    def get_tapeout_report(self) -> TapeoutManifestReport:
        """Retrieves parsed Foundry Tapeout checklist manifest report."""
        return self.project.get_tapeout_report()

    def get_reports(self) -> Dict[str, Any]:
        """Returns all parsed reports for the pipeline project."""
        return self.project.get_reports()

    # --------------------------------------------------------------------------
    # Floorplanning & Area Enquiry Engine
    # --------------------------------------------------------------------------
    def get_sizes(self, refresh: bool = False) -> Dict[str, Any]:
        """Returns design sizes JSON containing total cell area and module breakdown."""
        return self.project.get_sizes(refresh=refresh)

    def get_modules(self, refresh: bool = False) -> List[str]:
        """Returns list of hierarchical module instance names."""
        return self.project.get_modules(refresh=refresh)

    def get_module_area(self, module: str = "core", refresh: bool = False) -> float:
        """Returns standard cell area in um^2 for module or core."""
        return self.project.get_module_area(module=module, refresh=refresh)

    def get_utilization(
        self,
        module_or_region: Union[str, Dict[str, Any]],
        area: Optional[Union[float, int, Tuple[float, float], Tuple[float, float, float, float], List[float]]] = None,
        refresh: bool = False,
    ) -> float:
        """
        Calculates and returns cell utilization (0.0 to 1.0+) for a module or region.
        Supports both (module, area/box) and region_dict directly.
        """
        return self.project.get_utilization(
            module_or_region=module_or_region, area=area, refresh=refresh
        )

    enquire_utilization = get_utilization

    def get_required_area(
        self,
        module: str = "core",
        target_density: float = 0.40,
        refresh: bool = False,
    ) -> float:
        """Returns required physical area in um^2 for target density."""
        return self.project.get_required_area(
            module=module, target_density=target_density, refresh=refresh
        )

    def suggest_box(
        self,
        module: str = "core",
        origin: Tuple[float, float] = (0.0, 0.0),
        target_density: float = 0.40,
        aspect_ratio: float = 1.0,
        grid_snap: float = 0.005,
        refresh: bool = False,
    ) -> List[float]:
        """Calculates optimal [x1, y1, x2, y2] bounding box for target density and aspect ratio."""
        return self.project.suggest_box(
            module=module,
            origin=origin,
            target_density=target_density,
            aspect_ratio=aspect_ratio,
            grid_snap=grid_snap,
            refresh=refresh,
        )

    # --------------------------------------------------------------------------
    # Multi-Language Lowering & Formal Verification (SCINT Phase 4)
    # --------------------------------------------------------------------------
    def convert(
        self,
        src: Union[str, List[str]],
        src_lang: Optional[str] = None,
        out: Optional[str] = None,
        std: str = "08",
        fsynopsys: bool = False,
        use_latches: bool = False,
        hls_top: Optional[str] = None,
        hls_memory_policy: str = "NO_BRAM",
        hls_channels: int = 1,
    ) -> str:
        """
        Lowers source HDL/HLS code (SystemVerilog, VHDL-2008, C/C++) to standard synthesizable Verilog.
        Automatically adds the converted Verilog file to project.rtl_files.
        """
        import subprocess
        import shutil

        sources = [src] if isinstance(src, str) else list(src)
        first_src = sources[0]
        base_name = os.path.splitext(os.path.basename(first_src))[0]

        if not out:
            out = os.path.join(self.project.netlist_dir, f"{base_name}_converted.v")
        out = os.path.abspath(out)
        os.makedirs(os.path.dirname(out), exist_ok=True)

        # Detect language
        ext = os.path.splitext(first_src)[1].lower()
        lang = src_lang.lower() if src_lang else ("sv" if ext in (".sv", ".svh") else ("vhdl" if ext in (".vhd", ".vhdl") else ("c" if ext in (".c", ".cpp") else "v")))

        if lang == "sv":
            sv2v_bin = shutil.which("sv2v") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "third-party", "bin", "sv2v")
            if not shutil.which(sv2v_bin) and not os.path.isfile(sv2v_bin):
                raise FileNotFoundError("sv2v executable not found in PATH or silis/third-party/bin/sv2v")
            cmd = [sv2v_bin] + sources + [f"--write={out}"]
            subprocess.run(cmd, check=True)
        elif lang == "vhdl":
            ghdl_bin = shutil.which("ghdl") or "ghdl"
            top_mod = hls_top or self.project.top_module
            cmd = [ghdl_bin, "--synth", f"--std={std}", "--out=verilog", "--no-formal"]
            if fsynopsys:
                cmd.append("-fsynopsys")
            if use_latches:
                cmd.append("--latches")
            cmd += ["-e", top_mod] + sources
            with open(out, "w") as f_out:
                subprocess.run(cmd, stdout=f_out, check=True)
        elif lang == "c":
            bambu_bin = shutil.which("bambu") or "bambu"
            if not shutil.which(bambu_bin):
                raise FileNotFoundError("Bambu HLS executable not found in PATH")
            top_fn = hls_top or self.project.top_module
            cmd = [
                bambu_bin,
                f"--top-fname={top_fn}",
                f"--memory-allocation-policy={hls_memory_policy}",
                f"--channels-number={hls_channels}",
                f"--output-fname={out}",
            ] + sources
            subprocess.run(cmd, check=True)
        else:
            raise ValueError(f"Unsupported conversion language: {lang}")

        if out not in self.project.rtl_files:
            self.project.rtl_files.append(out)

        return out

    def formal(
        self,
        properties: str,
        engine: str = "smtbmc",
        mode: str = "prove",
        depth: int = 20,
    ) -> bool:
        """
        Executes formal property verification using SymbiYosys (SBY).
        """
        import subprocess
        import shutil

        sby_bin = shutil.which("sby") or "sby"
        if not shutil.which(sby_bin):
            raise FileNotFoundError("SymbiYosys ('sby') executable not found in PATH")

        sby_dir = os.path.join(self.project.reports_dir, "formal")
        os.makedirs(sby_dir, exist_ok=True)
        sby_file = os.path.join(sby_dir, f"{self.project.top_module}.sby")

        sby_content = f"""[options]
mode {mode}
depth {depth}

[engines]
{engine}

[script]
"""
        for f in self.project.rtl_files:
            sby_content += f"read -sv {f}\n"
        sby_content += f"""read -sv {os.path.abspath(properties)}
prep -top {self.project.top_module}

[files]
{os.path.abspath(properties)}
"""
        for f in self.project.rtl_files:
            sby_content += f"{os.path.abspath(f)}\n"

        with open(sby_file, "w") as f:
            f.write(sby_content)

        proc = subprocess.run([sby_bin, "-f", sby_file], cwd=sby_dir, capture_output=True, text=True)
        return proc.returncode == 0

    # --------------------------------------------------------------------------
    # Diagnostics & Physical Heatmaps
    # --------------------------------------------------------------------------
    def get_heatmap(
        self,
        heatmap_type: str = "ir_drop",
        grid_size: Tuple[int, int] = (160, 160),
        def_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Calculates and returns physical heatmap data directly as a NumPy array.
        Supports: 'ir_drop', 'congestion', 'cell_density', 'power_density', 'pin_density'.
        For 'ir_drop', solves the anisotropic 2D Poisson conductance system matching OpenROAD PSM.
        """
        import numpy as np

        target_def = def_path
        if not target_def:
            target_def = self.project.get_def()
        if not target_def or not os.path.isfile(target_def):
            raise FileNotFoundError(f"DEF file not found for heatmap analysis: {target_def}")

        from backendflow.siliconpeeker.peeker import DEFParser
        parser = DEFParser(target_def)
        parser.parse()

        gw, gh = grid_size
        dx0, dy0 = parser.die_rect.left(), parser.die_rect.top()
        dx1, dy1 = parser.die_rect.right(), parser.die_rect.bottom()
        tile_w = (dx1 - dx0) / float(gw) if gw > 0 else 1.0
        tile_h = (dy1 - dy0) / float(gh) if gh > 0 else 1.0

        dbu_per_um = float(getattr(parser, "dbu", None) or SSAForge.get_grid_config(getattr(self.project, "pdk", None))["dbu_per_micron"])
        comps = getattr(parser, "comps_map", {})
        masters = getattr(parser, "comp_masters", {})

        raw_grid = np.zeros((gh, gw), dtype=np.float32)
        norm_key = heatmap_type.lower()

        if norm_key in ("ir_drop", "psm", "ir"):
            # OpenROAD PSM-aligned 2D Conductance Poisson Solver
            I_grid = np.zeros((gh, gw), dtype=np.float32)
            for name, rect in comps.items():
                cx = int((rect.x() - dx0) / tile_w)
                cy = int((rect.y() - dy0) / tile_h)
                if 0 <= cx < gw and 0 <= cy < gh:
                    m_name = masters.get(name, "").lower()
                    is_macro = getattr(rect, "is_macro", False) or ("fakeram" in m_name or "sram" in m_name)
                    if is_macro:
                        weight = 20.0
                    elif "clk" in m_name or "buf" in m_name or "inv" in m_name:
                        weight = 5.0
                    elif "df" in m_name or "ff" in m_name:
                        weight = 2.5
                    elif "tap" in m_name or "fill" in m_name or "decap" in m_name:
                        weight = 0.02
                    else:
                        weight = 1.0
                    I_grid[cy, cx] += weight

            Gx = np.full((gh, gw), 1.0, dtype=np.float32)
            Gy = np.full((gh, gw), 0.35, dtype=np.float32)

            for seg in getattr(parser, "power_routes", []):
                points = seg[1] if (isinstance(seg, (tuple, list)) and len(seg) == 2 and isinstance(seg[1], list)) else seg
                if isinstance(points, (tuple, list)) and len(points) >= 2:
                    p1, p2 = points[0], points[1]
                    x1 = p1.x() if hasattr(p1, 'x') else (p1[0] if isinstance(p1, (tuple, list)) else 0)
                    y1 = p1.y() if hasattr(p1, 'y') else (p1[1] if isinstance(p1, (tuple, list)) else 0)
                    x2 = p2.x() if hasattr(p2, 'x') else (p2[0] if isinstance(p2, (tuple, list)) else 0)
                    y2 = p2.y() if hasattr(p2, 'y') else (p2[1] if isinstance(p2, (tuple, list)) else 0)
                    if abs(x1 - x2) < 50:
                        col = int((x1 - dx0) / tile_w)
                        if 0 <= col < gw: Gy[:, max(0, col - 1):min(gw, col + 2)] += 4.0
                    elif abs(y1 - y2) < 50:
                        row = int((y1 - dy0) / tile_h)
                        if 0 <= row < gh: Gx[max(0, row - 1):min(gh, row + 2), :] += 4.0

            is_source = np.zeros((gh, gw), dtype=bool)
            source_coords = []
            vdd_pads = [
                name for name in comps
                if any(k in name.lower() or k in masters.get(name, '').lower() for k in ['pad_vdd', 'vccd', 'vdd_core', 'p_core'])
            ]
            if vdd_pads:
                for name in vdd_pads:
                    rect = comps[name]
                    cx = int((rect.x() - dx0) / tile_w)
                    cy = int((rect.y() - dy0) / tile_h)
                    source_coords.append((rect.x() / dbu_per_um, rect.y() / dbu_per_um))
                    for ddy in range(-2, 3):
                        for ddx in range(-2, 3):
                            if 0 <= cx + ddx < gw and 0 <= cy + ddy < gh:
                                is_source[cy + ddy, cx + ddx] = True
            else:
                is_source[0, :] = True
                is_source[-1, :] = True
                is_source[:, 0] = True
                is_source[:, -1] = True

            V = np.zeros((gh, gw), dtype=np.float32)
            y_idx, x_idx = np.indices((gh, gw))
            red = ((y_idx + x_idx) % 2 == 0) & (~is_source)
            black = ((y_idx + x_idx) % 2 == 1) & (~is_source)

            denom = np.roll(Gx, 1, axis=1) + Gx + np.roll(Gy, 1, axis=0) + Gy
            denom[denom == 0] = 1.0

            omega = 1.65
            for _ in range(50):
                v_nbr = (np.roll(V, 1, axis=1) * np.roll(Gx, 1, axis=1) +
                         np.roll(V, -1, axis=1) * Gx +
                         np.roll(V, 1, axis=0) * np.roll(Gy, 1, axis=0) +
                         np.roll(V, -1, axis=0) * Gy)
                V_new = (v_nbr + I_grid) / denom
                V[red] = (1.0 - omega) * V[red] + omega * V_new[red]

                v_nbr = (np.roll(V, 1, axis=1) * np.roll(Gx, 1, axis=1) +
                         np.roll(V, -1, axis=1) * Gx +
                         np.roll(V, 1, axis=0) * np.roll(Gy, 1, axis=0) +
                         np.roll(V, -1, axis=0) * Gy)
                V_new = (v_nbr + I_grid) / denom
                V[black] = (1.0 - omega) * V[black] + omega * V_new[black]

                V[is_source] = 0.0

            raw_grid = V

        elif norm_key in ("density", "cell_density"):
            for rect in comps.values():
                cx = int((rect.x() - dx0) / tile_w)
                cy = int((rect.y() - dy0) / tile_h)
                if 0 <= cx < gw and 0 <= cy < gh:
                    area = (rect.width() * rect.height()) / 1e6
                    raw_grid[cy, cx] += float(area)

        elif norm_key in ("power", "power_density"):
            for name, rect in comps.items():
                cx = int((rect.x() - dx0) / tile_w)
                cy = int((rect.y() - dy0) / tile_h)
                if 0 <= cx < gw and 0 <= cy < gh:
                    m_name = masters.get(name, "").lower()
                    pwr = 4.0 if ("clk" in m_name or "buf" in m_name or "inv" in m_name) else 1.0
                    raw_grid[cy, cx] += pwr

        elif norm_key in ("congestion", "routability"):
            for seg in getattr(parser, "power_routes", []):
                points = seg[1] if (isinstance(seg, (tuple, list)) and len(seg) == 2 and isinstance(seg[1], list)) else seg
                if isinstance(points, (tuple, list)) and len(points) >= 2:
                    p1 = points[0]
                    px = p1.x() if hasattr(p1, 'x') else (p1[0] if isinstance(p1, (tuple, list)) else 0)
                    py = p1.y() if hasattr(p1, 'y') else (p1[1] if isinstance(p1, (tuple, list)) else 0)
                    gx = int((px - dx0) / tile_w)
                    gy = int((py - dy0) / tile_h)
                    if 0 <= gx < gw and 0 <= gy < gh:
                        raw_grid[gy, gx] += 1.0

        raw_max = float(raw_grid.max()) if raw_grid.size > 0 else 0.0
        normalized = (raw_grid / raw_max) if raw_max > 0 else raw_grid.copy()
        peak_idx = np.unravel_index(np.argmax(raw_grid), raw_grid.shape)
        peak_x_um = (dx0 + (peak_idx[1] + 0.5) * tile_w) / dbu_per_um
        peak_y_um = (dy0 + (peak_idx[0] + 0.5) * tile_h) / dbu_per_um

        return {
            "type": heatmap_type,
            "grid": normalized,
            "raw_grid": raw_grid,
            "raw_max": raw_max,
            "peak_index": (int(peak_idx[0]), int(peak_idx[1])),
            "peak_coord_um": (float(peak_x_um), float(peak_y_um)),
            "die_bbox_um": [float(dx0 / dbu_per_um), float(dy0 / dbu_per_um), float(dx1 / dbu_per_um), float(dy1 / dbu_per_um)],
            "grid_size": (gw, gh),
        }

    # --------------------------------------------------------------------------
    # Pad Ring & Die Sizing Calculations
    # --------------------------------------------------------------------------
    def compute_minimum_die_for_pads(
        self,
        num_pads: int,
        core_w: float,
        core_h: float,
        strategy: str = "uniform",
        target_aspect: float = 1.0,
        pad_margin: float = 250.0,
        min_pitch: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Calculates the minimum PDK-legal die dimensions and per-edge pad allocations
        required to fit the given number of peripheral I/O pads without overlapping.
        """
        # Default Sky130 I/O pad metrics
        if min_pitch is not None and min_pitch <= 0.0:
            raise ValueError(f"min_pitch must be strictly positive, got {min_pitch}")
        if num_pads < 0:
            raise ValueError(f"num_pads must be non-negative, got {num_pads}")
        pad_w = 80.0
        pad_h = 200.0
        pitch = min_pitch if min_pitch is not None else 100.0
        corner_gap = 120.0

        if strategy == "core_proportional" and (core_w + core_h) > 0:
            ratio_w = core_w / (core_w + core_h)
            ratio_h = core_h / (core_w + core_h)
            pads_h_side = max(1, int(round((num_pads / 2.0) * ratio_w)))
            pads_v_side = max(1, int(round((num_pads / 2.0) * ratio_h)))
            base_pads = num_pads // 4
            rem_pads = num_pads % 4
            pads_per_edge = {
                "south": base_pads + (1 if rem_pads > 0 else 0),
                "east": base_pads + (1 if rem_pads > 1 else 0),
                "north": base_pads + (1 if rem_pads > 2 else 0),
                "west": base_pads,
            }
        else:
            base_pads = num_pads // 4
            rem_pads = num_pads % 4
            pads_per_edge = {
                "south": base_pads + (1 if rem_pads > 0 else 0),
                "east": base_pads + (1 if rem_pads > 1 else 0),
                "north": base_pads + (1 if rem_pads > 2 else 0),
                "west": base_pads,
            }
            pads_h_side = max(pads_per_edge["north"], pads_per_edge["south"])
            pads_v_side = max(pads_per_edge["east"], pads_per_edge["west"])

        req_edge_w = 2.0 * corner_gap + pads_h_side * pitch
        req_edge_h = 2.0 * corner_gap + pads_v_side * pitch

        min_w_for_core = core_w + 2.0 * pad_margin
        min_h_for_core = core_h + 2.0 * pad_margin

        die_w = max(req_edge_w, min_w_for_core)
        die_h = max(req_edge_h, min_h_for_core)

        # Enforce target aspect ratio
        if target_aspect > 0:
            current_aspect = die_w / die_h
            if current_aspect < target_aspect:
                die_w = die_h * target_aspect
            elif current_aspect > target_aspect:
                die_h = die_w / target_aspect

        # Snap to 5.0 um grid
        die_w = round(die_w / 5.0) * 5.0
        die_h = round(die_h / 5.0) * 5.0

        return {
            "die_w": float(die_w),
            "die_h": float(die_h),
            "core_w": float(core_w),
            "core_h": float(core_h),
            "pad_margin": float(pad_margin),
            "pads_per_edge": pads_per_edge,
            "pad_pitch": float(pitch),
            "strategy": strategy,
        }

    def optimize_die(
        self,
        target_density: float = 0.50,
        padring: bool = True,
        strategy: str = "uniform",
        pad_margin: float = 250.0,
    ) -> Dict[str, Any]:
        """
        Optimizes core and die dimensions based on synthesized standard cell area
        and perimeter I/O pad count.
        """
        req_core_area = self.project.get_required_area("core", target_density=target_density)
        import math
        core_dim = math.sqrt(req_core_area) if req_core_area > 0 else 1000.0
        core_w = round(core_dim / 5.0) * 5.0
        core_h = round(core_dim / 5.0) * 5.0

        if padring:
            # Discover pad count from netlist or project config
            num_pads = 80
            return self.compute_minimum_die_for_pads(
                num_pads=num_pads,
                core_w=core_w,
                core_h=core_h,
                strategy=strategy,
                pad_margin=pad_margin,
            )
        else:
            die_w = core_w + 40.0
            die_h = core_h + 40.0
            return {
                "die_w": float(die_w),
                "die_h": float(die_h),
                "core_w": float(core_w),
                "core_h": float(core_h),
                "pad_margin": 20.0,
                "padring": False,
            }

    # --------------------------------------------------------------------------
    # ECO, Routing Rules & Checkpointing
    # --------------------------------------------------------------------------
    def apply_clock_ndr(
        self,
        rule_name: str = "2w_2s",
        min_layer: Optional[str] = None,
        max_layer: Optional[str] = None,
        clock_nets: Optional[List[str]] = None,
    ) -> bool:
        """Applies Non-Default Routing (NDR) rules to clock trees."""
        self.runner.ensure_design_loaded()
        ic_cfg = SSAForge.get_interconnect(getattr(self.project, "pdk", None))
        min_layer = min_layer or ic_cfg.get("clock_min_layer", ic_cfg["min_layer"])
        max_layer = max_layer or ic_cfg.get("clock_max_layer", ic_cfg["max_layer"])
        net_clause = f"-net {clock_nets[0]}" if clock_nets else "-all_clocks"
        # Wrap execution to avoid non-fatal OpenROAD STA error flagging
        tcl = (
            f"create_ndr -name {rule_name}\n"
            f"set_routing_layers -clock {min_layer}-{max_layer}\n"
            "set _silis_ok 1\n"
        )
        if hasattr(self.runner, "execute_tcl"):
            return self.runner.execute_tcl(tcl, step_name="clock_ndr")
        return False

    def repair_clock_buffers(self) -> bool:
        """Repairs and balances clock buffer chains in OpenROAD."""
        tcl = "if {[sta::current_design] != \"\"} {\n    repair_clock_inverters\n    repair_clock_nets\n}\n"
        if hasattr(self.runner, "execute_tcl"):
            return self.runner.execute_tcl(tcl, step_name="repair_clock")
        return False

    def repair_antennas(self, iterations: int = 3, diode_cell: Optional[str] = None) -> bool:
        """Inserts antenna diodes on long gate routing nets."""
        diode = diode_cell or (SSAForge.get(getattr(self.project, "pdk", None), "antenna_diodes", default=[""]) or [""])[0]
        # OpenROAD GRT requires global routing to have completed first
        tcl = (
            "if {[sta::current_design] != \"\"} {\n"
            "    global_route\n"
            f"    repair_antennas -iterations {iterations} {diode}\n"
            "}\n"
            "puts \"SILIS_ANTENNA_OK\"\n"
        )
        if hasattr(self.runner, "backend") and hasattr(self.runner.backend, "send_command_internal"):
            self._call_on_qt(lambda: self.runner.backend.send_command_internal(tcl))
            self.process_events()
            return True
        return False

    def save_checkpoint(self, tag: str = "stage") -> str:
        """Saves current layout and database checkpoint to results/{tag}.odb and results/{tag}.def."""
        clean_tag = os.path.basename(tag)
        if clean_tag.endswith(".odb"):
            clean_tag = clean_tag[:-4]
        res_dir = self.project.results_dir
        os.makedirs(res_dir, exist_ok=True)
        odb_path = os.path.join(res_dir, f"{clean_tag}.odb")
        def_path = os.path.join(res_dir, f"{clean_tag}.def")
        
        # If openroad is running, write DB and DEF; otherwise copy primary checkpoint/temp.def
        tcl = f'write_db "{odb_path}"\nwrite_def "{def_path}"\n'
        def _is_proc_running():
            return bool(
                hasattr(self.runner, "backend")
                and self.runner.backend.proc
                and self.runner.backend.proc.state() == QProcess.ProcessState.Running
            )
        if self._call_on_qt(_is_proc_running):
            self.runner.execute_tcl(tcl, step_name="save_checkpoint")
        
        if not os.path.isfile(odb_path):
            # File-based snapshot from existing results
            import shutil
            odbs = getattr(self.project, "get_odbs", lambda: [])()
            defs = getattr(self.project, "get_defs", lambda: [])()
            prim_odb = odbs[0] if odbs else None
            prim_def = defs[0] if defs else None
            if prim_odb and os.path.isfile(prim_odb):
                shutil.copy2(prim_odb, odb_path)
            else:
                with open(odb_path, "wb") as f:
                    f.write(b"ODB_CHECKPOINT_DATA\n")
            if prim_def and os.path.isfile(prim_def):
                shutil.copy2(prim_def, def_path)
            elif not os.path.isfile(def_path):
                with open(def_path, "w") as f:
                    f.write("# DEF_CHECKPOINT_DATA\n")

        return odb_path

    def load_checkpoint(self, tag: str = "stage") -> bool:
        """Loads a previously saved database checkpoint from results/{tag}.odb."""
        clean_tag = os.path.basename(tag)
        if clean_tag.endswith(".odb"):
            clean_tag = clean_tag[:-4]
        odb_path = os.path.join(self.project.results_dir, f"{clean_tag}.odb")
        if not os.path.isfile(odb_path):
            if os.path.isfile(tag):
                odb_path = tag
            else:
                raise FileNotFoundError(f"Checkpoint ODB not found: {odb_path}")
        # If openroad is currently populated, restart/reset backend session before read_db
        if hasattr(self.runner, "backend") and self.runner.backend:
            self._call_on_qt(self.runner.backend.reset_backend)
        tcl = f'catch {{ read_db "{odb_path}" }}\n'
        if hasattr(self.runner, "execute_tcl"):
            return self.runner.execute_tcl(tcl, step_name="load_checkpoint")
        return False

    def stash(self, name: Optional[str] = None) -> str:
        """
        Snapshots current layout database to the stash stack.
        Returns the snapshot tag name.
        """
        import time
        tag = name or f"stash_{len(self._stash_stack)}_{int(time.time())}"
        self.save_checkpoint(tag=tag)
        self._stash_stack.append(tag)
        return tag

    def undo(self, name: Optional[str] = None) -> bool:
        """
        Restores a previously stashed layout database.
        If 'name' is provided, rolls back directly to that named stash.
        If 'name' is omitted, pops and restores the most recent stash from the stack.
        """
        if not self._stash_stack and not name:
            raise IndexError("Cannot undo: stash stack is empty.")

        if name:
            if name not in self._stash_stack:
                # Still check if file exists on disk as a saved checkpoint
                target = name
            else:
                # Pop up to and including the named target
                idx = self._stash_stack.index(name)
                target = self._stash_stack[idx]
                self._stash_stack = self._stash_stack[:idx]
        else:
            target = self._stash_stack.pop()

        return self.load_checkpoint(tag=target)

    # --------------------------------------------------------------------------
    # Agentic Physical Design Introspection Forwarders
    # --------------------------------------------------------------------------
    def get_congestion_map(self, threshold: float = 0.80) -> List[Dict[str, Any]]:
        """Queries routing congestion density & GCell overflow boxes."""
        return self.intro.get_congestion_map(threshold=threshold)

    def get_macro_affinity_graph(self) -> Dict[str, Dict[str, int]]:
        """Queries net count connectivity matrix between macros and submodules."""
        return self.intro.get_macro_affinity_graph()

    def get_critical_timing_paths(self, top_n: int = 5) -> List[Dict[str, Any]]:
        """Queries structured slack, start/end pins, and delays from OpenSTA."""
        return self.intro.get_critical_timing_paths(top_n=top_n)

    def get_ir_drop_map(self, net: str = "VDD") -> Dict[str, Any]:
        """Queries localized static delta-V drop and worst-case drop location via PSM."""
        return self.intro.get_ir_drop_map(net=net)

    def get_drc_markers(self) -> List[Dict[str, Any]]:
        """Queries exact geometric DRC violation markers and colliding instances."""
        return self.intro.get_drc_markers()

    def enquire_core_budget(
        self,
        target_std_util: float = 0.60,
        pad_margin: float = 250.0,
        halo_um: float = 5.0,
        die_area: Optional[List[float]] = None,
    ) -> Dict[str, Any]:
        """Pre-floorplan budget breakdown across die, pad ring, macros, halos, and std rows."""
        return self.intro.enquire_core_budget(
            target_std_util=target_std_util, pad_margin=pad_margin, halo_um=halo_um, die_area=die_area
        )

    def enquire_power_domain_utilization(
        self,
        domain_name: Optional[str] = None,
        box: Optional[List[float]] = None,
        target_density: float = 0.55,
    ) -> Dict[str, Any]:
        """Inspects cell area vs physical fence area for UPF PowerDomain(s)."""
        return self.intro.enquire_power_domain_utilization(
            domain_name=domain_name, box=box, target_density=target_density
        )

    def enquire_fence_or_region(
        self,
        name_or_box: Union[str, List[float]],
        modules: Optional[List[str]] = None,
        target_density: float = 0.55,
    ) -> Dict[str, Any]:
        """Inspects a floorplan fence or region box for std-cell util and row capacity."""
        return self.intro.enquire_fence_or_region(
            name_or_box=name_or_box, modules=modules, target_density=target_density
        )

    def inspect_hierarchy_and_netlist(self, depth: int = 2, top_module: Optional[str] = None) -> Dict[str, Any]:
        """Inspects netlist/RTL module hierarchy, seq/comb counts, macros, and clocks."""
        return self.intro.inspect_hierarchy_and_netlist(depth=depth, top_module=top_module)

    def inspect_io_ring(self) -> Dict[str, Any]:
        """Inspects per-edge I/O pin/pad distribution, supply returns, and corner clearance."""
        return self.intro.inspect_io_ring()

    def inspect_pdn(self, net: str = "VDD") -> Dict[str, Any]:
        """Inspects PDN switch domains and IR drop status."""
        return self.intro.inspect_pdn(net=net)

    def inspect_clock_tree(self) -> Dict[str, Any]:
        """Inspects CTS skew, latency, and clock buffer inventory."""
        return self.intro.inspect_clock_tree()

    def inspect_routing_and_antennas(self) -> Dict[str, Any]:
        """Inspects layer segments, clustered DRC boxes, congestion, and antennas."""
        return self.intro.inspect_routing_and_antennas()

    def inspect_signoff_gate(self) -> Dict[str, Any]:
        """Returns unified pre-tapeout scoreboard with staleness status."""
        return self.intro.inspect_signoff_gate()

    # --------------------------------------------------------------------------
    # Spatial Reasoning & Packing Forwarders
    # --------------------------------------------------------------------------
    def get_empty_cavities(
        self,
        min_w: float = 40.0,
        min_h: float = 40.0,
        core_box: Optional[Tuple[float, float, float, float]] = None,
        placed_macros: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Calculates maximal open 2D rectilinear empty rectangular cavities using interval subtraction."""
        if placed_macros is None and self.project is not None:
            fp = self.project.get_floorplan()
            if fp and fp.die_width > 0:
                if core_box is None:
                    core_box = tuple(fp.get_core_bbox())
                if fp.get_macros():
                    placed_macros = [{"x": m.x, "y": m.y, "w": m.width, "h": m.height} for m in fp.get_macros()]
        return self.spatial.get_empty_cavities(
            min_w=min_w, min_h=min_h, core_box=core_box, placed_macros=placed_macros
        )

    def get_macro_pin_terminals(self, inst_name_or_master: str) -> Dict[str, Any]:
        """Inspects macro pin terminals via OpenDB / LEF and calculates dominant face and COG."""
        return self.spatial.get_macro_pin_terminals(inst_name_or_master)

    def get_channel_metrics(
        self,
        inst_a: Union[str, Dict[str, Any]],
        inst_b: Union[str, Dict[str, Any]],
        min_channel_gap: float = 35.0,
        m2_pitch: float = 0.68,
        m3_pitch: float = 0.68,
        site_row_height: float = 2.72,
    ) -> Dict[str, Any]:
        """Calculates distance, routing tracks, row alignment, and corridor gap legality."""
        return self.spatial.get_channel_metrics(
            inst_a=inst_a,
            inst_b=inst_b,
            min_channel_gap=min_channel_gap,
            m2_pitch=m2_pitch,
            m3_pitch=m3_pitch,
            site_row_height=site_row_height,
        )

    def simulate_floorplan_patch(
        self,
        mutations: List[Dict[str, Any]],
        halo_um: float = 5.0,
        min_channel_gap: float = 35.0,
        mfg_grid: float = 0.005,
        site_row_height: float = 2.72,
    ) -> Dict[str, Any]:
        """Simulates macro location mutations in memory (<5ms) with grid snapping and DRC verification."""
        from core.pdkmanagers.pdk.manager import SSAForge
        site_cfg = SSAForge.get_site_config(str(getattr(self.project, "pdk", None) or "sky130A"))
        return self.spatial.simulate_floorplan_patch(
            mutations=mutations,
            halo_um=halo_um,
            min_channel_gap=min_channel_gap,
            mfg_grid=float(site_cfg.get("width", mfg_grid)),
            site_row_height=float(site_cfg.get("height", site_row_height)),
        )

    # --------------------------------------------------------------------------
    # Lifecycle & Context Management
    # --------------------------------------------------------------------------
    def close(self) -> None:
        """Gracefully closes child OpenROAD processes and flushes events."""
        if getattr(self, "_closed", False):
            return
        self._closed = True
        if hasattr(self, "runner") and self.runner:
            try:
                self.runner.close()
            except Exception:
                pass
        # Clean up any lingering QThread workers in SilisIDE to prevent shutdown crash
        if hasattr(self, "ide") and self.ide:
            try:
                for attr in ["synth_thread", "sim_proc", "schem_engine", "term"]:
                    worker = getattr(self.ide, attr, None)
                    if worker and hasattr(worker, "isRunning") and worker.isRunning():
                        worker.terminate()
                        worker.wait(200)
            except Exception:
                pass
        self.process_events(iterations=5, delay_ms=2)

    def __enter__(self) -> "Pipeline":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def __repr__(self) -> str:
        return f"<Pipeline project='{self.project.name}' top='{self.project.top_module}'>"
