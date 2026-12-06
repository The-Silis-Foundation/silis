<div align="center">

<pre>
███████╗ ██╗ ██╗      ██╗ ███████╗
██╔════╝ ██║ ██║      ██║ ██╔════╝
███████╗ ██║ ██║      ██║ ███████╗
╚════██║ ██║ ██║      ██║ ╚════██║
███████║ ██║ ███████╗ ██║ ███████║
╚══════╝ ╚═╝ ╚══════╝ ╚═╝ ╚══════╝
</pre>

# SILIS — Silicon Scaffold
### Production End-to-End RTL-to-GDSII ASIC Design Studio: GUI, CLI & Python SDK

<h4>
  <a href="#overview">Overview</a>
  ·
  <a href="#frontend-studio-cockpit--debugging-synergy">Frontend Studio</a>
  ·
  <a href="#end-to-end-rtl-to-gdsii-pipeline">RTL-to-GDSII Pipeline</a>
  ·
  <a href="#siliconcompiler-vendoring--co-processor-bridge">SiliconCompiler Bridge</a>
  ·
  <a href="#polyglot-frontend-and-formal-verification">Polyglot Frontend</a>
  ·
  <a href="#floorplanning-and-multi-voltage-power-intent">Floorplanning & UPF</a>
  ·
  <a href="#native-c-acceleration-engines">C++ Engines</a>
  ·
  <a href="#technology-support--ssaforge">PDK & SSAForge</a>
  ·
  <a href="#quick-start-python-sdk">Quick Start</a>
  ·
  <a href="#pre-release-packages">Downloads</a>
  ·
  <a href="#documentation-manual">Documentation</a>
</h4>

<p>
  <img alt="License" src="https://img.shields.io/badge/License-AGPL_v3-blue.svg?style=for-the-badge&logo=gnu&logoColor=white">
  <img alt="Platform" src="https://img.shields.io/badge/Platform-Linux-lightgrey.svg?style=for-the-badge&logo=linux&logoColor=white">
  <img alt="Language" src="https://img.shields.io/badge/Language-Python%203.12%20%7C%20C%2B%2B17-4169E1.svg?style=for-the-badge&logo=python&logoColor=white">
  <a href="https://github.com/The-Silis-Foundation/silis/releases/tag/v0.1.2-pre"><img alt="Release" src="https://img.shields.io/badge/Release-v0.1.2--pre-orange.svg?style=for-the-badge"></a>
</p>

<p align="center">
  Founded &amp; Developed by <strong>Jerome Antony Robin</strong> (Lead Developer &amp; BDFL).<br>
  Co-developed with <strong>Eatheshwar</strong>.<br>
  <em>Silis took 11 months from POC to pre-release.</em>
</p>

<br>

<img src="docs/images/screenshots/frontend.jpeg" alt="Silis End-to-End RTL to GDSII EDA Studio Interface" width="100%">

</div>

---

## Overview

**Silis (Silicon Scaffold)** is a unified, end-to-end digital ASIC design studio that takes digital integrated circuits all the way from high-level hardware description language (RTL) sources to tapeout-ready physical GDSII mask layouts and foundry signoff verification.

Silicon design has historically suffered from acute fragmentation: engineers jump between disconnected command-line compilers, disparate configuration schemas, and isolated layout viewers. Silis eliminates this divide by orchestrating industry-standard open-source EDA engines—including **SiliconCompiler**, **OpenROAD**, **Yosys**, **Magic VLSI**, **Netgen LVS**, **SymbiYosys**, **GHDL**, and **Verilator**—into a single, mathematically verified physical design platform.

Silis delivers this complete flow across three synchronized operational modalities:
1. **Interactive Visual CAD (SilisIDE)**: A pure native Qt6 desktop studio featuring hardware-accelerated OpenGL DEF inspection (`SiliconPeeker`), OpenROAD visual parity (`LayerViewerPanel`), gate-level schematic drawers, Intel ROHD-powered waveform viewers (`SignalPeeker`), Monaco code editors with live simulation value cards, and real-time congestion analytics.
2. **The Silis Python SDK (`silis.*`)**: A strongly typed, object-oriented physical design API (`SilisProject`, `Pipeline`, `Floorplan`, `PowerNetwork`, `TimingGraph`, `Layout`, `SDCBuilder`) providing complete programmatic flow automation with 100% GUI parity under The Parity Law.
3. **Automated CLI Tooling (`silis-flow`, `silis-project`)**: Non-interactive command-line utilities and batch execution runners (`HeadlessASICRunner`) designed for compute clusters and continuous integration pipelines.

