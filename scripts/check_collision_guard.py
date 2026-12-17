"""Verify Collision Guard on isolated nested Git repositories."""
import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import sqlite3
import subprocess
import sys
from threading import Thread
import time
import uuid

from collision_guard import STATE


HOOKS = {
    "Collision Guard: checking file owner": ("preToolUse", "^apply_patch$"),
    "Collision Guard: releasing files": ("stop", None),
}
# Invoke the source hook's production JSON entry point in a separate interpreter.
HOOK_ENTRY = (
    "import sys; sys.path.insert(0,sys.argv[1]); "
    "import harness_runtime_hook as hook; hook.main(sys.argv[2],sys.argv[3])"
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def record(event, **details):
    print(json.dumps({"event": event, **details}, ensure_ascii=True), flush=True)


def git(git_exe, cwd, *args, check=True):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    return subprocess.run([git_exe, *args], cwd=cwd, env=env, encoding="utf-8",
                          capture_output=True, check=check, timeout=20)


def checkout(git_exe, path):
    return Path(git(git_exe, path, "rev-parse", "--show-toplevel").stdout.strip()).resolve(strict=True)


def hook(git_exe, cwd, session, path=None):
    kind = "Stop" if path is None else "PreToolUse"
    event = {"hook_event_name": kind, "cwd": str(cwd), "session_id": session}
    if path is not None:
        event["tool_name"] = "apply_patch"
        event["tool_input"] = {
            "command": f"*** Begin Patch\n*** Update File: {path.relative_to(cwd).as_posix()}"
                       "\n@@\n-before\n+after\n*** End Patch"
        }
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", HOOK_ENTRY,
         str(Path(__file__).resolve().parent), kind, git_exe],
        cwd=cwd, input=json.dumps(event), encoding="utf-8", capture_output=True,
        check=True, timeout=15,
    )
    return json.loads(completed.stdout)


