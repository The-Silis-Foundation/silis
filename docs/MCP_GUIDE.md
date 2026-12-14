# Silis MCP Server & Remote AI Integration Guide

This guide documents the **Silis Live EDA MCP Server**, its local and remote HTTPS authentication flows, security sandbox, exposed tools, and troubleshooting workflows. Every CLI flag, HTTP endpoint, security rule, and tool schema below is verified against `silis/silis.py`, `silis/core/cli/main.py`, and `silis/core/mcp/` (`protocol.py`, `oauth.py`, `security.py`, `tunnel.py`, `registry.py`, `jobs.py`).

---

## 1. Overview & Architecture

Silis exposes a pure-Python **Streamable HTTP JSON-RPC 2.0 MCP Server** (`SilisMCPServer`, protocol version `2025-03-26`, supporting `2026-07-28`, `2025-03-26`, and `2024-11-05`) bound strictly to `127.0.0.1:<port>` alongside the live `SilisIDE` instance.

External AI clients connect through one of three transports:
1. **Local Streamable HTTP (`127.0.0.1:<port>/mcp`)**: Direct HTTP + SSE notifications for local desktop/IDE agents.
2. **Local Stdio Bridge (`silis --mcp-bridge URL`)**: Lightweight stdin/stdout JSON-RPC relay forwarding line-delimited requests to a running `silis -mcp` server for stdio-only CLI/IDE clients.
3. **Remote HTTPS Tunnel (`silis -mcp --tunnel` or `--public-url URL`)**: Exposes the local server over public HTTPS via **Tailscale Funnel** (or a custom HTTPS reverse proxy), gated by hardened **OAuth 2.1 + PKCE (S256)**, a single-use **8-character Pairing Code**, GNU AGPLv3 risk acknowledgement, and remote-only workspace/HDL/Tcl sandboxing.

### Connection Modes Quick Reference

| Mode | Command | Auth Mechanism | Typical Clients |
| :--- | :--- | :--- | :--- |
| **Local Streamable HTTP** | `silis -mcp [-p PORT] [--mcp-token TOKEN] [PROJECT]` | Optional Bearer token (`--mcp-token` / `SILIS_MCP_TOKEN`) or `--no-auth` | Local HTTP MCP clients, custom scripts |
| **Local Stdio Bridge** | `silis --mcp-bridge URL [--mcp-token TOKEN]` | Optional Bearer token forwarded in `Authorization` header | Cursor, Claude Code, Gemini CLI, VS Code (stdio config) |
| **Remote HTTPS Tunnel** | `silis -mcp --tunnel [-p PORT] [--headless] [--public-url URL] [--workspace-root DIR] [--allow-ai-host HOST]... [--allow-remote-tcl] [--accept-remote-risk]` | Mandatory OAuth 2.1 + PKCE + 8-char Pairing Code (`--no-auth` is forbidden) | ChatGPT, Claude, Gemini Connected Apps, Perplexity, web AI clients |

**Additional OAuth Client & Endpoint Management Flags:**
- `silis -mcp --create-client [--client-name NAME] [--redirect-uri URL]... [--allow-ai-host HOST]...` — Provision a static confidential OAuth 2.1 client (`client_id` + `client_secret`).
- `silis -mcp --list-clients` — List persisted paired/static remote OAuth 2.1 clients in `~/.silis/mcp_oauth_state.json`.
- `silis -mcp --revoke-clients` — Revoke all persisted remote OAuth 2.1 clients and delete `~/.silis/mcp_oauth_state.json`.
- `silis -mcp --tunnel --reroll` — Force-rotate the randomized `/mcp-<4hex>` endpoint path on startup (purging dynamic clients and minting a fresh pairing code).
- `--debug` — Enable verbose `[UI-TRACE]` diagnostics and Qt WebEngine logs.

---

## 2. Step-by-Step Connection Guides

### Mode A — Link-Only Connection (Dynamic Client Registration / RFC 7591 + PKCE)

