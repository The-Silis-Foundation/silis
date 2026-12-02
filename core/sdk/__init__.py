"""
silis/sdk/__init__.py
Silis Python SDK Root.
Exposes Project, Pipeline, SignoffReport, SynthesisReport, DRCReport,
view_layout, view_gds3d, view_waveforms, view_schematic, open_gui,
and SiliconCompiler integration (silis.sc, from_sc, to_sc).
"""

import sys as _sys
import os as _os

# ============================================================
# SCINT Phase 0: Auto-inject vendored SiliconCompiler
# ============================================================
_SDK_DIR = _os.path.dirname(_os.path.abspath(__file__))
# Check both repo root and parent of core/ for third-party/siliconcompiler
_CANDIDATE_ROOTS = [
    _os.path.dirname(_os.path.dirname(_SDK_DIR)),
    _os.path.dirname(_SDK_DIR),
]
for _root in _CANDIDATE_ROOTS:
    _sc_cand = _os.path.normpath(_os.path.join(_root, "third-party", "siliconcompiler"))
    if _os.path.isdir(_sc_cand) and _sc_cand not in _sys.path:
        _sys.path.insert(0, _sc_cand)
        break

for _root in _CANDIDATE_ROOTS:
    _tp_bin = _os.path.normpath(_os.path.join(_root, "third-party", "bin"))
    if _os.path.isdir(_tp_bin):
        _path_parts = _os.environ.get("PATH", "").split(_os.pathsep) if _os.environ.get("PATH") else []
        for _tb in [
            _tp_bin,
            _os.path.normpath(_os.path.join(_root, "third-party", "OpenSTA", "build")),
            _os.path.normpath(_os.path.join(_root, "third-party", "OpenROAD", "build", "src")),
        ]:
            if _os.path.isdir(_tb) and _tb not in _path_parts:
                _path_parts.insert(0, _tb)
        _os.environ["PATH"] = _os.pathsep.join(_path_parts)
        break


try:
    import siliconcompiler as sc
    _SC_AVAILABLE = True
except ImportError:
    sc = None
    _SC_AVAILABLE = False

del _sys, _os, _SDK_DIR, _CANDIDATE_ROOTS

from .exceptions import (
    SilisEDAError,
    DRCViolationError,
    LVSViolationError,
    TimingSlackViolationError,
    AntennaViolationError,
    PowerGridSynthesisError,
    RoutingOverflowError,
    PipelineStateError,
    PipelineExecutionError,
    OverlappingHaloError,
    MacroCollisionError,
    FloorplanCollisionError,
    IllegalVoltageError,
    GridLegalizationError,
    PlacementContainmentError,
    SignoffHandoffIntegrityError,
)
from .dft_config import DFTConfig

from .project import Project
SilisProject = Project
from .floorplan import Floorplan, MacroInstance, Margins, Orientation, Halo, legalize_coord, snap_to_site_row, CoreArea
from .power import PowerNetwork, PowerDomain, IsolationRule, LevelShifterRule, PowerSwitch, PowerStateTable
from .timing import TimingGraph, TimingPin
from .layout import Layout, LayoutNet
from .introspection import PhysicalDesignIntrospector, AgenticIntrospectionEngine
from .spatial import SpatialReasoningEngine, SpatialGrid
from .opendb_bridge import OpenDBBridge, OpenDBInstance, OpenDBPin
from .sdc import (
    SDCBuilder,
    extract_netlist_clock_ports,
    parse_sdc_clocks,
    validate_sdc_clocks_against_netlist,
)
from .pipeline import (
    Pipeline,
    FloorplanCollisionError,
    check_floorplan_collisions,
)
from backendflow.power.upf_engine import power_domain, parse_upf, generate_upf

from .report import (
    SignoffReport,
    SynthesisReport,
    DRCReport,
    DFTSignoffReport,
    GLSSignoffReport,
    LVSSignoffReport,
    TapeoutManifestReport,
    AntennaSignoffReport,
)
from .viewers import (
    view_layout,
    view_layers,
    view_gds3d,
    view_waveforms,
    view_schematic,
    open_gui,
    open_floorplanner,
    open_ioplacer,
    view_magic,
    view_gtkwave,
    view_openroad_gui,
)

load_project = Project.load
create_project = Project.create

def get_utilization(module_or_region, area=None, project=None, refresh=False):
    """Computes module/region cell utilization using the specified Project or Pipeline."""
    if project is None:
        raise ValueError("A Project or Pipeline must be provided: get_utilization(..., project=proj)")
    return project.get_utilization(module_or_region, area=area, refresh=refresh)

enquire_utilization = get_utilization

def get_required_area(module, target_density=0.40, project=None, refresh=False):
    """Computes required physical area for target density using the specified Project or Pipeline."""
    if project is None:
        raise ValueError("A Project or Pipeline must be provided: get_required_area(..., project=proj)")
    return project.get_required_area(module=module, target_density=target_density, refresh=refresh)