---

## Frontend Studio Cockpit & Debugging Synergy

The Silis Frontend Studio (`Compile/Sim` tab) provides a synchronized tri-pane debugging cockpit that interconnects the source code, gate-level schematic structure, and timeline waveforms:

### 1. Monaco Code Editor & Live Signal Hover Cards
- **Embedded Monaco Editor**: Full Microsoft Monaco engine integration featuring syntax highlighting for SystemVerilog, Verilog, VHDL, and C/C++, with code folding, minimap navigation, and HDL snippet completion (`always_ff`, `always_comb`, `instantiation`, `fsm_3state`).
- **Live Simulation Value Cards**: Hovering over any signal or bus token in the RTL editor immediately renders an inspection card displaying its **real-time simulation value** at the exact timestamp selected by the waveform cursor.
- **Radix Switching & Bus Decoding**: Automatic formatting into binary or hexadecimal representation (e.g. `0x1A (8'b00011010)`) with automatic handling of high-impedance (`z`) and unknown (`x`) logic states.
- **Compiler Linter Diagnostics**: Instant visual gutter markers and squiggly underlines mapping Yosys and Verilator compilation warnings and syntax errors directly to source lines and columns.

### 2. Side-by-Side Structural Schematic Viewer (`SchematicTab`)
- **Native C++ Schematic Engine**: Backed by `schematic_engine.SchematicViewerCore`, parsing synthesized netlists and rendering interactive logic gates and hierarchy blocks via DigitalJS and ELK graph layout.
- **Bidirectional Cross-Probing**:
  - Clicking any module, net, or cell in the schematic viewer automatically opens and highlights its definition in the Monaco RTL editor.
  - Positioning the cursor over a wire or identifier in Monaco broadcasts a cross-probing event (`SILIS_CROSS_PROBE:<token>`) that highlights the corresponding net and connected gate pins in the schematic.
- **Hierarchical Descent & Module Traversal**: Double-clicking any hierarchical block descends into its sub-circuit implementation, with full navigation stack history (Back, Forward, Home).

### 3. Intel ROHD Waveform Drawer (`SignalPeeker`) & Waveform Synergy
- **Integrated Waveform Drawer**: Hardware-accelerated waveform viewer running directly in the bottom drawer, with support for multi-gigabyte VCD and FST simulation traces.
- **One-Click Waveform Add**:
  - Right-click any signal in the Monaco editor and select **Add to Waveform Viewer**.
  - Right-click any net in the schematic viewer or double-click in the Design Hierarchy Explorer to instantly pin it into the active waveform display.
- **Timeline Flag Marker to Source Jump**: Clicking any assertion violation or flag marker along the simulation timeline automatically jumps the editor to the exact line of RTL code and updates the schematic wire states to reflect that precise picosecond.

### 4. Design Hierarchy & Instance QuickPick Explorer
- **Design Explorer Panel**: Hierarchical tree inspecting top-level ports, instantiated modules, clock domains, and sub-blocks.
- **Find Instance Dialog (`Ctrl+Shift+P` / QuickPick)**: Instant fuzzy-search dialog across all design module instances with single-click navigation to HDL source declarations.

---

## End-to-End RTL-to-GDSII Pipeline

Silis unifies every phase of silicon implementation into a coherent, deterministic dataflow:

```
+-----------------------------------------------------------------------------------+
|                            FRONTEND: RTL & CONSTRAINTS                            |
|    SystemVerilog / Verilog / VHDL / C++ HLS  +  IEEE 1801 UPF  +  IEEE 1497 SDC   |
+-----------------------------------------+-----------------------------------------+
                                          |
                                          v
+-----------------------------------------------------------------------------------+
|                        SYNTHESIS & FORMAL VERIFICATION                            |
|       Yosys Logic Synthesis  |  SymbiYosys Formal Check  |  Gate-Level Netlist    |
+-----------------------------------------+-----------------------------------------+
                                          |
                                          v
+-----------------------------------------------------------------------------------+
|                         FLOORPLAN & MULTI-VOLTAGE INTENT                          |
|    Core/Die Legalization  |  Macro Placement (RTL-MP / Corner)  |  UPF Level Shift|
+-----------------------------------------+-----------------------------------------+
                                          |
                                          v
+-----------------------------------------------------------------------------------+
|                        POWER DISTRIBUTION NETWORK (PDN)                           |
|        Dual-Layer Orthogonal Grid  |  Power Switches  |  Static IR Drop Check     |
+-----------------------------------------+-----------------------------------------+
                                          |
                                          v
+-----------------------------------------------------------------------------------+
|                           PHYSICAL IMPLEMENTATION                                 |
|      Global Placement (RePlAce)  |  CTS (TritonCTS)  |  Detailed Route (Triton)   |
+-----------------------------------------+-----------------------------------------+
                                          |
                                          v
+-----------------------------------------------------------------------------------+
|                              SIGNOFF & MASK STREAM                                |
|    OpenSTA Timing  |  Magic / KLayout DRC  |  Netgen LVS  |  Final GDSII Stream   |
+-----------------------------------------+-----------------------------------------+
```

