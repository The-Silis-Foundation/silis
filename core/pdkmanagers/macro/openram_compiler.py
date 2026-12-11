"""
silis/core/pdkmanagers/macro/openram_compiler.py
Unified SDK/GUI/MCP wrapper around VLSIDA OpenRAM for compiling 6T-bitcell Sky130 SRAM macros.
"""

import json
import os
import shutil
import subprocess
from typing import Any, Callable, Dict, Optional

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_SILIS_ROOT = os.path.abspath(os.path.join(_THIS_DIR, "..", "..", ".."))
OPENRAM_DIR = os.path.join(_SILIS_ROOT, "third-party", "openram")
OPENRAM_COMPILER_SCRIPT = os.path.join(OPENRAM_DIR, "sram_compiler.py")
OPENRAM_HOME = os.path.join(OPENRAM_DIR, "compiler")
OPENRAM_TECH = os.path.join(OPENRAM_DIR, "technology")


def canonical_sram_name(
    word_size: int,
    num_words: int,
    write_size: int = 8,
    num_rw_ports: int = 1,
    num_r_ports: int = 0,
    num_w_ports: int = 0,
    tech_name: str = "sky130A",
) -> str:
    """Returns canonical OpenRAM macro identifier (e.g., sram_512byte_1rw_32x128_8)."""
    tech_family = tech_name[:-1].lower() if tech_name.lower() in ("sky130a", "sky130b") else tech_name
    cap_bytes = (int(word_size) * int(num_words)) // 8
    if cap_bytes >= 1024 and cap_bytes % 1024 == 0:
        cap_label = f"{cap_bytes // 1024}kbyte"
    else:
        cap_label = f"{cap_bytes}byte"
    if num_rw_ports == 1 and num_r_ports == 0 and num_w_ports == 0:
        ports = "1rw"
    elif num_rw_ports == 1 and num_r_ports == 1 and num_w_ports == 0:
        ports = "1rw1r"
    else:
        ports = f"{num_rw_ports}rw{num_r_ports}r{num_w_ports}w"
    return f"{tech_family}_sram_{cap_label}_{ports}_{word_size}x{num_words}_{write_size}"