Use this flow for DCR-capable clients that only ask for an **MCP Server URL** (such as ChatGPT or Claude):

1. **Start the remote tunnel:**
   ```bash
   silis -mcp --tunnel
   ```
   On first run, Silis prompts you to accept the Remote MCP Security & AGPLv3 Risk Notice by typing `I ACCEPT` (persisted in `~/.silis/remote_consent.json`; pass `--accept-remote-risk` to skip in non-interactive setups) and configures Tailscale Funnel automatically.
2. **Copy the full `Remote MCP URL` and `Pairing Code` printed at startup:**
   ```text
   Remote MCP URL : https://<node>.<tailnet>.ts.net/mcp-XXXX
   Pairing Code   : ABCD-2345 (expires in 10 min, single-use, 5-attempt lockout)
   ```
   > **Important:** Always paste the **full** `Remote MCP URL` including its `/mcp` or randomized `/mcp-XXXX` path suffix—never just the bare root domain (`https://<node>.<tailnet>.ts.net`).
3. **Authorize in the browser:**
   - The AI client discovers OAuth metadata, dynamically registers via `POST /oauth/register`, and opens `/oauth/authorize` in your browser.
   - Enter the 8-character **Pairing Code** (`ABCD-2345`), check the GNU AGPLv3 Sections 15 & 16 acknowledgement box, and click **Pair & Authorize**.
   - **Pairing Code Policy (`oauth.py`):** 10-minute TTL (`600s`), single-use, and 5-attempt failure lockout (`300s`, after which the pairing code automatically rotates).

---

### Mode B — Link + Pre-Provisioned Client ID & Client Secret (Static Confidential Client)

Use this flow for clients that require an **OAuth Client ID** and **Client Secret** upfront (such as **Gemini Connected Apps**) or when Dynamic Client Registration is not supported by the client.

1. **Provision a static confidential client once:**
   - **Recommended (dynamic provider callback paths):** Omit `--redirect-uri` so `allow_ai_hosts` defaults to `true`, permitting any `https://` redirect URI whose host is in `ALLOWED_AI_HOSTS` (plus any `--allow-ai-host`):
     ```bash
     silis -mcp --create-client --client-name "gemini-connected-app"
     ```
   - **Strict (pinned callback URI):** Pass one or more `--redirect-uri` flags to pin exact callback URLs:
     ```bash
     silis -mcp --create-client --client-name "custom-client" --redirect-uri "https://oauth-redirect.googleusercontent.com/r/..."
     ```
   - Save the printed `Client ID` (`silis_client_...`) and `Client Secret` (`silis_sec_...`). **The secret is printed only once**; only its SHA-256 hash is stored on disk (`~/.silis/mcp_oauth_state.json`, mode `0600`).
2. **Start the tunnel and connect:**
   ```bash
   silis -mcp --tunnel
   ```
   In your AI client's connector setup, enter **all three values together**:
   - **MCP Server URL:** Full `Remote MCP URL` including `/mcp` or `/mcp-XXXX`
   - **Client ID:** `silis_client_...`
   - **Client Secret:** `silis_sec_...`
   Then complete browser consent using the 8-character **Pairing Code**.

**Credential & Endpoint Management:**
- **Inspect clients:** `silis -mcp --list-clients`
- **Revoke all clients & tokens:** `silis -mcp --revoke-clients`
- **Interactive endpoint re-roll:** When running `silis -mcp --tunnel` in an interactive TTY, Silis displays:
  `Can't connect? Re-roll MCP server address & reset pairing? [y/N]:`
  Answering `y`/`yes` rotates the endpoint to `/mcp-<4hex>`, purges dynamic (non-static) clients and their tokens, preserves static clients, and mints a fresh pairing code. Answering `n` or pressing Enter exits the prompt cleanly.

---

### Mode C — Local Token / Bridge Connection (Zero OAuth)

For local CLI/IDE clients on the same machine (Cursor, Claude Code, Gemini CLI, VS Code):

