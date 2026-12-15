"""Canonical $SILIS_HOME PDKSetupAgent: remote sync, SHA-256 verification, _store/ versioning, migrate & verify."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_REMOTE_REPO = "https://raw.githubusercontent.com/The-Silis-Foundation/silis-pdk-configs/main"
DEFAULT_VOLARE_REPO = "chipfoundry/volare"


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


class FetchHelpers:
    """Contracted stdlib-only helper toolkit passed to PDK fetch.py plugins."""

    def __init__(self, pdk_id: str = ""):
        self.pdk_id = pdk_id

    @staticmethod
    def _atomic_promote(staging_root: Path, dest_dir: Path) -> None:
        dest_dir = Path(dest_dir)
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        tmp_old = None
        if dest_dir.exists() or dest_dir.is_symlink():
            tmp_old = dest_dir.parent / f"._old_{dest_dir.name}_{os.getpid()}"
            if tmp_old.exists():
                shutil.rmtree(tmp_old, ignore_errors=True)
            os.replace(str(dest_dir), str(tmp_old))
        try:
            os.replace(str(staging_root), str(dest_dir))
        except Exception:
            if tmp_old and tmp_old.exists() and not dest_dir.exists():
                os.replace(str(tmp_old), str(dest_dir))
            raise
        finally:
            if tmp_old and tmp_old.exists():
                shutil.rmtree(tmp_old, ignore_errors=True)

    @staticmethod
    def _render_tui_progress(label: str, done_bytes: int, total_bytes: int, final: bool = False) -> None:
        mb_done = done_bytes / (1024 * 1024)
        is_tty = sys.stderr.isatty()
        if total_bytes > 0:
            pct = min(100, int(done_bytes * 100 / total_bytes))
            filled = int(pct * 24 / 100)
            bar = "#" * filled + "-" * (24 - filled)
            mb_tot = total_bytes / (1024 * 1024)
            msg = f"[PDK PULL] {label} [{bar}] {pct:3d}% ({mb_done:.1f}/{mb_tot:.1f} MB)"
        else:
            spin = "|/-\\"[int(done_bytes / 262144) % 4]
            msg = f"[PDK PULL] {label} [{spin}] {mb_done:.1f} MB"
        end = "\n" if (final or not is_tty) else "\r"
        sys.stderr.write(("\r\033[K" if is_tty else "") + msg + end)
        sys.stderr.flush()

    @staticmethod
    def _download_file(url: str, out_path: Path, expected_sha256: Optional[str] = None) -> None:
        last_err: Optional[Exception] = None
        label = out_path.name
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "silis-pdk-setup"})
                with urllib.request.urlopen(req, timeout=300) as resp, open(out_path, "wb") as fh:
                    total = int(resp.headers.get("Content-Length") or 0)
                    done = 0
                    last_step = -1
                    last_t = 0.0
                    while True:
                        chunk = resp.read(262144)
                        if not chunk:
                            break
                        fh.write(chunk)
                        done += len(chunk)
                        now = time.monotonic()
                        if sys.stderr.isatty():
                            if now - last_t >= 0.12 or (total > 0 and done >= total):
                                FetchHelpers._render_tui_progress(label, done, total, final=(total > 0 and done >= total))
                                last_t = now
                        else:
                            step = int(done * 5 / total) if total > 0 else int(done / (10 * 1024 * 1024))
                            if step > last_step:
                                FetchHelpers._render_tui_progress(label, done, total, final=False)
                                last_step = step
                    if total <= 0 or sys.stderr.isatty():
                        FetchHelpers._render_tui_progress(label, done, total, final=True)
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
        if last_err is not None:
            raise last_err
        if expected_sha256:
            want = expected_sha256.strip().lower().removeprefix("sha256:")
            got = _sha256_file(out_path).lower()
            if got != want:
                raise ValueError(f"SHA-256 mismatch for {url}: expected {want}, got {got}")

    @staticmethod
    def _extract_archive(archive_path: Path, stage_dir: Path) -> None:
        name_low = archive_path.name.lower()
        if name_low.endswith((".tar.zst", ".tzst")):
            zstd_bin = shutil.which("zstd") or shutil.which("unzstd")
            tar_bin = shutil.which("tar")
            if not tar_bin:
                raise RuntimeError("Missing 'tar' executable required to extract .tar.zst PDK archives.")
            if not zstd_bin:
                raise RuntimeError("Missing 'zstd' / 'unzstd' executable required to decompress Volare .tar.zst archives.")
            # Prefer `tar --zstd -xf` when GNU tar supports it, else pipe `zstd -dc | tar -xf -`
            proc = subprocess.run(
                [tar_bin, "--zstd", "-xf", str(archive_path), "-C", str(stage_dir)],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                p1 = subprocess.Popen([zstd_bin, "-dc", str(archive_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                p2 = subprocess.run([tar_bin, "-xf", "-", "-C", str(stage_dir)], stdin=p1.stdout, capture_output=True, text=True)
                p1.stdout.close()
                _, zerr = p1.communicate()
                if p1.returncode != 0 or p2.returncode != 0:
                    raise RuntimeError(f"Failed extracting {archive_path.name}: {zerr.decode(errors='ignore')} {p2.stderr}")
            return
        with tarfile.open(archive_path, "r:*") as tf:
            tf.extractall(stage_dir)

    @staticmethod
    def _find_volare_cmd() -> Optional[List[str]]:
        v_bin = shutil.which("volare")
        if v_bin:
            return [v_bin]
        import importlib.util as _iu
        if _iu.find_spec("volare") is not None:
            import sys
            return [sys.executable, "-m", "volare"]
        return None

    def _resolve_volare_assets(self, family: str, variant: str, commit: str, version: dict) -> List[Dict[str, str]]:
        if version.get("archives"):
            out = []
            for item in version["archives"]:
                if isinstance(item, str):
                    out.append({"url": item, "sha256": ""})
                else:
                    out.append({"url": item["url"], "sha256": str(item.get("sha256", "") or item.get("digest", ""))})
            return out
        if version.get("archive_url"):
            return [{"url": str(version["archive_url"]), "sha256": str(version.get("sha256", ""))}]

        volare_repo = str(version.get("volare_repo") or DEFAULT_VOLARE_REPO)
        tag = f"{family}-{commit}"
        api_url = f"https://api.github.com/repos/{volare_repo}/releases/tags/{tag}"
        req = urllib.request.Request(api_url, headers={"User-Agent": "silis-pdk-setup"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            rel = json.loads(resp.read().decode("utf-8"))
        assets = rel.get("assets") or []
        include_libs = set(version.get("volare_assets") or [])
        selected = []
        for a in assets:
            nm = str(a.get("name", ""))
            if not nm.endswith((".tar.zst", ".tzst", ".tar.xz", ".tar.gz", ".tgz")):
                continue
            if include_libs:
                stem = nm.split(".tar.")[0]
                if nm not in include_libs and stem not in include_libs:
                    continue
            selected.append({
                "name": nm,
                "url": str(a["browser_download_url"]),
                "sha256": str(a.get("digest") or ""),
            })
        if not selected:
            raise RuntimeError(f"No downloadable Volare assets found for {volare_repo} tag '{tag}'.")
        return selected

    def run_volare(self, dest_dir: Path, version: dict) -> dict:
        dest_dir = Path(dest_dir)
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        commit = str(version.get("commit", "") or "").strip()
        family = str(version.get("family", "") or "").strip()
        variant = str(version.get("variant", "") or self.pdk_id or family).strip()
        has_explicit_url = bool(version.get("archive_url") or version.get("archives"))
        if not has_explicit_url and not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
            raise ValueError(
                f"Invalid Volare commit '{commit}' for PDK '{variant}': expected a 7-40 hex git commit hash or explicit archive_url."
            )
        if not family:
            raise ValueError(f"Missing 'family' in version config for PDK '{variant}'.")

        stage_parent = Path(tempfile.mkdtemp(prefix=f"._volare_stage_{variant}_", dir=str(dest_dir.parent)))
        try:
            stage_content = stage_parent / "content"
            stage_content.mkdir(parents=True, exist_ok=True)
            v_cmd = self._find_volare_cmd() if not has_explicit_url else None
            if v_cmd:
                proc = subprocess.run(
                    v_cmd + ["enable", "--pdk-root", str(stage_content), "--pdk", family, commit],
                    capture_output=True,
                    text=True,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"volare enable failed ({proc.returncode}): {proc.stderr or proc.stdout}")
                cand = stage_content / variant
                if not cand.is_dir():
                    cand = stage_content / family
                promote_src = cand if cand.is_dir() else stage_content
            else:
                dl_dir = stage_parent / "downloads"
                dl_dir.mkdir(parents=True, exist_ok=True)
                assets = self._resolve_volare_assets(family, variant, commit, version)
                for idx, item in enumerate(assets):
                    fname = item.get("name") or Path(item["url"].split("?")[0]).name or f"asset_{idx}.tar.zst"
                    arc = dl_dir / fname
                    self._download_file(item["url"], arc, expected_sha256=item.get("sha256") or None)
                    self._extract_archive(arc, stage_content)
                cand = stage_content / variant
                fam_cands = [
                    d for d in sorted(stage_content.iterdir())
                    if d.is_dir() and d.name.lower().startswith(family.lower())
                    and ((d / "libs.ref").is_dir() or (d / "libs.tech").is_dir())
                ]
                if cand.is_dir():
                    promote_src = cand
                elif (stage_content / "volare" / variant).is_dir():
                    promote_src = stage_content / "volare" / variant
                elif fam_cands:
                    promote_src = fam_cands[0]
                else:
                    promote_src = stage_content
                other_cands = [d for d in fam_cands if d != promote_src]
                if other_cands:
                    merged_dir = stage_content.parent / "merged"
                    merged_dir.mkdir(parents=True, exist_ok=True)
                    for extra_dir in other_cands:
                        shutil.copytree(extra_dir, merged_dir, dirs_exist_ok=True)
                    # Copy target variant last so sibling trees (e.g. gf180mcuC) cannot overwrite variant-specific files.
                    shutil.copytree(promote_src, merged_dir, dirs_exist_ok=True)
                    promote_src = merged_dir

            self._atomic_promote(promote_src, dest_dir)
            return {"status": "ok", "method": "volare", "dest": str(dest_dir), "commit": commit}
        finally:
            shutil.rmtree(stage_parent, ignore_errors=True)

    def download_and_extract(self, dest_dir: Path, version: dict) -> dict:
        dest_dir = Path(dest_dir)
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        url = str(version.get("archive_url") or version.get("url") or "").strip()
        if not url:
            raise ValueError("download_and_extract requires 'archive_url' or 'url' in version metadata.")
        stage_parent = Path(tempfile.mkdtemp(prefix="._dl_stage_", dir=str(dest_dir.parent)))
        try:
            stage_content = stage_parent / "content"
            stage_content.mkdir(parents=True, exist_ok=True)
            arc = stage_parent / (Path(url.split("?")[0]).name or "archive.tar.gz")
            self._download_file(url, arc, expected_sha256=version.get("sha256") or None)
            self._extract_archive(arc, stage_content)
            entries = [p for p in stage_content.iterdir()]
            promote_src = entries[0] if len(entries) == 1 and entries[0].is_dir() and not (stage_content / "libs.ref").exists() else stage_content
            self._atomic_promote(promote_src, dest_dir)
            return {"status": "ok", "method": "archive", "dest": str(dest_dir)}
        finally:
            shutil.rmtree(stage_parent, ignore_errors=True)

    def run_git_sparse(self, dest_dir: Path, version: dict) -> dict:
        dest_dir = Path(dest_dir)
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        repo = str(version.get("repo") or "").strip()
        commit = str(version.get("commit") or version.get("ref") or "HEAD").strip()
        if not repo:
            raise ValueError("run_git_sparse requires 'repo' in version metadata.")
        stage_parent = Path(tempfile.mkdtemp(prefix="._git_stage_", dir=str(dest_dir.parent)))
        try:
            checkout_dir = stage_parent / "repo"
            paths = [str(p) for p in (version.get("paths") or [])]
            cmd = ["git", "clone", "--depth", "1", "--filter=blob:none"]
            if paths:
                cmd.append("--sparse")
            cmd.extend([repo, str(checkout_dir)])
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            if commit and commit != "HEAD":
                subprocess.run(["git", "-C", str(checkout_dir), "fetch", "--depth", "1", "origin", commit], check=True, capture_output=True, text=True)
                subprocess.run(["git", "-C", str(checkout_dir), "checkout", commit], check=True, capture_output=True, text=True)
            if paths:
                subprocess.run(["git", "-C", str(checkout_dir), "sparse-checkout", "set"] + paths, check=True, capture_output=True, text=True)
            self._atomic_promote(checkout_dir, dest_dir)
            return {"status": "ok", "method": "git_sparse", "dest": str(dest_dir), "commit": commit}
        finally:
            shutil.rmtree(stage_parent, ignore_errors=True)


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
            if meta.get("agent_context"):
                ctx_bytes = self._fetch_remote_bytes(meta["agent_context"])
                exp_ctx_sha = meta.get("agent_context_sha256")
                if exp_ctx_sha and _sha256_bytes(ctx_bytes) != exp_ctx_sha:
                    raise ValueError(f"SHA-256 mismatch for {meta['agent_context']}")
                (dest_dir / "agent_context.md").write_bytes(ctx_bytes)
            synced.append(pdk_id)
        (self.ssa_dir / "index.json").write_text(json.dumps(idx, indent=2))
        return synced

    def list_installed(self) -> Dict[str, Any]:
        return self._read_state().get("pdks", {})

    def get_pdk_lock(self, pdk_id: str) -> Optional[Dict[str, Any]]:
        """Returns pinned lock metadata for an installed PDK from state.json, or None if unrecorded."""
        if not pdk_id:
            return None
        installed = self.list_installed()
        matched_id = pdk_id if pdk_id in installed else next(
            (k for k in installed if k.lower() == str(pdk_id).lower()), None
        )
        if not matched_id:
            return None
        entry = installed.get(matched_id) or {}
        active_ver = entry.get("active_version")
        if not active_ver:
            return None
        vinfo = (entry.get("versions") or {}).get(active_ver) or {}
        return {
            "pdk": matched_id,
            "active_version": active_ver,
            "config_sha256": vinfo.get("config_sha256", ""),
            "files_fingerprint": vinfo.get("files_fingerprint", ""),
        }

    def check_pdk_lock(
        self, pdk_lock: Optional[Dict[str, Any]], pdk_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Compares a saved pdk_lock dict against currently installed PDK state in state.json."""
        if not pdk_lock or not isinstance(pdk_lock, dict):
            actual = self.get_pdk_lock(pdk_id) if pdk_id else None
            return {
                "ok": True,
                "status": "UNPINNED",
                "expected": None,
                "actual": actual,
                "message": "Project has no pinned pdk_lock (legacy/unpinned).",
            }
        target_pdk = pdk_lock.get("pdk") or pdk_id or ""
        actual = self.get_pdk_lock(target_pdk) if target_pdk else None
        if actual is None:
            return {
                "ok": False,
                "status": "MISSING",
                "expected": pdk_lock,
                "actual": None,
                "message": f"Pinned PDK '{target_pdk}' (version {pdk_lock.get('active_version')}) is not installed.",
            }
        mismatches = []
        for field in ("active_version", "config_sha256", "files_fingerprint"):
            exp_val = pdk_lock.get(field)
            act_val = actual.get(field)
            if exp_val and act_val != exp_val:
                mismatches.append(f"{field}: expected {exp_val}, got {act_val}")
        if mismatches:
            return {
                "ok": False,
                "status": "DRIFT",
                "expected": pdk_lock,
                "actual": actual,
                "message": f"PDK '{target_pdk}' drift detected ({'; '.join(mismatches)}).",
            }
        return {
            "ok": True,
            "status": "MATCH",
            "expected": pdk_lock,
            "actual": actual,
            "message": f"PDK '{target_pdk}' matches pinned lock ({actual.get('active_version')}).",
        }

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
        sys.stderr.write(f"[PDK] Pulling '{pdk_id}' (version={ver_name or 'default'})...\n")
        sys.stderr.flush()
        helpers = FetchHelpers(pdk_id=pdk_id)
        mod.fetch(dest, ver_dict, helpers)
        res = self.install_from_path(pdk_id, str(dest), version_hash=ver_name or None, set_default=set_default)
        sys.stderr.write(f"[PDK] Installed '{pdk_id}' -> {self.pdks_dir / pdk_id}\n")
        sys.stderr.flush()
        return res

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
        if v_dir.is_symlink():
            v_dir.unlink()
        if not v_dir.exists():
            # Never symlink to ephemeral /tmp/.mount_* AppImage FUSE mounts (breaks after exit)
            if str(src).startswith("/tmp/.mount_") or "/.mount_" in str(src):
                shutil.copytree(str(src), str(v_dir), symlinks=True)
            else:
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
        silis_root = Path(__file__).resolve().parents[3]
        repo_root = silis_root.parent
        appdir = Path(os.environ["APPDIR"]) if os.environ.get("APPDIR") else None

        def _resolve_cad_bin(name: str) -> Path:
            cands = []
            if appdir is not None:
                cands.append(appdir / "third-party" / "bin" / name)
            cands.extend([
                silis_root / "third-party" / "bin" / name,
                repo_root / "silis" / "third-party" / "bin" / name,
                repo_root / "third-party" / "bin" / name,
                self.home / "bin" / name,
            ])
            for cand in cands:
                if cand.is_file():
                    return cand
            found = shutil.which(name)
            return Path(found) if found else Path(name)

        or_bin = _resolve_cad_bin("openroad")
        yosys_bin = _resolve_cad_bin("yosys")
        tlef = cfg["paths"]["tech_lef"].replace("${PDK_ROOT}", str(active_root))
        sclef = cfg["paths"]["std_cell_lef"].replace("${PDK_ROOT}", str(active_root))
        def_corner = cfg.get("default_corner", "")
        lib_p = cfg.get("corners", {}).get(def_corner, {}).get("lib", "").replace("${PDK_ROOT}", str(active_root))
        extra_lefs_raw = cfg.get("paths", {}).get("extra_lefs", [])
        extra_lefs = []
        missing_extra = []
        assets_cand = (appdir / "assets") if (appdir and (appdir / "assets").is_dir()) else (silis_root / "assets")
        silis_assets = str(assets_cand)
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
                yo_cmd = [str(yosys_bin), "-q", "-p", f'read_liberty -lib "{lib_p}"']
                p_yo = subprocess.run(yo_cmd, capture_output=True, text=True, timeout=60)
                if p_yo.returncode != 0:
                    out_txt = (p_yo.stdout or "").strip()
                    err_txt = (p_yo.stderr or "").strip()
                    if not out_txt and not err_txt:
                        p_yo_diag = subprocess.run(
                            [str(yosys_bin), "-p", f'read_liberty -lib "{lib_p}"'],
                            capture_output=True, text=True, timeout=60,
                        )
                        out_txt = (p_yo_diag.stdout or "").strip()
                        err_txt = (p_yo_diag.stderr or "").strip()
                    raise RuntimeError(
                        f"Yosys verify failed for {pdk_id} (rc={p_yo.returncode}, cmd={yo_cmd}):\n"
                        f"{out_txt}\n{err_txt}".strip()
                    )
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
