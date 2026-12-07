"""
silis/core/sdk/flow_schema.py
Canonical typed schema (Single Source of Truth) for Silis SDK, MCP, CLI, and 5-Tab FPS GUI.
Zero Pydantic dependency; all PDK defaults resolved dynamically via SSAForge.
"""
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional, Tuple, Union


def _ssa():
    from pdkmanagers.pdk.manager import SSAForge
    return SSAForge


@dataclass
class FloorplanSpec:
    die_area: Optional[List[float]] = None
    core_margin: Union[float, List[float]] = 20.0
    site: Optional[str] = None
    macros: List[Dict[str, Any]] = field(default_factory=list)
    regions: List[Dict[str, Any]] = field(default_factory=list)
    blockages: List[Dict[str, Any]] = field(default_factory=list)
    routing_blockages: List[Dict[str, Any]] = field(default_factory=list)
    auto_macro_placer: bool = False
    macro_halo: float = 10.0
    macro_channel: float = 35.0
    check_collisions: bool = True
    strict_collisions: bool = True
    target_util: Optional[float] = None

    def resolve_defaults(self, pdk_name: Optional[str] = None) -> "FloorplanSpec":
        if not self.site:
            self.site = _ssa().get_site_config(pdk_name).get("name")
        return self

    def validate(self, pdk_name: Optional[str] = None) -> None:
        ssa = _ssa()
        for rb in self.routing_blockages:
            for lyr in rb.get("layers", []):
                ssa.validate_layer(pdk_name, lyr)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "FloorplanSpec":
        d = dict(data or {})
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in valid})


@dataclass
class IOSpec:
    mode: str = "chip"
    pad_strategy: str = "single"
    pad_ring_margin: float = 250.0
    upf_aware: bool = True
    supply_pairs_per_edge: Optional[Dict[str, Tuple[int, int]]] = None
    edge_assignments: Optional[Dict[str, List[str]]] = None
    pin_target: str = "pad_inner"
    hor_layers: Optional[str] = None
    ver_layers: Optional[str] = None
    pad_pin_hor_layer: Optional[str] = None
    pad_pin_ver_layer: Optional[str] = None
    corner_avoidance: float = 0.0
    min_distance: float = 0.0
    pin_constraints: List[Dict[str, Any]] = field(default_factory=list)
    pin_order_file: Optional[str] = None
    explicit_pin_coords: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def resolve_defaults(self, pdk_name: Optional[str] = None) -> "IOSpec":
        ic = _ssa().get_interconnect(pdk_name)
        if not self.hor_layers:
            self.hor_layers = ic.get("pin_hor_layer")
        if not self.ver_layers:
            self.ver_layers = ic.get("pin_ver_layer")
        if not self.pad_pin_hor_layer:
            self.pad_pin_hor_layer = ic.get("pad_pin_hor_layer")
        if not self.pad_pin_ver_layer:
            self.pad_pin_ver_layer = ic.get("pad_pin_ver_layer")
        return self

    def validate(self, pdk_name: Optional[str] = None) -> None:
        ssa = _ssa()
        for lyr in (self.hor_layers, self.ver_layers, self.pad_pin_hor_layer, self.pad_pin_ver_layer):
            if lyr:
                for part in str(lyr).split():
                    ssa.validate_layer(pdk_name, part)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "IOSpec":
        d = dict(data or {})
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in valid})


@dataclass
class RingSpec:
    enabled: bool = True
    v_layer: Optional[str] = None
    h_layer: Optional[str] = None
    widths: Optional[Union[float, List[float]]] = None
    spacings: Optional[Union[float, List[float]]] = None
    core_offsets: Optional[Union[float, List[float]]] = None
    pad_offsets: Optional[Union[float, List[float]]] = None
    starts_with: Optional[str] = None
    extend_to_boundary: bool = False
    allow_out_of_die: bool = False
    connect_to_pads: bool = False
    connect_to_pad_layers: Optional[List[str]] = None
    nets: Optional[List[str]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "RingSpec":
        d = dict(data or {})
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in valid})


@dataclass
class StripeLayerSpec:
    layer: Optional[str] = None
    width: Optional[float] = None
    pitch: Optional[float] = None
    spacing: Optional[float] = None
    offset: Optional[float] = None
    number_of_straps: Optional[int] = None
    starts_with: Optional[str] = None
    snap_to_grid: bool = False
    extend_mode: str = "core_ring"  # core_ring | boundary | none
    nets: Optional[List[str]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "StripeLayerSpec":
        d = dict(data or {})
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in valid})