- **Direct Local HTTP:**
  ```bash
  silis -mcp -p 8765 --mcp-token my-secret-token /path/to/project
  ```
  Point the client to `http://127.0.0.1:8765/mcp` with header `Authorization: Bearer my-secret-token` (or omit `--mcp-token` / pass `--no-auth` for unauthenticated loopback-only access).
- **Stdio Relay Bridge:**
  Configure your stdio-only MCP client to spawn:
  ```bash
  silis --mcp-bridge http://127.0.0.1:8765/mcp --mcp-token my-secret-token
  ```
  (`--mcp-bridge` automatically appends `/mcp` if omitted and relays line-delimited JSON-RPC over stdin/stdout with `Mcp-Session-Id` tracking.)

---

## 3. OAuth 2.1, Protocol Endpoints & Remote Security Model

### HTTP Endpoints Served (`protocol.py` & `oauth.py`)

| Endpoint | Methods | Purpose |
| :--- | :--- | :--- |
| `/.well-known/oauth-protected-resource` & `/.well-known/oauth-protected-resource<mcp_path>` | `GET`, `HEAD` | RFC 9728 Protected Resource Metadata (`resource`, `authorization_servers`, `bearer_methods_supported: ["header"]`) |
| `/.well-known/oauth-authorization-server` & `/.well-known/openid-configuration` | `GET`, `HEAD` | RFC 8414 Authorization Server Metadata (endpoints, `scopes_supported: ["mcp:tools"]`, `S256` PKCE) |
| `/oauth/register` | `POST` | RFC 7591 Dynamic Client Registration (`redirect_uris` max 16, validated against `ALLOWED_AI_HOSTS`) |
| `/oauth/authorize` | `GET`, `POST` | Browser pairing consent page + CSRF-protected form handler (`302` redirect with `code`, `iss`, `state`) |
| `/oauth/token` | `POST` | Authorization Code + PKCE (`S256`) exchange & Refresh Token grant (`access_token` TTL `86400s` / 24h, `refresh_token` TTL `2592000s` / 30d) |
| `/oauth/revoke` | `POST` | Revoke access or refresh token |
| `<mcp_path>` (`/mcp` or `/mcp-<4hex>`) | `POST`, `GET`, `HEAD`, `DELETE`, `OPTIONS` | Streamable HTTP JSON-RPC 2.0 (`POST`), SSE notification stream (`GET`), session termination (`DELETE`) |
| `/health` | `GET`, `HEAD` | Authenticated health check (`{"status": "ok", ...}`) |

### Token Endpoint Auth & Google Refresh Behavior (`oauth.py`)
- **Supported `token_endpoint_auth_methods`:**
  - `none` (public PKCE client)
  - `client_secret_post` (client credentials in POST body)
  - `client_secret_basic` (`Authorization: Basic ...` header)
  - `client_secret_any` (used by `--create-client` static clients; accepts either POST body or Basic header)
- **Google Refresh-Token Handling (`_is_google_redirect_client_locked`):** When refreshing a token for a client whose `redirect_uri` host is `oauth-redirect.googleusercontent.com`, `oauth-redirect-sandbox.googleusercontent.com`, or `oauth-redirect-test.googleusercontent.com`, Silis preserves the existing `refresh_token` and extends its 30-day expiry instead of rotating/invalidating it. Other clients receive a rotated refresh token.

### Built-In `ALLOWED_AI_HOSTS` (`security.py`)

