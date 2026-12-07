"""
silis/core/sdk/project_git.py
Auto-maintained per-project Git repository for Silis ASIC workspaces.
Enforces strict parent-repo isolation (GIT_CEILING_DIRECTORIES), EDA .gitignore,
allowlisted subcommands, ref/label sanitization, and path jailing.
"""

import os
import re
import subprocess
from typing import Any, Dict, List, Optional

_ALLOWED_SUBCOMMANDS = frozenset({
    "init", "config", "status", "add", "commit",
    "log", "diff", "checkout", "tag", "rev-parse",
})

_RX_REV = re.compile(r"^[A-Za-z0-9._/~^-]+$")
_RX_LABEL = re.compile(r"^[A-Za-z0-9._-]+$")

_EDA_GITIGNORE = """# Silis EDA Auto-Generated .gitignore (Zero Heavy Binaries)
results/
reports/
netlist/
obj_dir/
build/
checkpoints/
__pycache__/
*.def
*.odb
*.gds
*.oas
*.vcd
*.fst
*.spef
*.sdf
*.log
*.rpt
*.o
*.cpp
.silis_flow_state.json
"""


def _validate_rev(rev: str) -> str:
    s = str(rev or "").strip()
    if not s or s.startswith("-") or ".." in s or not _RX_REV.match(s):
        raise ValueError(f"Invalid or unsafe git revision '{rev}'.")
    return s


def _validate_label(label: str) -> str:
    s = str(label or "").strip()
    if not s or s.startswith("-") or not _RX_LABEL.match(s):
        raise ValueError(f"Invalid or unsafe git tag label '{label}'.")
    return s


def _jail_relpath(root_dir: str, raw_path: str) -> str:
    root_real = os.path.realpath(root_dir)
    cand = raw_path if os.path.isabs(raw_path) else os.path.join(root_real, raw_path)
    cand_real = os.path.realpath(cand)
    if os.path.commonpath([root_real, cand_real]) != root_real:
        raise ValueError(f"Path jail violation: '{raw_path}' escapes project root.")
    rel = os.path.relpath(cand_real, root_real).replace("\\", "/")
    if rel == ".git" or rel.startswith(".git/"):
        raise ValueError("Access to .git internals is forbidden.")
    return rel