@dataclass
class ConnectSpec:
    layers: List[str] = field(default_factory=list)
    fixed_vias: Optional[List[str]] = None
    dont_use_vias: Optional[List[str]] = None
    max_rows: Optional[int] = None
    max_columns: Optional[int] = None
    cut_pitch: Optional[List[float]] = None
    ongrid: Optional[List[str]] = None
    min_width_layers: Optional[List[str]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ConnectSpec":
        d = dict(data or {})
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in valid})


@dataclass
class MacroPDNOverride:
    cells: Optional[List[str]] = None
    instances: Optional[List[str]] = None
    orient: Optional[List[str]] = None
    mode: Optional[str] = None
    obstruct_layers: Optional[List[str]] = None
    grid_over: Optional[str] = None
    halo: Optional[List[float]] = None
    ring_enable: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "MacroPDNOverride":
        d = dict(data or {})
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in valid})


@dataclass
class MacroPDNSpec:
    mode: str = "auto"  # auto | block_over_macros | strap_over_macros | macro_ring_only
    obstruct_layers: List[str] = field(default_factory=list)
    grid_over: str = "pg_pins"  # pg_pins | boundary
    halo: Optional[List[float]] = None
    ring_enable: bool = False
    ring_width: float = 2.0
    ring_spacing: float = 2.0
    ring_offset: float = 2.0
    starts_with: Optional[str] = None
    overrides: List[MacroPDNOverride] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "MacroPDNSpec":
        d = dict(data or {})
        ovs = [MacroPDNOverride.from_dict(o) if isinstance(o, dict) else o for o in d.pop("overrides", [])]
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        obj = cls(**{k: v for k, v in d.items() if k in valid})
        obj.overrides = ovs
        return obj


@dataclass
class DomainPDNSpec:
    ring_enable: Optional[bool] = None
    ring_v_layer: Optional[str] = None
    ring_h_layer: Optional[str] = None
    ring_width: Optional[float] = None
    ring_spacing: Optional[float] = None
    ring_offset: Optional[float] = None
    rail_layer: Optional[str] = None
    rail_width: Optional[float] = None
    stripe_layer: Optional[str] = None
    stripe_width: Optional[float] = None
    stripe_pitch: Optional[float] = None
    enable_h_stripes: Optional[bool] = None
    h_stripe_layer: Optional[str] = None
    h_stripe_width: Optional[float] = None
    h_stripe_pitch: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "DomainPDNSpec":
        d = dict(data or {})
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in valid})


