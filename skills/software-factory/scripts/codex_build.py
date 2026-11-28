#!/usr/bin/env python3
"""Codex build driver for the software factory: section 5 of SKILL.md, run with `codex exec` workers.

Codex has no Workflow tool, so this script is the deterministic build-and-test loop. For each wave it
runs a queue of packages across the lanes, one package per lane at a time. Each package gets builder
and tester cycles on the worker ladder, and then one merge agent in lane 0 merges the wave's clean
package branches into the feature branch. Stdlib only.

    python3 codex_build.py --factory .factory --lanes 1,2,3            # all waves in packages.json
    python3 codex_build.py --factory .factory --lanes 1 --wave 1       # the foundation wave alone
    python3 codex_build.py --factory .factory --watch 10               # wait for news, print status
    python3 codex_build.py --factory .factory --lanes 1,2 --dry-run    # print the plan and commands

Outputs: one line per finished package in .factory/results.jsonl (the latest line per package wins),
a live .factory/codex-status.json for the lead, and per-agent logs in .factory/tmp/codex/.
Re-running skips packages whose latest result is clean, so a re-run is the resume.
"""
import argparse, glob, json, os, re, shlex, shutil, signal, subprocess, sys, threading, time
from datetime import datetime, timezone

APP_CODEX = "/Applications/ChatGPT.app/Contents/Resources/codex"
# Tier -> Codex model. Override any of them with run.json {"models": {"cheap": "...", ...}}.
DEFAULT_MODELS = {"cheap": "gpt-6-luna", "mid": "gpt-6.1-terra", "strong": "gpt-6.1-sol", "top": "gpt-6-astra"}
WORKER_TIER = {"luna": "cheap", "cheap": "cheap", "haiku": "cheap", "terra": "mid", "mid": "mid", "sonnet": "mid"}
SEVERE = ("critical", "high")
TERMINAL = ("clean", "unverified", "needs-decision", "blocked")


def bugs_schema():
    """The BUGS report as an OpenAI structured-output schema: every object closes with
    additionalProperties false and lists every property as required, so the optional
    `decision` is a required, nullable string."""
    def obj(props):
        return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}

    count = {"type": "integer"}
    text = {"type": "string"}
    strings = {"type": "array", "items": text}
    bug = obj({
        "title": text,
        "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
        "repro": text,
        "expected": text,
        "actual": text,
        "evidence": text,
        "files": strings,
        "decision": {"type": ["string", "null"]},
    })
    ran = obj({"app_started": {"type": "boolean"}, "commands": strings,
               "tests": obj({"passed": count, "failed": count, "skipped": count})})
    return obj({"ran": ran, "bugs": {"type": "array", "items": bug}})


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path, default=None):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as handle:
        json.dump(data, handle, indent=2)
    os.replace(tmp, path)


def latest_results(path):
    latest = {}
    try:
        for line in open(path, errors="ignore"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("id"):
                latest[row["id"]] = row.get("status")
    except OSError:
        pass
    return latest


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def find_codex(given):
    if given:
        return given
    return shutil.which("codex") or (APP_CODEX if os.path.exists(APP_CODEX) else "codex")


def label_part(text):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(text)).strip("_") or "x"