Non-loopback `redirect_uri` and `Origin` headers must use `https://` and match one of the built-in hosts below (extendable via `--allow-ai-host HOST`):
- **OpenAI / ChatGPT:** `chatgpt.com` (requires non-empty `/connector/oauth/<id>` path without query/fragment), `chat.openai.com`, `platform.openai.com`
- **Anthropic / Claude:** `claude.ai`, `claude.com`
- **Google / Gemini:** `gemini.google.com`, `aistudio.google.com`, `oauth-redirect.googleusercontent.com`, `oauth-redirect-sandbox.googleusercontent.com`, `oauth-redirect-test.googleusercontent.com`
- **Perplexity:** `www.perplexity.ai`, `perplexity.ai`, `enterprise.perplexity.ai`
- **Mistral:** `chat.mistral.ai`, `console.mistral.ai`, `mistral.ai`
- **Cursor:** `www.cursor.com`, `cursor.com`
- **VS Code / Copilot:** `vscode.dev`, `insiders.vscode.dev`, `github.com`
- **Other AI Clients:** `grok.com`, `x.ai`, `chat.deepseek.com`, `windsurf.com`, `codeium.com`, `poe.com`, `www.typingmind.com`, `replit.com`
- **Loopback:** `localhost`, `127.0.0.1` (also `::1` in `LOOPBACK_HOSTS`)

