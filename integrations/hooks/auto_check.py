"""Shared, bounded UserPromptSubmit/Stop hook for Claude Code and Codex."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
sys.path.insert(0, str(SOURCE / "src"))
from regression_guard.project import policy_config, relevant  # noqa: E402


def mappings(repo: Path) -> list:
    try:
        return policy_config(repo).get("mappings", [])
    except (OSError, ValueError):
        return []


def git(repo: Path, *args: str) -> bytes:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=10)
    if p.returncode:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip() or "git failed")
    return p.stdout


def repository(cwd: str) -> Path | None:
    try:
        return Path(os.fsdecode(git(Path(cwd), "rev-parse", "--show-toplevel").strip())).resolve()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None


def snapshot(repo: Path) -> dict:
    head = git(repo, "rev-parse", "HEAD").strip().decode("ascii")
    names = set()
    for args in (("diff", "--no-renames", "--name-only", "-z"),
                 ("diff", "--cached", "--no-renames", "--name-only", "-z"),
                 ("ls-files", "--others", "--exclude-standard", "-z")):
        names.update(os.fsdecode(x) for x in git(repo, *args).split(b"\0") if x)
    rules = mappings(repo)
    names = {name for name in names if relevant(name, rules)}
    index = {}
    for item in git(repo, "ls-files", "--stage", "-z").split(b"\0"):
        if not item or b"\t" not in item:
            continue
        meta, name = item.split(b"\t", 1)
        decoded = os.fsdecode(name)
        if decoded in names:
            index[decoded] = meta.decode("ascii", "replace")
    files = {}
    for name in sorted(names):
        path = repo / name
        try:
            data = path.read_bytes() if path.is_file() else b"<missing>"
            files[name] = {"worktree": hashlib.sha256(data).hexdigest(), "index": index.get(name)}
        except OSError:
            files[name] = {"worktree": "<unreadable>", "index": index.get(name)}
    return {"head": head, "files": files}


def state_path(agent: str, session: str, repo: Path) -> Path:
    key = hashlib.sha256(f"{agent}\0{session}\0{repo}".encode()).hexdigest()
    directory = Path(tempfile.gettempdir()) / "regression-guard-hooks"
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory / f"{key}.json"


def output(agent: str, message: str | None = None) -> None:
    if message is None:
        print("{}")
    elif agent == "claude":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": message}}))
    elif agent == "antigravity":
        print(json.dumps({"decision": "continue", "reason": message}))
    elif agent == "generic":
        print(json.dumps({"report": message}))
    else:
        print(json.dumps({"decision": "block", "reason": message}))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", choices=("claude", "codex", "antigravity", "generic"), required=True)
    parser.add_argument("--phase", choices=("start", "stop"), required=True)
    args = parser.parse_args()
    try:
        event = json.load(sys.stdin)
    except (ValueError, UnicodeError):
        output(args.agent)
        return 0
    if not isinstance(event, dict):
        output(args.agent)
        return 0
    if os.environ.get("REGRESSION_GUARD_DISABLE", "").lower() in {"1", "true", "yes"}:
        output(args.agent)
        return 0
    if (Path.home() / ".regression-guard.disabled").exists():
        output(args.agent)
        return 0
    if args.phase == "stop" and event.get("stop_hook_active"):
        output(args.agent)
        return 0
    if args.agent == "antigravity":
        # PreInvocation repeats within a task. Never reset its baseline on continuation.
        if args.phase == "start" and event.get("invocationNum") != 1:
            output(args.agent)
            return 0
        session = event.get("conversationId")
        workspaces = event.get("workspacePaths", [])
        cwd = workspaces[0] if isinstance(workspaces, list) and len(workspaces) == 1 else None
    else:
        session = event.get("session_id")
        cwd = event.get("cwd")
    if not isinstance(session, str) or not session or not isinstance(cwd, str):
        output(args.agent)
        return 0
    repo = repository(cwd)
    if repo is None:
        output(args.agent)
        return 0
    state = state_path(args.agent, session, repo)
    claim = state.with_suffix(".claimed")
    if args.phase == "start":
        try:
            before = snapshot(repo)
            staged = state.with_suffix(".tmp")
            staged.write_text(json.dumps(before), encoding="utf-8")
            os.replace(staged, state)
            claim.unlink(missing_ok=True)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            state.unlink(missing_ok=True)
        output(args.agent)
        return 0
    try:
        before = json.loads(state.read_text(encoding="utf-8"))
        after = snapshot(repo)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        output(args.agent)
        return 0
    committed = set()
    if before["head"] != after["head"]:
        try:
            committed = {os.fsdecode(x) for x in git(repo, "diff", "--no-renames", "--name-only", "-z",
                                                    before["head"], after["head"]).split(b"\0") if x}
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            committed = set()
    rules = mappings(repo) if committed else ()
    if before["files"] == after["files"] and not any(relevant(x, rules) for x in committed):
        output(args.agent)
        return 0
    try:
        fd = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    except FileExistsError:
        output(args.agent)
        return 0
    try:
        timeout = max(1, min(float(os.environ.get("REGRESSION_GUARD_TIMEOUT", "120")), 150))
    except ValueError:
        timeout = 120
    # FAST keeps the automatic check inside the hook budget; TARGETED/FULL stay manual (run.py).
    command = [sys.executable, str(SOURCE / "scripts" / "run.py"), "check", "--repo", str(repo),
               "--mode", "fast", "--timeout", str(timeout), "--compact"]
    if before["head"] != after["head"]:
        command += ["--base", before["head"]]
    try:
        proc = subprocess.run(command, cwd=repo, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout + 20)
        report = proc.stdout.strip() or proc.stderr.strip()[-1000:]
        if len(report) > 2500:
            report = report.splitlines()[0] + "\n...\n" + report[-2300:]
        if proc.returncode not in {0, 1, 2, 3}:
            report = f"Regression Guard: UNKNOWN (runner error {proc.returncode}). {report}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        report = f"Regression Guard: INCOMPLETE ({type(exc).__name__}: {exc})"
    # Label every hook result FAST: it is not a TARGETED/FULL validation.
    report = report.replace("Regression Guard: ", "Regression Guard (FAST): ", 1)
    output(args.agent, report + "\nFAST check of the changed files only; consumers are not covered. "
           "Before a commit or release, run a manual TARGETED check (run.py check --mode targeted)."
           "\nReport this result to the user. Do not change code automatically to repair a failure. Do not run Regression Guard again for this task.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