class OpenRAMCompiler:
    """Executes VLSIDA OpenRAM to generate genuine 6T-bitcell GDS, LEF, Liberty, SPICE, and Verilog."""

    @staticmethod
    def _resolve_openram_paths() -> tuple:
        env_home = os.environ.get("OPENRAM_HOME")
        if env_home:
            home = os.path.abspath(env_home)
            parent = os.path.dirname(home)
            script = os.path.join(parent, "sram_compiler.py")
            tech = os.environ.get("OPENRAM_TECH") or os.path.join(parent, "technology")
            return script, home, tech
        return OPENRAM_COMPILER_SCRIPT, OPENRAM_HOME, OPENRAM_TECH

    @classmethod
    def is_available(cls) -> bool:
        script, home, _ = cls._resolve_openram_paths()
        return os.path.isfile(script) and os.path.isdir(home)

    @classmethod
    def _resolve_openram_tech(cls, tech_name: str, openram_tech_dir: str) -> str:
        if not os.path.isdir(openram_tech_dir):
            raise FileNotFoundError(
                f"OpenRAM technology directory not found at {openram_tech_dir} (set OPENRAM_HOME / OPENRAM_TECH)."
            )
        avail = [
            d for d in sorted(os.listdir(openram_tech_dir))
            if os.path.isdir(os.path.join(openram_tech_dir, d)) and d != "setup_scripts" and not d.startswith("_")
        ]
        if tech_name in avail:
            return tech_name
        low = tech_name.lower()
        matches = [d for d in avail if low.startswith(d.lower())]
        if matches:
            return max(matches, key=len)
        raise ValueError(
            f"OpenRAM does not support PDK/technology '{tech_name}' "
            f"(available in {openram_tech_dir}: {', '.join(avail)}). "
            f"Use a pre-built SRAM macro from the PDK or RTL register-array memory instead."
        )

    @classmethod
    def compile(
        cls,
        word_size: int = 32,
        num_words: int = 128,
        write_size: int = 8,
        num_rw_ports: int = 1,
        num_r_ports: int = 0,
        num_w_ports: int = 0,
        words_per_row: Optional[int] = 4,
        num_spare_rows: int = 1,
        num_spare_cols: int = 1,
        route_supplies: str = "ring",
        tech_name: str = "sky130A",
        pdk_root: Optional[str] = None,
        macro_name: Optional[str] = None,
        output_dir: Optional[str] = None,
        project_dir: Optional[str] = None,
        check_lvsdrc: bool = False,
        analytical_delay: bool = True,
        timeout_sec: int = 600,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        script_path, home_dir, tech_dir = cls._resolve_openram_paths()
        if not cls.is_available():
            raise FileNotFoundError(
                f"OpenRAM compiler not available (OPENRAM_HOME={home_dir}, script={script_path}). "
                f"Set OPENRAM_HOME to a valid OpenRAM compiler installation."
            )
        openram_tech = cls._resolve_openram_tech(tech_name, tech_dir)
        total_ports = int(num_rw_ports) + int(num_r_ports) + int(num_w_ports)
        if total_ports > 2 or total_ports < 1:
            raise ValueError(
                f"Sky130 OpenRAM 6T bitcell compiler supports 1..2 total ports (e.g. 1rw, 1rw1r, 1rw1w, 2rw); "
                f"got {num_rw_ports}rw+{num_r_ports}r+{num_w_ports}w={total_ports} ports. "
                f"To build a {num_r_ports}R/{num_w_ports}W memory, compile 1rw or 1rw1r bank macros via OpenRAM and compose multi-bank/LVT wrapper logic in RTL."
            )

        name = macro_name or canonical_sram_name(
            word_size=word_size,
            num_words=num_words,
            write_size=write_size,
            num_rw_ports=num_rw_ports,
            num_r_ports=num_r_ports,
            num_w_ports=num_w_ports,
            tech_name=tech_name,
        )
        _silis_home = os.environ.get("SILIS_HOME") or os.path.expanduser("~/.silis")
        _canon_pdk = "sky130A" if tech_name.lower() in ("sky130a", "sky130b") else tech_name
        _openram_dir = os.path.abspath(os.path.join(_silis_home, "macrocache", _canon_pdk, "openram", name))
        _legacy_dir = os.path.abspath(os.path.join(_silis_home, "macrocache", tech_name, name))
        if output_dir:
            cache_dir = os.path.abspath(output_dir)
        elif os.path.isfile(os.path.join(_openram_dir, f"{name}.lef")):
            cache_dir = _openram_dir
        elif os.path.isfile(os.path.join(_legacy_dir, f"{name}.lef")):
            cache_dir = _legacy_dir
        else:
            cache_dir = _openram_dir
        os.makedirs(cache_dir, exist_ok=True)
        out_slash = cache_dir.rstrip("/") + "/"

        _cached_lef = os.path.join(cache_dir, f"{name}.lef")
        _cached_v = os.path.join(cache_dir, f"{name}.v")
        _cached_lib = os.path.join(cache_dir, "lib", f"{name}__tt_025C_1v80.lib")
        _cached_gds = os.path.join(cache_dir, f"{name}.gds")
        if os.path.isfile(_cached_lef) and os.path.isfile(_cached_v) and os.path.isfile(_cached_lib):
            return {
                "macro_name": name,
                "cache_dir": cache_dir,
                "cache_hit": True,
                "lef": _cached_lef,
                "lib": _cached_lib,
                "gds": _cached_gds if os.path.isfile(_cached_gds) else None,
                "verilog": _cached_v,
            }

        resolved_pdk_root = os.path.expanduser(pdk_root or os.environ.get("PDK_ROOT") or "~/.silis/pdks")
        if not (
            os.path.isdir(os.path.join(resolved_pdk_root, tech_name))
            or os.path.isdir(os.path.join(resolved_pdk_root, openram_tech))
        ):
            raise FileNotFoundError(
                f"PDK '{tech_name}' directory not found under PDK_ROOT={resolved_pdk_root}"
            )

        cfg_lines = [
            f"word_size = {int(word_size)}",
            f"num_words = {int(num_words)}",
            f"write_size = {int(write_size)}",
            f"num_rw_ports = {int(num_rw_ports)}",
            f"num_r_ports = {int(num_r_ports)}",
            f"num_w_ports = {int(num_w_ports)}",
            f"num_spare_rows = {int(num_spare_rows)}",
            f"num_spare_cols = {int(num_spare_cols)}",
            f'tech_name = "{openram_tech}"',
            "use_nix = False",
            "nominal_corner_only = True",
            f"analytical_delay = {bool(analytical_delay)}",
            f"check_lvsdrc = {bool(check_lvsdrc)}",
            f'route_supplies = "{route_supplies}"',
            "uniquify = True",
            f'output_name = "{name}"',
            f'output_path = "{out_slash}"',
        ]
        if words_per_row:
            cfg_lines.insert(6, f"words_per_row = {int(words_per_row)}")

        cfg_path = os.path.join(cache_dir, f"{name}_openram_cfg.py")
        tmp_cfg = cfg_path + ".tmp"
        with open(tmp_cfg, "w", encoding="utf-8") as f:
            f.write("\n".join(cfg_lines) + "\n")
        os.replace(tmp_cfg, cfg_path)

        env = os.environ.copy()
        env["PDK_ROOT"] = resolved_pdk_root
        env["OPENRAM_HOME"] = home_dir
        env["OPENRAM_TECH"] = tech_dir

        proc = subprocess.Popen(
            ["python3", script_path, cfg_path],
            cwd=cache_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        log_lines = []
        if proc.stdout:
            for line in iter(proc.stdout.readline, ""):
                s = line.rstrip()
                log_lines.append(s)
                if progress_cb and s:
                    progress_cb(s)
        rc = proc.wait(timeout=timeout_sec)
        if rc != 0:
            tail = "\n".join(log_lines[-20:])
            raise RuntimeError(f"OpenRAM compilation failed (rc={rc}):\n{tail}")

        import glob as _glob
        lib_cands = [
            os.path.join(cache_dir, f"{name}.lib"),
            os.path.join(cache_dir, f"{name}_TT_1p8V_25C.lib"),
        ] + sorted(_glob.glob(os.path.join(cache_dir, f"{name}*.lib")))
        lib_path = next((p for p in lib_cands if os.path.isfile(p)), "")

        artifacts = {
            "macro_name": name,
            "cache_dir": cache_dir,
            "gds": os.path.join(cache_dir, f"{name}.gds"),
            "lef": os.path.join(cache_dir, f"{name}.lef"),
            "lib": lib_path,
            "spice": os.path.join(cache_dir, f"{name}.sp"),
            "lvs_spice": os.path.join(cache_dir, f"{name}.lvs.sp"),
            "verilog": os.path.join(cache_dir, f"{name}.v"),
            "config": cfg_path,
        }
        for key in ("gds", "lef", "lib", "verilog"):
            if not artifacts[key] or not os.path.isfile(artifacts[key]):
                raise FileNotFoundError(f"OpenRAM did not produce expected artifact {key}: {artifacts[key]}")

        # Mirror nominal Liberty into lib/<name>__tt_025C_1v80.lib for Silis macrocache discovery
        lib_dir = os.path.join(cache_dir, "lib")
        os.makedirs(lib_dir, exist_ok=True)
        shutil.copy2(artifacts["lib"], os.path.join(lib_dir, f"{name}__tt_025C_1v80.lib"))

        if project_dir and os.path.isdir(project_dir):
            cls._register_in_project(project_dir, artifacts)

        return artifacts

    @staticmethod
    def _register_in_project(project_dir: str, artifacts: Dict[str, Any]) -> None:
        name = artifacts["macro_name"]
        rtl_dir = os.path.join(project_dir, "rtl")
        os.makedirs(rtl_dir, exist_ok=True)
        dest_v = os.path.join(rtl_dir, f"{name}.v")
        dest_lef = os.path.join(rtl_dir, f"{name}.lef")
        dest_lib = os.path.join(rtl_dir, f"{name}.lib")
        dest_gds = os.path.join(rtl_dir, f"{name}.gds")
        shutil.copy2(artifacts["verilog"], dest_v)
        shutil.copy2(artifacts["lef"], dest_lef)
        shutil.copy2(artifacts["lib"], dest_lib)
        shutil.copy2(artifacts["gds"], dest_gds)

        proj_file = os.path.join(project_dir, "silis.silisproj")
        if os.path.isfile(proj_file):
            with open(proj_file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            macros = cfg.get("macros", [])
            if name not in macros:
                macros.append(name)
            cfg["macros"] = macros
            rtl_files = cfg.get("rtl_files", [])
            rel_v = os.path.relpath(dest_v, project_dir)
            if rel_v not in rtl_files and dest_v not in rtl_files:
                rtl_files.append(rel_v)
            cfg["rtl_files"] = rtl_files
            tmp = proj_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=4)
            os.replace(tmp, proj_file)
