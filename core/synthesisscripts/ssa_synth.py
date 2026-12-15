"""SSA-backed synthesis & STA script builder shared by SilisIDE and HeadlessASICRunner."""
import glob
import os
import re
from typing import Any, Dict, List, Optional, Tuple


def _resolve_macro_libs(
    root: str,
    pdk_name: str,
    macros: List[str],
    pdk_paths: Dict[str, Any],
) -> List[str]:
    """Discovers Liberty files for declared macros via project, macrocache, and SSA PDK paths."""
    if not macros:
        return []
    home_dir = os.path.expanduser("~")
    search_dirs: List[str] = [
        os.path.join(root, "macros"),
        os.path.join(root, "source"),
        os.path.join(root, "rtl"),
        os.path.join(home_dir, ".silis", "macrocache", pdk_name),
        os.path.join(home_dir, ".silis", "macrocache"),
    ]
    pdk_root = pdk_paths.get("pdk_root") or ""
    if pdk_root and os.path.isdir(pdk_root):
        search_dirs.append(pdk_root)

    found: List[str] = []
    seen: set = set()
    for sdir in search_dirs:
        if not sdir or not os.path.isdir(sdir):
            continue
        for lib in sorted(glob.glob(os.path.join(sdir, "**", "*.lib"), recursive=True)):
            if lib in seen:
                continue
            bname = os.path.basename(lib).replace(".lib", "")
            if any(m in bname for m in macros):
                seen.add(lib)
                found.append(lib)
    return found


def _filter_dont_use_liberty(root: str, lib_path: str, pdk_name: str) -> str:
    """Marks physical-only low-power cells (lpflow_*) dont_use for ABC/dfflibmap when applicable."""
    if not lib_path or not os.path.isfile(lib_path):
        return lib_path
    if "sky130" not in pdk_name.lower():
        return lib_path
    try:
        cache_dir = os.path.join(root, ".silis_cache")
        os.makedirs(cache_dir, exist_ok=True)
        synth_cand = os.path.join(cache_dir, os.path.basename(lib_path).replace(".lib", ".synth.lib"))
        src_mtime = os.path.getmtime(lib_path)
        if not os.path.isfile(synth_cand) or os.path.getmtime(synth_cand) < src_mtime:
            with open(lib_path, "r", errors="ignore") as lf:
                lib_txt = lf.read()
            patched_lib = re.sub(
                r'(cell\s*\(\s*"?[^"\)]*lpflow_[^"\)]*"?\s*\)\s*\{)',
                r"\1\n        dont_use : true;",
                lib_txt,
            )
            tmp_lib = synth_cand + ".tmp"
            with open(tmp_lib, "w") as tf:
                tf.write(patched_lib)
            os.replace(tmp_lib, synth_cand)
        return synth_cand
    except Exception:
        return lib_path


def _select_mcmm_corners(
    active_pdk: Optional[Dict[str, Any]],
    pdk_paths: Dict[str, Any],
) -> Dict[str, str]:
    """Resolves valid multi-corner Liberty files from active_pdk / SSAForge without PDK hardcoding."""
    raw_corners: Dict[str, str] = {}
    if isinstance(active_pdk, dict) and isinstance(active_pdk.get("corners"), dict):
        raw_corners.update(active_pdk["corners"])
    for k, v in (pdk_paths.get("corners") or {}).items():
        raw_corners.setdefault(k, v)

    mcmm: Dict[str, str] = {}
    for k, path in raw_corners.items():
        if path and os.path.isfile(path):
            kl = k.lower()
            if kl in ("ss", "slow") or kl.startswith("ss_"):
                mcmm.setdefault("ss", path)
            elif kl in ("tt", "typ", "nom", "typical") or kl.startswith("tt_"):
                mcmm.setdefault("tt", path)
            elif kl in ("ff", "fast") or kl.startswith("ff_"):
                mcmm.setdefault("ff", path)
            else:
                mcmm.setdefault(k, path)
    return mcmm


def _extract_upf_keep_modules(root: str, upf_path: Optional[str] = None, macros: Optional[List[str]] = None) -> Tuple[bool, List[str]]:
    """Detect project UPF file and resolve UPF -elements instances to child RTL module names."""
    cand_upf = upf_path
    if not cand_upf or not os.path.isfile(cand_upf):
        proj_json = os.path.join(root, "silis.silisproj")
        if os.path.isfile(proj_json):
            try:
                import json
                with open(proj_json, "r", encoding="utf-8") as f:
                    pj = json.load(f)
                cand_upf = pj.get("upf_file") or ""
            except Exception:
                cand_upf = ""
    if not cand_upf or not os.path.isfile(cand_upf):
        upfs = sorted(glob.glob(os.path.join(root, "power", "*.upf")))
        cand_upf = upfs[0] if upfs else ""
    if not cand_upf or not os.path.isfile(cand_upf):
        return False, list(macros or [])

    inst_names = set()
    try:
        with open(cand_upf, "r", errors="ignore") as f:
            upf_txt = f.read()
        for m in re.finditer(r"-elements\s+\{([^}]+)\}", upf_txt):
            for tok in m.group(1).split():
                leaf = tok.split("/")[-1].strip()
                if leaf and leaf != "." and "*" not in leaf:
                    inst_names.add(leaf)
    except Exception:
        pass

    keep_mods = set(macros or [])
    if inst_names:
        try:
            from core.mcp.rtl_ast import parse_file_ast
            for vf in sorted(glob.glob(os.path.join(root, "rtl", "**", "*.v"), recursive=True) + glob.glob(os.path.join(root, "rtl", "**", "*.sv"), recursive=True)):
                try:
                    ast_i = parse_file_ast(vf, max_depth=2)
                    for nd in ast_i.get("nodes", []):
                        for c in nd.get("children", []):
                            if c.get("kind") == "instance" and c.get("name") in inst_names and c.get("master"):
                                keep_mods.add(str(c["master"]))
                except Exception:
                    pass
        except Exception:
            pass
    return True, sorted(keep_mods)


