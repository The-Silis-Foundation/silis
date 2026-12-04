"""
silis/core/sdk/builders.py
Domain-centric fluent SDK builders for Power, PDN, IO, and Flow Stages.
"""
from typing import Any, Dict, List, Optional, Tuple, Union


class PowerBuilder:
    def __init__(self, pipeline: Any):
        self._pipe = pipeline
        self._domains: Dict[str, Dict[str, Any]] = {}
        self._psts: List[Dict[str, Any]] = []
        self._active: Optional[str] = None

    def domain(
        self,
        name: str,
        voltage: Optional[float] = None,
        elements: Optional[List[str]] = None,
        area: Optional[List[float]] = None,
        halo: Optional[List[float]] = None,
        supply_type: str = "always_on_core",
        site: Optional[str] = None,
        tapcell: Optional[str] = None,
        isolation_clamp: Optional[int] = None,
        applies_to: str = "outputs",
        level_shift_to: Optional[List[Dict[str, Any]]] = None,
        auto_level_shifters: bool = True,
        switches: Optional[Dict[str, Any]] = None,
        pdn: Optional[Dict[str, Any]] = None,
    ) -> "PowerBuilder":
        self._active = name
        self._domains[name] = {
            "name": name,
            "voltage": voltage,
            "elements": list(elements or []),
            "area": list(area) if area else None,
            "halo": list(halo) if halo else None,
            "domain_type": supply_type,
            "site": site,
            "tapcell": tapcell,
            "isolation_clamp": isolation_clamp,
            "applies_to": applies_to,
            "level_shift_to": list(level_shift_to or []),
            "auto_level_shifters": auto_level_shifters,
            "switches": dict(switches or {}),
            "pdn": dict(pdn or {}),
        }
        return self

    def with_switches(self, domain: Optional[str] = None, **kwargs) -> "PowerBuilder":
        target = domain or self._active
        if target and target in self._domains:
            self._domains[target]["switches"].update(kwargs)
        return self

    def with_isolation(self, domain: Optional[str] = None, clamp: int = 0, applies_to: str = "outputs") -> "PowerBuilder":
        target = domain or self._active
        if target and target in self._domains:
            self._domains[target]["isolation_clamp"] = clamp
            self._domains[target]["applies_to"] = applies_to
        return self

    def with_tapcell(self, master_or_alias: str, domain: Optional[str] = None) -> "PowerBuilder":
        target = domain or self._active
        if target and target in self._domains:
            self._domains[target]["tapcell"] = master_or_alias
        return self

    def with_level_shifter(self, sink: str, direction: str = "both", cell_master: Optional[str] = None, domain: Optional[str] = None) -> "PowerBuilder":
        target = domain or self._active
        if target and target in self._domains:
            self._domains[target]["level_shift_to"].append({"sink_domain": sink, "direction": direction, "cell_master": cell_master})
        return self

    def with_pst(self, name: str, supplies: List[str], states: Dict[str, Any]) -> "PowerBuilder":
        self._psts.append({"name": name, "supplies": supplies, "states": states})
        return self

    def apply(self) -> Any:
        pnet = self._pipe.project.get_power_network()
        dom_taps = {}
        for dname, dcfg in self._domains.items():
            if dcfg.get("tapcell"):
                dom_taps[dname] = dcfg["tapcell"]
            if dcfg.get("pdn"):
                self._pipe.configure_domain_pdn(dname, **dcfg["pdn"])
        if dom_taps:
            prev_t = getattr(self._pipe, "_spec_fps", {}).get("tapcells", {})
            self._pipe.spec_tapcells(
                distance=prev_t.get("distance", 14.0),
                tapcell_master=prev_t.get("tapcell_master"),
                endcap_cpp=prev_t.get("endcap_cpp"),
                endcap_master=prev_t.get("endcap_master"),
                domain_tapcells={**(prev_t.get("domain_tapcells") or {}), **dom_taps},
            )
        return self._pipe


