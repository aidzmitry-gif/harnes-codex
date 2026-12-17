"""Capture one trusted test command and verify its terminal output before reporting."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
import uuid


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def verify_inputs(version, version_hash, cwd):
    contents = version.read_bytes()
    if hashlib.sha256(contents).hexdigest() != version_hash:
        raise ValueError("input manifest changed during verification")
    entries = {}
    for number, line in enumerate(contents.decode("utf-8-sig").splitlines(), 1):
        fields = line.rstrip().rsplit(maxsplit=1)
        if not fields:
            continue
        if len(fields) != 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", fields[1]):
            raise ValueError(f"invalid input manifest entry on line {number}")
        name, expected = fields
        relative = PureWindowsPath(name)
        if (relative.anchor or not relative.parts or ".." in relative.parts or ":" in name
                or relative.is_reserved()):
            raise ValueError(f"input path must be relative to checkout on line {number}")
        path = cwd.joinpath(*relative.parts)
        if path in entries:
            raise ValueError(f"duplicate input on line {number}")
        entries[path] = (number, expected.lower())
    if not entries:
        raise ValueError("input manifest is empty")
    for path, (number, expected) in entries.items():
        if path.resolve(strict=False) != path or not path.is_file():
            raise ValueError(f"missing, redirected or non-file input on line {number}")
        if digest(path) != expected:
            raise ValueError(f"input hash mismatch on line {number}")


def present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def write_receipt(path, record):
    pending = path.with_suffix(".tmp")
    with pending.open("x", encoding="utf-8") as file:
        json.dump(record, file)
    os.replace(pending, path)


def read_receipt(path, identity):
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("redirected or non-file receipt")
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or any(record.get(key) != value for key, value in identity.items()):
        raise ValueError("run, checkout, scenario or version mismatch")
    if "verified_inputs" in record and record["verified_inputs"] is not True:
        raise ValueError("invalid input verification flag")
    return record


def execute(args):
    if uuid.UUID(args.run_id).hex != args.run_id:
        raise ValueError("use a lowercase UUID without dashes")
    root = Path(args.root).resolve(strict=True)
    folder = root / args.run_id
    version = Path(args.version_file).resolve(strict=True)
    cwd = Path.cwd()
    identity = dict(run_id=args.run_id, scenario=args.scenario, cwd=str(cwd),
                    version_file=str(version), version_sha256=digest(version))
    started = folder / "started.json"
    log = folder / "output.log"
    receipt = folder / "finished.json"
    if args.action == "run":
        command = args.command
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            raise ValueError("missing test command")
        if args.verify_inputs:
            verify_inputs(version, identity["version_sha256"], cwd)
        verification = {"verified_inputs": True} if args.verify_inputs else {}
        folder.mkdir()  # An existing or concurrent run must never be overwritten.
        write_receipt(started, dict(**identity, **verification, command=command))
        with log.open("xb") as stream:
            result = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT)
        if digest(version) != identity["version_sha256"]:
            raise ValueError("version changed during execution")
        if args.verify_inputs:
            verify_inputs(version, identity["version_sha256"], cwd)
        write_receipt(receipt, dict(**identity, **verification, command=command,
                                    exit_code=result.returncode, log_sha256=digest(log)))
    if args.action == "status" and not present(folder):
        print(json.dumps(dict(**identity, state="not_started")))
        return 3
    if folder.resolve(strict=True) != folder or not folder.is_dir():
        raise ValueError("redirected or invalid run directory")
    if args.action == "status" and not present(started):
        if present(log) or present(receipt):
            # The start might have been published between directory observations.
            if not present(started):
                raise ValueError("missing start receipt for existing run evidence")
        else:
            print(json.dumps(dict(**identity, state="not_started")))
            return 3
    start_record = read_receipt(started, identity)
    command = start_record.get("command")
    if not isinstance(command, list) or not command or any(not isinstance(arg, str) for arg in command):
        raise ValueError("invalid start command")
    if present(log) and (log.resolve(strict=True) != log or not log.is_file()):
        raise ValueError("redirected or non-file log")
    if args.action == "status" and not present(receipt):
        print(json.dumps(dict(**identity, state="started")))
        return 4
    record = read_receipt(receipt, identity)
    if command != record.get("command"):
        raise ValueError("terminal command mismatch")
    code = record["exit_code"]
    if type(code) is not int or record["log_sha256"] != digest(log):
        raise ValueError("invalid terminal evidence")
    if start_record.get("verified_inputs") != record.get("verified_inputs"):
        raise ValueError("input verification flag mismatch")
    if record.get("verified_inputs"):
        if args.action != "run":
            verify_inputs(version, identity["version_sha256"], cwd)
        identity["verified_inputs"] = True
    result_payload = dict(**identity, command=command, exit_code=code, log=str(log),
                          log_sha256=record["log_sha256"])
    if args.action == "status":
        result_payload["state"] = "passed" if code == 0 else "failed"
    print(json.dumps(result_payload))
    return 0 if code == 0 else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("run", "check", "status"):
        sub = actions.add_parser(action, epilog=(
            "Exit codes: 0 passed, 1 failed, 2 invalid, 3 not_started, 4 started. "
            "Started means a start receipt exists without a terminal receipt."
        ) if action == "status" else None)
        for name in ("root", "run-id", "scenario", "version-file"):
            sub.add_argument("--" + name, required=True)
        if action == "run":
            sub.add_argument("--verify-inputs", action="store_true", help=(
                "treat version-file as a UTF-8 manifest with one relative path and SHA-256 per line"
            ))
            sub.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        return execute(args)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
        if args.action == "status":
            print(json.dumps(dict(run_id=args.run_id, scenario=args.scenario,
                                  state="invalid", error=str(error))))
            return 2
        print(f"HOLD: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