def suggest_box(module, origin=(0.0, 0.0), target_density=0.40, aspect_ratio=1.0, project=None, refresh=False):
    """Calculates suggested [x1, y1, x2, y2] bounding box using the specified Project or Pipeline."""
    if project is None:
        raise ValueError("A Project or Pipeline must be provided: suggest_box(..., project=proj)")
    return project.suggest_box(module=module, origin=origin, target_density=target_density, aspect_ratio=aspect_ratio, refresh=refresh)

def enquire_core_budget(project, target_std_util=0.60, pad_margin=250.0, halo_um=5.0, die_area=None):
    """Computes full core/die/pad-ring/macro-halo budget breakdown for a Project or Pipeline."""
    return project.enquire_core_budget(target_std_util=target_std_util, pad_margin=pad_margin, halo_um=halo_um, die_area=die_area)

def enquire_power_domain_utilization(project, domain_name=None, box=None, target_density=0.55):
    """Inspects element cell area vs fence utilization across UPF power domain(s)."""
    return project.enquire_power_domain_utilization(domain_name=domain_name, box=box, target_density=target_density)

def enquire_fence_or_region(project, name_or_box, modules=None, target_density=0.55):
    """Inspects std-cell utilization, row capacity, and suggested box for a fence or region."""
    return project.enquire_fence_or_region(name_or_box=name_or_box, modules=modules, target_density=target_density)

def inspect_hierarchy_and_netlist(project, depth=2, top_module=None):
    """Inspects netlist/RTL module hierarchy, seq/comb mix, hard macros, and clock ports."""
    return project.inspect_hierarchy_and_netlist(depth=depth, top_module=top_module)

def auto_place_regions(pipeline_or_project, **kwargs):
    """Headless auto region placer for SDK."""
    if hasattr(pipeline_or_project, "auto_place_regions"):
        return pipeline_or_project.auto_place_regions(**kwargs)
    raise AttributeError("Object does not support auto_place_regions")

def place_io(pipeline_or_project, **kwargs):
    """Stages pins or full-chip pad ring into declarative FPS spec."""
    if hasattr(pipeline_or_project, "spec_iopins"):
        return pipeline_or_project.spec_iopins(**kwargs)
    elif hasattr(pipeline_or_project, "pipeline") and hasattr(pipeline_or_project.pipeline, "spec_iopins"):
        return pipeline_or_project.pipeline.spec_iopins(**kwargs)
    raise AttributeError("Object does not support place_io / spec_iopins")

__all__ = [
    "SilisEDAError",
    "DRCViolationError",
    "LVSViolationError",
    "TimingSlackViolationError",
    "AntennaViolationError",
    "PowerGridSynthesisError",
    "RoutingOverflowError",
    "PipelineStateError",
    "Project",
    "SilisProject",
    "Pipeline",
    "Floorplan",
    "MacroInstance",
    "Margins",
    "CoreArea",
    "Orientation",
    "Halo",
    "legalize_coord",
    "snap_to_site_row",
    "PowerNetwork",
    "PowerDomain",
    "IsolationRule",
    "LevelShifterRule",
    "SDCBuilder",
    "extract_netlist_clock_ports",
    "parse_sdc_clocks",
    "validate_sdc_clocks_against_netlist",
    "TimingGraph",
    "TimingPin",
    "Layout",
    "LayoutNet",
    "power_domain",
    "parse_upf",
    "generate_upf",
    "place_io",
    "SignoffReport",
    "SynthesisReport",
    "DRCReport",
    "DFTSignoffReport",
    "GLSSignoffReport",
    "LVSSignoffReport",
    "TapeoutManifestReport",
    "AntennaSignoffReport",
    "PhysicalDesignIntrospector",
    "AgenticIntrospectionEngine",
    "SpatialReasoningEngine",
    "SpatialGrid",
    "OpenDBBridge",
    "OpenDBInstance",
    "OpenDBPin",
    "load_project",
    "create_project",
    "get_utilization",
    "enquire_utilization",
    "enquire_core_budget",
    "enquire_power_domain_utilization",
    "enquire_fence_or_region",
    "inspect_hierarchy_and_netlist",
    "get_required_area",
    "suggest_box",
    "auto_place_regions",
    "view_layout",
    "view_layers",
    "view_gds3d",
    "view_waveforms",
    "view_schematic",
    "open_gui",
    "open_floorplanner",
    "open_ioplacer",
    "view_magic",
    "view_gtkwave",
    "view_openroad_gui",
    # SiliconCompiler Integration (SCINT)
    "sc",
    "from_sc",
    "to_sc",
    "_SC_AVAILABLE",
]

# Bridge exports
from .sc_bridge import from_sc, to_sc