def normalize_report(raw):
    """Parse the tester's last message into a BUGS report, or None if it isn't one."""
    if isinstance(raw, str):
        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-z]*\n?|\n?```$", "", raw).strip()
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict) or not isinstance(raw.get("ran"), dict) or not isinstance(raw.get("bugs"), list):
        return None
    ran, tests = raw["ran"], raw["ran"].get("tests") or {}
    try:
        report = {
            "ran": {
                "app_started": bool(ran.get("app_started")),
                "commands": [str(c) for c in ran.get("commands") or []],
                "tests": {k: int(tests.get(k) or 0) for k in ("passed", "failed", "skipped")},
            },
            "bugs": [],
        }
    except (TypeError, ValueError):
        return None
    for bug in raw["bugs"]:
        if not isinstance(bug, dict):
            continue
        bug = dict(bug)
        bug["severity"] = str(bug.get("severity") or "low").lower()
        bug["decision"] = bug.get("decision") or None
        report["bugs"].append(bug)
    return report


def proven(r):
    return r["ran"]["app_started"] or r["ran"]["tests"]["passed"] + r["ran"]["tests"]["failed"] > 0


def severe(b):
    return b.get("severity") in SEVERE


def blocking(r):
    return r["ran"]["tests"]["failed"] > 0 or any(severe(b) for b in r["bugs"])


def git_allow_rule(paths):
    """True if a Codex execpolicy rules file allows `git` by prefix."""
    pattern = re.compile(r'prefix_rule\(\s*pattern\s*=\s*\[\s*"git"\s*\]\s*,\s*decision\s*=\s*"allow"', re.S)
    for folder in paths:
        for path in glob.glob(os.path.join(folder, "*.rules")):
            try:
                if pattern.search(open(path, errors="ignore").read()):
                    return True
            except OSError:
                pass
    return False


class Driver:
    def __init__(self, opts):
        self.opts = opts
        self.factory = os.path.abspath(opts.factory)
        self.repo = os.path.dirname(self.factory)
        self.run = read_json(os.path.join(self.factory, "run.json"), {}) or {}
        self.models = dict(DEFAULT_MODELS, **(self.run.get("models") or {}))
        workers = opts.workers or self.run.get("workers") or "luna"
        if workers not in WORKER_TIER:
            sys.exit(f"--workers must be luna or terra, not {workers!r}")
        self.worker_tier = WORKER_TIER[workers]
        mid = self.models["mid"]
        self.ladder = ([(mid, "medium"), (mid, "high")] if self.worker_tier == "mid"
                       else [(self.models["cheap"], "medium"), (mid, "medium"), (mid, "high")])
        self.tester = (mid, "medium")
        self.merger = (self.models["strong"], "medium")
        self.feature = self.run.get("feature") or opts.feature
        started = self.run.get("started") or now()
        self.run_tag = self.run.get("run_tag") or re.sub(r"[^0-9A-Za-z]", "", started)
        self.run_id = "codex-build-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.codex = find_codex(opts.codex)
        self.codex_home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
        self.tmp = os.path.join(self.factory, "tmp", "codex")
        self.results_path = os.path.join(self.factory, "results.jsonl")
        self.status_path = os.path.join(self.factory, "codex-status.json")
        self.lock = threading.RLock()
        self.git_lock = threading.Lock()
        self.latest = latest_results(self.results_path)
        self.children = set()
        self.stopping = False
        self.manifest = self.read_manifest()
        self.lanes = [self.resolve_lane(x) for x in opts.lanes.split(",") if x.strip()] if opts.lanes else [
            lane for name, lane in sorted(self.manifest.items()) if name != "lane0"]
        self.lane0 = self.resolve_lane(opts.merge_lane or "0")
        if not self.lanes:
            sys.exit("no lanes: pass --lanes 1,2 (lane numbers from .factory/manifest, or absolute worktree paths)")
        self.lanes_root = os.path.dirname(self.lanes[0]["path"])
        self.waves = self.load_waves()
        self.builder_sandbox = self.pick_sandbox()
        self.status = {
            "run_id": self.run_id, "run_tag": self.run_tag, "pid": os.getpid(), "state": "starting",
            "started": now(), "updated": now(), "seq": 0, "feature": self.feature,
            "workers": workers, "ladder": self.ladder, "tester": self.tester, "merger": self.merger,
            "sandbox": {"builder": self.builder_sandbox, "tester": "workspace-write"},
            "lanes": {lane["name"]: {"path": lane["path"], "package": None} for lane in self.lanes},
            "packages": {}, "decisions": [], "merges": [], "threads": [], "log": self.log_path(),
        }

    # ---- setup -------------------------------------------------------------------------------
    def log_path(self):
        return os.path.join(self.factory, "tmp", "codex-build.log")

    def read_manifest(self):
        lanes = {}
        try:
            for line in open(os.path.join(self.factory, "manifest"), errors="ignore"):
                parts = line.rstrip("\n").split("\t")
                if len(parts) >= 2 and parts[0].startswith("lane"):
                    lanes[parts[0]] = {"name": parts[0], "path": parts[1],
                                       "port": parts[2] if len(parts) > 2 else "",
                                       "db": parts[3] if len(parts) > 3 else ""}
        except OSError:
            pass
        return lanes

    def resolve_lane(self, value):
        value = value.strip()
        if os.path.isabs(value):
            for lane in self.manifest.values():
                if os.path.realpath(lane["path"]) == os.path.realpath(value):
                    return lane
            return {"name": os.path.basename(value.rstrip("/")), "path": value, "port": "", "db": ""}
        name = value if value.startswith("lane") else f"lane{value}"
        if name in self.manifest:
            return self.manifest[name]
        base = os.path.join(os.path.dirname(self.repo), os.path.basename(self.repo) + "-lanes", name)
        return {"name": name, "path": base, "port": str(3200 + 10 * int(re.sub(r"\D", "", name) or 0)), "db": ""}

    def load_waves(self):
        spec = self.opts.waves or os.path.join(self.factory, "packages.json")
        data = json.loads(spec) if spec.lstrip().startswith(("{", "[")) else read_json(spec)
        if data is None:
            sys.exit(f"can't read waves from {spec}")
        waves = data.get("waves") if isinstance(data, dict) else data
        if not isinstance(waves, list) or not all(isinstance(w, list) for w in waves):
            sys.exit('waves must be {"waves": [[package, ...], ...]}')
        for wave in waves:
            for p in wave:
                if not isinstance(p, dict) or not p.get("id"):
                    sys.exit(f"every package needs an id: {p!r}")
        picked = self.opts.wave or list(range(1, len(waves) + 1))
        return [(n, waves[n - 1]) for n in picked if 1 <= n <= len(waves)]

    def pick_sandbox(self):
        choice = self.opts.sandbox
        if choice != "auto":
            return choice
        rules = [os.path.join(self.codex_home, "rules"), os.path.join(self.repo, ".codex", "rules")]
        if git_allow_rule(rules) or self.opts.dry_run:
            return "workspace-write"
        sys.exit(
            "Builders and the merger must commit, and Codex's workspace-write sandbox keeps .git read-only.\n"
            "Either ask the user to add this line to ~/.codex/rules/default.rules (git then runs outside the sandbox):\n"
            '    prefix_rule(pattern=["git"], decision="allow")\n'
            "or, with the user's agreement, rerun with --sandbox danger-full-access (no sandbox for builders and the merger).")

    def record_run(self):
        """Write what the ledger needs to find this run's workers into run.json: the platform, the exact
        --thread-source run tag, and the lanes root. Re-read first so the lead's own fields are kept."""
        path = os.path.join(self.factory, "run.json")
        run = read_json(path, {}) or {}
        roots = run.get("lane_roots") or []
        if self.lanes_root not in roots:
            roots.append(self.lanes_root)
        changes = {"platform": "codex", "run_tag": self.run_tag, "lane_roots": roots}
        if any(run.get(k) != v for k, v in changes.items()):
            run.update(changes)
            write_json(path, run)

    # ---- status ------------------------------------------------------------------------------
    def save_status(self, bump=False, **changes):
        with self.lock:
            self.status.update(changes)
            self.status["updated"] = now()
            if bump:
                self.status["seq"] += 1
            if not self.opts.dry_run:
                write_json(self.status_path, self.status)

    def log(self, text):
        line = f"{now()} {text}"
        print(line, flush=True)

    def heartbeat(self):
        while not self.stopping:
            time.sleep(30)
            self.save_status()

    # ---- prompts -----------------------------------------------------------------------------
    def common_tail(self):
        return (
            f"Before each step, read `{self.factory}/STEER.md`. Its entries override the spec. "
            "Keep each shell command to one simple line. Put anything longer, or anything with nested quotes, "
            f"`$(...)`, redirection, or JSON, in a script under `{self.factory}/tmp/` and run it with `bash <path>`. "
            "Send JSON request bodies from files with `curl -d @<file>`. Commands are never approved interactively in this "
            "run: if the sandbox refuses one, don't work around it; say so in your final message."
        )

    def lane_head(self, lane):
        return (f"`cd {lane['path']}` and run `git rev-parse --show-toplevel`. "
                f"If it doesn't print `{lane['path']}`, stop and report it.\n\n")

    def package_text(self, p):
        files = p.get("files") or p.get("owns") or p.get("owned_files") or []
        check = p.get("done") or p.get("done_check") or p.get("doneCheck") or p.get("check") or "see the package text"
        return (f"Package `{p['id']}`:\n```json\n{json.dumps(p, indent=2)}\n```\n"
                f"Owned files: {', '.join(files) if isinstance(files, list) else files or 'see the package text'}\n"
                f"Done-check: {check}\n")

    def env_text(self, lane):
        parts = [f"Lane worktree: {lane['path']}"]
        if lane.get("port"):
            parts.append(f"port {lane['port']} (pass it on the start command)")
        if lane.get("db"):
            parts.append(f"its own database `{lane['db']}`")
        secrets = os.path.join(self.lanes_root, ".secrets.env")
        return (", ".join(parts) + ". Use local or sandbox services only and never print env values. "
                f"If `{secrets}` exists, load it with `set -a; . {secrets}; set +a` inside a script.\n")

    def tests_text(self, p):
        skill = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "SKILL.md")
        ids = p.get("tests") or []
        plan = os.path.join(self.factory, "TESTS.md")
        where = (f"This package's planned tests are entries {', '.join(map(str, ids))} in `{plan}`; read them in full. "
                 if ids and os.path.exists(plan) else "This package has no planned tests. ")
        return (where + f"The test rule is the \"Tests\" subsection of section 3 in `{skill}`: test only critical business, user, "
                "architecture, and transport rules, never mocks, copied constants, echoed stubs, existence checks, or greps, and name "
                "every test after the rule it protects, with at most one short comment line on why.\n")

    def build_prompt(self, p, lane, cycle, last):
        branch = f"factory/{p['id']}"
        start = (f"The driver has already checked out `{branch}` in this lane; confirm with `git branch --show-current`. "
                 f"If it shows another branch, run `git switch -q {branch}` before anything else.\n")
        if cycle == 1:
            start += "Then reset the lane's own database and run migrations and codegen.\n"
        fix = ("\nThe tester's last report is below. Fix every critical and high bug and every failing test in it; "
               "medium and low bugs are logged, not fixed.\n```json\n" + json.dumps(last, indent=2) + "\n```\n") if last else ""
        return (
            self.lane_head(lane)
            + f"You are the implementer for one package of a software factory run, cycle {cycle} of at most {self.opts.max_cycles}.\n"
            f"Spec: `{self.factory}/SPEC.md`. Feature branch: `{self.feature}`. Package branch: `{branch}`.\n"
            + self.env_text(lane) + "\n" + self.package_text(p) + "\n" + start + fix
            + "\n" + self.tests_text(p)
            + "Write exactly the planned tests, each named after its rule, plus one regression test for each critical or high bug the last "
            "report proved; add no others unless they guard a critical rule, and list those with the bug each catches. While you work, run only your "
            "package's tests and the typecheck; the merger runs the full suite. Commit only your files on the package branch. "
            "Finish within 20 minutes. "
            f"Never wait more than 10 minutes on one command: run it in the background with its output in `{self.factory}/tmp/`, "
            "commit what you have, and say what's still running. Commit after each working step, since an outage loses anything "
            "uncommitted. Your final message: what you built, the commits, and the done-check result, in under 150 words.\n\n"
            + self.common_tail()
        )

    def test_prompt(self, p, lane, last):
        prev = ("\nThe previous test report, for comparison:\n```json\n" + json.dumps(last, indent=2) + "\n```\n") if last else ""
        return (
            self.lane_head(lane)
            + f"You are the tester for one package of a software factory run. Spec and acceptance criteria: `{self.factory}/SPEC.md`.\n"
            + self.env_text(lane) + "\n" + self.package_text(p) + prev
            + "\n" + self.tests_text(p)
            + "Restart the app on the latest commit, run the package's tests and drive the feature, reproduce each bug twice, cite "
            "evidence, do not edit code except for this check: for each test the package added, break the code it protects the way "
            "its `TESTS.md` entry or regression bug says, run that test, confirm it fails, then restore the file from HEAD with a script that runs "
            "`git show HEAD:<path> > <path>` (`.git` is read-only in your sandbox, so don't use `git checkout`) and confirm "
            "`git diff --quiet` succeeds. A test that still passes, a planned test that's missing, or a test the rule says not to "
            "write is a high bug, and the fix for the last one is to delete it. Report every command you ran. If the app won't start or tests can't run, report that as a critical bug. "
            "Report within 5 minutes of the done-check passing, and drive the UI at most twice. If a blocking bug from the last "
            "report is still there, or fixing it needs an `AGENTS.md` or `CLAUDE.md` rule changed, a safety test removed, or work "
            "outside the package, set `decision` on that bug to a question for the user with a safe default. If the sandbox or the "
            "approval policy refuses a command, don't work around it: report a critical bug with the refused command as evidence "
            "and a `decision` asking the user to allow it. Severity: critical and high block the package; medium and low are logged. "
            "Set `decision` to null on bugs that need no answer from the user.\n"
            "Your final message is the JSON report only, matching the output schema.\n\n"
            + self.common_tail()
        )

    def merge_prompt(self, wave_no, ids):
        branches = "\n".join(f"- factory/{i}" for i in ids)
        return (
            self.lane_head(self.lane0)
            + f"You are the merger for wave {wave_no} of a software factory run. Spec: `{self.factory}/SPEC.md`.\n"
            f"This lane has `{self.feature}` checked out. Merge each of these clean package branches into it, one at a time, "
            "and nothing else:\n" + branches + "\n"
            "Resolve conflicts against the spec, and run the build and the full test suite after each merge. If a merge can't be made to "
            "pass, abort it, leave that branch unmerged, and continue with the next one. Commit every merge. "
            "Your final message: which branches merged, conflicts and how you resolved them, and the end of the build and test "
            "output, in under 200 words.\n\n" + self.common_tail()
        )

    # ---- codex exec --------------------------------------------------------------------------
    def rollout_mtime(self, thread_id, cache):
        if not thread_id:
            return 0
        path = cache.get("path")
        if not path:
            found = glob.glob(os.path.join(self.codex_home, "sessions", "*", "*", "*", f"rollout-*-{thread_id}.jsonl"))
            if not found:
                return 0
            path = cache["path"] = found[0]
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0

    def exec_agent(self, label, prompt, model, effort, lane, sandbox, timeout_min, schema=None, on_thread=None):
        """Run one `codex exec` worker. Returns {ok, thread_id, message, error, minutes}."""
        last = os.path.join(self.tmp, f"{label}.last")
        events = os.path.join(self.tmp, f"{label}.jsonl")
        cmd = [self.codex, "exec", "-m", model, "-c", f'model_reasoning_effort="{effort}"',
               "-c", 'approval_policy="never"', "-s", sandbox, "-C", lane["path"],
               "--add-dir", self.factory, "--add-dir", self.lanes_root]
        if sandbox == "workspace-write" and self.opts.network:
            cmd += ["-c", "sandbox_workspace_write.network_access=true"]
        if schema:
            cmd += ["--output-schema", schema]
        cmd += ["--json", "-o", last, "--thread-source", f"factory:{self.run_tag}:{label}", prompt]
        if self.opts.dry_run:
            print("  $ " + shlex.join(cmd[:-1]) + " '<prompt: %d chars>' </dev/null" % len(prompt))
            return {"ok": False, "dry_run": True}
        for path in (last, events):
            try:
                os.remove(path)
            except OSError:
                pass
        with open(os.path.join(self.tmp, f"{label}.prompt.md"), "w") as handle:
            handle.write(prompt)
        result = {"ok": False, "thread_id": None, "message": None, "error": None}
        state = {"activity": time.time(), "failed": None}
        started = time.time()
        env = dict(os.environ, FACTORY_WORKER="1")
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=open(os.path.join(self.tmp, f"{label}.err"), "w"),
                                    env=env, start_new_session=True, text=True, errors="replace")
        except OSError as error:
            result["error"] = f"couldn't start codex: {error}"
            return result
        with self.lock:
            self.children.add(proc)

        def reader():
            with open(events, "w") as out:
                for line in proc.stdout:
                    out.write(line)
                    out.flush()
                    state["activity"] = time.time()
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    kind = event.get("type")
                    if kind == "thread.started" and event.get("thread_id"):
                        result["thread_id"] = event["thread_id"]
                        if on_thread:
                            on_thread(event["thread_id"])
                    elif kind in ("turn.failed", "error"):
                        err = event.get("error") or event.get("message") or event
                        state["failed"] = json.dumps(err)[:500] if not isinstance(err, str) else err[:500]

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        cache, killed = {}, None
        while proc.poll() is None:
            time.sleep(self.opts.poll)
            elapsed = time.time() - started
            idle = time.time() - max(state["activity"], self.rollout_mtime(result["thread_id"], cache))
            if self.stopping:
                killed = "driver stopped"
            elif elapsed > timeout_min * 60:
                killed = f"timed out after {timeout_min} minutes"
            elif idle > self.opts.stall * 60:
                killed = f"hung: no events and no transcript writes for {self.opts.stall} minutes"
            if killed:
                self.kill(proc)
                break
        proc.wait()
        thread.join(timeout=5)
        with self.lock:
            self.children.discard(proc)
        result["minutes"] = round((time.time() - started) / 60, 1)
        try:
            result["message"] = open(last, errors="replace").read()
        except OSError:
            pass
        if killed:
            result["error"] = killed
        elif proc.returncode != 0:
            result["error"] = state["failed"] or f"codex exited with {proc.returncode}; see {label}.err"
        elif state["failed"]:
            result["error"] = state["failed"]
        else:
            result["ok"] = True
        return result

    def kill(self, proc):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except OSError:
                return
            try:
                proc.wait(timeout=10)
                return
            except subprocess.TimeoutExpired:
                continue

    # ---- the loop ----------------------------------------------------------------------------
    def set_lane(self, lane, **info):
        with self.lock:
            self.status["lanes"][lane["name"]] = dict({"path": lane["path"], "package": None}, **info)
        self.save_status()

    def record_thread(self, label, model, effort, lane):
        def record(thread_id):
            with self.lock:
                self.status["threads"].append({"label": label, "thread_id": thread_id, "model": model,
                                               "effort": effort, "lane": lane["name"], "started": now()})
                info = self.status["lanes"].get(lane["name"]) or {}
                if info.get("label") == label:
                    info["thread_id"] = thread_id
            self.save_status()
        return record

    def finish(self, p, lane, cycle, status, reports, agents, note=None):
        row = {"runId": self.run_id, "platform": "codex", "id": p["id"], "cycle": cycle, "status": status,
               "lane": lane["name"], "finished": now(), "agents": agents, "reports": reports}
        if note:
            row["note"] = note
        with self.lock:
            self.latest[p["id"]] = status
            if not self.opts.dry_run:
                with open(self.results_path, "a") as handle:
                    handle.write(json.dumps(row) + "\n")
            self.status["packages"][p["id"]] = {"status": status, "cycle": cycle, "lane": lane["name"],
                                                "note": note, "finished": row["finished"]}
        self.log(f"{p['id']}: {status} after {cycle} cycle(s) in {lane['name']}" + (f" ({note})" if note else ""))
        self.save_status(bump=True)
        return row

    def prepare_lane(self, pid, lane):
        """Package start, done by the driver under one lock so lanes never race on branches: commit leftovers in
        this lane as wip, take the package branch back from any other lane that still holds it (a re-run can put a
        package in a different lane, and git won't check one branch out in two worktrees), then switch to it.
        Returns an error string, or None."""
        branch = f"factory/{pid}"
        def git(path, *a):
            return subprocess.run(["git", "-C", path, *a], capture_output=True, text=True)
        def stash_wip(path):
            git(path, "add", "-u")
            if git(path, "diff", "--cached", "--quiet").returncode != 0:
                git(path, "commit", "-qm", "wip: interrupted")
        with self.git_lock:
            listing = git(lane["path"], "worktree", "list", "--porcelain").stdout
            for block in listing.split("\n\n"):
                fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
                path = fields.get("worktree")
                if fields.get("branch") != f"refs/heads/{branch}" or not path:
                    continue
                if os.path.realpath(path) in (os.path.realpath(lane["path"]), os.path.realpath(self.lane0["path"])):
                    continue
                stash_wip(path)
                git(path, "switch", "-q", "--detach")
                self.log(f"{pid}: detached {branch} from {path} so {lane['name']} can use it")
            stash_wip(lane["path"])
            switched = git(lane["path"], "switch", "-q", branch)
            if switched.returncode != 0:
                switched = git(lane["path"], "switch", "-qc", branch, self.feature)
            if switched.returncode != 0:
                return f"couldn't switch {lane['name']} to {branch}: {switched.stderr.strip()[:300]}"
        return None

    def run_package(self, p, lane):
        pid, reports, agents, cycle = p["id"], [], [], 0
        bad_deps = [d for d in p.get("deps") or [] if self.latest.get(d) not in (None, "clean")]
        if bad_deps:
            return self.finish(p, lane, 0, "blocked", reports, agents, f"depends on {', '.join(bad_deps)}")
        with self.lock:
            self.latest.pop(pid, None)
        if not self.opts.dry_run:
            error = self.prepare_lane(pid, lane)
            if error:
                return self.finish(p, lane, 0, "unverified", reports, agents, error)
        part = label_part(pid)
        while cycle < self.opts.max_cycles:
            cycle += 1
            model, effort = self.ladder[min(cycle, len(self.ladder)) - 1]
            label = f"{part}_build_{cycle}"
            self.set_lane(lane, package=pid, cycle=cycle, role="build", label=label, model=model, effort=effort, since=now())
            if self.opts.dry_run:
                print(f"{pid} cycle {cycle} in {lane['name']}: build on {model} {effort}")
            built = self.exec_agent(label, self.build_prompt(p, lane, cycle, reports[-1] if reports else None),
                                    model, effort, lane, self.builder_sandbox, self.opts.timeout,
                                    on_thread=self.record_thread(label, model, effort, lane))
            agents.append({"label": label, "role": "build", "model": model, "effort": effort,
                           "thread_id": built.get("thread_id"), "minutes": built.get("minutes"), "error": built.get("error")})
            if built.get("dry_run"):
                tmodel, teffort = self.tester
                print(f"{pid} cycle {cycle} in {lane['name']}: test on {tmodel} {teffort}")
                self.exec_agent(f"{part}_test_{cycle}", "", tmodel, teffort, lane, "workspace-write", 0, self.schema_path)
                return None
            if self.stopping:
                return None
            if not built["ok"]:
                return self.finish(p, lane, cycle, "unverified", reports, agents, f"builder: {built['error']}")
            label = f"{part}_test_{cycle}"
            tmodel, teffort = self.tester
            self.set_lane(lane, package=pid, cycle=cycle, role="test", label=label, model=tmodel, effort=teffort, since=now())
            tested = self.exec_agent(label, self.test_prompt(p, lane, reports[-1] if reports else None),
                                     tmodel, teffort, lane, "workspace-write", self.opts.test_timeout, self.schema_path,
                                     on_thread=self.record_thread(label, tmodel, teffort, lane))
            agents.append({"label": label, "role": "test", "model": tmodel, "effort": teffort,
                           "thread_id": tested.get("thread_id"), "minutes": tested.get("minutes"), "error": tested.get("error")})
            if self.stopping:
                return None
            report = normalize_report(tested.get("message")) if tested["ok"] else None
            if not report:
                return self.finish(p, lane, cycle, "unverified", reports, agents,
                                   f"tester: {tested.get('error') or 'no valid BUGS report'}")
            reports.append(report)
            asks = [b for b in report["bugs"] if b.get("decision")]
            if asks:
                with self.lock:
                    for b in asks:
                        self.status["decisions"].append({"package": pid, "cycle": cycle, "severity": b["severity"],
                                                         "title": b.get("title"), "decision": b["decision"],
                                                         "stops_package": severe(b), "asked": now()})
                self.save_status(bump=True)
            if any(severe(b) for b in asks):
                return self.finish(p, lane, cycle, "needs-decision", reports, agents)
            if blocking(report):
                continue
            return self.finish(p, lane, cycle, "clean" if proven(report) else "unverified", reports, agents,
                               None if proven(report) else "the report has no proof that testing ran")
        return self.finish(p, lane, cycle, "blocked", reports, agents, f"still blocking after {cycle} cycles")

    def lane_worker(self, lane, queue):
        while not self.stopping:
            with self.lock:
                if not queue:
                    break
                p = queue.pop(0)
            try:
                self.run_package(p, lane)
            except Exception as error:  # one package's crash must not stop the lane
                self.finish(p, lane, 0, "unverified", [], [], f"driver error: {error!r}")
        self.set_lane(lane, package=None)

    def git(self, *args):
        return subprocess.run(["git", "-C", self.lane0["path"], *args], capture_output=True, text=True)

    def unmerged(self, ids):
        out = []
        for i in ids:
            if self.git("rev-parse", "-q", "--verify", f"refs/heads/factory/{i}").returncode != 0:
                continue  # no branch: nothing to merge
            if self.git("merge-base", "--is-ancestor", f"factory/{i}", "HEAD").returncode != 0:
                out.append(i)
        return out

    def merge_wave(self, wave_no, wave):
        clean = [p["id"] for p in wave if self.latest.get(p["id"]) == "clean"]
        if self.opts.dry_run:
            model, effort = self.merger
            print(f"wave {wave_no}: merge the wave's clean packages in {self.lane0['name']} on {model} {effort}")
            self.exec_agent(f"merge_wave_{wave_no}", "", model, effort, self.lane0, self.builder_sandbox, 0)
            return True
        if not clean:
            return True
        todo = self.unmerged(clean)
        if not todo:
            return True
        model, effort = self.merger
        label = f"merge_wave_{wave_no}"
        if any(t["label"] == label for t in self.status["threads"]):
            label += "_" + datetime.now(timezone.utc).strftime("%H%M%S")
        self.log(f"wave {wave_no}: merging {', '.join(todo)} in {self.lane0['name']}")
        entry = {"wave": wave_no, "label": label, "packages": todo, "state": "running", "started": now()}
        with self.lock:
            self.status["merges"].append(entry)
        self.save_status(bump=True)
        merged = self.exec_agent(label, self.merge_prompt(wave_no, todo), model, effort, self.lane0,
                                 self.builder_sandbox, self.opts.merge_timeout,
                                 on_thread=self.record_thread(label, model, effort, self.lane0))
        left = self.unmerged(todo)
        with self.lock:
            entry.update(state="done" if not left else "incomplete", unmerged=left, thread_id=merged.get("thread_id"),
                         error=merged.get("error"), finished=now(), minutes=merged.get("minutes"))
        self.save_status(bump=True)
        self.log(f"wave {wave_no}: merge {entry['state']}" + (f", unmerged: {', '.join(left)}" if left else ""))
        return not left

    def stop(self, *_):
        self.stopping = True
        with self.lock:
            for proc in list(self.children):
                self.kill(proc)

    def main(self):
        os.makedirs(self.tmp, exist_ok=True)
        self.schema_path = os.path.join(self.tmp, "bugs.schema.json")
        with open(self.schema_path, "w") as handle:
            json.dump(bugs_schema(), handle, indent=2)
        old = read_json(self.status_path, {}) or {}
        if not self.opts.dry_run and old.get("state") == "running" and old.get("pid") != os.getpid() and pid_alive(old.get("pid")):
            sys.exit(f"another build driver is running (pid {old['pid']}); use --watch to follow it")
        if not self.feature:
            sys.exit("run.json has no feature branch; pass --feature")
        if os.environ.get("CODEX_SANDBOX") and not self.opts.dry_run and not self.opts.allow_sandboxed:
            sys.exit("This driver is running inside the Codex sandbox, and its workers would inherit it: no writes to the "
                     "lanes, a read-only .git, and maybe no network. Run this one command with escalated permissions "
                     "(outside the sandbox), or pass --allow-sandboxed if the sandbox is set up for it.")
        if not self.opts.dry_run:
            self.record_run()
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        self.log(f"run {self.run_id}: {len(self.waves)} wave(s), lanes {', '.join(l['name'] for l in self.lanes)}, "
                 f"ladder {self.ladder}, builder sandbox {self.builder_sandbox}, codex {self.codex}")
        self.save_status(bump=True, state="running")
        if not self.opts.dry_run:
            threading.Thread(target=self.heartbeat, daemon=True).start()
        outcome = "done"
        for wave_no, wave in self.waves:
            if self.stopping:
                break
            todo = [p for p in wave if self.latest.get(p["id"]) != "clean"]
            for p in wave:
                if p not in todo:
                    self.status["packages"].setdefault(p["id"], {"status": "clean", "skipped": "clean in an earlier run"})
            self.log(f"wave {wave_no}: {len(todo)} to build, {len(wave) - len(todo)} already clean")
            self.save_status(bump=True, wave=wave_no)
            queue = list(todo)
            workers = [threading.Thread(target=self.lane_worker, args=(lane, queue)) for lane in self.lanes]
            for t in workers:
                t.start()
            for t in workers:
                while t.is_alive():
                    t.join(timeout=1)
            if self.stopping:
                break
            if not self.merge_wave(wave_no, wave):
                outcome = "merge-incomplete"
                break
        state = "stopped" if self.stopping else outcome
        self.stopping = True
        self.save_status(bump=True, state=state, finished=now())
        summary = {}
        for wave_no, wave in self.waves:
            for p in wave:
                summary[p["id"]] = self.latest.get(p["id"]) or "not run"
        self.log(f"{state}: " + ", ".join(f"{k} {v}" for k, v in summary.items()))
        return 0 if state == "done" else 1


def watch(opts):
    """Block until codex-status.json changes (a package finished, a decision, a merge, or the driver ended),
    or the time runs out; then print a short status. Codex has no Monitor tool; the lead runs this instead."""
    path = os.path.join(os.path.abspath(opts.factory), "codex-status.json")
    first = read_json(path, {}) or {}
    seq, deadline = first.get("seq"), time.time() + opts.watch * 60
    status = first
    while time.time() < deadline:
        status = read_json(path, {}) or {}
        if status.get("seq") != seq or status.get("state") != "running" or not pid_alive(status.get("pid")):
            break
        time.sleep(5)
    if not status:
        print("no codex-status.json yet: the driver hasn't started")
        return 1
    state = status.get("state")
    if state == "running" and not pid_alive(status.get("pid")):
        state = f"dead (pid {status.get('pid')} is gone; relaunch the driver, it skips clean packages)"
    print(f"driver {state}, wave {status.get('wave')}, updated {status.get('updated')}")
    for name, lane in sorted((status.get("lanes") or {}).items()):
        if lane.get("package"):
            print(f"  {name}: {lane['package']} {lane.get('role')} {lane.get('cycle')} on {lane.get('model')} "
                  f"{lane.get('effort')} since {lane.get('since')} thread {lane.get('thread_id')}")
        else:
            print(f"  {name}: idle")
    for pid, info in sorted((status.get("packages") or {}).items()):
        print(f"  {pid}: {info.get('status')}" + (f" ({info['note']})" if info.get("note") else ""))
    for d in status.get("decisions") or []:
        print(f"  decision [{d['package']}, {d['severity']}{', stops the package' if d.get('stops_package') else ''}]: {d['decision']}")
    for m in status.get("merges") or []:
        print(f"  merge wave {m['wave']}: {m['state']}" + (f", unmerged {m.get('unmerged')}" if m.get("unmerged") else ""))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--factory", default=".factory")
    ap.add_argument("--waves", help="JSON text or a path; default: <factory>/packages.json")
    ap.add_argument("--wave", type=int, action="append", help="run only this wave, 1-based; repeatable")
    ap.add_argument("--lanes", help="comma-separated lane numbers from .factory/manifest, or absolute worktree paths")
    ap.add_argument("--merge-lane", help="lane 0 (number or path) for the merger; default 0")
    ap.add_argument("--max-cycles", type=int, default=3, help="3 on M; 5 or 10 on L")
    ap.add_argument("--workers", choices=sorted(WORKER_TIER), help="luna (default) or terra; default from run.json workers")
    ap.add_argument("--feature", help="feature branch, if run.json has none")
    ap.add_argument("--codex", help=f"codex binary; default codex on PATH, else {APP_CODEX}")
    ap.add_argument("--sandbox", default="auto", choices=["auto", "workspace-write", "danger-full-access"],
                    help="sandbox for builders and the merger; auto needs a git allow rule (testers always use workspace-write)")
    ap.add_argument("--allow-sandboxed", action="store_true", help="run even though CODEX_SANDBOX is set")
    ap.add_argument("--no-network", dest="network", action="store_false", help="keep network off in workspace-write")
    ap.add_argument("--timeout", type=float, default=30, help="minutes per builder")
    ap.add_argument("--test-timeout", type=float, default=20, help="minutes per tester")
    ap.add_argument("--merge-timeout", type=float, default=60, help="minutes per merge agent")
    ap.add_argument("--stall", type=float, default=15, help="minutes without events or transcript writes before an agent counts as hung")
    ap.add_argument("--poll", type=float, default=2, help=argparse.SUPPRESS)
    ap.add_argument("--dry-run", action="store_true", help="print the plan and codex commands; run nothing and write only the schema file")
    ap.add_argument("--watch", type=float, metavar="MIN", help="wait up to MIN minutes for news from a running driver, then print status")
    opts = ap.parse_args()
    if opts.watch is not None:
        return watch(opts)
    return Driver(opts).main()


if __name__ == "__main__":
    sys.exit(main())