class PDNBuilder:
    def __init__(self, pipeline: Any):
        self._pipe = pipeline
        self._cfg: Dict[str, Any] = dict(getattr(pipeline, "_spec_fps", {}).get("pdn", {}))

    def with_ring(
        self,
        enabled: bool = True,
        v_layer: Optional[str] = None,
        h_layer: Optional[str] = None,
        width: Optional[float] = None,
        spacing: Optional[float] = None,
        offset: Optional[float] = None,
        v_width: Optional[float] = None,
        h_width: Optional[float] = None,
        core_offset: Optional[float] = None,
    ) -> "PDNBuilder":
        self._cfg.update({
            "enable_ring": enabled,
            "ring_v_layer": v_layer,
            "ring_h_layer": h_layer,
            "ring_width": width,
            "ring_v_width": v_width,
            "ring_h_width": h_width,
            "ring_spacing": spacing,
            "ring_offset": offset if offset is not None else core_offset,
            "ring_core_offset": core_offset if core_offset is not None else offset,
        })
        return self

    def with_followpins(self, rail_layer: Optional[str] = None, rail_width: Optional[float] = None, followpin_stripes: Optional[List[Dict[str, Any]]] = None) -> "PDNBuilder":
        self._cfg.update({"rail_layer": rail_layer, "rail_width": rail_width})
        if followpin_stripes is not None:
            self._cfg["followpin_stripes"] = list(followpin_stripes)
        return self

    def with_v_stripes(self, layer: Optional[str] = None, width: Optional[float] = None, pitch: Optional[float] = None, spacing: Optional[float] = None, offset: Optional[float] = None) -> "PDNBuilder":
        self._cfg.update({"stripe_layer": layer, "stripe_width": width, "stripe_pitch": pitch})
        if spacing is not None:
            self._cfg["v_spacing"] = spacing
        if offset is not None:
            self._cfg["stripe_offset"] = offset
        return self

    def with_h_stripes(self, enabled: bool = True, layer: Optional[str] = None, width: Optional[float] = None, pitch: Optional[float] = None, offset: Optional[float] = None, spacing: Optional[float] = None) -> "PDNBuilder":
        self._cfg.update({"enable_h_stripes": enabled, "h_stripe_layer": layer, "h_stripe_width": width, "h_stripe_pitch": pitch, "h_stripe_offset": offset})
        if spacing is not None:
            self._cfg["h_spacing"] = spacing
        return self

    def with_connections(self, connect_pairs: List[List[str]]) -> "PDNBuilder":
        self._cfg["connect_pairs"] = [list(p) for p in connect_pairs]
        return self

    def with_pad_trunks(self, enabled: bool = True, layer: Optional[str] = None, width: Optional[float] = None) -> "PDNBuilder":
        self._cfg.update({"enable_trunks": enabled, "trunk_layer": layer, "trunk_width": width})
        return self

    def with_macro_policy(self, mode: str = "auto", obstruct_layers: Optional[List[str]] = None, grid_over: str = "pg_pins", ring_enable: bool = False) -> "PDNBuilder":
        self._cfg["macro_pdn"] = {"mode": mode, "obstruct_layers": list(obstruct_layers or []), "grid_over": grid_over, "ring_enable": ring_enable}
        return self

    def for_domain(self, name: str, **overrides) -> "PDNBuilder":
        self._cfg.setdefault("domain_pdn", {})[name] = overrides
        return self

    def with_tapcells(self, distance: Optional[float] = None, master: Optional[str] = None, endcap_cpp: Optional[int] = None, endcap_master: Optional[str] = None) -> "PDNBuilder":
        self._pipe.spec_tapcells(distance=distance, tapcell_master=master, endcap_cpp=endcap_cpp, endcap_master=endcap_master)
        return self

    def apply(self) -> Any:
        return self._pipe.spec_pdn(**{k: v for k, v in self._cfg.items() if k in self._pipe.spec_pdn.__code__.co_varnames})


class IOBuilder:
    def __init__(self, pipeline: Any):
        self._pipe = pipeline
        self._cfg: Dict[str, Any] = dict(getattr(pipeline, "_spec_fps", {}).get("iopins", {}))

    def chip_mode(self, pad_strategy: str = "single", pad_ring_margin: float = 250.0, upf_aware: bool = True, pin_target: str = "pad_inner") -> "IOBuilder":
        self._cfg.update({"mode": "chip", "pad_strategy": pad_strategy, "pad_ring_margin": pad_ring_margin, "upf_aware": upf_aware, "pin_target": pin_target})
        return self

    def block_mode(self, hor_layers: Optional[str] = None, ver_layers: Optional[str] = None, corner_avoidance: float = 0.0, min_distance: float = 0.0) -> "IOBuilder":
        self._cfg.update({"mode": "block", "hor_layers": hor_layers, "ver_layers": ver_layers, "corner_avoidance": corner_avoidance, "min_distance": min_distance})
        return self

    def assign_edges(self, edge_assignments: Dict[str, List[str]]) -> "IOBuilder":
        self._cfg["edge_assignments"] = dict(edge_assignments)
        return self

    def with_explicit_pins(self, explicit_pin_coords: Dict[str, Dict[str, Any]]) -> "IOBuilder":
        self._cfg["explicit_pin_coords"] = dict(explicit_pin_coords)
        return self

    def apply(self) -> Any:
        return self._pipe.spec_iopins(**{k: v for k, v in self._cfg.items() if k in self._pipe.spec_iopins.__code__.co_varnames})


class FlowBuilder:
    def __init__(self, pipeline: Any):
        self._pipe = pipeline

    def place(self, **kwargs) -> "FlowBuilder":
        self._pipe.spec_place(**kwargs)
        return self

    def cts(self, **kwargs) -> "FlowBuilder":
        self._pipe.spec_cts(**kwargs)
        return self

    def route(self, **kwargs) -> "FlowBuilder":
        self._pipe.spec_route(**kwargs)
        return self

    def fill(self, **kwargs) -> "FlowBuilder":
        self._pipe.spec_fill(**kwargs)
        return self

    def dft(self, **kwargs) -> "FlowBuilder":
        self._pipe.spec_dft(**kwargs)
        return self

    def apply(self) -> Any:
        return self._pipe
