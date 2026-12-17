"""Reserve the paths in a local Codex apply_patch call before it writes."""

import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import time


LEASE_SECONDS = 30 * 60
STATE = Path(".harness/runtime/collision-guard.sqlite3")
HEADERS = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")
MAX_INPUT = 1_000_000


def targets(command, cwd, root):
    if not isinstance(command, str):
        raise ValueError("patch text is missing")
    lines = command.strip().replace("\r\n", "\n").split("\n")
    if len(lines) < 3 or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise ValueError("unsupported patch format")
    found = {}
    for line in lines[1:-1]:
        if not line.startswith("*** ") or line == "*** End of File":
            continue
        header = next((prefix for prefix in HEADERS if line.startswith(prefix)), None)
        if header is None:
            raise ValueError("unsupported patch header")
        name = line[len(header):]
        if not name or name != name.strip() or any(ord(char) < 32 for char in name):
            raise ValueError("invalid patch path")
        raw = Path(name)
        if os.name == "nt" and (
            raw.is_reserved() or (raw.anchor and not raw.is_absolute())
            or name.startswith(("\\\\", "//"))
            or any(":" in part or part.rstrip(" .") != part
                   for part in raw.parts if part not in (raw.anchor, ".", ".."))
        ):
            raise ValueError("unsupported Windows path")
        path = (cwd / raw).resolve()
        relative = path.relative_to(root)
        if (not relative.parts or ".git" in (part.casefold() for part in relative.parts)
                or relative.as_posix().casefold().startswith(STATE.as_posix().casefold())):
            raise ValueError("reserved patch path")
        for parent in path.parents:
            if parent == root:
                break
            if (parent / ".git").exists():
                raise ValueError("open the nested repository in its own chat")
        if path.exists() and (not path.is_file() or path.stat().st_nlink > 1):
            raise ValueError("ambiguous patch target")
        label = relative.as_posix()
        found[os.path.normcase(str(relative))] = label
    if not found:
        raise ValueError("patch has no file paths")
    return found


def reserve(root, files, session, now):
    state = root / STATE
    folder = root
    for part in STATE.parent.parts:
        folder = folder / part
        folder.mkdir(exist_ok=True)
        if folder.resolve(strict=True) != folder:
            raise ValueError("redirected guard directory")
    try:
        info = state.lstat()
    except FileNotFoundError:
        pass  # Concurrent first-time creation is serialized by SQLite.
    else:
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("redirected guard registry")
    db = sqlite3.connect(state, timeout=2)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS claims "
                       "(path TEXT PRIMARY KEY, session TEXT NOT NULL, expires REAL NOT NULL)")
            db.execute("DELETE FROM claims WHERE expires <= ?", (now,))
            for key, label in files.items():
                owner = db.execute("SELECT session FROM claims WHERE path = ?", (key,)).fetchone()
                if owner and owner[0] != session:
                    return f"«{label}» зарезервирован другим чатом. Продолжите в том чате или откройте отдельный worktree."
            db.executemany("INSERT OR REPLACE INTO claims VALUES (?, ?, ?)",
                           [(key, session, now + LEASE_SECONDS) for key in files])
    finally:
        db.close()
    return None


def decide(event):
    if not isinstance(event, dict):
        raise ValueError("invalid hook request")
    if event.get("hook_event_name") != "PreToolUse" or event.get("tool_name") != "apply_patch":
        return {}
    session = event["session_id"]
    if not isinstance(session, str) or not session or len(session) > 128:
        raise ValueError("invalid session id")
    cwd = Path(event["cwd"]).resolve(strict=True)
    repo = subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], cwd=cwd, encoding="utf-8",
        stderr=subprocess.DEVNULL, timeout=3,
    ).strip()
    root = Path(repo).resolve(strict=True)
    files = targets(event["tool_input"]["command"], cwd, root)
    conflict = reserve(root, files, session, time.time())
    return deny(conflict) if conflict else {}


def deny(message):
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": f"Collision Guard. {message}",
    }}


def main():
    try:
        data = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(data) > MAX_INPUT:
            raise ValueError("hook input too large")
        result = decide(json.loads(data))
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        # The input may contain source text or personal paths. Keep diagnostics out of the hook output.
        result = deny("Не удалось проверить владельца файла. Правка остановлена.")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
