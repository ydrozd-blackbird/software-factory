# Running the factory on Codex

Read this when the skill runs in Codex. SKILL.md still applies: sizing, research angles, the spec, lanes, `lane.sh`, Git Flow, steering, the PR, cleanup, and the ledger are the same. This file replaces only the Claude Code mechanisms. Paths below are relative to the directory holding SKILL.md, which the skills list shows as an absolute `file:` path.

## Substitutions

| SKILL.md says | On Codex |
|---|---|
| `haiku`, `sonnet`, `opus`, `fable` | the model tiers below |
| `agent()` or `Agent` with `model` and `effort` | `spawn_agent` with `model`, `reasoning_effort`, and `task_name`; then `wait_agent`, then `close_agent` |
| `Workflow` build loop (section 5) and merge (section 6) | `scripts/codex_build.py`, which runs `codex exec` workers |
| `schema: BUGS` | `codex_build.py` passes `--output-schema`; a spawned agent is told to end with the JSON and you check it |
| `SendMessage` to a running agent | `send_input` |
| `TaskStop` | `close_agent`; for a driver worker, the driver's own timeouts |
| `Monitor` wake-ups | `codex_build.py --watch <minutes>`, run in a loop while the driver works |
| `resumeFromRunId` | re-run `codex_build.py`: it skips clean packages |
| `${CLAUDE_SESSION_ID}` | `$CODEX_THREAD_ID` |
| `.claude/settings.local.json` pre-flight | the Codex pre-flight below |
| `CLAUDE.md` rules | `AGENTS.md` rules, and `CLAUDE.md` too if the repo has one |
| `Artifact` | none: give the path to `.factory/LEDGER.html` |
| `git checkout -- <file>` in the tester's break-and-restore check | `git show HEAD:<path> > <path>` in a script |
| transcripts in `~/.claude/projects/` | `~/.codex/sessions/YYYY/MM/DD/rollout-*-<thread id>.jsonl` |

## Model tiers

Every spawn and every `codex exec` names its model and effort. Codex's `spawn_agent` tool says not to set `model` without a task-specific reason; this table is that reason. Without it, agents inherit the lead's model.

| Tier | Claude name | Codex model (default) | Used for |
|---|---|---|---|
| cheap | `haiku` | `gpt-6-luna` | first builder rung |
| mid | `sonnet` | `gpt-6.1-terra` | testers, Code/Web/Environment research, fixers, later builder rungs |
| strong | `opus` | `gpt-6.1-sol` | Spec/Security/Architect research, M architect and critic, S builder and critic, merger, acceptance testers |
| top | `fable` | `gpt-6-astra` | L architect and critics |

Efforts carry over unchanged from SKILL.md (`low`, `medium`, `high`, `xhigh`, `max`). The catalog changes often. If the user names other models, or a model is missing from `codex debug models`, put the override in `run.json` as `"models": {"cheap": "...", "mid": "...", "strong": "...", "top": "..."}`, and use those names everywhere, including in the driver, which reads them.

**Workers:** `workers` in `run.json` is `luna` (the default) or `terra`. If the user asks for terra, sol, or "stronger" workers, use `terra`. The ladder is cheap `medium`, then mid `medium`, then mid `high`; with `terra` workers it is mid `medium`, then mid `high`.

## Start

In section 1, step 3, write `run.json` with `"platform": "codex"`, `"sessions": ["<value of $CODEX_THREAD_ID>"]`, and `"run_tag"`: `started` with everything but letters and digits removed, such as `20261112T100000Z`. If `CODEX_THREAD_ID` is empty, read the newest rollout under `~/.codex/sessions/` whose first line has this repo as `cwd` and a `source` other than `exec`, and record its id. Add `"service_tier": "fast"` if the user runs the Fast tier, so the ledger prices it. The driver adds `lane_roots` when it starts.

**Hooks:** the plugin's start-up hook runs only after the user trusts it in `/hooks` (or Settings > Hooks in the app). If they haven't, mention that once.

## Pre-flight

Codex runs commands in a sandbox. In `workspace-write`, the session can write only to its workspace, `/tmp`, and added directories. `.git` stays read-only even inside the workspace, and so does the gitdir that a worktree's `.git` file points to, so a sandboxed agent can't commit, switch branches, or add worktrees. The network is off by default. Never edit the user's Codex config, rules, or this repo's `.codex/` yourself. In your first reply, ask the user once for what's missing, with real absolute paths, and start research while you wait, since research only reads the repo and writes to `.factory/`.