def rows(repo, table, column, value):
    registry = repo / STATE
    if not registry.exists():
        return []
    with closing(sqlite3.connect(registry.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (table,)).fetchone():
            return []
        return db.execute(f"SELECT session,expires FROM {table} WHERE {column}=?", (value,)).fetchall()


class Scenario:
    def __init__(self, git_exe, outer, inner, first_from_outer):
        self.git = git_exe
        self.outer, self.inner = outer, inner
        self.name = "outer-to-nested" if first_from_outer else "nested-to-outer"
        self.owner_cwd, self.peer_cwd = (outer, inner) if first_from_outer else (inner, outer)
        self.owner, self.peer = uuid.uuid4().hex, uuid.uuid4().hex
        self.path = inner / f"{self.name}.txt"
        self.path.write_bytes(b"before\n")

    def snapshot(self):
        path = os.path.normcase(self.path.relative_to(self.inner).as_posix())
        container_path = os.path.normcase(self.path.relative_to(self.outer).as_posix())
        require(not rows(self.outer, "claims", "path", container_path), "duplicate outer claim")
        return rows(self.inner, "claims", "path", path)

    def start(self):
        earliest = time.time()
        self.started = time.monotonic()
        require(self.invoke(self.owner_cwd, self.owner, self.path) == {}, "owner denied")
        claims = self.snapshot()
        require(len(claims) == 1 and claims[0][0] == self.owner, "expected exactly one owner claim")
        self.deadline = claims[0][1]
        require(earliest + 1800 <= self.deadline <= time.time() + 1800, "expected 1800-second lease")
        record("reserved", direction=self.name, count=1, deadline=self.deadline)
        self.blocked("initial")

    def invoke(self, cwd, session, path=None):
        return hook(self.git, cwd, session, path)

    def unchanged(self):
        require(self.snapshot() == [(self.owner, self.deadline)], "owner or expiration changed")
        require(self.path.read_bytes() == b"before\n", "reserved file changed")

    def blocked(self, stage):
        outcome = self.invoke(self.peer_cwd, self.peer, self.path).get("hookSpecificOutput", {})
        remaining = self.deadline - time.time()
        require(outcome.get("permissionDecision") == "deny"
                and "другим чатом" in outcome.get("permissionDecisionReason", "")
                and remaining > 0, "peer was not denied by the current owner")
        self.unchanged()
        self.stop(self.peer_cwd, self.peer)
        self.unchanged()
        record("denied", direction=self.name, stage=stage, remainingSeconds=round(remaining, 3))

    def stop(self, cwd, session):
        require(self.invoke(cwd, session) == {}, "Stop failed")

    def finish(self, *, expiry):
        if expiry:
            require(time.time() >= self.deadline and time.monotonic() - self.started >= 1800,
                    "the original lease has not expired")
        else:
            self.stop(self.owner_cwd, self.owner)
            require(not self.snapshot(), "owner Stop left a claim")
        require(self.invoke(self.peer_cwd, self.peer, self.path) == {}, "peer denied after release")
        claims = self.snapshot()
        require(len(claims) == 1 and claims[0][0] == self.peer, "expected one peer claim")
        self.path.write_bytes(b"after\n")
        self.stop(self.peer_cwd, self.peer)
        require(not self.snapshot(), "peer Stop left a claim")
        for session in (self.owner, self.peer):
            require(not any(deadline > time.time() for _, deadline in
                            rows(self.outer, "nested_routes", "session", session)), "active route remains")
        record("written-and-released", direction=self.name, method="expiry" if expiry else "stop",
               at=time.time(), claims=0)


def wait_until(when):
    while (remaining := when - time.time()) > 0:
        time.sleep(min(remaining, 30))


def run_scenarios(git_exe, outer, inner, expiry):
    scenarios = [Scenario(git_exe, outer, inner, first_from_outer=True),
                 Scenario(git_exe, outer, inner, first_from_outer=False)]
    for scenario in scenarios:
        scenario.start()
    if expiry:
        for scenario in scenarios:
            wait_until(scenario.deadline - 45)
            scenario.blocked("before-expiry")
        wait_until(max(scenario.deadline for scenario in scenarios) + 1)
    for scenario in scenarios:
        scenario.finish(expiry=expiry)


def within(project, path):
    candidate = project / path
    real = candidate.resolve(strict=True)
    require(not path.is_absolute() and ".." not in path.parts and real == candidate
            and real != project and real.is_relative_to(project) and real.is_dir(),
            "expected an existing, non-redirected project subdirectory")
    return real


@contextmanager
def fixture(scratch):
    outer = scratch / f"collision-guard-{uuid.uuid4().hex}"
    outer.mkdir()
    try:
        require(outer.resolve(strict=True) == outer, "redirected fixture directory")
        yield outer
    finally:
        require(outer.resolve(strict=True) == outer and outer.parent == scratch,
                "fixture escaped its parent before cleanup")
        shutil.rmtree(outer)


def installed_hooks(project, nested):
    codex = shutil.which("codex")
    require(codex, "Codex CLI is required to verify installed trust")
    messages = Queue()
    config_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    profile = (config_home / "config.toml").resolve(strict=True)
    with subprocess.Popen([codex, "app-server", "--listen", "stdio://"], cwd=project,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as server:
        def read():
            for line in server.stdout:
                messages.put(line)
            messages.put(None)

        def send(**message):
            server.stdin.write(json.dumps(message) + "\n")
            server.stdin.flush()

        def result(request_id):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    line = messages.get(timeout=max(0, deadline - time.monotonic()))
                except Empty as error:
                    raise RuntimeError("Codex hooks query timed out") from error
                require(line is not None, "Codex closed the hooks query")
                response = json.loads(line)
                if response.get("id") == request_id and "method" not in response:
                    require("result" in response, "Codex hooks query failed")
                    return response["result"]
            raise RuntimeError("Codex hooks query timed out")

        reader = Thread(target=read, daemon=True)
        reader.start()
        try:
            send(id=1, method="initialize", params={
                "clientInfo": {"name": "harness_collision_guard_check", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            })
            result(1)
            send(method="initialized", params={})
            send(id=2, method="hooks/list", params={"cwds": [str(project), str(nested)]})
            views = result(2)["data"]
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
            reader.join(timeout=5)

    require(len(views) == 2 and {Path(view["cwd"]).resolve() for view in views} == {project, nested},
            "Codex returned unexpected workspaces")
    definitions = {}
    for view in views:
        require(not view.get("errors"), "Codex reported a hooks configuration error")
        for name, (event, matcher) in HOOKS.items():
            matches = [h for h in view["hooks"] if h.get("statusMessage") == name
                       and Path(h["sourcePath"]).resolve() == profile]
            require(len(matches) == 1, f"expected one installed definition for {name}")
            hook = matches[0]
            require(hook["enabled"] and hook["trustStatus"] == "trusted"
                    and hook["eventName"] == event and hook.get("matcher") == matcher
                    and bool(hook.get("currentHash")), f"invalid installed trust or definition for {name}")
            observed = (hook["key"], hook["currentHash"])
            require(definitions.setdefault(name, observed) == observed,
                    f"installed definition differs between workspaces for {name}")
    return definitions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expiry", action="store_true", help="wait for the actual 30-minute lease in both directions")
    parser.add_argument("--project", type=Path, help="existing Git project that hosts the isolated fixture")
    parser.add_argument("--nested", type=Path, help="existing nested Git root relative to --project")
    parser.add_argument("--scratch", type=Path, help="existing ignored directory relative to --project")
    args = parser.parse_args()
    if bool(args.project) != bool(args.nested) or bool(args.project) != bool(args.scratch):
        parser.error("--project, --nested and --scratch must be supplied together")
    try:
        git_exe = shutil.which("git")
        require(git_exe, "Git is required")
        git_exe = str(Path(git_exe).resolve(strict=True))
        project = args.project.resolve(strict=True) if args.project else None
        scratch = Path(__file__).resolve().parents[1] / ".harness" / "runtime"
        if project:
            nested = within(project, args.nested)
            scratch = within(project, args.scratch)
            require(checkout(git_exe, project) == project and checkout(git_exe, nested) == nested,
                    "the project and its nested directory must be separate Git roots")
            require(checkout(git_exe, scratch) == project,
                    "scratch directory must belong to the outer checkout")
            require(git(git_exe, project, "check-ignore", "-q", "--",
                        scratch.relative_to(project).as_posix() + "/", check=False).returncode == 0,
                    "scratch directory must already be ignored by the project")
            before = [git(git_exe, repo, "--no-optional-locks", "status", "--porcelain=v1", "-z").stdout
                      for repo in (project, nested)]
            trust = installed_hooks(project, nested)
            record("installed-hooks", stage="before", definitions=trust)
        else:
            require(scratch.resolve() == scratch, "redirected Harness runtime directory")
            scratch.mkdir(parents=True, exist_ok=True)
        with fixture(scratch) as outer:
            inner = outer / "nested"
            inner.mkdir()
            for repo in (outer, inner):
                git(git_exe, repo, "init", "-q", "--template=")
                require(checkout(git_exe, repo) == repo, "fixture did not create its own Git root")
            record("start", project=str(project) if project else None, mode="expiry" if args.expiry else "stop",
                   nestedProject=str(nested) if project else None, fixture=str(outer))
            run_scenarios(git_exe, outer, inner, args.expiry)
        require(not outer.exists(), "fixture directory remains")
        if project:
            after = installed_hooks(project, nested)
            require(after == trust, "active Collision Guard definitions or trust changed")
            record("installed-hooks", stage="after", definitions=after)
            require(before == [git(git_exe, repo, "--no-optional-locks", "status", "--porcelain=v1", "-z").stdout
                               for repo in (project, nested)], "project Git status changed")
        print("PASS Collision Guard 2/2", flush=True)
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"FAIL Collision Guard: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