@dataclass
class PDNSpec:
    ring: RingSpec = field(default_factory=RingSpec)
    rail_layer: Optional[str] = None
    rail_width: Optional[float] = None
    rail_nets: Optional[List[str]] = None
    stripes: List[StripeLayerSpec] = field(default_factory=list)
    connections: List[ConnectSpec] = field(default_factory=list)
    macro_pdn: MacroPDNSpec = field(default_factory=MacroPDNSpec)
    trunk_mode: str = "targeted_odb"  # targeted_odb | openroad_native | off
    trunk_layer: Optional[str] = None
    trunk_width: Optional[float] = None
    dogleg_to_domain_ring: bool = True
    domain_pdn: Dict[str, DomainPDNSpec] = field(default_factory=dict)
    tap_distance: Optional[float] = None
    tapcell_master: Optional[str] = None
    endcap_cpp: Optional[int] = None
    endcap_master: Optional[str] = None
    domain_tapcells: Dict[str, str] = field(default_factory=dict)

    def resolve_defaults(self, pdk_name: Optional[str] = None) -> "PDNSpec":
        ssa = _ssa()
        ic = ssa.get_interconnect(pdk_name)
        pdn_def = ssa.get_pdn_defaults(pdk_name) if hasattr(ssa, "get_pdn_defaults") else {}
        if not self.ring.v_layer:
            self.ring.v_layer = pdn_def.get("ring_v_layer") or ic.get("ring_v_layer")
        if not self.ring.h_layer:
            self.ring.h_layer = pdn_def.get("ring_h_layer") or ic.get("ring_h_layer")
        if self.ring.widths is None and (pdn_def.get("ring_v_width") is not None or pdn_def.get("ring_width") is not None):
            vw = float(pdn_def.get("ring_v_width") or pdn_def.get("ring_width"))
            hw = float(pdn_def.get("ring_h_width") or pdn_def.get("ring_width") or vw)
            self.ring.widths = [vw, hw]
        if self.ring.spacings is None and pdn_def.get("ring_spacing") is not None:
            sp = float(pdn_def.get("ring_spacing"))
            self.ring.spacings = [sp, sp]
        if self.ring.core_offsets is None and pdn_def.get("ring_core_offset") is not None:
            off = float(pdn_def.get("ring_core_offset"))
            self.ring.core_offsets = [off, off]
        if not self.rail_layer:
            self.rail_layer = pdn_def.get("rail_layer") or ic.get("rail_layer")
        if self.rail_width is None:
            rw = pdn_def.get("rail_width") or ic.get("rail_width")
            if rw is not None:
                self.rail_width = float(rw)
        if not self.trunk_layer:
            self.trunk_layer = pdn_def.get("trunk_layer") or ic.get("trunk_layer")
        if self.trunk_width is None:
            tw = pdn_def.get("trunk_width") or pdn_def.get("ring_v_width") or pdn_def.get("ring_width")
            if tw is not None:
                self.trunk_width = float(tw)
        if self.tap_distance is None:
            td = pdn_def.get("tap_distance") or ssa.get(pdk_name, "tap_dist", default=None)
            if td is not None:
                self.tap_distance = float(td)
        if not self.tapcell_master:
            self.tapcell_master = ssa.get(pdk_name, "tap_cell", default=None)
        return self

    def validate(self, pdk_name: Optional[str] = None) -> None:
        ssa = _ssa()
        if self.ring.v_layer:
            ssa.validate_layer(pdk_name, self.ring.v_layer, expected_dir="V")
        if self.ring.h_layer:
            ssa.validate_layer(pdk_name, self.ring.h_layer, expected_dir="H")
        if self.rail_layer:
            ssa.validate_layer(pdk_name, self.rail_layer)
        if self.trunk_layer:
            ssa.validate_layer(pdk_name, self.trunk_layer)
        for st in self.stripes:
            if st.layer:
                ssa.validate_layer(pdk_name, st.layer)
        for cn in self.connections:
            for lyr in cn.layers:
                ssa.validate_layer(pdk_name, lyr)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "PDNSpec":
        d = dict(data or {})
        ring = RingSpec.from_dict(d.pop("ring", None))
        stripes = [StripeLayerSpec.from_dict(s) if isinstance(s, dict) else s for s in d.pop("stripes", [])]
        conns = [ConnectSpec.from_dict(c) if isinstance(c, dict) else c for c in d.pop("connections", [])]
        mpdn = MacroPDNSpec.from_dict(d.pop("macro_pdn", None))
        dpdn = {k: (DomainPDNSpec.from_dict(v) if isinstance(v, dict) else v) for k, v in d.pop("domain_pdn", {}).items()}
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        obj = cls(**{k: v for k, v in d.items() if k in valid})
        obj.ring = ring
        obj.stripes = stripes
        obj.connections = conns
        obj.macro_pdn = mpdn
        obj.domain_pdn = dpdn
        return obj