1. **Git and the lanes, for you and spawned agents.** Spawned agents inherit your sandbox and approval policy, and the lanes are outside the repo. The user can start the session with `codex --add-dir /abs/path/<repo>-lanes`, or add this to `~/.codex/config.toml`:

   ```toml
   [sandbox_workspace_write]
   writable_roots = ["/abs/path/<repo>-lanes"]
   network_access = true
   ```

2. **Git for driver workers.** Builders and the merger must commit. Offer the user two options and let them choose:
   - **Recommended:** add a git rule to `~/.codex/rules/default.rules`, so `git` runs outside the sandbox without a prompt and everything else stays sandboxed. It's the same trust as Claude's `Bash(git:*)`: git can still write anywhere the user can.

     ```text
     prefix_rule(pattern=["git"], decision="allow")
     ```
   - **Simpler, less safe:** run builders and the merger with `--sandbox danger-full-access`. They then have no sandbox at all, so a confused builder can write outside its lane or reach production. Testers stay in `workspace-write` either way, because they never commit.

   The driver checks for the rule, and refuses to start without it unless it gets `--sandbox danger-full-access`.

3. **The driver itself runs outside your sandbox.** Workers inherit the sandbox of whatever starts them. Start the driver with escalated permissions, as one command the user approves once, or ask the user to add `prefix_rule(pattern=["python3", "<absolute path to scripts/codex_build.py>"], decision="allow")`. The driver refuses to start if `CODEX_SANDBOX` is set.

4. **Network.** Driver workers get `sandbox_workspace_write.network_access=true` (turn it off with `--no-network`). Package installs and tests against localhost services need it.

5. **Data outside the repo.** Rules for which data agents may touch are in SKILL.md. On Codex, reading is allowed everywhere in `workspace-write`, so ask only for write access, and only where it's needed.

6. **Login.** `codex login status` must say logged in. Driver workers use the same login as the lead.

Commands that use redirection, `$(...)`, env assignments, or globs don't match prefix rules, so the "one simple line, scripts in `.factory/tmp/`" rule in SKILL.md matters on Codex too.

## Research, spec, S builds, and acceptance: spawned agents

Use `spawn_agent` for the handful of agents outside the build loop. On each call:

- set `model` and `reasoning_effort` from the tier table;
- set `task_name` to the label from SKILL.md with spaces as underscores: `research_code`, `research_spec`, `architect`, `critic`, `critic_2`, `solo_build`, `solo_test`, `solo_critic`, `accept_1`, `fix_1`. The ledger reads these labels;
- use a fresh context (no forked history): the prompt carries everything, with absolute paths to `BRIEF.md`, the user's files, and `.factory/`.

Codex limits how many agents run at once (`[agents] max_concurrent_threads_per_session`, often 6), and a finished agent still counts until you close it. Spawn up to the limit, `wait_agent` for any to finish, read its result, `close_agent` it, then spawn the next. If a spawn fails because of the limit, close finished agents and retry. Close every agent when its phase ends.

When a spawned agent must return the `BUGS` report (S testers, critics, acceptance testers), end its prompt with: "Your final message is only the JSON report: `{"ran": {"app_started": bool, "commands": [], "tests": {"passed": n, "failed": n, "skipped": n}}, "bugs": [{"title", "severity", "repro", "expected", "actual", "evidence", "files": [], "decision": string or null}]}`." If the reply isn't valid JSON, treat it as no report.

On **S**, `solo_build` is a strong-tier spawned agent working in lane 0, so it needs pre-flight items 1 and 2. To fix blocking bugs, continue it with `send_input` instead of spawning a new one.

For **acceptance fixers** in section 6, which commit to `$FEATURE` in lane 0, use spawned agents too, one at a time.

## Build and test: the driver

`scripts/codex_build.py` is section 5 and the per-wave merge from section 6. It's Python 3 with no dependencies. For each wave it queues the packages that aren't clean yet across the lanes, one package per lane at a time. In each cycle, it checks out the package branch in the lane (committing leftovers as `wip: interrupted`), runs a builder with `codex exec` on the ladder, then a mid-tier tester with `--output-schema` for `BUGS`. It applies SKILL.md's status rules: `clean`, `unverified`, `needs-decision`, and `blocked`, with packages whose dependencies aren't clean also `blocked`. Then one strong-tier merger in lane 0 merges the wave's clean branches. The prompts are SKILL.md's implementer, tester, and merger prompts, including the lane `cd` check and the `STEER.md` rule.

Run the foundation wave alone in lane 1, then the rest once the other lanes exist:

```bash
python3 <skill dir>/scripts/codex_build.py --factory .factory --lanes 1 --wave 1 --max-cycles 3
python3 <skill dir>/scripts/codex_build.py --factory .factory --lanes 1,2,3 --max-cycles 3
```

