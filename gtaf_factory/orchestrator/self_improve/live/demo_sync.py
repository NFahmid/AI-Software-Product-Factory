"""Apply a workflow's change to a demo copy, restore it, and start/stop its app.

STANDALONE: standard library only, no factory imports. The factory runs it with this Python on
this machine, or ships it to a server as ``ssh host python3 - <command> ...`` (the script on stdin),
so a local demo copy and a remote one follow exactly the same steps. Every command prints one JSON
object on stdout.

Commands
  apply    --repo R --state S --base B --head H   copy B..H into the working tree of R
  restore  --state S                              put back every touched file, verify by hash
  recover  --state S                              restore if a previous run left a manifest
  status   --state S                              whether a manifest (an unrestored change) exists
  start    --cwd D --log L --pidfile P [--env K=V ...] -- argv...   start detached (own group)
  stop     --pidfile P                            stop that process group (TERM, then KILL)
  http     --url U [--timeout T]                  HTTP status of U (null when unreachable)
  tail     --log L [--chars N]                    the end of a log file
  lock     --state S --owner O [--stale-after N]  take the demo copy's lock (atomic mkdir)
  unlock   --state S --owner O                    release it (only by its owner)

The manifest is written BEFORE any file of the demo copy changes, so a crash at any point leaves
enough to restore. Backups and the manifest live in the state folder, never inside the copy.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MANIFEST = "manifest.json"
BACKUP = "backup"
LOCK = "lock"
DEPENDENCY_MANIFEST_NAMES = {
    "package.json",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lockb",
    "pubspec.yaml",
    "pubspec.lock",
    "requirements.txt",
    "pyproject.toml",
    "poetry.lock",
    "Pipfile.lock",
    "uv.lock",
    "go.mod",
    "go.sum",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "pom.xml",
    "Gemfile.lock",
    "composer.lock",
}


def _out(payload: dict) -> int:
    sys.stdout.write(json.dumps(payload) + "\n")
    return 0 if payload.get("ok", True) else 1


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_rel(raw: str) -> str:
    rel = raw.strip().replace("\\", "/")
    if rel.startswith('"') and rel.endswith('"'):
        rel = rel[1:-1]
    parts = rel.split("/")
    if not rel or rel.startswith("/") or ".." in parts or parts[0] == ".git":
        raise ValueError(f"unsafe path in diff: {raw!r}")
    return rel


def _git(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            proc.stderr.decode("utf-8", "replace").strip() or f"git {args[0]} failed"
        )
    return proc.stdout


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ----- apply / restore -----------------------------------------------------------------------


def cmd_apply(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    state = Path(args.state).resolve()
    if (state / MANIFEST).exists():
        return _out({"ok": False, "error": "an earlier change is still applied; run recover"})
    if not (repo / ".git").exists():
        return _out({"ok": False, "error": f"{repo} is not a git working copy"})
    for sha in (args.base, args.head):
        if subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True
        ).returncode:
            return _out({"ok": False, "error": f"commit {sha[:12]} is not in the demo copy"})
    raw = _git(repo, "diff", "--name-status", "--no-renames", "-z", args.base, args.head)
    fields = [f for f in raw.decode("utf-8", "surrogateescape").split("\0") if f]
    changes: list[tuple[str, str]] = []
    for i in range(0, len(fields) - 1, 2):
        changes.append((fields[i][:1], _safe_rel(fields[i + 1])))

    state.mkdir(parents=True, exist_ok=True)
    backup = state / BACKUP
    if backup.exists():
        shutil.rmtree(backup)
    backup.mkdir()
    touched: dict[str, dict] = {}
    for _status, rel in changes:
        dest = repo / rel
        if dest.is_symlink():
            return _out({"ok": False, "error": f"refusing to write through a symlink: {rel}"})
        entry: dict = {"existed": dest.is_file()}
        if entry["existed"]:
            entry["sha"] = _sha(dest)
            entry["mode"] = dest.stat().st_mode & 0o7777
            target = backup / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, target)
        touched[rel] = entry
    created_dirs: list[str] = []
    for _status, rel in changes:
        parent = (repo / rel).parent
        missing = []
        while not parent.exists() and parent != repo:
            missing.append(parent)
            parent = parent.parent
        created_dirs.extend(str(p.relative_to(repo)) for p in missing)
    manifest = {
        "repo": str(repo),
        "base": args.base,
        "head": args.head,
        "touched": touched,
        "created_dirs": sorted(set(created_dirs), key=lambda p: -p.count("/")),
        "applied_at": time.time(),
    }
    _write_json_atomic(state / MANIFEST, manifest)  # before the first write to the copy

    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    for status, rel in changes:
        dest = repo / rel
        if status == "D":
            if dest.is_file():
                dest.unlink()
            deleted.append(rel)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_git(repo, "show", f"{args.head}:{rel}"))
        (added if status == "A" else modified).append(rel)
    deps = sorted(rel for _s, rel in changes if rel.rsplit("/", 1)[-1] in DEPENDENCY_MANIFEST_NAMES)
    return _out(
        {"ok": True, "added": added, "modified": modified, "deleted": deleted, "dependencies": deps}
    )


def _restore(state: Path) -> dict:
    manifest_path = state / MANIFEST
    if not manifest_path.exists():
        return {"ok": True, "restored": False, "restored_cleanly": True, "mismatches": []}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    repo = Path(manifest["repo"])
    backup = state / BACKUP
    mismatches: list[str] = []
    for rel, entry in manifest["touched"].items():
        dest = repo / rel
        if entry.get("existed"):
            source = backup / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink() or dest.is_dir():
                mismatches.append(f"{rel}: replaced by a link or folder")
                continue
            shutil.copy2(source, dest)
            if "mode" in entry:
                os.chmod(dest, entry["mode"])
            if _sha(dest) != entry.get("sha"):
                mismatches.append(f"{rel}: content differs after restore")
        elif dest.is_file() or dest.is_symlink():
            dest.unlink()
    for rel_dir in manifest.get("created_dirs") or []:
        path = repo / rel_dir
        try:
            path.rmdir()  # only when empty
        except OSError:
            pass
    deps = sorted(
        rel for rel in manifest["touched"] if rel.rsplit("/", 1)[-1] in DEPENDENCY_MANIFEST_NAMES
    )
    if not mismatches:
        shutil.rmtree(backup, ignore_errors=True)
        manifest_path.unlink()
    return {
        "ok": not mismatches,
        "restored": True,
        "restored_cleanly": not mismatches,
        "mismatches": mismatches,
        "dependencies": deps,
        "head": manifest.get("head"),
    }


def cmd_restore(args: argparse.Namespace) -> int:
    return _out(_restore(Path(args.state).resolve()))


def cmd_recover(args: argparse.Namespace) -> int:
    return _out(_restore(Path(args.state).resolve()))


def cmd_status(args: argparse.Namespace) -> int:
    path = Path(args.state).resolve() / MANIFEST
    if not path.exists():
        return _out({"ok": True, "dirty": False})
    manifest = json.loads(path.read_text(encoding="utf-8"))
    return _out({"ok": True, "dirty": True, "head": manifest.get("head")})


# ----- lock ----------------------------------------------------------------------------------


def cmd_lock(args: argparse.Namespace) -> int:
    state = Path(args.state).resolve()
    state.mkdir(parents=True, exist_ok=True)
    lock = state / LOCK
    try:
        lock.mkdir()
    except FileExistsError:
        owner_file = lock / "owner"
        age = time.time() - lock.stat().st_mtime
        owner = owner_file.read_text(encoding="utf-8").strip() if owner_file.exists() else "?"
        if age > args.stale_after:
            shutil.rmtree(lock, ignore_errors=True)
            lock.mkdir()
        else:
            return _out({"ok": False, "error": f"demo copy is busy (held by {owner})"})
    (lock / "owner").write_text(args.owner, encoding="utf-8")
    return _out({"ok": True})


def cmd_unlock(args: argparse.Namespace) -> int:
    lock = Path(args.state).resolve() / LOCK
    owner_file = lock / "owner"
    if lock.exists():
        owner = owner_file.read_text(encoding="utf-8").strip() if owner_file.exists() else ""
        if owner and owner != args.owner:
            return _out({"ok": False, "error": f"lock is held by {owner}"})
        shutil.rmtree(lock, ignore_errors=True)
    return _out({"ok": True})


# ----- processes -----------------------------------------------------------------------------


def cmd_start(args: argparse.Namespace) -> int:
    argv = list(args.argv)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        return _out({"ok": False, "error": "nothing to start"})
    env = dict(os.environ)
    for pair in args.env or []:
        key, _, value = pair.partition("=")
        env[key] = value
    log = Path(args.log)
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as fh:
        proc = subprocess.Popen(  # noqa: S603 - argv from the operator's config
            argv,
            cwd=args.cwd,
            env=env,
            stdout=fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    Path(args.pidfile).write_text(str(proc.pid), encoding="utf-8")
    return _out({"ok": True, "pid": proc.pid})


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def cmd_stop(args: argparse.Namespace) -> int:
    pidfile = Path(args.pidfile)
    if not pidfile.exists():
        return _out({"ok": True, "stopped": False})
    pid = int(pidfile.read_text(encoding="utf-8").strip() or "0")
    if pid > 1:
        for sig, wait in ((signal.SIGTERM, 15.0), (signal.SIGKILL, 5.0)):
            try:
                os.killpg(pid, sig)
            except ProcessLookupError:
                break
            deadline = time.time() + wait
            while time.time() < deadline and _alive(pid):
                time.sleep(0.25)
            if not _alive(pid):
                break
    pidfile.unlink(missing_ok=True)
    return _out({"ok": True, "stopped": True, "pid": pid})


def cmd_http(args: argparse.Namespace) -> int:
    try:
        with urllib.request.urlopen(args.url, timeout=args.timeout) as resp:  # noqa: S310
            return _out({"ok": True, "status": resp.status})
    except urllib.error.HTTPError as exc:
        return _out({"ok": True, "status": exc.code})
    except Exception as exc:  # noqa: BLE001
        return _out({"ok": True, "status": None, "error": type(exc).__name__})


def cmd_tail(args: argparse.Namespace) -> int:
    path = Path(args.log)
    if not path.exists():
        return _out({"ok": True, "text": ""})
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - args.chars))
        text = fh.read().decode("utf-8", "replace")
    return _out({"ok": True, "text": text})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="demo_sync")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("apply")
    p.add_argument("--repo", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--base", required=True)
    p.add_argument("--head", required=True)
    for name in ("restore", "recover", "status"):
        sub.add_parser(name).add_argument("--state", required=True)
    p = sub.add_parser("start")
    p.add_argument("--cwd", required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--pidfile", required=True)
    p.add_argument("--env", action="append")
    p.add_argument("argv", nargs=argparse.REMAINDER)
    sub.add_parser("stop").add_argument("--pidfile", required=True)
    p = sub.add_parser("http")
    p.add_argument("--url", required=True)
    p.add_argument("--timeout", type=float, default=5.0)
    p = sub.add_parser("tail")
    p.add_argument("--log", required=True)
    p.add_argument("--chars", type=int, default=4000)
    p = sub.add_parser("lock")
    p.add_argument("--state", required=True)
    p.add_argument("--owner", required=True)
    p.add_argument("--stale-after", type=float, default=6 * 3600)
    p = sub.add_parser("unlock")
    p.add_argument("--state", required=True)
    p.add_argument("--owner", required=True)
    args = parser.parse_args(argv)
    handler = {
        "apply": cmd_apply,
        "restore": cmd_restore,
        "recover": cmd_recover,
        "status": cmd_status,
        "start": cmd_start,
        "stop": cmd_stop,
        "http": cmd_http,
        "tail": cmd_tail,
        "lock": cmd_lock,
        "unlock": cmd_unlock,
    }[args.command]
    try:
        return handler(args)
    except Exception as exc:  # noqa: BLE001 - always answer in JSON
        return _out({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    sys.exit(main())