---

## SiliconCompiler Vendoring & Co-Processor Bridge

Silis vendors and deeply integrates **SiliconCompiler** (`silis/third-party/siliconcompiler/`), providing zero-configuration co-processor bridging between SiliconCompiler design manifests and Silis pipelines via `silis.sc`.

### Bi-Directional Handoffs (`silis.from_sc` & `silis.to_sc`)
Defined in `silis.core.sdk.sc_bridge`, Silis provides native, lossless translation between SC chips and Silis pipelines:

- **Ingesting from SiliconCompiler (`silis.from_sc(chip)`)**:
  - **PDK Schema Adaptation**: Automatically maps SiliconCompiler PDK names (`skywater130`, `gf180mcu`, `ihp130`, `asap7`, `freepdk45`) to Silis `SSAForge` technology definitions and resolves technology LEF and Liberty paths.
  - **Manifest & Fileset Harvesting**: Traverses modern SC filesets (`rtl`, `verilog`, `sv`, `vhdl`, `macro`, `lef`, `lib`, `sdc`) as well as legacy manifest keys.
  - **Timing Constraint Translation**: Ingests clock frequencies, pin delays, and jitter models via `SDCBuilder.from_sc_chip(chip)` directly into an in-memory SDC timing graph.
  - **Checkpoint Synchronization**: Deploys `SilisDirectoryAdapter` to locate the latest physical layout DEF checkpoint across SC task directories (`detailedroute`, `route`, `cts`, `detailedplace`, `floorplan`) and imports it directly into the active Silis workspace.

- **Exporting to SiliconCompiler (`silis.to_sc(pipe)`)**:
  - Hydrates an initialized `siliconcompiler.ASIC` instance with the active design parameters.
  - Serializes in-memory SDC constraints and RTL source trees back to SC manifest filesets.
  - Stages legalized, DRC-clean floorplan DEFs directly into SiliconCompiler step workdirs (e.g. `floorplan/outputs/<design>.def`) for downstream pipeline execution.

---

## Polyglot Frontend and Formal Verification

Silis natively ingests, translates, and verifies heterogeneous digital hardware representations:

- **Polyglot RTL Lowering**:
  - **SystemVerilog (IEEE 1800-2017)**: Lowered via bundled `sv2v` into synthesizable Verilog-2005 (handling interfaces, structs, packages, typedefs, and generate blocks).
  - **VHDL (IEEE 1076-1993 / 2008)**: Lowered via GHDL with Synopsys package support (`-fsynopsys`) and explicit latch preservation.
  - **C/C++ High-Level Synthesis (HLS)**: Algorithmic blocks compiled into cycle-accurate synthesizable Verilog via Bambu HLS [COMING SOON].
- **Cycle-Accurate Simulation**:
  - Multithreaded compilation and execution via bundled **Verilator** with native timing, coverage analysis, and direct UVM 1.2 package linking (`uvm_pkg.sv`, `uvm_dpi.cc`).
  - Fallback functional simulation via Icarus Verilog (`iverilog` / `vvp`).
- **Formal Verification (`pipe.formal()`)**:
  - Integrated bounded model checking (BMC) and k-induction proofs wrapping **SymbiYosys (SBY)** with configurable solver backends (`smtbmc`, `yices`, `z3`, `boolector`).

---

## Floorplanning and Multi-Voltage Power Intent