def build_ssa_synthesis_scripts(
    root: str,
    base: str,
    repo_root: str,
    pdk_name: str,
    active_pdk: Optional[Dict[str, Any]],
    read_cmd: str,
    macros: Optional[List[str]] = None,
    flatten: bool = False,
    preserve_hierarchy: bool = False,
    upf_file: Optional[str] = None,
) -> Tuple[str, str, str]:
    """
    Builds SSA-backed (ys_script, sta_tcl, abs_sdc) for Yosys + OpenSTA.
    Uses SSAForge for Liberty paths, corners, and default_clock_period_ns.
    """
    from pdkmanagers.pdk.manager import SSAForge

    canon_pdk = SSAForge.resolve_pdk_key(pdk_name) or pdk_name
    pdk_paths = SSAForge.get_pdk_paths(canon_pdk)
    typ_lib = (
        (active_pdk.get("lib") if isinstance(active_pdk, dict) else None)
        or pdk_paths.get("liberty")
        or ""
    )
    if not typ_lib or not os.path.isfile(typ_lib):
        _env_root = os.environ.get("PDK_ROOT", "")
        if _env_root:
            _alt_paths = SSAForge.get_pdk_paths(canon_pdk, pdk_base=_env_root)
            typ_lib = _alt_paths.get("liberty") or typ_lib
    if not typ_lib or not os.path.isfile(typ_lib):
        raise FileNotFoundError(
            f"Liberty (.lib) file not found for PDK '{canon_pdk}' (resolved='{typ_lib}'). "
            f"Install/sync the PDK via PDK Manager or 'silis -pdk install {canon_pdk}'."
        )
    v_net = os.path.join(root, "netlist", f"{base}_netlist.v")

    macro_lib_paths = _resolve_macro_libs(root, canon_pdk, list(macros or []), pdk_paths)
    macro_lib_cmds_yosys = "".join(
        f"read_liberty -lib {lib}\n        " for lib in macro_lib_paths if lib and os.path.isfile(lib)
    )

    latch_techmap_cmd = ""
    if "sky130" in canon_pdk.lower():
        for cand in (
            os.path.join(repo_root, "core", "techmap", "sky130_latches_map.v"),
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "techmap", "sky130_latches_map.v"),
        ):
            if os.path.isfile(cand):
                latch_techmap_cmd = f"techmap -map {cand}\n        "
                break

    has_upf, keep_mods = _extract_upf_keep_modules(root, upf_path=upf_file, macros=macros)
    keep_hier = bool(preserve_hierarchy or has_upf)
    synth_lib_path = _filter_dont_use_liberty(root, typ_lib, canon_pdk)
    keep_attr_cmds = "".join(f"setattr -set keep_hierarchy 1 {m}\n        " for m in keep_mods) if keep_hier else ""
    synth_cmd = f"synth -top {base}"
    flatten_cmd = "flatten\n        " if (flatten and not keep_hier) else "#flatten\n        "
    ys = f"""
        read_liberty -lib {typ_lib}
        {macro_lib_cmds_yosys}{read_cmd}
        {keep_attr_cmds}{synth_cmd}
        {latch_techmap_cmd}dfflibmap -liberty {synth_lib_path}
        abc -liberty {synth_lib_path}
        {flatten_cmd}tee -o {os.path.join(root, 'reports', 'area.rpt')} stat -liberty {typ_lib} -json
        write_verilog -noattr -noexpr -nodec {v_net}
        """

    # SDC resolution (respecting SSA default_clock_period_ns)
    sdc_files = glob.glob(os.path.join(root, "constr", "*.sdc")) + glob.glob(os.path.join(root, "source", "*.sdc"))
    abs_sdc = (
        sdc_files[0]
        if sdc_files
        else (
            os.path.join(root, "constr", f"{base}.sdc")
            if os.path.isdir(os.path.join(root, "constr"))
            else os.path.join(root, "source", f"{base}.sdc")
        )
    )
    if not os.path.isfile(abs_sdc):
        clk_port = "clk"
        try:
            from silis.core.sdk.sdc import extract_netlist_clock_ports
            if os.path.isfile(v_net):
                cand_clks = extract_netlist_clock_ports(v_net, base)
                if cand_clks:
                    clk_port = cand_clks[0]
        except Exception:
            pass
        period_ns = float(SSAForge.get(canon_pdk, "default_clock_period_ns", default=10.0) or 10.0)
        io_delay = period_ns * 0.2
        os.makedirs(os.path.dirname(abs_sdc), exist_ok=True)
        with open(abs_sdc, "w") as f_sdc:
            f_sdc.write(
                f"# Auto-generated SSA SDC constraint matching netlist clock port\n"
                f"create_clock -name {clk_port} -period {period_ns:.3f} [get_ports {{{clk_port}}}]\n"
                f"set_input_delay {io_delay:.3f} -clock [get_clocks {clk_port}] [all_inputs -no_clocks]\n"
                f"set_output_delay {io_delay:.3f} -clock [get_clocks {clk_port}] [all_outputs]\n"
            )

    mcmm_corners = _select_mcmm_corners(active_pdk, pdk_paths)
    macro_lib_cmds_sta = ""
    if len(mcmm_corners) > 1:
        sta_mcmm_defs = "catch { suppress_msg 1140 }\n"
        sta_mcmm_defs += f"define_corners {' '.join(mcmm_corners.keys())}\n"
        for c_name, c_lib in mcmm_corners.items():
            sta_mcmm_defs += f'read_liberty -corner {c_name} "{c_lib}"\n'
        for lib in dict.fromkeys(macro_lib_paths):
            for c_name in mcmm_corners.keys():
                macro_lib_cmds_sta += f'read_liberty -corner {c_name} "{lib}"\n'
        rpt_corner = "tt" if "tt" in mcmm_corners else list(mcmm_corners.keys())[0]
        pwr_cmd = f"report_power -corner {rpt_corner}"
        checks_cmd = (
            f"report_checks -path_delay max -fields {{slew cap input_pins nets fanout}} "
            f"-format full_clock_expanded -group_count 100 "
            f"-corner {rpt_corner} "
            f'> {os.path.join(root, "reports", "timing.rpt")}'
        )
    else:
        single_lib = next(iter(mcmm_corners.values()), typ_lib)
        sta_mcmm_defs = f'read_liberty "{single_lib}"\n'
        for lib in dict.fromkeys(macro_lib_paths):
            macro_lib_cmds_sta += f'read_liberty "{lib}"\n'
        pwr_cmd = "report_power"
        checks_cmd = (
            f"report_checks -path_delay max -fields {{slew cap input_pins nets fanout}} "
            f"-format full_clock_expanded -group_count 100 "
            f'> {os.path.join(root, "reports", "timing.rpt")}'
        )

    sta_tcl = f"""sta::set_thread_count [exec nproc]
{sta_mcmm_defs}
{macro_lib_cmds_sta}read_verilog {v_net}
link_design {base}
read_sdc "{abs_sdc}"
{checks_cmd}
{pwr_cmd} > {os.path.join(root, 'reports', 'power.rpt')}
exit
"""
    return ys, sta_tcl, abs_sdc


