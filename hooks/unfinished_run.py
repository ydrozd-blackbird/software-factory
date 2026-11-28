#!/usr/bin/env python3
"""SessionStart hook: tell the agent about an unfinished software factory run in this repo.

Runs on Claude Code and on Codex (which sets CLAUDE_PLUGIN_ROOT for plugin hooks too).
Prints nothing unless .factory/run.json exists with a phase other than "complete".
It never fails the session: any error means silence.
"""
import json, os, sys


def find_run(start):
    folder = os.path.abspath(start)
    while True:
        path = os.path.join(folder, ".factory", "run.json")
        if os.path.isfile(path):
            return folder, path
        if os.path.isdir(os.path.join(folder, ".git")) or os.path.dirname(folder) == folder:
            return None, None
        folder = os.path.dirname(folder)


def package_counts(factory):
    total = 0
    try:
        waves = json.load(open(os.path.join(factory, "packages.json"))).get("waves", [])
        total = sum(len(wave) for wave in waves)
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    latest = {}
    try:
        for line in open(os.path.join(factory, "results.jsonl"), errors="ignore"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("id"):
                latest[row["id"]] = row.get("status")
    except OSError:
        pass
    clean = sum(status == "clean" for status in latest.values())
    return clean, max(total, len(latest))


def session_platform(run):
    """The platform of the session being started, which can differ from the one that started the run."""
    env = os.environ
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if any(key.startswith("CODEX_") for key in env) or (env.get("PLUGIN_ROOT") and env.get("CLAUDE_PLUGIN_ROOT")):
        return "codex"
    return run.get("platform") if run.get("platform") in ("claude", "codex") else "claude"


def driver_note(factory):
    """A Codex build driver that is still running, from .factory/codex-status.json."""
    try:
        status = json.load(open(os.path.join(factory, "codex-status.json")))
        if status.get("state") == "running":
            os.kill(int(status["pid"]), 0)
            return f"Its Codex build driver is still running (pid {status['pid']}); follow it with codex_build.py --watch rather than starting another."
    except Exception:
        pass
    return ""


def main():
    if os.environ.get("FACTORY_WORKER"):
        return  # a factory worker, not a lead
    try:
        event = json.load(sys.stdin)
    except ValueError:
        event = {}
    repo, path = find_run(event.get("cwd") or os.getcwd())
    if not path:
        return
    try:
        run = json.load(open(path))
    except (OSError, ValueError):
        run = {"phase": "unknown (run.json is unreadable)"}
    if not isinstance(run, dict) or run.get("phase") == "complete":
        return
    clean, total = package_counts(os.path.dirname(path))
    facts = [
        f"branch {run.get('feature') or 'unknown'}",
        f"stopped in phase {run.get('phase') or 'unknown'}",
        f"last updated {run.get('updated') or run.get('started') or 'unknown'}",
    ]
    if total:
        facts.append(f"{clean} of {total} packages clean")
    pending = run.get("pending") or []
    if pending:
        facts.append(f"{len(pending)} decision{'s' if len(pending) != 1 else ''} waiting for the user")
    platform = session_platform(run)
    started_on = run.get("platform") or "claude"
    if platform == "codex":
        if event.get("source") == "resume":
            how = "This is a resumed Codex session; relaunching the build driver skips packages that are already clean."
        else:
            how = (
                "If the run's original Codex session still exists, `codex resume --last` in this repo reopens it "
                "(or `codex resume <id>` with an id from run.json `sessions`). Otherwise, resuming here continues "
                "from the branches and results on disk."
            )
        skill = "the software-factory skill (`$software-factory`, blackbird:software-factory), section 10, with its references/codex.md"
    else:
        if event.get("source") == "resume":
            how = "This is a resumed session, so its workflows can be relaunched with resumeFromRunId."
        else:
            how = (
                "If the run's original session still exists, `claude --continue` in this repo reopens it, "
                "so finished agents come back from cache. Otherwise, resuming here continues from the branches and results on disk."
            )
        skill = "the blackbird:software-factory skill, section 10"
    if started_on != platform:
        how = (f"The run was started on {'Codex' if started_on == 'codex' else 'Claude Code'}, so resuming here "
               "continues from the branches and results on disk.")
    message = (
        f"An unfinished software factory run exists in {repo}: " + ", ".join(facts) + ". "
        "In your first reply, tell the user in one or two lines and say they can reply 'resume' to continue it. "
        f"{how} {driver_note(os.path.dirname(path))} If they say resume, use {skill}. Don't resume without being asked."
    ).replace("  ", " ")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": message}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
