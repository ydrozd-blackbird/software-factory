#!/usr/bin/env python3
"""Build an agent ledger for a software factory run from Claude Code's or Codex's own transcripts.

Reads only labels, models, timings, token counts, and tool-call counts. It never
copies prompts, agent output, or tool arguments into the ledger.

    python3 ledger.py --factory .factory --title "Agent Ledger"

The platform comes from run.json "platform" ("claude" or "codex"), else from where the
run's session ids resolve, and --platform overrides both. Codex rollouts are read from
$CODEX_HOME (default ~/.codex), live and archived.
"""
import argparse, datetime as dt, glob, html, json, os, re, subprocess, sys

ROLE_COLORS = {"fable": "--fable", "opus": "--opus", "sonnet": "--sonnet", "haiku": "--haiku"}
# Claude API list prices in USD per million tokens for Haiku 5.5, Sonnet 5.5, Opus 5.5,
# and Fable 5.2: input, output, cache read. Haiku's second row applies to prompts over
# 100K tokens. Cache writes are priced at 1.25x input. Edit these if prices change.
PRICES = {
    "haiku": ((0.10, 0.50, 0.01), (0.50, 2.50, 0.05)),
    "sonnet": ((2.0, 10.0, 0.10),),
    "opus": ((4.0, 20.0, 0.20),),
    "fable": ((8.0, 40.0, 0.20),),
}
LONG_PROMPT = 100_000
IDLE_MINUTES = 10
FIRST_COMMIT_TARGETS = {"S": 15, "M": 30}

# OpenAI API Standard-tier list prices in USD per million tokens: input, cached input,
# output; the second row applies to prompts over 272K input tokens. Reasoning tokens are
# inside output. No cache-write surcharge. From developers.openai.com/api/docs/pricing,
# 2026-11-12. Edit these if prices change. Models not listed show n/a.
CODEX_PRICES = {
    "gpt-6-astra": ((10.00, 1.00, 50.00), (20.00, 2.00, 75.00)),
    "gpt-6.1-sol": ((2.00, 0.10, 10.00), (4.00, 0.20, 15.00)),
    "gpt-6.1-terra": ((1.00, 0.05, 5.00), (2.00, 0.10, 7.50)),
    "gpt-6-sol": ((2.00, 0.20, 10.00), (4.00, 0.40, 15.00)),
    "gpt-6-luna": ((0.10, 0.01, 0.50), (0.20, 0.02, 0.75)),
    "gpt-5.6-sol": ((4.00, 0.40, 20.00), (8.00, 0.80, 30.00)),
    "gpt-5.6-terra": ((2.00, 0.20, 12.00), (4.00, 0.40, 18.00)),
    "gpt-5.6-luna": ((0.20, 0.02, 1.20), (0.40, 0.04, 1.80)),
    "gpt-5.5": ((5.00, 0.50, 30.00), (10.00, 1.00, 45.00)),
    "gpt-5.4": ((2.50, 0.25, 15.00), (5.00, 0.50, 22.50)),
    "gpt-5.4-mini": ((0.75, 0.075, 4.50),),
    "gpt-5.3-codex": ((1.75, 0.175, 14.00),),
}
CODEX_LONG_PROMPT = 272_000
# The Fast (priority) tier is 2x Standard. Rollouts don't record the tier, so it's a run-level flag.
FAST_MULTIPLIER = 2.0
# Codex model tiers drawn in the four Claude colour slots.
CODEX_SLOTS = (("astra", "fable"), ("sol", "opus"), ("terra", "sonnet"), ("luna", "haiku"), ("mini", "haiku"))
CODEX_TOOL_ITEMS = {"function_call", "custom_tool_call", "web_search_call", "tool_search_call", "local_shell_call"}
# Phase from a Codex agent's label, first match wins. Claude agents get theirs from the workflow journal.
PHASE_BY_LABEL = (
    (r"^research\b", "Research"),
    (r"\b(architect|spec)\b", "Spec"),
    (r"^solo critic\b", "Test"),
    (r"\bcritic\b", "Spec"),
    (r"\b(build|fix)\b", "Build"),
    (r"\b(test|tester|verify)\b", "Test"),
    (r"\bmerge\b", "Merge"),
    (r"\baccept(ance)?\b", "Accept"),
)


def parse_time(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def find_sessions(args, run):
    """Session folders that ran this factory: named ones, the lead's own, and any holding its workflows."""
    if args.session_dir:
        return [args.session_dir]
    config = os.environ.get("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude"))
    root = os.path.join(config, "projects")
    ids = list(args.session_id or [])
    if not ids:
        # run.json lists every session that led the run; without it, assume the lead runs this script.
        ids = [s for s in run.get("sessions") or [] if isinstance(s, str)] or [os.environ.get("CLAUDE_CODE_SESSION_ID", "")]
    found = []
    def add(folder):
        if os.path.isdir(folder) and folder not in found:
            found.append(folder)
    for sid in ids:
        if re.fullmatch(r"[A-Za-z0-9-]+", sid or ""):
            for folder in glob.glob(os.path.join(root, "*", sid)):
                add(folder)
    for workflow in run.get("workflows") or []:
        run_id = workflow.get("runId") if isinstance(workflow, dict) else None
        if re.fullmatch(r"[A-Za-z0-9_-]+", run_id or ""):
            for folder in glob.glob(os.path.join(root, "*", "*", "subagents", "workflows", run_id)):
                add(os.path.dirname(os.path.dirname(os.path.dirname(folder))))
    if found:
        return found
    # Last resort: the transcript written most recently for this directory, which may be another session.
    project = os.path.join(root, re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()))
    logs = sorted(glob.glob(project + "/*.jsonl"), key=os.path.getmtime)
    if not logs:
        sys.exit(f"No session found for this run in {root}. Pass --session-dir or --session-id.")
    print(f"Warning: no session recorded for this run; using the newest one in {project}. "
          "Pass --session-id if that's wrong.", file=sys.stderr)
    return [logs[-1][: -len(".jsonl")]]


