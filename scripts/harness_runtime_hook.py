"""Connect the existing Collision Guard to user-level Codex hooks."""

import json
import os
from pathlib import Path
from contextlib import closing
import sqlite3
import stat
import subprocess
import sys
import tomllib

import collision_guard as guard
import collision_guard_release as release


def has_project_stop(cwd, root):
    for directory in (cwd, *cwd.parents):
        if directory != root and not directory.is_relative_to(root):
            break
        for filename, parse in (("config.toml", tomllib.loads), ("hooks.json", json.loads)):
            config = directory / ".codex" / filename
            if config.is_file() and parse(config.read_text(encoding="utf-8-sig")).get("hooks", {}).get("Stop"):
                return True
    return False


def git_root(cwd):
    git = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                         capture_output=True, encoding="utf-8", timeout=3)
    if git.returncode:
        if git.stderr.startswith("fatal: not a git repository"):
            return None
        raise ValueError("Git worktree discovery failed")
    root = Path(git.stdout.rstrip("\r\n")).resolve(strict=True)
    if not cwd.is_relative_to(root):
        raise ValueError("unexpected Git worktree")
    return root


def patch_scope(command, cwd, outer):
    """Find the checkout of the first file. Validate the entire batch there."""
    boundary = outer or cwd
    if not isinstance(command, str):
        raise ValueError("missing patch")
    names = [line[len(h):] for line in command.splitlines() for h in guard.HEADERS
             if line.startswith(h)]
    if not names:
        raise ValueError("empty patch")
    for name in names:
        if (not name or name.startswith(("\\\\", "//")) or "\0" in name
                or (os.name == "nt" and (Path(name).is_reserved()
                    or any(":" in part for part in Path(name).parts[1:])))):
            raise ValueError("invalid path")
        # Check both lexical containment and symlinks before asking Git anything.
        raw = cwd / name
        location = Path(os.path.abspath(raw))
        location.relative_to(boundary)
        if raw.resolve() != location or ".git" in (s.casefold() for s in location.parts):
            raise ValueError("redirected or internal path")
    parent = Path(os.path.abspath(cwd / names[0])).parent
    while not parent.exists():
        parent = parent.parent
    target = outer if parent == boundary else git_root(parent)
    if target is not None:
        target.relative_to(boundary)
    elif outer is not None:
        raise ValueError("lost repository")
    # targets also rejects a second checkout, including a Move to destination.
    return target, guard.targets(command, cwd, target or boundary)


def remember(boundary, target, session, now):
    # Use the same guarded state path as claims. Record before reserving so a
    # crash never leaves an unindexed lease. No checkout traversal on Stop.
    guard.reserve(boundary, {}, session, now)
    with closing(sqlite3.connect(boundary / guard.STATE, timeout=2)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS nested_routes "
                   "(session TEXT, repo TEXT, expires REAL, PRIMARY KEY(session,repo))")
        db.execute("DELETE FROM nested_routes WHERE expires <= ?", (now,))
        db.execute("INSERT OR REPLACE INTO nested_routes VALUES (?,?,?)",
                   (session, str(target.relative_to(boundary)), now + guard.LEASE_SECONDS))


def release_nested(boundary, session, event):
    state = boundary / guard.STATE
    try:
        info = state.lstat()
    except FileNotFoundError:
        return
    if (state.resolve(strict=True) != state or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("redirected nested registry")
    with closing(sqlite3.connect(state.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nested_routes'").fetchone():
            return
        rows = db.execute("SELECT repo FROM nested_routes WHERE session=? AND expires>?",
                          (session, guard.time.time())).fetchall()
        for (name,) in rows:
            path = Path(name)
            if not path.parts or path.anchor or ".." in path.parts:
                raise ValueError("invalid nested route")
            child = boundary / path
            if not child.exists():
                continue
            if child.resolve(strict=True) != child or git_root(child) != child:
                raise ValueError("nested repository changed")
            release.release_claims(dict(event, cwd=str(child)))
        db.execute("DELETE FROM nested_routes WHERE session=?", (session,))


def dispatch(event, kind, before_claim=None):
    if not isinstance(event, dict) or event.get("hook_event_name") != kind:
        raise ValueError("invalid hook request")
    if kind == "PreToolUse" and event.get("tool_name") != "apply_patch":
        return {}
    cwd = Path(event["cwd"]).resolve(strict=True)
    outer = git_root(cwd)
    boundary = outer or cwd
    session = event["session_id"]
    if not isinstance(session, str) or not session or len(session) > 128:
        raise ValueError("invalid session id")
    if kind == "PreToolUse":
        target, paths = patch_scope(event["tool_input"]["command"], cwd, outer)
        if before_claim:
            before_claim(target or boundary, paths)
        if target is None:
            return {}
        now = guard.time.time()
        if target != boundary:
            remember(boundary, target, session, now)
        conflict = guard.reserve(target, paths, session, now)
        return guard.deny(conflict) if conflict else {}
    if kind != "Stop":
        raise ValueError("unknown event")
    release_nested(boundary, session, event)
    if outer and not has_project_stop(cwd, outer):
        release.release_claims(event)
    return {}


def main(kind, git_path):
    # Only the Git selected at install time is on the hook's executable search path.
    # Ignore repo redirection inherited from the launching process.
    for variable in tuple(os.environ):
        if variable.upper().startswith("GIT_"):
            del os.environ[variable]
    os.environ.update(PATH=str(Path(git_path).parent), LC_ALL="C", NoDefaultCurrentDirectoryInExePath="1")
    try:
        data = sys.stdin.buffer.read(guard.MAX_INPUT + 1)
        if len(data) > guard.MAX_INPUT:
            raise ValueError("hook input too large")
        result = dispatch(json.loads(data), kind)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        if kind == "Stop":
            sys.exit("Collision Guard could not release reservations; the lease still applies.")
        result = guard.deny("Не удалось проверить владельца файла. Правка остановлена.")
    print(json.dumps(result))
