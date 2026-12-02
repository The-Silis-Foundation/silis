# Silis MCP Server & Tools Reference

## Connection
- **Endpoint**: `http://127.0.0.1:8765/mcp` (Streamable HTTP JSON-RPC 2.0 + SSE `notifications/progress`)
- **Launch**: `python3 silis/silis.py -mcp -p 8765`

## Tool Categories

### 1. Project & Flow Control
- `project_manage(action, path|name, pdk, ...)` — Load or create a `.silisproj` project.
- `rtl_synth(dft=True|False)` — Run Yosys synthesis (with optional DFT scan-cell mapping).
- `flow_run(steps=[...], wait_seconds=15)` — Run backend PnR steps (`init`, `floorplan`, `tapcells`, `pdn`, `iopins`, `place`, `cts`, `route`, `fill`, `gds`, `fps`).
- `job_control(action="status"|"list"|"cancel", job_id=...)` — Poll or cancel async jobs.
- `checkpoint(action="save"|"restore"|"stash"|"undo", tag=...)` — Save/restore `.odb` + `.def` checkpoints.

### 2. Floorplan, Power Intent, IO & PDN
- `floorplan_patch(dry_run, die_width, die_height, margins, macros, regions, auto_place)` — Mutate `Floorplan`, sync `Pipeline.spec_floorplan()`, and reload GUI.
- `power_intent(domains, psts, validate, export)` — Configure IEEE 1801 UPF domains, voltages, isolation, level shifters, and export `.upf`.
- `io_configure(mode, style, pad_count, pad_ring_margin, supply_pairs_per_edge, execute)` — Configure and optionally place I/O pad ring (`supply_pairs_per_edge=0|1|2` controls auto power/ground pads).
- `pdn_configure(enable_ring, ring_width, trunk_width, tap_distance, execute)` — Configure and synthesize PDN + tapcells.

### 3. Introspection, QoR & Signoff
- `enquire_core_budget(target_std_util, pad_margin, halo_um)` — Pre-floorplan die/core utilization budget.
- `enquire_power_domain_utilization(domain_name, box, target_density)` — UPF domain cell area vs. region utilization.
- `enquire_fence_or_region(name_or_box, modules, target_density)` — Region/fence capacity check.
- `inspect_hierarchy(depth, top_module)` — Netlist hierarchy & macro discovery.
- `inspect_qor(kind="signoff_gate"|"timing_paths"|"congestion"|"ir_drop"|"drc_markers"|"io_ring"|"pdn"|"clock_tree"|"routing_layers")` — Query QoR metrics and route heatmaps.
- `run_drc_verify(stage, allow_unplaced)` — Runs `Floorplan.check_drc()` on DEF.
- `decode_eda_error(code_or_log_line)` — Decode OpenROAD/Yosys/KLayout error codes.

### 4. GUI Control
- `gui_focus(...)` — Switch IDE world/subview.
- `get_gui_snapshot(view, heatmap, zoom_box, max_width)` — Capture PNG snapshot of the active viewport.

## Known Tool Caveats
1. **`get_gui_snapshot`**: Depends on a live composited Qt/OpenGL window; returns an error if `capture_agent_snapshot()` returns `None` or incomplete data (e.g., offscreen/Xwayland or busy UI thread).
2. **`run_drc_verify`**: Calls `Floorplan.check_drc()` (OpenROAD `check_placement` + geometric checks), **not** full KLayout signoff DRC/antenna/spacing; can also surface OpenROAD `DPL-0008`/`DPL-0033` region-check artifacts after `read_def`.
3. **`flow_run` / `pdn_configure` / `io_configure`**: Async Qt jobs return `{"job_id": ...}` after `wait_seconds` and require `job_control(action="status")` polling unless listening to SSE `notifications/progress`.