Run it in the background with escalated permissions, with its output in `.factory/tmp/codex-build.log`. Run `--dry-run` first to check the plan and the exact `codex exec` commands. Useful options: `--workers luna|terra` (default from `run.json`), `--sandbox` (see pre-flight), `--wave N` (repeatable), `--timeout`, `--test-timeout`, `--merge-timeout` (minutes; defaults 30, 20, 60), `--stall` (15), and `--codex <path>` (default: `codex` on `PATH`, else `/Applications/ChatGPT.app/Contents/Resources/codex`).

It writes:

- `.factory/results.jsonl`: one line per finished package, with `runId`, `status`, `cycle`, `lane`, the agents with their thread ids, and every report. The latest line per package wins. Copy every medium and low bug into `BUGS.md`.
- `.factory/codex-status.json`: live state, rewritten on every change and every 30 seconds. It has what each lane runs (package, role, model, thread id, since when), finished packages, `decisions`, and `merges`.
- `.factory/tmp/codex/<label>.*`: each worker's prompt, JSON event stream, stderr, and last message.
- `run.json`: `platform`, `run_tag`, and `lane_roots`.

Every worker runs with `--thread-source factory:<run_tag>:<label>`, with labels such as `p1_build_1`, `p1_test_1`, and `merge_wave_1`, so the ledger finds them.

## Monitoring, hung agents, and outages

Codex has no timer that wakes you. While the driver runs, keep your turn going with:

```bash
python3 <skill dir>/scripts/codex_build.py --factory .factory --watch 10
```

It returns as soon as a package finishes, a tester asks a decision, a merge starts or ends, or the driver stops, and otherwise after 10 minutes. It then prints each lane's work, the package statuses, decisions, and merges. If your shell tool times out sooner, use a shorter wait. After each return, act on news (decisions, `BUGS.md`, the TL;DR) and run it again.

The driver handles hung workers itself. A worker that has written no JSON event and no rollout update for `--stall` minutes is hung, and a worker past its timeout is overdue. Either way the driver kills it and the package ends `unverified` with the reason in `note`. If `--watch` says the driver is dead, or `updated` in the status file is more than 2 minutes old, re-run the same driver command. It skips clean packages, and a package with a branch continues on it. To look inside a stuck worker, read its rollout or `.factory/tmp/codex/<label>.jsonl`. To continue one by hand, run `codex exec resume <thread id> "<prompt>"`. After an outage, run the driver again over the same waves.

## Decisions

The driver puts every tester `decision` in `codex-status.json` under `decisions`. As in Claude Code, only a decision on a critical or high bug stops a package (`needs-decision`); the rest finish on the default. Ask the user right away with the default, record it in `STEER.md` as `pending` with the time asked, and keep watching. A user can type into a running Codex turn, and that message reaches you as steering. If 30 minutes pass with no answer, apply the default and record it. If you must end your turn with only decisions left, say which default you'll apply and apply it at the start of your next turn if 30 minutes have passed. Rerun a package whose default or answer changes it with the driver, after editing `packages.json` or `STEER.md`.

## Steering

As in SKILL.md. Builders and testers read `STEER.md` before each step. The driver reads `packages.json` at start, so a changed package takes effect in the next driver run: mark it `stale` in `STEER.md`, then run the driver again with that wave once the current run ends.

## Ledger

Run the ledger as in SKILL.md. It reads `platform`, `sessions`, `run_tag`, and `lane_roots` from `run.json`, and Codex rollouts from `~/.codex/sessions/`, and prices them at OpenAI API list prices. There's no Artifact tool, so give the user the absolute path to `.factory/LEDGER.html`.

## Resume

Follow section 10 with these changes. Add `$CODEX_THREAD_ID` to `sessions`. Instead of `resumeFromRunId`, re-run the driver over the same waves: clean packages are skipped, merged branches aren't merged again, and other packages restart on their branches. The user can reopen the original lead with `codex resume --last` (or `codex resume <id>` with an id from `sessions`). That only restores the conversation. Driver workers aren't cached, so an interrupted package restarts its current cycle.

## Tests

The Tests rule in SKILL.md section 3 applies as written. The driver gives each builder and tester the package's `tests` ids from `packages.json` and points them to `TESTS.md` and the rule. On Codex, testers run in `workspace-write`, where `.git` is read-only, so their break-and-restore check puts the file back with `git show HEAD:<path> > <path>` in a script, not `git checkout`. Spawned S testers and critics get the same instruction.

## Handover

Section 8's handover applies as written. The dev server must outlive your command and bind a local port, which the sandbox may not allow, so run `bash .factory/dev.sh` with escalated permissions (one approval) and the `curl` check the same way. If the user declines, switch the branch and give them the start command instead.