def _run_git(root_dir: str, args: List[str], check: bool = True, verify_repo: bool = True) -> subprocess.CompletedProcess:
    if not args or args[0] not in _ALLOWED_SUBCOMMANDS:
        raise ValueError(f"Disallowed git subcommand: {args[0] if args else '<empty>'}")
    root_real = os.path.realpath(root_dir)
    if verify_repo and not os.path.isdir(os.path.join(root_real, ".git")):
        raise RuntimeError(f"Project git repository not initialized at '{root_real}'.")
    env = dict(os.environ)
    env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(root_real)
    # Prevent interactive prompts or global config interference
    env["GIT_TERMINAL_PROMPT"] = "0"
    p = subprocess.run(
        ["git"] + args,
        cwd=root_real,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed (rc={p.returncode}): {(p.stderr or p.stdout).strip()}")
    return p


def _ensure_gitignore(root_real: str) -> None:
    gi_path = os.path.join(root_real, ".gitignore")
    required_lines = [ln.strip() for ln in _EDA_GITIGNORE.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    existing = ""
    if os.path.isfile(gi_path):
        try:
            with open(gi_path, "r", encoding="utf-8", errors="ignore") as f:
                existing = f.read()
        except OSError:
            existing = ""
    existing_set = {ln.strip() for ln in existing.splitlines() if ln.strip()}
    missing = [ln for ln in required_lines if ln not in existing_set]
    if not existing:
        content = _EDA_GITIGNORE
    elif missing:
        content = existing.rstrip() + "\n" + "\n".join(missing) + "\n"
    else:
        return
    tmp = gi_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, gi_path)


def ensure_project_repo(root_dir: str) -> Dict[str, Any]:
    """
    Initializes <root_dir>/.git if missing, writes strict EDA .gitignore,
    sets local user.name/email, and creates initial snapshot commit if empty.
    """
    root_real = os.path.realpath(root_dir)
    os.makedirs(root_real, exist_ok=True)
    git_dir = os.path.join(root_real, ".git")
    created = False
    if not os.path.isdir(git_dir):
        _run_git(root_real, ["init"], verify_repo=False)
        _run_git(root_real, ["config", "--local", "user.name", "Silis MCP"])
        _run_git(root_real, ["config", "--local", "user.email", "silis@local"])
        created = True
    else:
        # Ensure local identity is configured
        un = _run_git(root_real, ["config", "--local", "--get", "user.name"], check=False)
        if un.returncode != 0 or not un.stdout.strip():
            _run_git(root_real, ["config", "--local", "user.name", "Silis MCP"])
        ue = _run_git(root_real, ["config", "--local", "--get", "user.email"], check=False)
        if ue.returncode != 0 or not ue.stdout.strip():
            _run_git(root_real, ["config", "--local", "user.email", "silis@local"])

    _ensure_gitignore(root_real)

    # Check if repo has at least one commit
    head_chk = _run_git(root_real, ["rev-parse", "--verify", "HEAD"], check=False)
    initial_commit = None
    if head_chk.returncode != 0:
        _run_git(root_real, ["add", "-A"])
        st = _run_git(root_real, ["status", "--porcelain"], check=False)
        if st.stdout.strip():
            _run_git(root_real, ["commit", "-m", "silis(init): initial project snapshot"])
            initial_commit = _run_git(root_real, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip() or None

    return {"ok": True, "created": created, "initial_commit": initial_commit, "root_dir": root_real}


def commit_source_change(root_dir: str, paths: List[str], message: str) -> Dict[str, Any]:
    """
    Stages ONLY the specified jailed paths (skipping ignored/non-existent untracked paths)
    and commits with `message` if staged changes exist.
    """
    ensure_project_repo(root_dir)
    root_real = os.path.realpath(root_dir)
    rels: List[str] = []
    for p in paths or []:
        if not p:
            continue
        try:
            rel = _jail_relpath(root_real, str(p))
            if rel and rel != ".":
                rels.append(rel)
        except ValueError:
            continue

    rels = list(dict.fromkeys(rels))
    if not rels:
        return {"committed": False, "hash": None, "message": message, "files": []}

    # Stage each path individually (git add -A -- <path>), skipping ignored paths cleanly
    staged_rels: List[str] = []
    for rel in rels:
        # Check if ignored (git check-ignore isn't in allowlist, so git add -A handles it; ignore rc!=0 from ignored)
        p_add = _run_git(root_real, ["add", "-A", "--", rel], check=False)
        if p_add.returncode == 0:
            staged_rels.append(rel)

    # Check staged diff
    diff_chk = _run_git(root_real, ["diff", "--cached", "--name-only"], check=False)
    changed_files = [ln.strip() for ln in (diff_chk.stdout or "").splitlines() if ln.strip()]
    if not changed_files:
        return {"committed": False, "hash": None, "message": message, "files": []}

    msg = str(message or "mcp(workspace): update").strip()
    _run_git(root_real, ["commit", "-m", msg])
    commit_hash = _run_git(root_real, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip() or None
    return {"committed": True, "hash": commit_hash, "message": msg, "files": changed_files}


def tag_milestone(root_dir: str, stage: str) -> Dict[str, Any]:
    """Creates an auto-incrementing lightweight tag pass/<stage>-<N> at HEAD."""
    ensure_project_repo(root_dir)
    st = _validate_label((stage or "milestone").lower())
    head_chk = _run_git(root_dir, ["rev-parse", "--verify", "HEAD"], check=False)
    if head_chk.returncode != 0:
        return {"tagged": False, "tag": None, "reason": "No commits in repository yet."}
    p_tags = _run_git(root_dir, ["tag", "--list", f"pass/{st}-*"], check=False)
    max_n = 0
    for ln in (p_tags.stdout or "").splitlines():
        ln = ln.strip()
        m = re.match(rf"^pass/{re.escape(st)}-(\d+)$", ln)
        if m:
            max_n = max(max_n, int(m.group(1)))
    tag_name = f"pass/{st}-{max_n + 1}"
    _run_git(root_dir, ["tag", tag_name])
    return {"tagged": True, "tag": tag_name, "head": head_chk.stdout.strip()}


def git_status(root_dir: str) -> Dict[str, Any]:
    ensure_project_repo(root_dir)
    br = _run_git(root_dir, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip() or "main"
    head = _run_git(root_dir, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip() or None
    head_msg = ""
    if head:
        head_msg = _run_git(root_dir, ["log", "-1", "--pretty=%s"], check=False).stdout.strip()
    st = _run_git(root_dir, ["status", "--porcelain"], check=False)
    dirty: List[str] = []
    untracked: List[str] = []
    for ln in (st.stdout or "").splitlines():
        if len(ln) < 4:
            continue
        code = ln[:2]
        fpath = ln[3:].strip()
        if code == "??":
            untracked.append(fpath)
        else:
            dirty.append(fpath)
    tags_p = _run_git(root_dir, ["tag", "--sort=-creatordate"], check=False)
    recent_tags = [t.strip() for t in (tags_p.stdout or "").splitlines() if t.strip()][:10]
    return {
        "ok": True,
        "branch": br,
        "head": head,
        "head_message": head_msg,
        "dirty_files": dirty,
        "untracked_files": untracked,
        "recent_tags": recent_tags,
    }


def git_log(root_dir: str, limit: int = 15, path: Optional[str] = None) -> Dict[str, Any]:
    ensure_project_repo(root_dir)
    lim = max(1, min(50, int(limit or 15)))
    head_chk = _run_git(root_dir, ["rev-parse", "--verify", "HEAD"], check=False)
    if head_chk.returncode != 0:
        return {"ok": True, "commits": [], "count": 0}
    cmd = ["log", f"-n{lim}", "--date=iso-strict", "--pretty=format:%H%x1f%h%x1f%ad%x1f%D%x1f%s", "--name-only"]
    if path:
        rel = _jail_relpath(root_dir, path)
        cmd.extend(["--", rel])
    res = _run_git(root_dir, cmd, check=False)
    commits: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for ln in (res.stdout or "").splitlines():
        if "\x1f" in ln:
            if cur is not None:
                commits.append(cur)
            parts = ln.split("\x1f", 4)
            h_full, h_short, dt, refs_raw, msg = (parts + ["", "", "", "", ""])[:5]
            tags = []
            for tok in refs_raw.split(","):
                tok = tok.strip()
                if tok.startswith("tag: "):
                    tags.append(tok[5:].strip())
            cur = {
                "hash": h_full,
                "short_hash": h_short,
                "date": dt,
                "tags": tags,
                "message": msg,
                "files": [],
            }
        elif ln.strip() and cur is not None:
            cur["files"].append(ln.strip())
    if cur is not None:
        commits.append(cur)
    return {"ok": True, "commits": commits, "count": len(commits)}


def git_diff(
    root_dir: str,
    rev: Optional[str] = None,
    rev2: Optional[str] = None,
    path: Optional[str] = None,
    max_lines: int = 250,
) -> Dict[str, Any]:
    ensure_project_repo(root_dir)
    cap = max(10, min(1000, int(max_lines or 250)))
    cmd = ["diff"]
    if rev and rev2:
        r1 = _validate_rev(rev)
        r2 = _validate_rev(rev2)
        cmd.append(f"{r1}..{r2}")
    elif rev:
        r1 = _validate_rev(rev)
        cmd.append(r1)
    if path:
        rel = _jail_relpath(root_dir, path)
        cmd.extend(["--", rel])
    res = _run_git(root_dir, cmd, check=False)
    lines = (res.stdout or "").splitlines()
    truncated = len(lines) > cap
    return {
        "ok": True,
        "rev": rev,
        "rev2": rev2,
        "path": path,
        "truncated": truncated,
        "total_lines": len(lines),
        "diff": "\n".join(lines[:cap]),
    }


def git_restore(
    root_dir: str,
    rev: str,
    path: Optional[str] = None,
    paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Non-destructive restore: checks out `paths` / `path` (or all tracked files) from `rev`
    into working tree and creates a new forward commit.
    """
    ensure_project_repo(root_dir)
    r = _validate_rev(rev)
    short_rev = _run_git(root_dir, ["rev-parse", "--short", r]).stdout.strip()
    raw_targets: List[str] = []
    if paths:
        for p in paths:
            if p and str(p).strip():
                rel_p = _jail_relpath(root_dir, str(p).strip())
                if rel_p not in raw_targets:
                    raw_targets.append(rel_p)
    if path and str(path).strip():
        rel_single = _jail_relpath(root_dir, str(path).strip())
        if rel_single not in raw_targets:
            raw_targets.append(rel_single)

    if raw_targets:
        targets = raw_targets
        _run_git(root_dir, ["checkout", r, "--"] + targets)
        target_lbl = targets[0] if len(targets) == 1 else f"{len(targets)} paths ({', '.join(targets[:3])})"
    else:
        _run_git(root_dir, ["checkout", r, "--", "."])
        targets = ["."]
        target_lbl = "all tracked files"

    _run_git(root_dir, ["add", "-A", "--"] + targets)
    diff_chk = _run_git(root_dir, ["diff", "--cached", "--name-only"], check=False)
    changed = [ln.strip() for ln in (diff_chk.stdout or "").splitlines() if ln.strip()]
    commit_hash = None
    if changed:
        msg = f"mcp(project:git_restore): restored {target_lbl} from {short_rev}"
        _run_git(root_dir, ["commit", "-m", msg])
        commit_hash = _run_git(root_dir, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip() or None
    return {
        "ok": True,
        "restored_from": short_rev,
        "target": target_lbl,
        "restored_files": changed,
        "commit_hash": commit_hash,
    }


def git_checkpoint(root_dir: str, label: str) -> Dict[str, Any]:
    """Commits any pending tracked source edits and creates tag checkpoint/<label>."""
    ensure_project_repo(root_dir)
    lbl = _validate_label(label)
    _run_git(root_dir, ["add", "-A"])
    diff_chk = _run_git(root_dir, ["diff", "--cached", "--name-only"], check=False)
    changed = [ln.strip() for ln in (diff_chk.stdout or "").splitlines() if ln.strip()]
    if changed:
        _run_git(root_dir, ["commit", "-m", f"mcp(project:git_checkpoint): {lbl}"])
    tag_name = f"checkpoint/{lbl}"
    _run_git(root_dir, ["tag", tag_name])
    head = _run_git(root_dir, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip() or None
    return {
        "ok": True,
        "tag": tag_name,
        "head": head,
        "committed_files": changed,
    }