@dataclass
class PowerSwitchSpec:
    enabled: bool = False
    cell_master: Optional[str] = None
    topology: str = "internal_columns"  # internal_columns | perimeter_ring | adaptive_cog
    ring_edges: Union[str, List[str]] = "all"
    control_network: str = "DAISY"  # DAISY | STAR
    columns: int = 2
    pitch_um: float = 20.0
    row_stride: int = 2
    feeder_mode: str = "nearest_top_mesh"  # nearest_top_mesh | shortest_ring_only | full_span
    feeder_layer: Optional[str] = None
    feeder_width: float = 0.9
    shrink_wrap: bool = True
    tile_size_um: float = 50.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PowerDomainSpec:
    name: str = "PD_TOP"
    voltage: Optional[float] = None
    elements: List[str] = field(default_factory=list)
    area: Optional[List[float]] = None
    halo: Optional[List[float]] = None
    domain_type: str = "always_on_core"  # always_on_core | internally_gated | dedicated_pad_aon | dedicated_pad_gated
    site: Optional[str] = None
    tapcell: Optional[str] = None
    isolation_clamp: Optional[int] = None
    isolation_applies_to: str = "outputs"
    isolation_location: str = "parent"
    switches: PowerSwitchSpec = field(default_factory=PowerSwitchSpec)
    level_shift_to: List[Dict[str, Any]] = field(default_factory=list)
    auto_level_shifters: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PowerIntentSpec:
    domains: List[PowerDomainSpec] = field(default_factory=list)
    psts: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PlaceSpec:
    density: float = 0.60
    pad_left: int = 0
    pad_right: int = 0
    timing_driven: bool = True
    init_density_penalty: float = 0.0001
    adaptive_density: bool = True
    tcl: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CTSSpec:
    root_buf: Optional[str] = None
    buf_list: Optional[List[str]] = None
    sink_clustering: bool = True
    rc_layer: Optional[str] = None
    ndr_rule: Optional[str] = None
    clock_min_layer: Optional[str] = None
    clock_max_layer: Optional[str] = None
    clock_nets: Optional[List[str]] = None
    tcl: Optional[str] = None

    def resolve_defaults(self, pdk_name: Optional[str] = None) -> "CTSSpec":
        ic = _ssa().get_interconnect(pdk_name)
        if not self.rc_layer:
            self.rc_layer = ic.get("rc_layer")
        if not self.clock_min_layer:
            self.clock_min_layer = ic.get("clock_min_layer")
        if not self.clock_max_layer:
            self.clock_max_layer = ic.get("clock_max_layer")
        return self

    def validate(self, pdk_name: Optional[str] = None) -> None:
        ssa = _ssa()
        if self.rc_layer:
            ssa.validate_layer(pdk_name, self.rc_layer)
        if self.clock_min_layer and self.clock_max_layer:
            ssa.get_layer_range(pdk_name, self.clock_min_layer, self.clock_max_layer)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RouteSpec:
    bottom_layer: Optional[str] = None
    top_layer: Optional[str] = None
    layer_adjustments: Optional[Dict[str, float]] = None
    congestion_iterations: int = 50
    allow_congestion: bool = False
    tcl: Optional[str] = None

    def resolve_defaults(self, pdk_name: Optional[str] = None) -> "RouteSpec":
        ic = _ssa().get_interconnect(pdk_name)
        if not self.bottom_layer:
            self.bottom_layer = ic.get("signal_min_layer")
        if not self.top_layer:
            self.top_layer = ic.get("signal_max_layer")
        if self.layer_adjustments is None:
            self.layer_adjustments = dict(ic.get("default_layer_adjustments", {}))
        return self

    def validate(self, pdk_name: Optional[str] = None) -> None:
        ssa = _ssa()
        if self.bottom_layer and self.top_layer:
            ssa.get_layer_range(pdk_name, self.bottom_layer, self.top_layer)
        for lyr in (self.layer_adjustments or {}):
            ssa.validate_layer(pdk_name, lyr)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FillSpec:
    insert_decap: bool = True
    filler_masters: Optional[List[str]] = None
    decap_masters: Optional[List[str]] = None
    tcl: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DFTSpec:
    compression: bool = False
    compression_ratio: int = 4
    mbist: bool = False
    march_algorithm: str = "march_c_minus"
    enable_bira: bool = True
    jtag: bool = False
    device_id: str = "0x1CE00001"
    ir_length: int = 4
    export_bsdl: bool = True
    at_speed: bool = False
    launch_mode: str = "loc"
    slack_cutoff_ns: float = 0.0
    tcl: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FlowStageSpec:
    place: PlaceSpec = field(default_factory=PlaceSpec)
    cts: CTSSpec = field(default_factory=CTSSpec)
    route: RouteSpec = field(default_factory=RouteSpec)
    fill: FillSpec = field(default_factory=FillSpec)
    dft: DFTSpec = field(default_factory=DFTSpec)

    def resolve_defaults(self, pdk_name: Optional[str] = None) -> "FlowStageSpec":
        self.cts.resolve_defaults(pdk_name)
        self.route.resolve_defaults(pdk_name)
        return self

    def validate(self, pdk_name: Optional[str] = None) -> None:
        self.cts.validate(pdk_name)
        self.route.validate(pdk_name)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FullFlowConfig:
    floorplan: FloorplanSpec = field(default_factory=FloorplanSpec)
    io: IOSpec = field(default_factory=IOSpec)
    pdn: PDNSpec = field(default_factory=PDNSpec)
    power: PowerIntentSpec = field(default_factory=PowerIntentSpec)
    stages: FlowStageSpec = field(default_factory=FlowStageSpec)

    def resolve_defaults(self, pdk_name: Optional[str] = None) -> "FullFlowConfig":
        self.floorplan.resolve_defaults(pdk_name)
        self.io.resolve_defaults(pdk_name)
        self.pdn.resolve_defaults(pdk_name)
        self.stages.resolve_defaults(pdk_name)
        return self

    def validate(self, pdk_name: Optional[str] = None) -> None:
        self.floorplan.validate(pdk_name)
        self.io.validate(pdk_name)
        self.pdn.validate(pdk_name)
        self.stages.validate(pdk_name)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