def build_sta_cmd(sta_bin: str, tcl_file: str = "sta.tcl") -> list:
    """Build non-interactive OpenSTA command flags so errors exit immediately instead of dropping to '%'."""
    return [sta_bin, "-no_init", "-exit", tcl_file]


def run_sta_subprocess(sta_bin: str, root: str, tcl_file: str = "sta.tcl", queue_obj=None, timeout_s: float = 120.0) -> None:
    """Run standalone OpenSTA non-interactively with -no_init -exit, stdin=DEVNULL, and bounded timeout."""
    import subprocess as _sp
    import threading as _th

    cmd = build_sta_cmd(sta_bin, tcl_file)
    p2 = _sp.Popen(
        cmd,
        cwd=root,
        stdin=_sp.DEVNULL,
        stdout=_sp.PIPE,
        stderr=_sp.STDOUT,
        text=True,
        bufsize=1,
    )
    timed_out = [False]

    def _on_timeout():
        timed_out[0] = True
        try:
            p2.kill()
        except Exception:
            pass

    timer = _th.Timer(float(timeout_s), _on_timeout)
    timer.daemon = True
    timer.start()
    err_lines = []
    try:
        if p2.stdout is not None:
            for line in iter(p2.stdout.readline, ""):
                s = line.strip()
                if s:
                    if queue_obj is not None:
                        queue_obj.put(("[STA]", s))
                    if s.startswith("Error:") or "Error:" in s or "[ERROR" in s:
                        err_lines.append(s)
        p2.wait()
    finally:
        timer.cancel()

    if timed_out[0]:
        detail = f": {err_lines[-1]}" if err_lines else ""
        raise TimeoutError(f"OpenSTA timed out after {timeout_s:.0f}s{detail}")
    if p2.returncode != 0 or err_lines:
        detail = "; ".join(err_lines[-3:]) if err_lines else f"exit code {p2.returncode}"
        raise RuntimeError(f"OpenSTA Failed ({detail})")