def read_agent(path):
    """Summarize one agent transcript. Repeated message ids count once."""
    start = end = model = None
    tools = 0
    usage = {}
    for line in open(path, errors="ignore"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        stamp = row.get("timestamp")
        if stamp:
            start = start or stamp
            end = stamp
        message = row.get("message") or {}
        if row.get("type") != "assistant":
            continue
        model = message.get("model") or model
        if message.get("id") and message.get("usage"):
            usage[message["id"]] = message["usage"]
        content = message.get("content")
        if isinstance(content, list):
            tools += sum(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)
    return {
        "start": start,
        "end": end,
        "model": model or "unknown",
        "tool_calls": tools,
        "output_tokens": sum(u.get("output_tokens", 0) for u in usage.values()),
        "cost": cost(model or "", usage.values()),
    }


def cost(model, usages):
    """Estimated USD at list prices, or None for a model with no price."""
    tiers = PRICES.get(family(model))
    if not tiers:
        return None
    total = 0.0
    for u in usages:
        fresh = u.get("input_tokens", 0) or 0
        written = u.get("cache_creation_input_tokens", 0) or 0
        read = u.get("cache_read_input_tokens", 0) or 0
        prompt = fresh + written + read
        rate_in, rate_out, rate_read = tiers[1 if len(tiers) > 1 and prompt > LONG_PROMPT else 0]
        total += (fresh * rate_in + written * rate_in * 1.25 + read * rate_read + (u.get("output_tokens", 0) or 0) * rate_out) / 1e6
    return round(total, 4)


def money(value):
    return "n/a" if value is None else f"${value:,.2f}"


def total_cost(rows):
    priced = [r["cost"] for r in rows if r.get("cost") is not None]
    return sum(priced) if priced else None


def collect(sessions, since):
    agents = {}
    journals = [j for session in sessions for j in glob.glob(session + "/subagents/workflows/*/journal.jsonl")]
    directs = [a for session in sessions for a in glob.glob(session + "/subagents/agent-*.jsonl")]
    for journal in journals:
        folder = os.path.dirname(journal)
        for line in open(journal, errors="ignore"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") != "started" or not row.get("agentId"):
                continue
            path = os.path.join(folder, f"agent-{row['agentId']}.jsonl")
            if os.path.exists(path):
                agents[path] = (row.get("label") or row["agentId"], row.get("phase") or "Workflow")
    for path in directs:
        meta = path[: -len(".jsonl")] + ".meta.json"
        label = os.path.basename(path)[6:-6]
        try:
            label = json.load(open(meta)).get("description") or label
        except (OSError, ValueError):
            pass
        agents.setdefault(path, (label, "Direct"))

    cutoff = parse_time(since) if since else None
    rows = []
    for path, (label, phase) in agents.items():
        row = read_agent(path)
        if not row["start"] or (cutoff and parse_time(row["start"]) < cutoff):
            continue
        row.update(label=label, phase=phase)
        row["minutes"] = round((parse_time(row["end"]) - parse_time(row["start"])).total_seconds() / 60, 1)
        rows.append(row)
    return sorted(rows, key=lambda r: r["start"])


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def codex_index(home=None):
    """{thread id: (path, session_meta payload)} for every rollout, live and archived.

    Reads only the first line of each file."""
    home = home or codex_home()
    paths = glob.glob(os.path.join(home, "sessions", "*", "*", "*", "rollout-*.jsonl"))
    paths += glob.glob(os.path.join(home, "archived_sessions", "rollout-*.jsonl"))
    index = {}
    for path in sorted(paths):
        try:
            with open(path, errors="ignore") as handle:
                row = json.loads(handle.readline())
        except (OSError, ValueError):
            continue
        meta = row.get("payload") if isinstance(row, dict) else None
        if row.get("type") == "session_meta" and isinstance(meta, dict) and meta.get("id"):
            index.setdefault(meta["id"], (path, meta))
    return index


def spawn_parent(meta):
    """The thread that spawned this one with spawn_agent, if any."""
    source = meta.get("source")
    if isinstance(source, dict):
        return ((source.get("subagent") or {}).get("thread_spawn") or {}).get("parent_thread_id")
    return None


def codex_turn_ids(path):
    ids = set()
    with open(path, errors="ignore") as handle:
        for line in handle:
            if '"turn_id"' not in line:
                continue
            try:
                payload = json.loads(line).get("payload") or {}
            except (ValueError, AttributeError):
                continue
            if isinstance(payload, dict) and payload.get("turn_id"):
                ids.add(payload["turn_id"])
    return ids


def codex_cost(model, requests, fast=False):
    """Estimated USD for [(input incl. cached, cached, output)] per model request, or None if unpriced."""
    lowered = (model or "").lower()
    key = next((k for k in sorted(CODEX_PRICES, key=len, reverse=True) if lowered == k or lowered.startswith(k + "-")), None)
    if not key:
        return None
    tiers = CODEX_PRICES[key]
    total = 0.0
    for prompt, cached, out in requests:
        rate_in, rate_cached, rate_out = tiers[1 if len(tiers) > 1 and prompt > CODEX_LONG_PROMPT else 0]
        total += ((prompt - cached) * rate_in + cached * rate_cached + out * rate_out) / 1e6
    return round(total * (FAST_MULTIPLIER if fast else 1), 4)


def replay_end(rows, meta, index):
    """Index of the first row this agent produced itself.

    A forked subagent's rollout opens with a replay of its parent's history, including the
    parent's cumulative token totals, all stamped at spawn time. Newer Codex marks where the
    replay ends with subagent_history_start_ordinal. Otherwise the replay ends at the first
    turn id the parent never used, or, without the parent's file, after the spawn second."""
    ordinal = meta.get("subagent_history_start_ordinal")
    if isinstance(ordinal, int):
        return next((i for i, r in enumerate(rows) if isinstance(r.get("ordinal"), int) and r["ordinal"] >= ordinal), len(rows))
    replayed = [
        (r.get("payload") or {}).get("id")
        for r in rows[1:]
        if r.get("type") == "session_meta" and isinstance(r.get("payload"), dict)
    ]
    parent_id = meta.get("forked_from_id") or next((i for i in replayed if i and i != meta.get("id")), None)
    if not parent_id:
        return 0
    parent = index.get(parent_id)
    if parent:
        seen = codex_turn_ids(parent[0])
        return next(
            (i for i, r in enumerate(rows)
             if isinstance(r.get("payload"), dict) and r["payload"].get("turn_id") and r["payload"]["turn_id"] not in seen),
            len(rows),
        )
    try:
        spawned = parse_time(meta.get("timestamp") or rows[0].get("timestamp")).replace(microsecond=0)
    except (TypeError, ValueError, AttributeError):
        return 0
    for i, r in enumerate(rows):
        try:
            if r.get("timestamp") and parse_time(r["timestamp"]).replace(microsecond=0) > spawned:
                return i
        except ValueError:
            continue
    return len(rows)


def read_codex_agent(path, meta, index, fast=False):
    """Summarize one Codex rollout like read_agent(). Tokens count only when the cumulative total grows."""
    rows = []
    with open(path, errors="ignore") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    start_at = replay_end(rows, meta, index)
    # Totals carried in by the replay are the baseline, not this agent's spend.
    previous = 0
    for row in rows[:start_at]:
        payload = row.get("payload") or {}
        if isinstance(payload, dict) and payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
            previous = (payload["info"].get("total_token_usage") or {}).get("total_tokens", 0) or previous
    start = end = None
    model = meta.get("model")
    effort = None
    tools = 0
    by_model = {}
    tokens = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}
    for row in rows[start_at:]:
        kind = row.get("type")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        if kind == "session_meta":
            continue
        stamp = row.get("timestamp")
        if stamp:
            start = start or stamp
            end = stamp
        if kind == "turn_context":
            model = payload.get("model") or model
            effort = payload.get("effort") or effort
        elif kind == "response_item" and payload.get("type") in CODEX_TOOL_ITEMS:
            tools += 1
        elif kind == "event_msg" and payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
            total = (payload["info"].get("total_token_usage") or {}).get("total_tokens", 0) or 0
            if total <= previous:  # a repeated event, or the replayed baseline
                continue
            previous = total
            last = payload["info"].get("last_token_usage") or {}
            for key in tokens:
                tokens[key] += last.get(key, 0) or 0
            by_model.setdefault(model or "unknown", []).append(
                (last.get("input_tokens", 0) or 0, last.get("cached_input_tokens", 0) or 0, last.get("output_tokens", 0) or 0)
            )
    costs = [codex_cost(m, requests, fast) for m, requests in by_model.items()]
    return {
        "start": start,
        "end": end,
        "model": model or "unknown",
        "effort": effort,
        "tool_calls": tools,
        "output_tokens": tokens["output_tokens"],
        "tokens": tokens,
        "cost": None if any(c is None for c in costs) else round(sum(costs), 4),
    }


def codex_tags(run):
    """Thread-source prefixes that mark this run's `codex exec` workers, factory:<tag>[:<label>].

    The tag is run.json run_tag, else `started` as written or with only its letters and digits kept."""
    names = [run.get(key) for key in ("run_tag", "started", "run_id", "runId")]
    if isinstance(run.get("started"), str):
        names.append(re.sub(r"[^0-9A-Za-z]", "", run["started"]))
    return list(dict.fromkeys(f"factory:{n}" for n in names if isinstance(n, str) and n))


def codex_label(meta, tags=()):
    """The spawn task_name (agent_path), else the exec tag's label, else the nickname, as words."""
    path = meta.get("agent_path") or ""
    source = meta.get("source")
    if not path and isinstance(source, dict):
        path = ((source.get("subagent") or {}).get("thread_spawn") or {}).get("agent_path") or ""
    label = path.rstrip("/").rsplit("/", 1)[-1] if path.strip("/") else ""
    tag = meta.get("thread_source") or ""
    if not label and isinstance(tag, str):
        label = next((tag[len(t) + 1:] for t in tags if tag.startswith(t + ":")), "")
        if not label and tag.startswith("factory:"):
            label = tag.rsplit(":", 1)[-1]
    if not label:
        thread_spawn = ((source.get("subagent") or {}).get("thread_spawn") or {}) if isinstance(source, dict) else {}
        label = meta.get("agent_nickname") or thread_spawn.get("agent_nickname") or meta.get("agent_role") or str(meta.get("id", ""))[-8:]
    # "p1_build_2" -> "p1 build 2", keeping underscores inside the package id so package costs match.
    package = re.match(r"^(.+?)[_\s]+(build|test|fix)[_\s]+(\d+)$", label.strip())
    if package:
        return f"{package.group(1)} {package.group(2)} {package.group(3)}"
    return re.sub(r"[_\s]+", " ", label).strip()


def codex_phase(label, fallback):
    for pattern, phase in PHASE_BY_LABEL:
        if re.search(pattern, label, re.I):
            return phase
    return fallback


def codex_lane_roots(run, factory):
    """Folders the lanes run in: run.json's lane roots, else <repo>-lanes next to the repo."""
    roots = []
    for key in ("lane_roots", "lanes_root", "lane_root"):
        value = run.get(key)
        values = value if isinstance(value, list) else [value]
        roots += [v for v in values if isinstance(v, str) and v]
    repo = os.path.dirname(os.path.abspath(factory)) if factory else (git("rev-parse", "--show-toplevel") or "").strip()
    if repo:
        roots.append(repo.rstrip(os.sep) + "-lanes")
    return [os.path.realpath(r) for r in roots]


def codex_leads(args, run, index):
    """Thread ids that led the run: --session-id, run.json sessions, or $CODEX_THREAD_ID."""
    ids = list(args.session_id or [])
    if not ids:
        ids = [s for s in run.get("sessions") or [] if isinstance(s, str)]
    if not ids:
        ids = [os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID") or ""]
    ids = [i for i in ids if i in index]
    if ids:
        return ids
    # Last resort: the newest interactive rollout in this directory, which may be another session.
    here = os.path.realpath(os.getcwd())
    mine = [
        (meta.get("timestamp") or "", tid)
        for tid, (_, meta) in index.items()
        if meta.get("source") != "exec" and not spawn_parent(meta) and os.path.realpath(meta.get("cwd") or "/") == here
    ]
    if not mine:
        return []
    print("Warning: no Codex session recorded for this run; using the newest one for this directory. "
          "Pass --session-id if that's wrong.", file=sys.stderr)
    return [max(mine)[1]]


def collect_codex(args, run, since, fast=False):
    """Every agent in a Codex run, as rows like collect() builds; the leads aren't counted.

    Agents are spawn_agent descendants of a lead at any depth; `codex exec` workers tagged
    --thread-source factory:<run started>:<label> or listed in run.json sessions_exec; untagged
    exec runs in a lane folder that started after the run did; and their own descendants."""
    index = codex_index()
    leads = codex_leads(args, run, index)
    tags = codex_tags(run)
    roots = codex_lane_roots(run, args.factory)
    cutoff = parse_time(since) if since else None

    def started_after(meta):
        try:
            return cutoff is not None and parse_time(meta.get("timestamp") or "") >= cutoff
        except ValueError:
            return False

    children = {}
    for tid, (_, meta) in index.items():
        parent = spawn_parent(meta)
        if parent:
            children.setdefault(parent, []).append(tid)
    picked = {}
    explicit = {s for s in run.get("sessions_exec") or [] if isinstance(s, str)}
    for tid, (_, meta) in index.items():
        tag = meta.get("thread_source") if isinstance(meta.get("thread_source"), str) else ""
        cwd = os.path.realpath(meta.get("cwd") or "/")
        if tid in explicit or any(tag == t or tag.startswith(t + ":") for t in tags):
            picked[tid] = "Exec"
        elif (meta.get("source") == "exec" and not tag.startswith("factory:") and started_after(meta)
              and any(cwd.startswith(root + os.sep) for root in roots)):
            picked[tid] = "Exec"
    stack = list(leads) + list(picked)
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in picked:
                picked[child] = "Subagents"
                stack.append(child)
    rows = []
    for tid, fallback in picked.items():
        if tid in leads:
            continue
        path, meta = index[tid]
        row = read_codex_agent(path, meta, index, fast)
        if not row["start"] or (cutoff and parse_time(row["start"]) < cutoff):
            continue
        label = codex_label(meta, tags)
        row.update(label=label, phase=codex_phase(label, fallback))
        row["minutes"] = round((parse_time(row["end"]) - parse_time(row["start"])).total_seconds() / 60, 1)
        rows.append(row)
    return sorted(rows, key=lambda r: parse_time(r["start"])), leads


def detect_platform(args, run):
    """--platform, else run.json platform, else where the run's session ids resolve."""
    if args.platform:
        return args.platform
    if run.get("platform") in ("claude", "codex"):
        return run["platform"]
    if args.session_dir:
        return "claude"
    ids = list(args.session_id or []) or [s for s in run.get("sessions") or [] if isinstance(s, str)]
    if not ids:
        codex_env = os.environ.get("CODEX_THREAD_ID") and not os.environ.get("CLAUDE_CODE_SESSION_ID")
        return "codex" if codex_env else "claude"
    if not os.path.isdir(codex_home()):
        return "claude"
    index = codex_index()
    if not all(i in index for i in ids):
        return "claude"
    config = os.environ.get("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude"))
    in_claude = any(glob.glob(os.path.join(config, "projects", "*", glob.escape(i) + "*")) for i in ids)
    return "claude" if in_claude else "codex"


def read_sizes(path):
    """Sizes in the order they were declared, such as ["S", "M"] after a size-up."""
    return [size for size, _ in read_size_lines(path)]


def read_size_lines(path):
    """(size, reason) pairs from SIZE.md lines like 'M: 9 files, one migration'."""
    if not path or not os.path.exists(path):
        return []
    return re.findall(r"^([SML]):[ \t]*(.*)$", open(path, errors="ignore").read(), re.M)


def read_summary(path):
    """The lead's plain-language summary: paragraphs, and lines starting with '- ' as bullets."""
    if not path or not os.path.exists(path):
        return ""
    return open(path, errors="ignore").read().strip()


def git(*args):
    done = subprocess.run(["git", *args], capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else None


def changes(base, feature):
    """Commits, files, lines, and the top areas the feature branch changed against its base."""
    if not (base and feature):
        return None
    numstat = git("diff", "--numstat", f"{base}...{feature}")
    commits = git("rev-list", "--count", f"{base}..{feature}")
    if numstat is None or commits is None:
        return None
    added = removed = 0
    areas = {}
    files = 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        added += int(parts[0]) if parts[0].isdigit() else 0
        removed += int(parts[1]) if parts[1].isdigit() else 0
        path = re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", parts[2]).split(" => ")[-1].replace("//", "/")
        segments = path.split("/")
        area = "/".join(segments[:2]) if len(segments) > 2 else (segments[0] if len(segments) > 1 else "(root)")
        areas[area] = areas.get(area, 0) + 1
    top = sorted(areas.items(), key=lambda item: (-item[1], item[0]))
    return {
        "commits": int(commits.strip() or 0),
        "files": files,
        "added": added,
        "removed": removed,
        "areas": [{"area": a, "files": n} for a, n in top[:8]],
        "more_areas": max(len(top) - 8, 0),
    }


def read_results(path):
    """A JSON list, or JSON lines where the latest line for each package wins."""
    if not path or not os.path.exists(path):
        return None
    text = open(path, errors="ignore").read()
    if not path.endswith(".jsonl"):
        return json.loads(text)
    latest = {}
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            latest.pop(row.get("id"), None)
            latest[row.get("id")] = row
    return list(latest.values())


def first_commit_minutes(base, feature, since):
    """Minutes from the run's start to its earliest commit, including unmerged package branches."""
    if not (base and feature and since):
        return None
    done = subprocess.run(
        ["git", "log", "--format=%ct", feature, "--branches=factory/*", "^" + base],
        capture_output=True,
        text=True,
    )
    if done.returncode:
        return None
    begin = parse_time(since).timestamp()
    stamps = [int(line) for line in done.stdout.split() if int(line) >= begin]
    return round((min(stamps) - begin) / 60, 1) if stamps else None


def is_codex_model(model):
    return model.lower().startswith(("gpt-", "codex-"))


def family(model):
    """The colour slot: a Claude family, or the slot a Codex tier is drawn in."""
    lowered = model.lower()
    if is_codex_model(lowered):
        return next((slot for key, slot in CODEX_SLOTS if key in lowered), "other")
    for name in ROLE_COLORS:
        if name in lowered:
            return name
    return "other"


def timeline(rows):
    """Phases as swimlanes on one time axis, with overlapping agents stacked.

    Idle gaps over IDLE_MINUTES, such as outages or overnight pauses, are cut from
    the axis so they don't squash the work into a sliver.
    """
    begin = parse_time(rows[0]["start"])
    spans = sorted((parse_time(r["start"]), parse_time(r["end"])) for r in rows)
    gaps, reach = [], spans[0][1]
    for start, end in spans:
        if (start - reach).total_seconds() > IDLE_MINUTES * 60:
            gaps.append((reach, start))
        reach = max(reach, end)

    def active(stamp):
        when = parse_time(stamp)
        cut = sum((min(when, b) - a).total_seconds() for a, b in gaps if when > a)
        return ((when - begin).total_seconds() - cut) / 60

    span = max(active(max(r["end"] for r in rows)), 1)
    left, right, bar, gap = 130, 1090, 6, 2
    x = lambda minutes: left + minutes / span * (right - left)
    phases = list(dict.fromkeys(r["phase"] for r in rows))
    y = 30
    marks = []
    for phase in phases:
        ends = []
        top = y + 8
        for row in (r for r in rows if r["phase"] == phase):
            a, b = active(row["start"]), active(row["end"])
            x0, x1 = x(a), max(x(b), x(a) + 2)
            slot = next((i for i, e in enumerate(ends) if e < x0 - 1), None)
            if slot is None:
                slot = len(ends)
                ends.append(0)
            ends[slot] = x1
            tip = f"{row['label']}: {row['model']}, {row['minutes']} min, {row['tool_calls']} tool calls"
            marks.append(
                f'<rect x="{x0:.1f}" y="{top + slot * (bar + gap)}" width="{x1 - x0:.1f}" height="{bar}" '
                f'class="m-{family(row["model"])}"><title>{html.escape(tip)}</title></rect>'
            )
        height = max(len(ends) * (bar + gap), 14) + 16
        marks.append(f'<text x="12" y="{y + 20}" class="lane">{html.escape(phase[:18])}</text>')
        marks.append(f'<line x1="0" x2="1100" y1="{y + height}" y2="{y + height}" class="rule"/>')
        y += height
    step = next((s for s in (1, 2, 5, 10, 15, 30, 60, 120, 240, 480) if span / s <= 8), 960)
    ticks = []
    for minute in range(0, int(span) + 1, step):
        ticks.append(f'<line x1="{x(minute):.1f}" x2="{x(minute):.1f}" y1="24" y2="{y}" class="rule"/>')
        ticks.append(f'<text x="{x(minute):.1f}" y="16" class="tick">{minute} min</text>')
    return (
        f'<svg viewBox="0 0 1100 {y + 6}" role="img" aria-label="Agents by phase over {span:.0f} minutes">'
        + "".join(ticks + marks)
        + "</svg>",
        span,
        len(gaps),
    )


SIZE_NAMES = {
    "S": ("Small", "up to 5 existing files, no schema change, no live-data checks"),
    "M": ("Medium", "up to 15 existing files"),
    "L": ("Large", "more than 15 existing files, a new subsystem, or greenfield"),
}


def duration(minutes):
    return f"{minutes:.0f} minutes" if minutes < 120 else f"{minutes / 60:.1f} hours"


def summary_html(text):
    esc = html.escape
    out, bullets = [], []
    for block in re.split(r"\n\s*\n", text):
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if lines and all(l.startswith(("- ", "* ")) for l in lines):
            out.append("<ul>" + "".join(f"<li>{esc(l[2:])}</li>" for l in lines) + "</ul>")
        elif lines:
            out.append(f"<p>{esc(' '.join(lines))}</p>")
    return "".join(out)


def tldr(rows, results, size_lines, change, summary, pr, span, platform="claude"):
    esc = html.escape
    facts = []
    if size_lines:
        letters = " to ".join(s for s, _ in size_lines)
        size, reason = size_lines[-1]
        name, rule = SIZE_NAMES[size]
        detail = f"{name}: {rule}." + (f" Sized this way because {reason.rstrip('.')}." if reason else "")
        if len(size_lines) > 1:
            detail += " Sized up during the run."
        facts.append(("Size", letters, detail))
    if change:
        facts.append((
            "Changes",
            f"{change['files']:,} files",
            f"+{change['added']:,} / −{change['removed']:,} lines in {change['commits']:,} commit{'s' if change['commits'] != 1 else ''}",
        ))
    if results:
        clean = sum(1 for p in results if p.get("status") == "clean")
        facts.append(("Packages", f"{clean} of {len(results)} clean", "Built and tested in parallel lanes"))
    priced = total_cost(rows)
    facts.append(("Effort", f"{len(rows)} agents", f"{duration(span)} of active time" + (f", about {money(priced)} at {'OpenAI ' if platform == 'codex' else ''}API list prices" if priced is not None else "")))
    cells = "".join(f"<div><span>{esc(k)}</span><b>{esc(v)}</b><small>{esc(d)}</small></div>" for k, v, d in facts)
    areas = ""
    if change and change["areas"]:
        chips = "".join(f"<li><code>{esc(a['area'])}</code> {a['files']}</li>" for a in change["areas"])
        more = f"<li>and {change['more_areas']} more</li>" if change["more_areas"] else ""
        areas = f'<div class="areas"><span>Areas changed, by files</span><ul>{chips}{more}</ul></div>'
    link = ""
    if pr and re.match(r"^https?://", str(pr)):
        link = f'<p class="pr"><a href="{esc(str(pr))}">Pull request</a></p>'
    body = summary_html(summary) if summary else '<p class="muted">No summary was written for this run.</p>'
    return f'<section class="tldr"><h2>TL;DR</h2><div class="summary">{body}</div>{link}<div class="facts">{cells}</div>{areas}</section>'


SLOT_ORDER = ("fable", "opus", "sonnet", "haiku", "other")


def codex_models(rows):
    """Models seen, by colour slot then name, with how many agents ran on each."""
    counts = {}
    for row in rows:
        counts[row["model"]] = counts.get(row["model"], 0) + 1
    return sorted(counts.items(), key=lambda item: (SLOT_ORDER.index(family(item[0])), item[0]))


def render(rows, results, title, sizes=(), first_commit=None, top="", platform="claude", fast=False):
    esc = html.escape
    codex = platform == "codex"
    chart, span, skipped = timeline(rows)
    counts = {}
    for row in rows:
        counts[family(row["model"])] = counts.get(family(row["model"]), 0) + 1
    if codex:
        by_model = [(n, f"{m} agents") for m, n in codex_models(rows)]
    else:
        by_model = [(counts.get(n, 0), n.capitalize() + " agents") for n in ("fable", "opus", "sonnet", "haiku") if counts.get(n) or n != "fable"]
    stats = [
        (len(rows), "agents"),
        (*by_model,),
        (f"{span:.0f} min", "active time"),
        (f"{sum(r['tool_calls'] for r in rows):,}", "tool calls"),
        (f"{sum(r['output_tokens'] for r in rows):,}", "output tokens"),
        (money(total_cost(rows)), "estimated cost"),
    ]
    flat = []
    for stat in stats:
        flat.extend(stat if isinstance(stat[0], tuple) else [stat])
    if first_commit is not None:
        target = FIRST_COMMIT_TARGETS.get(sizes[-1]) if sizes else None
        flat.insert(0, (f"{first_commit:.0f} min", f"to first commit (target {target})" if target else "to first commit"))
    tiles = "".join(f"<div><b>{esc(str(a))}</b><span>{esc(b)}</span></div>" for a, b in flat)

    # Agents that never replied have no model, so they can't be judged here.
    off_model = [
        r
        for r in rows
        if re.search(r"\b(build|fix) \d+$", r["label"], re.I) and family(r["model"]) in ("opus", "fable")
    ]
    big, small = ("Astra or Sol", "Luna or Terra") if codex else ("Opus or Fable", "Haiku or Sonnet")
    warning = (
        f'<p class="warn">{len(off_model)} build or fix agents ran on {big} instead of {small}. Check that their model was set.</p>'
        if off_model
        else ""
    )

    def package_cost(pid):
        pattern = re.compile(rf"^{re.escape(str(pid))} (build|test) \d+$")
        return total_cost([r for r in rows if pattern.match(r["label"])])

    by_phase = {}
    for row in rows:
        by_phase.setdefault(row["phase"], []).append(row)
    phase_cells = "".join(
        f'<tr><td>{esc(name)}</td><td class="n">{len(group)}</td><td class="n">{sum(r["output_tokens"] for r in group):,}</td>'
        f'<td class="n">{money(total_cost(group))}</td></tr>'
        for name, group in by_phase.items()
    )
    if codex:
        tier = "Fast tier, 2x Standard" if fast else "Standard tier"
        basis = f"Estimated at OpenAI API list prices ({tier}) from each agent's token counts. Models without a list price show n/a. ChatGPT plan billing may differ."
    else:
        basis = "Estimated at Claude API list prices from each agent's token counts. Plan pricing may differ."
    phases = (
        f'<section><h2>Cost by phase</h2><p>{basis}</p>'
        '<div class="scroll"><table><thead><tr><th>Phase</th><th class="n">Agents</th><th class="n">Output tokens</th><th class="n">Estimated cost</th></tr></thead>'
        f"<tbody>{phase_cells}</tbody></table></div></section>"
    )

    packages = ""
    if results:
        cells = "".join(
            f'<tr><td>{esc(str(p.get("id", "")))}</td><td><span class="s-{esc(str(p.get("status", "")))}">{esc(str(p.get("status", "")))}</span></td>'
            f'<td class="n">{esc(str(p.get("cycle", "")))}</td>'
            f'<td class="n">{sum(len((r or {}).get("bugs", [])) for r in p.get("reports", []))}</td>'
            f'<td class="n">{money(package_cost(p.get("id", "")))}</td></tr>'
            for p in results
        )
        tally = {}
        for p in results:
            tally[p.get("status")] = tally.get(p.get("status"), 0) + 1
        summary = ", ".join(f"{v} {k}" for k, v in sorted(tally.items(), key=str))
        packages = (
            f"<section><h2>Packages</h2><p>{esc(summary)}</p><div class=\"scroll\"><table><thead><tr><th>Package</th><th>Outcome</th>"
            f'<th class="n">Cycles</th><th class="n">Bugs reported</th><th class="n">Build and test cost</th></tr></thead><tbody>{cells}</tbody></table></div></section>'
        )

    roster = "".join(
        f'<tr><td>{esc(r["label"])}</td><td>{esc(r["phase"])}</td><td><span class="p-{family(r["model"])}">{esc(r["model"])}</span></td>'
        f'<td class="t">{esc(r["start"][11:19])}</td><td class="n">{r["minutes"]}</td><td class="n">{r["tool_calls"]}</td><td class="n">{r["output_tokens"]:,}</td><td class="n">{money(r.get("cost"))}</td></tr>'
        for r in rows
    )
    day = esc(rows[0]["start"][:10])
    if codex:
        key = "".join(f'<span><i style="background:var(--{family(m)})"></i>{esc(m)}</span>' for m, _ in codex_models(rows))
    else:
        key = '<span><i style="background:var(--fable)"></i>Fable</span><span><i style="background:var(--opus)"></i>Opus</span><span><i style="background:var(--haiku)"></i>Haiku</span><span><i style="background:var(--sonnet)"></i>Sonnet</span><span><i style="background:var(--other)"></i>Other</span>'
    gap_note = f" {skipped} idle gaps over {IDLE_MINUTES} minutes are cut from the axis." if skipped else ""
    return f"""<title>{esc(title)}</title>
<meta charset="utf-8">
<meta name="claude:viewport-fit-sides" content="cover">
<style>
:root{{--bg:#EDF1F3;--panel:#F8FAFB;--fg:#14232B;--muted:#4F626D;--line:#C9D3D9;--fable:#8A2F7A;--opus:#3D42A8;--haiku:#B05A00;--sonnet:#0A7570;--other:#6B7780;--ok:#23723F;--bad:#B7322C}}
@media (prefers-color-scheme: dark){{:root:not([data-theme="light"]){{--bg:#10181D;--panel:#172228;--fg:#E6EDF0;--muted:#9DAFB9;--line:#2E3E47;--fable:#E58BD6;--opus:#9CA1F2;--haiku:#EFA650;--sonnet:#55CFC8;--other:#9DAFB9;--ok:#6FCF8F;--bad:#F2857F;color-scheme:dark}}}}
:root[data-theme="dark"]{{--bg:#10181D;--panel:#172228;--fg:#E6EDF0;--muted:#9DAFB9;--line:#2E3E47;--fable:#E58BD6;--opus:#9CA1F2;--haiku:#EFA650;--sonnet:#55CFC8;--other:#9DAFB9;--ok:#6FCF8F;--bad:#F2857F;color-scheme:dark}}
*{{box-sizing:border-box}}
body{{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;margin:0}}
.wrap{{max-width:1160px;margin:0 auto;padding-block:36px 56px;padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px));display:flex;flex-direction:column;gap:32px}}
h1{{font-size:32px;line-height:1.1;margin:0 0 6px}}h2{{font-size:19px;margin:0}}p{{margin:0;color:var(--muted)}}
section{{display:flex;flex-direction:column;gap:10px;min-width:0}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:1px;background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:hidden}}
.tiles div{{background:var(--panel);outline:1px solid var(--line);padding:12px 14px;display:flex;flex-direction:column;min-width:0}}.tiles b{{font-size:22px;font-variant-numeric:tabular-nums;white-space:nowrap}}.tiles span{{font-size:13px;color:var(--muted)}}
.warn{{color:var(--bad);font-weight:600}}
.tldr{{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:20px 22px;gap:14px}}
.tldr .summary{{display:flex;flex-direction:column;gap:8px}}.tldr .summary p,.tldr .summary li{{color:var(--fg);font-size:16px}}.tldr .summary ul{{margin:0;padding-left:20px}}
.tldr .muted{{color:var(--muted)}}.tldr a{{color:var(--opus);font-weight:600}}
.facts{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}}
.facts div{{display:flex;flex-direction:column;gap:2px;border-top:2px solid var(--line);padding-top:8px;min-width:0}}
.facts span,.areas>span{{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}}.facts b{{font-size:21px;font-variant-numeric:tabular-nums}}.facts small{{font-size:13px;color:var(--muted)}}
.areas ul{{list-style:none;margin:6px 0 0;padding:0;display:flex;flex-wrap:wrap;gap:6px}}.areas li{{font-size:13px;border:1px solid var(--line);border-radius:999px;padding:2px 10px;color:var(--muted)}}.areas code{{color:var(--fg);overflow-wrap:anywhere}}
.scroll{{background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow-x:auto}}
svg{{display:block;width:100%;min-width:760px;height:auto;padding:8px 0}}
svg text{{fill:var(--muted);font-size:11px}}svg .lane{{fill:var(--fg);font-size:12px;font-weight:600}}svg .rule{{stroke:var(--line)}}
.m-fable{{fill:var(--fable)}}.m-opus{{fill:var(--opus)}}.m-haiku{{fill:var(--haiku)}}.m-sonnet{{fill:var(--sonnet)}}.m-other{{fill:var(--other)}}
.key{{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:13px;color:var(--muted)}}.key i{{display:inline-block;width:11px;height:11px;border-radius:2px;margin-right:5px}}
table{{border-collapse:collapse;width:100%;font-size:13px;min-width:700px}}th,td{{padding:7px 11px;text-align:left;border-bottom:1px solid var(--line)}}th{{font-size:12px;color:var(--muted)}}
.n{{text-align:right;font-variant-numeric:tabular-nums}}.t{{font-variant-numeric:tabular-nums;white-space:nowrap}}
.p-fable{{color:var(--fable)}}.p-opus{{color:var(--opus)}}.p-haiku{{color:var(--haiku)}}.p-sonnet{{color:var(--sonnet)}}.p-other{{color:var(--other)}}
.s-clean{{color:var(--ok);font-weight:600}}.s-blocked,.s-unverified,.s-needs-decision{{color:var(--bad);font-weight:600}}
</style>
<div class="wrap">
<header><h1>{esc(title)}</h1><p>Started {day} at {esc(rows[0]["start"][11:16])} UTC. Taken from the agents' own records; the lead session isn't counted.</p></header>
{top}
<div class="tiles">{tiles}</div>
{warning}
<section><h2>Timeline</h2><p>Each bar is one agent, grouped by phase. Hover a bar for details.{gap_note}</p>
<div class="scroll">{chart}</div>
<div class="key">{key}</div></section>
{phases}
{packages}
<section><h2>Every agent</h2><div class="scroll"><table><thead><tr><th>Agent</th><th>Phase</th><th>Model</th><th>Start (UTC)</th><th class="n">Minutes</th><th class="n">Tool calls</th><th class="n">Output tokens</th><th class="n">Estimated cost</th></tr></thead><tbody>{roster}</tbody></table></div></section>
</div>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--factory", help="A .factory folder: fills --since, --base, --feature, --pr, --size-file, --summary, --results, --out, and --json")
    parser.add_argument("--session-dir", help="One session folder to read instead of finding them")
    parser.add_argument("--session-id", action="append", help="A session id to read; repeat for several. Defaults to run.json sessions, the current session, and sessions holding the run's workflows")
    parser.add_argument("--since", help="ISO time; ignore agents that started earlier")
    parser.add_argument("--results", help="JSON list of package results from the build loop")
    parser.add_argument("--title", default="Agent Ledger")
    parser.add_argument("--out")
    parser.add_argument("--json", help="Also write the rows as JSON")
    parser.add_argument("--size-file", help="SIZE.md with lines like 'S: reason'")
    parser.add_argument("--base", help="Base ref, used with --feature and --since to time the first commit")
    parser.add_argument("--feature", help="Feature branch")
    parser.add_argument("--summary", help="SUMMARY.md: the lead's plain-language account of the work, shown in the TL;DR")
    parser.add_argument("--pr", help="Pull request URL for the TL;DR")
    parser.add_argument("--platform", choices=("claude", "codex"), help="Whose transcripts to read. Defaults to run.json platform, else where the session ids resolve")
    parser.add_argument("--fast", action="store_true", help="Codex: price at the Fast (priority) tier, 2x Standard. Also set by run.json service_tier \"fast\"")
    args = parser.parse_args()
    run = {}
    if args.factory:
        try:
            run = json.load(open(os.path.join(args.factory, "run.json")))
        except (OSError, ValueError):
            pass
        args.since = args.since or run.get("started")
        args.base = args.base or run.get("base")
        args.feature = args.feature or run.get("feature")
        args.size_file = args.size_file or os.path.join(args.factory, "SIZE.md")
        args.results = args.results or os.path.join(args.factory, "results.jsonl")
        args.out = args.out or os.path.join(args.factory, "LEDGER.html")
        args.json = args.json or os.path.join(args.factory, "ledger.json")
        args.summary = args.summary or os.path.join(args.factory, "SUMMARY.md")
        args.pr = args.pr or (run.get("pr") if isinstance(run.get("pr"), str) else None)
    args.out = args.out or ".factory/LEDGER.html"

    platform = detect_platform(args, run)
    fast = args.fast or run.get("service_tier") in ("fast", "priority")
    if platform == "codex":
        rows, sessions = collect_codex(args, run, args.since, fast)
        if not sessions and not rows:
            sys.exit(f"No Codex session found for this run in {codex_home()}. Pass --session-id.")
        where = f"Codex threads {', '.join(sessions)}" if sessions else codex_home()
    else:
        sessions = find_sessions(args, run)
        rows = collect(sessions, args.since)
        where = ", ".join(sessions)
    if not rows:
        sys.exit(f"No agents found in {where}" + (f" since {args.since}" if args.since else ""))
    results = read_results(args.results)
    sizes = read_sizes(args.size_file)
    first_commit = first_commit_minutes(args.base, args.feature, args.since)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w") as handle:
        size_lines = read_size_lines(args.size_file)
        change = changes(args.base, args.feature)
        summary = read_summary(args.summary)
        span = timeline(rows)[1]
        top = tldr(rows, results, size_lines, change, summary, args.pr, span, platform)
        handle.write(render(rows, results, args.title, sizes, first_commit, top, platform, fast))
    if args.json:
        with open(args.json, "w") as handle:
            json.dump({**({"platform": platform, "service_tier": "fast" if fast else "standard"} if platform == "codex" else {}), "summary": summary, "changes": change, "pr": args.pr, "size": sizes, "first_commit_minutes": first_commit, "estimated_cost_usd": total_cost(rows), "agents": rows, "packages": results}, handle, indent=1)
    print(f"{len(rows)} agents -> {args.out}")


if __name__ == "__main__":
    main()