### Declarative Floorplan Synthesis (FPS) & Strict Legalization
Silis floorplanning is governed by strict semiconductor tapeout invariants:
- **Manufacturing Grid Invariance**: Every spatial coordinate, width, height, and margin is quantized to the technology manufacturing grid ($g = 0.005\ \mu\text{m}$ for SkyWater 130nm / 5 DBU).
- **Site Row Snapping**: Standard cell and macro $y$-origins snap strictly to standard cell site rows ($y = k \times 2.72\ \mu\text{m}$ for `sky130_fd_sc_hd`).
- **Multi-Mode Macro Placement**:
  - **Peripheral Boundary Solver**: Places memory macros across the four die corners with terminals facing inward toward the core cavity, accompanied by perimeter walking with guaranteed halo keepouts.
  - **RTL-MP & TritonMacroPlace**: Hierarchical clustering, sequence-pair simulated annealing, and electrostatic wirelength-weighted placement via OpenROAD engines.
- **Fences & Soft Keepouts**: Programmatic definition of exclusive voltage fences and regional blockages.

### IEEE 1801 Multi-Voltage Power Intent (UPF 3.0)
- **UPF Normalization Shim**: Automatically adapts industry-standard UPF commands to OpenROAD subsets, enforcing idempotency to prevent duplicate domain faults (`[ERROR UPF-0019]`), translating `-include_scope` to `-elements`, and mapping power switches to physical cell masters.
- **Level Shifter & Isolation Rules**: Formal verification ensures all cross-domain nets crossing a potential gradient ($|V_1 - V_2| > 0.05\text{V}$) declare level shifters, and power-gated domain outputs clamp via isolation rules.
- **PDN & Static IR Drop Physics**: Dual-layer orthogonal power meshes (`met4` vertical trunks, `met5` horizontal straps) with pre-route special net promotion and static IR drop signoff via `::psm` ($\le 5\%\ V_{\text{nominal}}$).

---

## Native C++ Acceleration Engines

To eliminate Python GUI latency on multi-million instance netlists, Silis implements native compiled C++ modules:

| Engine | Location | Role & Performance Profile |
| :--- | :--- | :--- |
| **`silis_def_viewer`** | `core/backendflow/def_viewer_cpp/` | Embedded X11 window (`QWindow.fromWinId`) for GPU-accelerated DEF rendering. |
| **`FastSiliconPeeker`** | `core/backendflow/siliconpeeker/` | Zero-overhead C++ ingest of standard cell coordinates (`std_coords_flat`), spatial quadtrees, and 2D Poisson conductance heatmaps. |
| **`schematic_engine`** | `core/schematicviewer/` | Native C++ logic netlist parser and layout generator interfacing with WebEngine and DigitalJS/ELK. |
| **`fast_layout_viewer`** | `core/backendflow/fast_viewer/` | Hardware-accelerated GDS/DEF geometry peeker. |
| **`VSCodeTerminalWidget`** | `core/terminal/` | Native pseudoterminal (PTY) emulation for seamless in-app terminal operations. |

---

## Technology Support & SSAForge

Silis decouples physical design algorithms from foundry-specific PDK conventions through **SSAForge (Silis Standard Aliases)** (`silis.core.pdkmanagers.pdk.manager`):

- **Technology-Decoupled Aliasing**: Maps canonical logical functions (`tap_cell`, `cts_root`, `cts_leaf`, `tie_hi`, `tie_lo`, `driver`, `min_layer`, `max_layer`, `site`) to foundry cell masters.
- **Supported Technology Nodes**:
  - **SkyWater 130nm** (`sky130_fd_sc_hd`, `unithd` site, 2.72 $\mu\text{m}$ pitch)
  - **GlobalFoundries 180nm MCU** (`gf180mcu_fd_sc_mcu9t5v0` / `7t5v0`)
  - **IHP 130nm BiCMOS** (`ihp130_sg13g2`)
  - **ASAP7 7nm FinFET** (`asap7`)
  - **FreePDK45** (`FreePDK45`)
- **Supported PDK Profiles (5 SSA Configs)**: `sky130A`, `sky130B`, `gf180mcuD`, `asap7`, `freepdk45`
- **SSAForge / `silis-pdk-configs` Multi-PDK Management**: Declarative PDK registry and toolchain verification (`silis pdk sync`, `silis pdk install <pdk>`, `silis pdk verify <pdk>`) backed by versioned JSON manifests in `silis-pdk-configs` with SHA-256 integrity checks.

---

## 10-Tool Silis MCP Server & Tailscale Funnel Remote Mode

Silis exposes a unified **10-tool Model Context Protocol (MCP)** server (`project`, `sources`, `fps`, `flow`, `debug`, `gui`, `pdk`, `waveform`, `checkpoint`, `workspace`) for autonomous RTL-to-GDSII physical design with live **Cursor-style Monaco diff highlights** in the IDE:

- **Local Mode (`silis -mcp`)**: Unrestricted local stdio/HTTP MCP binding on `127.0.0.1` for local agents and scripts.
- **Remote Mode (`silis -mcp --tunnel`)**: Automated first-run **Tailscale Funnel** permanent HTTPS endpoint secured with **OAuth 2.1 + PKCE (`S256`)**, an AI-provider host allowlist, persistent SHA-256-hashed token reconnection (`~/.silis/mcp_oauth_state.json`), workspace jail (`~/silis_projects`), Tcl/Verilog RCE sandboxing, and mandatory **GNU AGPLv3 Sections 15 & 16** clickwrap risk acknowledgement.

---

## Core Architectural Pillars

### The Parity Law: Zero GUI-SDK Deviance
Silis enforces strict parity: *The GUI is a presentation shell over the Python SDK.* Every interactive gesture on canvas—such as moving a macro, sizing a fence, running synthesis, or routing a power mesh—invokes the identical SDK class method called by batch scripts. This guarantees that any physical state achieved interactively can be reproduced in a headless 5-line Python script for continuous integration.

### Downstream Data Integrity & Atomic Emission
Downstream engines execute Silis instructions verbatim. All OpenROAD TCL scripts, UPF manifests, and DEF files are generated defensively and written to disk transactionally (`.tmp` file followed by an atomic `os.replace`), preventing partial writes or corrupted runs.

---

## Pre-Release Packages (v0.1.2-pre)

