"""Canonical $SILIS_HOME PDKSetupAgent: remote sync, SHA-256 verification, _store/ versioning, migrate & verify."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_REMOTE_REPO = "https://raw.githubusercontent.com/The-Silis-Foundation/silis-pdk-configs/main"


def get_silis_home() -> Path:
    return Path(os.environ.get("SILIS_HOME") or os.path.expanduser("~/.silis")).resolve()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class PDKSetupAgent:
    """Manages $SILIS_HOME/{config,ssa,pdks/_store,macrocache,ip,asics,reports}."""

    def __init__(self, silis_home: Optional[Path] = None, remote_repo: Optional[str] = None):
        self.home = Path(silis_home).resolve() if silis_home else get_silis_home()
        self.remote_repo = remote_repo or os.environ.get("SILIS_PDK_CONFIG_REPO") or DEFAULT_REMOTE_REPO
        self.config_dir = self.home / "config"
        self.ssa_dir = self.home / "ssa"
        self.pdks_dir = self.home / "pdks"
        self.store_dir = self.pdks_dir / "_store"
        self.macrocache_dir = self.home / "macrocache"
        self.ip_dir = self.home / "ip"
        self.asics_dir = self.home / "asics"
        self.reports_dir = self.home / "reports"
        self.state_path = self.config_dir / "state.json"
        self.settings_path = self.config_dir / "settings.json"

    def ensure_layout(self):
        for d in (self.config_dir, self.ssa_dir / "pdks", self.pdks_dir, self.store_dir, self.macrocache_dir, self.ip_dir, self.asics_dir, self.reports_dir):
            d.mkdir(parents=True, exist_ok=True)
        if not self.settings_path.is_file():
            self._atomic_write_json(self.settings_path, {"default_pdk": "sky130A", "remote_repo": self.remote_repo})
        if not self.state_path.is_file():
            self._atomic_write_json(self.state_path, {"pdks": {}})

    @staticmethod
    def _atomic_write_json(path: Path, data: Any):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)

    def _read_state(self) -> Dict[str, Any]:
        self.ensure_layout()
        return json.loads(self.state_path.read_text())

    def _write_state(self, state: Dict[str, Any]):
        self._atomic_write_json(self.state_path, state)

    def _fetch_remote_bytes(self, rel_path: str) -> bytes:
        local_root = Path(self.remote_repo)
        if local_root.is_dir():
            p = local_root / rel_path
            if not p.is_file():
                raise FileNotFoundError(f"Missing {p} in local config repo")
            return p.read_bytes()
        url = f"{self.remote_repo.rstrip('/')}/{rel_path.lstrip('/')}"
        with urllib.request.urlopen(url, timeout=30) as resp:
            return resp.read()

    def list_remote(self) -> Dict[str, Any]:
        cache_path = self.ssa_dir / "index_cache.json"
        try:
            raw = self._fetch_remote_bytes("index.json")
            data = json.loads(raw.decode("utf-8"))
            try:
                self._atomic_write_json(cache_path, data)
            except Exception:
                pass
            return data
        except Exception:
            if cache_path.is_file():
                return json.loads(cache_path.read_text())
            raise

    def sync(self) -> List[str]:
        self.ensure_layout()
        idx = self.list_remote()
        synced = []
        for pdk_id, meta in idx.get("pdks", {}).items():
            cfg_bytes = self._fetch_remote_bytes(meta["config"])
            if _sha256_bytes(cfg_bytes) != meta["config_sha256"]:
                raise ValueError(f"SHA-256 mismatch for {meta['config']}")
            dest_dir = self.ssa_dir / "pdks" / pdk_id
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / "config.json").write_bytes(cfg_bytes)
            if meta.get("fetch"):
                f_bytes = self._fetch_remote_bytes(meta["fetch"])
                if _sha256_bytes(f_bytes) != meta["fetch_sha256"]:
                    raise ValueError(f"SHA-256 mismatch for {meta['fetch']}")
                (dest_dir / "fetch.py").write_bytes(f_bytes)
            synced.append(pdk_id)
        (self.ssa_dir / "index.json").write_text(json.dumps(idx, indent=2))
        return synced

    def list_installed(self) -> Dict[str, Any]:
        return self._read_state().get("pdks", {})

    def _load_pdk_config(self, pdk_id: str) -> Dict[str, Any]:
        cpath = self.ssa_dir / "pdks" / pdk_id / "config.json"
        if not cpath.is_file():
            bundled = Path(__file__).resolve().parents[3] / "assets" / "ssa" / "pdks" / pdk_id / "config.json"
            if bundled.is_file():
                cpath = bundled
        if not cpath.is_file():
            raise FileNotFoundError(f"No config.json found for PDK '{pdk_id}'")
        return json.loads(cpath.read_text())

    def install(self, pdk_id: str, version: Optional[str] = None, set_default: bool = False) -> Dict[str, Any]:
        """Install a PDK using its contracted fetch.py from SILIS_PDK_CONFIG_REPO, synced ssa_dir, or legacy ~/pdk-configs."""
        import importlib.util
        env_repo = os.environ.get("SILIS_PDK_CONFIG_REPO", "").strip()
        cand_dirs: List[Path] = []
        if env_repo:
            cand_dirs.append(Path(env_repo) / "pdks" / pdk_id)
            if pdk_id.lower() != pdk_id:
                cand_dirs.append(Path(env_repo) / "pdks" / pdk_id.lower())
        cand_dirs.append(self.ssa_dir / "pdks" / pdk_id)
        if pdk_id.lower() != pdk_id:
            cand_dirs.append(self.ssa_dir / "pdks" / pdk_id.lower())
        cand_dirs.append(self.home / "pdk-configs" / "pdks" / pdk_id)
        if pdk_id.lower() != pdk_id:
            cand_dirs.append(self.home / "pdk-configs" / "pdks" / pdk_id.lower())

        fetch_py: Optional[Path] = None
        checked_paths: List[str] = []
        for cdir in cand_dirs:
            fp_cand = cdir / "fetch.py"
            checked_paths.append(str(fp_cand))
            if fp_cand.is_file():
                fetch_py = fp_cand
                break
        if fetch_py is None:
            raise FileNotFoundError(
                f"Missing fetch.py for {pdk_id}. Checked: {', '.join(checked_paths)}. "
                f"Run 'silis pdk sync' first."
            )

        cfg_cand = fetch_py.parent / "config.json"
        cfg = json.loads(cfg_cand.read_text()) if cfg_cand.is_file() else self._load_pdk_config(pdk_id)
        ver_name = version or cfg.get("default_version", "")
        ver_dict = cfg.get("versions", {}).get(ver_name, {})
        spec = importlib.util.spec_from_file_location(f"silis_fetch_{pdk_id}", str(fetch_py))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        dest = self.pdks_dir / "_downloads" / pdk_id / (ver_name or "default")
        dest.mkdir(parents=True, exist_ok=True)
        mod.fetch(dest, ver_dict, None)
        return self.install_from_path(pdk_id, str(dest), version_hash=ver_name or None, set_default=set_default)

    def install_from_path(self, pdk_id: str, src_path: str, version_hash: Optional[str] = None, set_default: bool = False) -> Dict[str, Any]:
        self.ensure_layout()
        src = Path(src_path).resolve()
        if not src.exists():
            raise FileNotFoundError(f"PDK source path not found: {src}")
        cfg = self._load_pdk_config(pdk_id)
        cfg_sha = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
        fp = hashlib.sha256(str(src).encode()).hexdigest()[:12]
        v_hash = version_hash or f"local:{fp}"
        v_dir = self.store_dir / pdk_id / v_hash
        v_dir.parent.mkdir(parents=True, exist_ok=True)
        if v_dir.is_symlink() or v_dir.exists():
            if v_dir.is_symlink():
                v_dir.unlink()
        if not v_dir.exists():
            os.symlink(str(src), str(v_dir))
        active_link = self.pdks_dir / pdk_id
        if active_link.is_symlink():
            active_link.unlink()
        if not active_link.exists():
            os.symlink(str(v_dir), str(active_link))
        state = self._read_state()
        p_entry = state["pdks"].setdefault(pdk_id, {"active_version": v_hash, "versions": {}})
        p_entry["active_version"] = v_hash
        p_entry["versions"][v_hash] = {
            "root": str(v_dir),
            "config_sha256": cfg_sha,
            "files_fingerprint": fp,
            "verified_at": int(time.time()),
        }
        self._write_state(state)
        if set_default:
            settings = json.loads(self.settings_path.read_text())
            settings["default_pdk"] = pdk_id
            self._atomic_write_json(self.settings_path, settings)
        return p_entry

    def use(self, pdk_id: str, version_hash: Optional[str] = None) -> str:
        state = self._read_state()
        p_entry = state["pdks"].get(pdk_id)
        if not p_entry:
            raise KeyError(f"PDK '{pdk_id}' is not installed")
        v_hash = version_hash or p_entry["active_version"]
        v_dir = self.store_dir / pdk_id / v_hash
        if not v_dir.exists():
            raise FileNotFoundError(f"Version '{v_hash}' not found in {v_dir}")
        active_link = self.pdks_dir / pdk_id
        if active_link.is_symlink():
            active_link.unlink()
        os.symlink(str(v_dir), str(active_link))
        p_entry["active_version"] = v_hash
        self._write_state(state)
        return str(active_link)

    def verify(self, pdk_id: str, deep: bool = True) -> Dict[str, Any]:
        cfg = self._load_pdk_config(pdk_id)
        active_root = self.pdks_dir / pdk_id
        if not active_root.exists():
            raise FileNotFoundError(f"PDK '{pdk_id}' is not installed at {active_root}")
        missing = []
        for req in cfg.get("verify", {}).get("required_files", []):
            resolved = req.replace("${PDK_ROOT}", str(active_root))
            if not Path(resolved).is_file():
                missing.append(resolved)
        if missing:
            raise FileNotFoundError(f"Missing required files for {pdk_id}: {missing}")
        res: Dict[str, Any] = {"pdk": pdk_id, "status": "VERIFIED", "root": str(active_root), "openroad_ok": False, "yosys_ok": False}
        if not deep:
            return res
        repo_root = Path(__file__).resolve().parents[4]
        or_bin = repo_root / "silis" / "third-party" / "bin" / "openroad"
        if not or_bin.is_file():
            or_bin = Path(shutil.which("openroad") or "openroad")
        yosys_bin = repo_root / "silis" / "third-party" / "bin" / "yosys"
        if not yosys_bin.is_file():
            yosys_bin = Path(shutil.which("yosys") or "yosys")
        tlef = cfg["paths"]["tech_lef"].replace("${PDK_ROOT}", str(active_root))
        sclef = cfg["paths"]["std_cell_lef"].replace("${PDK_ROOT}", str(active_root))
        def_corner = cfg.get("default_corner", "")
        lib_p = cfg.get("corners", {}).get(def_corner, {}).get("lib", "").replace("${PDK_ROOT}", str(active_root))
        extra_lefs_raw = cfg.get("paths", {}).get("extra_lefs", [])
        extra_lefs = []
        missing_extra = []
        silis_assets = str(repo_root / "silis" / "assets")
        for el in extra_lefs_raw:
            rel = el.replace("${PDK_ROOT}", str(active_root)).replace("${SILIS_ASSETS}", silis_assets)
            if Path(rel).is_file():
                extra_lefs.append(rel)
            else:
                missing_extra.append(rel)
        res["missing_extra_lefs"] = missing_extra
        res["missing_masters"] = []
        res["has_dff"] = False
        if missing_extra:
            res["status"] = "INCOMPLETE"
        with tempfile.TemporaryDirectory() as tmp:
            tcl_p = Path(tmp) / "verify.tcl"
            extra_cmds = "\n".join(f'read_lef "{x}"' for x in extra_lefs)
            tcl_p.write_text(
                f'read_lef "{tlef}"\nread_lef "{sclef}"\n{extra_cmds}\n'
                'set db [::ord::get_db]\nset tech [::ord::get_db_tech]\n'
                'puts "SILIS_DBU=[$tech getDbUnitsPerMicron]"\n'
                'set _sites {}; foreach _lib [$db getLibs] { foreach _s [$_lib getSites] { lappend _sites [$_s getName] } }\n'
                'puts "SILIS_SITES=[join $_sites ,]"\n'
                'set _lyrs {}; foreach _l [$tech getLayers] { lappend _lyrs [$_l getName] }\n'
                'puts "SILIS_LAYERS=[join $_lyrs ,]"\nexit 0\n'
            )
            p_or = subprocess.run([str(or_bin), "-exit", str(tcl_p)], capture_output=True, text=True, timeout=60)
            if p_or.returncode != 0:
                raise RuntimeError(f"OpenROAD verify failed for {pdk_id}:\n{p_or.stdout}\n{p_or.stderr}")
            res["openroad_ok"] = True
            for ln in p_or.stdout.splitlines():
                if ln.startswith("SILIS_DBU="):
                    res["dbu"] = int(ln.split("=", 1)[1].strip())
                elif ln.startswith("SILIS_SITES="):
                    sites = [s for s in ln.split("=", 1)[1].strip().split(",") if s]
                    res["site"] = sites[0] if sites else cfg.get("verify", {}).get("expected_site", "")
                elif ln.startswith("SILIS_LAYERS="):
                    all_l = set(ln.split("=", 1)[1].strip().split(","))
                    exp_l = [m["name"] for m in cfg.get("ssa", {}).get("metal_stack", [])] or cfg.get("verify", {}).get("expected_layers", [])
                    res["layers_verified"] = [l for l in exp_l if l in all_l]
            if lib_p and Path(lib_p).is_file():
                p_yo = subprocess.run([str(yosys_bin), "-q", "-p", f'read_liberty -lib "{lib_p}"'], capture_output=True, text=True, timeout=60)
                if p_yo.returncode != 0:
                    raise RuntimeError(f"Yosys verify failed for {pdk_id}:\n{p_yo.stdout}\n{p_yo.stderr}")
                res["yosys_ok"] = True
                res["has_dff"] = ("ff (" in Path(lib_p).read_text(errors="ignore") or "ff(" in Path(lib_p).read_text(errors="ignore"))
                if not res["has_dff"]:
                    res["status"] = "INCOMPLETE"
                    res["reason"] = "Liberty has no sequential ff() cells"
        return res

    def migrate(self, apply: bool = False) -> Dict[str, Any]:
        self.ensure_layout()
        plan = {"srams": [], "ips": [], "archived": []}
        if self.macrocache_dir.is_dir():
            for ns in list(self.macrocache_dir.iterdir()):
                if not ns.is_dir() or ns.name in ("sky130A", "sky130B", "gf180mcuD", "asap7"):
                    continue
                for item in list(ns.iterdir()):
                    if not item.is_dir():
                        continue
                    is_sram = "sram" in item.name.lower()
                    dest = (self.macrocache_dir / "sky130A" / "openram" / item.name) if is_sram else (self.ip_dir / "sky130A" / item.name)
                    if dest.exists():
                        arch = self.home / "_migrated_backup" / ns.name / item.name
                        plan["archived"].append((str(item), str(arch)))
                        if apply:
                            arch.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(item), str(arch))
                    else:
                        (plan["srams"] if is_sram else plan["ips"]).append((str(item), str(dest)))
                        if apply:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(item), str(dest))
        return plan