### Remote-Only Security Guardrails (`remote_mode=True`)
All sandbox restrictions below activate **only** when `--tunnel` or `--public-url` is active:
- **Workspace Jail (`--workspace-root DIR`):** All file/project paths are resolved and confined under `--workspace-root` (default: `~/silis_projects`). `rtl(action='import_local')` and `execute_sdk_python` are disabled in remote mode.
- **Static Tcl Sandbox (`validate_remote_tcl`):** Blocks backticks (`` ` ``), shell pipes (`|`), `::env` / `$env(...)`, and dangerous commands (`exec`, `open`, `socket`, `load`, `unload`, `file`, `cd`, `pwd`, `glob`, `pid`, `exit`, `eval`, `uplevel`, `interp`, `auto_execok`) unless `--allow-remote-tcl` is passed.
- **Verilog/HDL Sandbox (`validate_remote_hdl`):** Blocks `$system`, `DPI`/`DPI-C` import/export directives, and absolute or parent-traversing (`..`) `` `include `` paths.
- **CLI Argument Sanitization (`sanitize_cli_args`, `sanitize_defines`):** Restricts plusargs/CLI tokens to `^[A-Za-z0-9_./:=+-]+$` and macro define keys to `^[A-Za-z_][A-Za-z0-9_]*$`.
- **Rate Limiting & Payload Caps:** `TokenBucketRateLimiter` enforces `1.0 req/s` (`60 req/min`, burst `20`) on authenticated remote requests (`429`). Maximum request payload is `16 MiB`; idle sessions expire after `7200s` (max `256` concurrent sessions).

---

## 4. Complete Tool Reference

`tools/list` exposes **10 canonical consolidated tools** (plus `execute_sdk_python` locally when `SILIS_MCP_ALLOW_EXEC=1` and `remote_mode=False`). Backward-compatible legacy tool names remain callable via `tools/call` but are hidden from `tools/list`.

### Summary Matrix

| Tool | Category | `action` Enum | Execution | Primary Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `pdk` | Environment | `list`, `sync`, `install`, `verify` | Sync | Manage Silicon PDKs via SSA |
| `project` | Lifecycle & Git | `list`, `create`, `open`, `register`, `checkpoint_save`, `checkpoint_restore`, `checkpoint_list`, `git_status`, `git_log`, `git_diff`, `git_restore`, `git_checkpoint` | Sync | Manage projects, DB checkpoints, and auto-maintained Git history |
| `workspace` | Jailed Files & AST | `tree`, `list`, `read`, `write`, `patch`, `move`, `search`, `stat`, `delete`, `read_ast`, `read_symbol` | Sync | Shell-free workspace file I/O and HDL AST queries |
| `rtl` | Design & Sim | `define_rtl`, `define_tb`, `import_local`, `lint`, `simulate`, `probe_waves`, `wave_signals`, `wave_sample`, `wave_find`, `wave_window`, `wave_assert` | Sync (`simulate` = Async) | Author RTL/TB, lint, simulate, and probe waveforms |
| `constraints` | Constraints | `define_sdc`, `write_upf`, `write_pin_config` | Sync | Author & validate SDC (IEEE 1497), UPF (IEEE 1801), and `pin_order.cfg` |
| `rtl_verify` | Verification | `lint`, `simulate`, `probe_waves`, `wave_signals`, `wave_sample`, `wave_find`, `wave_window`, `wave_assert` | Sync (`simulate` = Async) | Unified Verilator lint/sim and VCD/FST waveform debugger |
| `fps` | Floorplanning | `declare`, `inspect`, `emit_tcl`, `write_tcl`, `budget`, `auto_plan` | Sync | Declarative Floorplan Synthesis (`FullFlowConfig`), budgets, and Tcl |
| `flow` | PnR & Signoff | `run`, `wait`, `status`, `cancel`, `list_jobs`, `drc_verify` | Async (`run`) / Sync | Execute & monitor PnR/signoff/OpenRAM jobs and DRC verification |
| `debug` | Forensics & DEF | `scan_log`, `arch_audit`, `qor`, `netlist`, `decode_error`, `def_summary`, `def_check`, `def_pdn`, `def_placement`, `def_trace_electrons`, `def_verify_all`, `def_map`, `def_components` | Sync | Log scans, QoR metrics, netlist hierarchy, error decoding, `DefInspector` |
| `gui` | Live IDE | `focus`, `snapshot` | Sync | Focus IDE panes/layers/heatmaps or capture calibrated PNG snapshots |
| `execute_sdk_python`* | Local Escape Hatch | *(no `action`; takes `code`, `refresh_gui`)* | Sync | Direct Python execution against live `proj`/`fp`/`pipe`/`pnet` SDK objects |

*\*`execute_sdk_python` is only listed/enabled when `SILIS_MCP_ALLOW_EXEC=1` and `remote_mode=False`.*

---

### Tool Details

#### `pdk`
- **Actions:** `list` (`remote`), `sync`, `install` (`pdk_name`/`pdk`, `set_default`), `verify` (`pdk_name`/`pdk`, `shallow`).

#### `project`
- **Actions:**
  - `list`, `create` (`name`, `top`/`top_module`, `pdk`, `loc`/`location`, `scaffold_template`, `rtl`, `tb`, `sdc`, `macros`), `open` (`path`/`name`), `register` (`paths`).
  - `checkpoint_save` (`tag`), `checkpoint_restore` (`tag`), `checkpoint_list`.
  - `git_status`, `git_log` (`limit`, `path`), `git_diff` (`rev`, `rev2`, `path`, `max_lines`), `git_restore` (`rev`, `path`, `paths`), `git_checkpoint` (`label`/`tag`).

#### `workspace`
- **Actions:** `tree` (`max_depth`, `include_artifacts`), `list` (`subdir`, `glob`), `read` (`path`, `start_line`, `end_line`, `max_lines`, `with_line_numbers`), `write` (`path`, `content`, `overwrite`, `encoding`, `register`, `set_top`, `top_module`), `patch` (`path`, `old_text`/`new_text` or `edits`, `expected_sha256`, `replace_all`, `dry_run`), `move` (`src`, `dst`), `search` (`pattern`, `subdir`, `glob`, `regex`, `case_sensitive`, `context_lines`, `max_hits`), `stat` (`path`), `delete` (`path`), `read_ast` (`path`, `module`, `filter_kinds`, `format`: `tree|json`, `include_lines`, `include_ports`), `read_symbol` (`path`, `symbol`, `kind`: `any|module|function|task|always|instance|typedef|param|package|interface`).

#### `rtl`
- **Actions:**
  - `define_rtl` (`filename`, `content`, `subdir`, `language`: `auto|verilog|sv|vhdl`, `register`, `set_top`, `top_module`, `lint`, `lint_strict`, `auto_format`, `defines`, `include_dirs`, `overwrite`, `return_ast_summary`)
  - `define_tb` (`filename`, `content`, `subdir`, `language`, `register`, `lint`, `defines`, `check_dump`, `check_finish`, `overwrite`)
  - `import_local` (`kind`: `rtl|tb|sdc|upf|io_config|macro`, `paths`, `macro_name`, `lef`, `lib`, `gds` — disabled in `remote_mode`)
  - `lint`, `simulate`, `probe_waves`, `wave_signals`, `wave_sample`, `wave_find`, `wave_window`, `wave_assert` (delegated to `rtl_verify` handler).

#### `constraints`
- **Actions:**
  - `define_sdc`: `filename`, `content` or structured `clocks` (`name`, `port`/`pin`, `period_ns`/`period`, `waveform`, `uncertainty_ns`), `clock_port`, `period_ns`, `input_delay_ns`, `output_delay_ns`, `false_paths`, `max_fanout`, `max_transition`, `load_pf`, `clock_groups`, `validate_ports`, `set_primary`, `overwrite`.
  - `write_upf`: `filename`, `content` or structured `domains`, `supplies`, `psts`, `isolation`, `level_shifters`, `power_switches`, `validate_pdk`, `validate_instances`, `stage_into_flow`, `overwrite`.
  - `write_pin_config`: `filename`, `content` or `edges` (`#NORTH`/`#SOUTH`/`#EAST`/`#WEST`), `min_distance`, `bus_sort`, `pad_entries`, `validate_directives`, `validate_against_ports`, `stage_into_io`, `overwrite`.

#### `rtl_verify`
- **Actions:**
  - `lint` (`files`, `strict`, `defines`)
  - `simulate` (`top_tb`, `plusargs`, `timeout_sec`, `wait_seconds` default `60.0`, `trace`, `coverage`)
  - `probe_waves` (`vcd_path`/`wave_path`, `trigger`, `window_before`, `window_after`, `max_events`)
  - `wave_signals` (`wave_path`, `scope`, `pattern`, `max_signals`)
  - `wave_sample` (`wave_path`, `signals`, `at_time`, `times`, `radix`: `hex|bin|dec|signed`)
  - `wave_find` (`wave_path`, `signal`, `expr`, `edge`: `any|posedge|negedge|change`, `value`, `t_start`, `t_end`, `occurrence`: `first|last|all`, `limit`, `clock`, `context_signals`, `context_cycles`)
  - `wave_window` (`wave_path`, `signals`, `t_start`, `t_end`, `max_rows`, `changes_only`, `radix`)
  - `wave_assert` (`wave_path`, `checks` with `signal`, `expect`/`value`, and `at_time` or `after_edge`).

#### `fps`
- **Actions:**
  - `declare` (`section`: `all|floorplan|io|power|pdn|stages`, `spec`, `dry_run`)
  - `auto_plan` (`mode`: `auto|chip|block`, `target_util`, `apply`, `pad_ring_margin`)
  - `inspect` (`section`: `all|floorplan|io|power|pdn|stages`)
  - `emit_tcl` (`dry_run`)
  - `write_tcl` (`target`: `fp|place|cts|route|fill|dft`, `content`)
  - `budget` (`kind`: `density|core_budget|domain_util|fence_region|spatial`, plus `module_or_region`, `target_density`, `target_std_util`, `pad_margin`, `halo_um`, `die_area`, `area`, `aspect_ratio`, `num_pads`, `domain_name`, `box`, `name_or_box`, `modules`, `query`: `empty_cavities|macro_pins|channel_metrics|macro_affinity`, `min_w`, `min_h`, `inst_or_master`, `inst_a`, `inst_b`, `min_channel_gap`).

#### `flow` & Async Job Lifecycle
- **Actions:**
  - `run`: Executes `steps` from enum: `synthesis`, `synth`, `init`, `floorplan`, `fp`, `fps`, `tapcells`, `pdn`, `iopins`, `io_pins`, `pins`, `place`, `cts`, `clock`, `route`, `routing`, `gds`, `stream`, `fill`, `decap`, `density`, `signoff`, `pat`, `sta`, `drc`, `antenna`, `dft`, `atpg`, `scan`, `lvs`, `gls`, `sdf`, `tapeout`, `manifest`, `signoff_all`, `compile_openram`, `export_macro`.
    - Defaults: `async_mode` defaults to `False`; `wait_seconds` defaults to `12.0` (capped at `12.0s` when `remote_mode=True`; `0.0` if `async_mode=True`).
    - Optional parameters: `step_options`, `fill_masters`, `insert_decap` (default `True`), and OpenRAM parameters (`macro_name`, `word_size`, `num_words`, `write_size`, `num_rw_ports`, `num_r_ports`, `num_w_ports`).
  - `status`, `wait`, `cancel` (`job_id`, `tail_lines` default `30`, `timeout_s` default `30.0` local / capped at `20.0s` remote).
  - `list_jobs` (lists tracked jobs).
  - `drc_verify` (`stage`, `allow_unplaced`).
- **Async Job Lifecycle (`MCPJobManager`):**
  - Long-running stages (`synth`, `floorplan`, `place`, `cts`, `route`, `fill`, `gds`, `signoff`, `compile_openram`, `simulate`) acquire a **serialized flow lock** and a **per-project single-writer lock** (mutating `fps`, `constraints`, `rtl`, or `workspace` actions return `PROJECT_LOCKED` if a flow job is running on that project).
  - When `wait_seconds` elapses before completion, `flow(action='run')` returns `status: "running"` with a `job_id` (`job_<10hex>`). Poll via `flow(action='status'|'wait', job_id=...)` until `DONE`, `FAILED`, or `CANCELLED`.

#### `debug`
- **Actions:**
  - `scan_log` (`stage`: `all|auto|preview|lint|sim|synth|fps|floorplan|place|placed|cts|route|routed|fill|filled|drc|lvs|antenna|sta|gds`, `max_items`)
  - `arch_audit` (structural/area/macro architecture audit)
  - `qor` (`kind`: `timing_paths|congestion|ir_drop|drc_markers|io_ring|pdn|clock_tree|routing_layers|signoff_gate|signoff_summary`, `top_n`, `threshold`, `net`)
  - `netlist` (`depth`, `top_module`)
  - `decode_error` (`code_or_log_line`)
  - `DefInspector`: `def_summary`, `def_check`, `def_pdn`, `def_placement`, `def_trace_electrons`, `def_verify_all`, `def_map`, `def_components` (`stage`, `def_path`, `upf_path`, `halo_um`, `channel_tracks_um`, `pattern`, `macros_only`, `limit`, `max_items`, `width`, `height`).

#### `gui`
- **Actions:**
  - `focus`: `world` (`0` = Frontend, `1` = Backend), `tab`, `artifact_path`, `heatmap`, `search_instance`, `layer_visibility`.
  - `snapshot`: `view`, `heatmap`, `zoom_box` (`[x1, y1, x2, y2]` in µm), `overlays`, `max_width` — returns an inline PNG image + calibrated micron bounding-box metadata.

---

## 5. What the Working AI Agent Actually Sees

### Tool Discovery (`initialize` & `tools/list`)
At session start, `initialize` supplies the server's `instructions` outlining the canonical ASIC flow (`project` → `rtl` + `constraints` → `rtl_verify` → `flow` → `debug` → `fps` → PnR → signoff + `gui`), and `tools/list` delivers the 10 consolidated tool schemas with typed `action` enums. The agent never needs raw shell commands.

### Tool Responses & Artifacts
Every canonical tool returns a structured JSON envelope (`ok`, `tool`, `action`, `duration_s`, `data`, `warnings`, optional `error`, optional `gui_view`):
- **Code & Hierarchy:** `workspace(read/read_ast/read_symbol/search)` returns line-numbered slices, SHA-256 hashes, and parsed module/port/instance ASTs.
- **Waveforms:** `rtl_verify(wave_signals/wave_sample/wave_find/wave_window/wave_assert)` returns scoped signal lists, sampled bus values in `hex`/`bin`/`dec`/`signed`, edge timestamps, and assertion pass/fail tables.
- **QoR & Physical Layout:** `debug(qor/arch_audit/def_*)` returns timing slack, congestion/IR metrics, macro halo/channel checks, and ASCII/coordinate DEF maps.
- **Live Visuals:** `gui(snapshot)` returns a PNG viewport capture alongside micron coordinates so the agent can visually verify floorplans, placement, PDN, and heatmaps.
- **Async Jobs & Forensics:** `flow` returns `job_id`, `status`, elapsed time, `log_tail`, and `error_decoded` (automatically matched against `silis/docs/memory/eda_error_registry.json`).

### Visibility & Sandbox Boundaries
- **No arbitrary terminal/bash shell:** There is no shell execution tool.
- **Remote workspace jail:** In `--tunnel` / `--public-url` mode, path traversal outside `--workspace-root` raises a `PermissionError`, `rtl(import_local)` is blocked, and `execute_sdk_python` is disabled.
- **Sanitized credentials & inputs:** `client_secret_hash` is never returned in API responses; dangerous Tcl (`exec`, `open`, `file`, backticks, pipes, `$env`) and Verilog (`$system`, `DPI-C`, out-of-tree `` `include ``) are rejected statically in remote mode unless explicitly relaxed with `--allow-remote-tcl`.

### Typical End-to-End Agent Workflow
1. `project(action='open'|'create')` → 2. `workspace` / `rtl(define_rtl, define_tb)` → 3. `rtl_verify(lint, simulate, wave_assert)` → 4. `constraints(define_sdc, write_upf, write_pin_config)` → 5. `flow(run, steps=['synth'])` + `debug(scan_log, arch_audit)` → 6. `fps(auto_plan|declare)` → 7. `flow(run, steps=['fps','place','cts','route','fill','gds'])` + `flow(status|wait)` → 8. `flow(drc_verify)` + `debug(def_verify_all, qor)` + `gui(snapshot)`.

---

## 6. Troubleshooting Common MCP Connection Issues

| Symptom | Root Cause | Fix |
| :--- | :--- | :--- |
| `POST /oauth/token -> 200` followed by `GET / -> 404` | The client's **MCP Server URL** was entered as the bare root domain without the `/mcp` or `/mcp-XXXX` path suffix. | Re-enter the **full** `Remote MCP URL` printed by Silis (including `/mcp-XXXX`). |
| `HEAD /mcp-XXXX -> 401 (unauthorized: missing_bearer)` followed by `GET /.well-known/... -> 200` | Normal unauthenticated OAuth 2.1 resource-discovery probe sent by MCP clients before starting OAuth. | No action needed. Confirm that actual tool calls log `POST /mcp-XXXX -> 200`. |
| `400: redirect_uri host '...' is not in the allowed AI provider list` | The client uses an OAuth callback domain not in `ALLOWED_AI_HOSTS`. | Restart Silis with `--allow-ai-host <callback-host>` (and pass it to `--create-client` if provisioning a static client). |
| `400: redirect_uri mismatch` | A static client was created with pinned `--redirect-uri` values that don't match the client's dynamic callback URL. | Re-create the client **without** `--redirect-uri` (`silis -mcp --create-client --client-name "<name>"`) so `allow_ai_hosts: true` permits dynamic callback paths, or pin the exact URI. |
| Client pairs (`200` on `/oauth/token`) but `POST /mcp-XXXX` never fires (e.g., Gemini Connected Apps) | Per-tool permission prompts are blocking execution, or the session is inside a restricted scope (such as a Notebook-scoped chat). | Open the client's **Review permissions** panel and pre-approve tools (**Always allow**), and test in a standard chat session. |
| OAuth callback fails or stalls on `oauth-redirect.googleusercontent.com` / provider redirect | Browser privacy extensions, ad-blockers, or strict third-party cookie/redirect blocking interfering with the OAuth `302` handoff. | Temporarily disable strict tracker/cookie blockers for the Silis tunnel domain and the AI provider's redirect domain, or retry in a clean browser profile. |