Standalone release deliverables and manifests are published on [GitHub Releases (v0.1.2-pre)](https://github.com/The-Silis-Foundation/silis/releases/tag/v0.1.2-pre):

<table>
<thead>
<tr>
<th>Platform / Architecture</th>
<th>Standalone Deliverable</th>
<th>Delta Updater</th>
<th>Web / Cloud Edition</th>
<th>Source Code</th>
</tr>
</thead>
<tbody>
<tr>
<td><strong>Linux x86-64 (64-bit)</strong></td>
<td><a href="https://github.com/The-Silis-Foundation/silis/releases/download/v0.1.2-pre/Silis-x86_64.AppImage">Download AppImage (1.4 GB)</a></td>
<td><a href="https://github.com/The-Silis-Foundation/silis/releases/download/v0.1.2-pre/Silis-x86_64.AppImage.zsync">Zsync Manifest</a></td>
<td><a href="https://codespaces.new/The-Silis-Foundation/silis-cs-edition" target="_blank" rel="noopener noreferrer">Launch in Codespaces</a></td>
<td><a href="https://github.com/The-Silis-Foundation/silis/archive/refs/tags/v0.1.2-pre.tar.gz">tar.gz</a> &nbsp;|&nbsp; <a href="https://github.com/The-Silis-Foundation/silis/archive/refs/tags/v0.1.2-pre.zip">zip</a></td>
</tr>
</tbody>
</table>

### Quickstart

```bash
# 1. Make executable
chmod +x Silis-x86_64.AppImage

# 2. Launch Silis Studio (GUI mode)
./Silis-x86_64.AppImage

# Alternatively, invoke headless CLI flow directly
./Silis-x86_64.AppImage --projects
```

> [!NOTE]
> **Ubuntu 24.04 and RHEL 9 Users**: On desktop Ubuntu 24.04 with `fuse3`, `./Silis-x86_64.AppImage` executes directly. In minimal containers or cloud images lacking FUSE helpers, execute directly with `--appimage-extract-and-run` or unpack via `--appimage-extract`.

### Verification & Checksums

| File | Size | MD5 Hash | SHA-256 Checksum |
| :--- | :--- | :--- | :--- |
| `Silis-x86_64.AppImage` | 1.4 GB | `15a157058104490be3062bd5286a0d78` | `2bae74d3f6bf37b083834d466ac6bbf558c97e64fc5eadeba8b5ce1b6bf1751f` |
| `Silis-x86_64.AppImage.zsync` | 2.7 MB | `c7bb0a15a8cb4d923f4ce6f17e3451db` | `9bd76391ff61dd5a700f8c0ec4dd8034901517c0f33997beb2ab0a0bd4a5771c` |

---

## Quick Start (Python SDK)

Execute a complete end-to-end RTL-to-GDSII pipeline from Python:

```python
import silis

# 1. Initialize Pipeline with RTL source and target PDK (sky130A, sky130B, gf180mcuD, asap7, freepdk45)
pipe = silis.Pipeline("sram_soc_system", pdk="sky130A")
pipe.add_source("rtl/sram_soc_top.v")
pipe.add_source("rtl/alu.v")

# 2. Logic Synthesis & Technology Mapping (Yosys)
pipe.synth(top="sram_soc_top")

# 3. In-Memory Timing Constraints (IEEE 1497 SDC)
pipe.sdc.clock("clk", period=10.0, uncertainty=0.2) \
        .inputs(delay=2.0, port="rst_n") \
        .outputs(delay=1.5, port="data*")

# 4. Floorplan with Auto Macro Placer & Voltage Fences
pipe.spec_floorplan(
    die_area=[0, 0, 1400, 1400],
    core_margin=20.0,
    auto_macro_placer="peripheral",
    regions=[
        pipe.add_fence("u_alu", origin=(300, 700), density=0.50)
    ]
)

# 5. Standard Cell Placement, CTS & Routing
pipe.place()
pipe.cts()
pipe.route()

# 6. Physical Verification & Signoff (DRC/LVS/Timing)
report = pipe.signoff()
report.print_summary()

# 7. Final GDSII Stream-out & Inspection
pipe.gds()
silis.view_layout("results/temp.def", title="SRAM SoC Signoff Layout")
```

### SiliconCompiler Co-Processing Example

```python
import silis
import siliconcompiler as sc

# 1. Create a SiliconCompiler chip object
chip = sc.Chip("heartbeat")
chip.input("heartbeat.v")
chip.set("option", "pdk", "skywater130")

# 2. Handoff to Silis for interactive floorplanning & UPF power intent
pipe = silis.from_sc(chip)
pipe.spec_floorplan(die_area=[0, 0, 1000, 1000], core_margin=15.0)

# 3. Hand back to SiliconCompiler for downstream compilation
chip = silis.to_sc(pipe)
chip.run()
```

---

## Documentation Manual

The indexed engineering manual is located in [`silis/docs/`](docs/INDEX.md):

| Document | Topic | Description |
| :--- | :--- | :--- |
| **GUI User Manual** | [GUI_USER_MANUAL.md](docs/GUI_USER_MANUAL.md) | Comprehensive interactive IDE walkthrough with annotated dark mode screenshots |
| **Architecture Decision Records** | [ADR_0001](docs/architecture/ADR_0001_ZERO_GUI_SDK_DEVIANCE.md) | ADR-0001: Zero GUI-SDK Deviance and Strict Downstream Integrity |
| **Python SDK Reference** | [SILIS_PYTHON_SDK_MANUAL.md](docs/SILIS_PYTHON_SDK_MANUAL.md) | Complete SDK method reference, classes, and exceptions |
| **OpenROAD Flow Reference** | [OPENROAD_FLOW_REFERENCE.md](docs/OPENROAD_FLOW_REFERENCE.md) | Downstream OpenROAD command mapping and execution rules |
| **Floorplanning Master** | [05_advanced_floorplanning.md](docs/book/05_advanced_floorplanning.md) | Advanced slicing trees, halos, and channel corridors |

---

## Build and Installation Guide

### Prerequisites
- Linux (x86_64, Ubuntu 22.04+ or Debian 12 recommended)
- `python3` (>= 3.10), `python3-pip`, `cmake` (>= 3.16), `ninja` or `make`
- Qt6 Development Packages (`qt6-base-dev`, `qt6-webengine-dev`)
- EDA Toolchains in `$PATH`: `openroad`, `yosys`, `magic`, `netgen`

### Building Native Acceleration Modules
```bash
# Build native acceleration engines
cd silis/schematicviewer && mkdir -p build && cd build && cmake .. && make -j$(nproc) && cd ../../..
cd silis/clocktreeviewer && mkdir -p build && cd build && cmake .. && make -j$(nproc) && cd ../../..
cd silis/terminal        && mkdir -p build && cd build && cmake .. && make -j$(nproc) && cd ../../..
cd silis/editor          && mkdir -p build && cd build && cmake .. && make -j$(nproc) && cd ../../..
```

### Running the Environments
```bash
# Launch Graphical Desktop IDE
python3 silis/silis.py

# Launch Headless CLI Flow
python3 silis/cli_flow.py --project silis/projects/sram_soc_system --step all

# Run Headless UI State & Physical Verification Suite
QT_QPA_PLATFORM=offscreen SILIS_HEADLESS_TEST=1 python3 silis/tests/test_ui_state_verifier.py
```

---

## License & Attribution

Developed by **The Silis Foundation**. Licensed under the **GNU Affero General Public License v3.0 (AGPLv3)**. See [LICENSE](LICENSE) for details.
