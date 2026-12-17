"""Release this Codex thread's file reservations when its turn finishes."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys


STATE = Path(".harness/runtime/collision-guard.sqlite3")
MAX_INPUT = 1_000_000


def release_claims(event):
    if not isinstance(event, dict):
        raise ValueError("invalid hook request")
    if event.get("hook_event_name") != "Stop":
        return
    session = event["session_id"]
    if not isinstance(session, str) or not session or len(session) > 128:
        raise ValueError("invalid session id")
    cwd = Path(event["cwd"]).resolve(strict=True)
    repo = subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], cwd=cwd, encoding="utf-8",
        stderr=subprocess.DEVNULL, timeout=3,
    ).strip()
    state = Path(repo).resolve(strict=True) / STATE
    try:
        if state.parent.resolve(strict=True) != state.parent:
            raise ValueError("redirected guard directory")
        info = state.lstat()
    except FileNotFoundError:
        return
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("redirected guard registry")
    # Opening in read/write mode preserves the no-create contract even if the file disappears.
    with closing(sqlite3.connect(state.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
        db.execute("DELETE FROM claims WHERE session = ?", (session,))


def main():
    try:
        data = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(data) > MAX_INPUT:
            raise ValueError("hook input too large")
        release_claims(json.loads(data))
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        # A failed Stop leaves the original expiration as the recovery path.
        sys.exit("Collision Guard could not release file reservations; the lease still applies.")
    print("{}")


if __name__ == "__main__":
    main()
