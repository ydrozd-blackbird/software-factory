"""Tests for the Codex side of ledger.py, on synthetic rollouts in a temporary CODEX_HOME.

    python3 -m unittest discover -s skills/software-factory/scripts/tests
"""
import importlib.util, json, os, shutil, subprocess, sys, tempfile, unittest
from types import SimpleNamespace

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ledger.py")
spec = importlib.util.spec_from_file_location("ledger", SCRIPT)
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)

STARTED = "2026-11-01T10:00:00Z"
LEAD = "019a0000-0000-7000-8000-00000000lead"
FORK = "019a0000-0000-7000-8000-00000000fork"
NESTED = "019a0000-0000-7000-8000-0000000nest"
EXEC_TEST = "019a0000-0000-7000-8000-00000000ex1"
EXEC_MERGE = "019a0000-0000-7000-8000-00000000ex2"
EXEC_LANE = "019a0000-0000-7000-8000-00000000ex3"
OLD_LANE = "019a0000-0000-7000-8000-00000000old"
OTHER_REPO = "019a0000-0000-7000-8000-00000000oth"
OTHER_RUN = "019a0000-0000-7000-8000-00000000run"


def read(path):
    with open(path) as handle:
        return handle.read()


def meta(tid, stamp, **extra):
    payload = {"id": tid, "session_id": tid, "timestamp": stamp, "cwd": "/repo", "originator": "codex_cli_rs",
               "cli_version": "0.150.0", "source": "cli", "thread_source": "user"}
    payload.update(extra)
    return {"timestamp": stamp, "type": "session_meta", "payload": payload}


def turn(stamp, turn_id, model, effort="medium"):
    return {"timestamp": stamp, "type": "turn_context", "payload": {"turn_id": turn_id, "model": model, "effort": effort, "cwd": "/repo"}}


def tool(stamp, kind="function_call"):
    return {"timestamp": stamp, "type": "response_item", "payload": {"type": kind, "name": "exec_command", "arguments": "{}"}}


def message(stamp):
    return {"timestamp": stamp, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": []}}


def tokens(stamp, total, inp=0, cached=0, out=0, reasoning=0):
    last = {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
            "reasoning_output_tokens": reasoning, "total_tokens": inp + out}
    return {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"total_tokens": total}, "last_token_usage": last, "model_context_window": 400000}}}


def started(stamp, turn_id):
    return {"timestamp": stamp, "type": "event_msg", "payload": {"type": "task_started", "turn_id": turn_id}}


def spawned(parent, path=None, nickname="Gauss"):
    spawn = {"parent_thread_id": parent, "depth": 1, "agent_nickname": nickname, "agent_role": "worker"}
    if path:
        spawn["agent_path"] = path
    return {"subagent": {"thread_spawn": spawn}}


def lead_rows():
    return [
        meta(LEAD, "2026-11-01T10:00:05.000Z"),
        turn("2026-11-01T10:00:06.000Z", "t-lead-1", "gpt-6.1-sol", "high"),
        tool("2026-11-01T10:00:07.000Z"),
        tokens("2026-11-01T10:00:08.000Z", 600_000, 500_000, 400_000, 100_000),
        turn("2026-11-01T10:04:00.000Z", "t-lead-2", "gpt-6.1-sol", "high"),
        tool("2026-11-01T10:04:30.000Z", "custom_tool_call"),
        tokens("2026-11-01T10:04:50.000Z", 1_000_000, 350_000, 300_000, 50_000),
    ]


def fork_rows(parent_known=True):
    # The fork's file opens with a replay of the lead's history and the lead's cumulative totals.
    rows = [meta(FORK, "2026-11-01T10:05:00.000Z", forked_from_id=LEAD if parent_known else "missing-parent",
                 source=spawned(LEAD if parent_known else "missing-parent", "/root/p1_build_1"),
                 agent_nickname="Gauss", agent_role="worker")]
    rows += [dict(r, timestamp="2026-11-01T10:05:00.%03dZ" % (i + 1)) for i, r in enumerate(lead_rows())]
    rows += [
        started("2026-11-01T10:05:02.000Z", "t-fork-1"),
        turn("2026-11-01T10:05:02.000Z", "t-fork-1", "gpt-6-luna", "low"),
        tool("2026-11-01T10:05:10.000Z"),
        message("2026-11-01T10:05:11.000Z"),
        tokens("2026-11-01T10:05:12.000Z", 1_210_000, 200_000, 150_000, 10_000, 4_000),
        tokens("2026-11-01T10:05:13.000Z", 1_210_000, 200_000, 150_000, 10_000, 4_000),  # repeated: must not count
        tool("2026-11-01T10:08:00.000Z", "custom_tool_call"),
        tokens("2026-11-01T10:11:00.000Z", 1_530_000, 300_000, 250_000, 20_000, 6_000),  # over 272K: long rate
    ]
    return rows


def exec_rows(tid, stamp, tag, model, cwd, inp, cached, out, end="2026-11-01T10:20:00.000Z"):
    return [
        meta(tid, stamp, source="exec", originator="codex_exec", thread_source=tag, cwd=cwd),
        turn(stamp, "t-" + tid[-3:], model),
        tool(stamp),
        tokens(end, inp + out, inp, cached, out),
    ]


def write(home, rows, tid, day="2026/11/01", archived=False):
    folder = os.path.join(home, "archived_sessions") if archived else os.path.join(home, "sessions", day)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"rollout-2026-11-01T10-00-00-{tid}.jsonl")
    with open(path, "w") as handle:
        handle.write("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


class CodexFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ledger-codex-")
        self.home = os.path.join(self.tmp, "codex")
        self.repo = os.path.join(self.tmp, "repo")
        self.lanes = self.repo + "-lanes"
        self.factory = os.path.join(self.repo, ".factory")
        os.makedirs(self.factory)
        os.makedirs(os.path.join(self.lanes, "lane-1"))
        self.saved = {k: os.environ.get(k) for k in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")}
        os.environ["CODEX_HOME"] = self.home
        os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(self.tmp, "claude")
        for key in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
            os.environ.pop(key, None)
        lane = os.path.join(self.lanes, "lane-1")
        write(self.home, lead_rows(), LEAD)
        write(self.home, fork_rows(), FORK)
        write(self.home, [
            meta(NESTED, "2026-11-01T10:06:00.000Z", source=spawned(FORK, "/root/p1_build_1/critic", "Linnaeus")),
            turn("2026-11-01T10:06:01.000Z", "t-nest", "gpt-6-astra", "high"),
            tool("2026-11-01T10:06:02.000Z"),
            tokens("2026-11-01T10:07:00.000Z", 11_000, 10_000, 0, 1_000),
        ], NESTED)
        write(self.home, exec_rows(EXEC_TEST, "2026-11-01T10:12:00.000Z", f"factory:{STARTED}:p1_test_1", "gpt-6.1-terra", lane, 100_000, 80_000, 5_000), EXEC_TEST)
        write(self.home, exec_rows(EXEC_MERGE, "2026-11-01T10:21:00.000Z", "factory:20261101T100000Z:merge_wave_1", "gpt-reserve", self.repo, 50_000, 0, 1_000, "2026-11-01T10:25:00.000Z"), EXEC_MERGE, archived=True)
        write(self.home, exec_rows(EXEC_LANE, "2026-11-01T10:13:00.000Z", "user", "gpt-6.1-terra", lane, 10_000, 0, 1_000), EXEC_LANE)
        # Not part of the run: an old lane exec, another repo's session, and another run's tagged worker.
        write(self.home, exec_rows(OLD_LANE, "2026-11-01T09:00:00.000Z", "user", "gpt-6.1-terra", lane, 9_000_000, 0, 9_000, "2026-11-01T09:30:00.000Z"), OLD_LANE)
        write(self.home, exec_rows(OTHER_REPO, "2026-11-01T10:30:00.000Z", "user", "gpt-6.1-sol", "/elsewhere", 7_000_000, 0, 7_000, "2026-11-01T10:40:00.000Z"), OTHER_REPO)
        write(self.home, exec_rows(OTHER_RUN, "2026-11-01T10:30:00.000Z", "factory:2026-10-01T08:00:00Z:p9_build_1", "gpt-6.1-sol", lane, 8_000_000, 0, 8_000, "2026-11-01T10:40:00.000Z"), OTHER_RUN)
        self.run = {"started": STARTED, "feature": "feat", "base": "main", "sessions": [LEAD], "phase": "build"}
        self.write_run()

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_run(self):
        with open(os.path.join(self.factory, "run.json"), "w") as handle:
            json.dump(self.run, handle)

    def args(self, **extra):
        values = {"factory": self.factory, "session_id": None, "session_dir": None, "platform": None}
        values.update(extra)
        return SimpleNamespace(**values)

    def collect(self, fast=False):
        rows, leads = ledger.collect_codex(self.args(), self.run, STARTED, fast)
        return {r["label"]: r for r in rows}, leads


class CollectTest(CodexFixture):
    def test_agents_and_labels(self):
        rows, leads = self.collect()
        self.assertEqual(leads, [LEAD])
        self.assertEqual(sorted(rows), sorted(["p1 build 1", "critic", "p1 test 1", "merge wave 1", EXEC_LANE[-8:]]))

    def test_unrelated_sessions_excluded(self):
        rows, _ = self.collect()
        total_input = sum(r["tokens"]["input_tokens"] for r in rows.values())
        self.assertLess(total_input, 1_000_000)  # each unrelated session alone carries 7M+

    def test_replay_tokens_and_tools_skipped(self):
        fork = self.collect()[0]["p1 build 1"]
        self.assertEqual(fork["tokens"], {"input_tokens": 500_000, "cached_input_tokens": 400_000,
                                          "output_tokens": 30_000, "reasoning_output_tokens": 10_000})
        self.assertEqual(fork["output_tokens"], 30_000)
        self.assertEqual(fork["tool_calls"], 2)
        self.assertEqual(fork["model"], "gpt-6-luna")
        self.assertEqual(fork["effort"], "low")
        self.assertEqual(fork["start"], "2026-11-01T10:05:02.000Z")
        self.assertEqual(fork["minutes"], 6.0)

    def test_replay_skipped_without_parent_file(self):
        path = write(self.home, fork_rows(parent_known=False), FORK)
        index = ledger.codex_index()
        row = ledger.read_codex_agent(path, index[FORK][1], index)
        self.assertEqual(row["output_tokens"], 30_000)
        self.assertEqual(row["tool_calls"], 2)

    def test_replay_skipped_by_ordinal(self):
        rows = fork_rows()
        for i, r in enumerate(rows):
            r["ordinal"] = i
        rows[0]["payload"]["subagent_history_start_ordinal"] = len(lead_rows()) + 1
        rows[0]["payload"].pop("forked_from_id")
        path = write(self.home, rows, FORK)
        index = ledger.codex_index()
        self.assertEqual(ledger.read_codex_agent(path, index[FORK][1], index)["output_tokens"], 30_000)

    def test_costs(self):
        rows, _ = self.collect()
        # luna: 50K fresh x 0.10 + 150K cached x 0.01 + 10K out x 0.50, then the >272K request
        # at 0.20 / 0.02 / 0.75: 50K fresh, 250K cached, 20K out.
        self.assertAlmostEqual(rows["p1 build 1"]["cost"], 0.0115 + 0.03, places=4)
        # terra: 20K fresh x 1 + 80K cached x 0.05 + 5K out x 5
        self.assertAlmostEqual(rows["p1 test 1"]["cost"], 0.049, places=4)
        self.assertAlmostEqual(rows["critic"]["cost"], (10_000 * 10 + 1_000 * 50) / 1e6, places=4)
        self.assertIsNone(rows["merge wave 1"]["cost"])  # gpt-reserve has no list price
        fast, _ = self.collect(fast=True)
        self.assertAlmostEqual(fast["p1 test 1"]["cost"], 0.098, places=4)

    def test_phases(self):
        rows, _ = self.collect()
        self.assertEqual(rows["p1 build 1"]["phase"], "Build")
        self.assertEqual(rows["p1 test 1"]["phase"], "Test")
        self.assertEqual(rows["merge wave 1"]["phase"], "Merge")
        self.assertEqual(rows["critic"]["phase"], "Spec")
        self.assertEqual(rows[EXEC_LANE[-8:]]["phase"], "Exec")

    def test_sessions_exec_listed_explicitly(self):
        self.run["sessions_exec"] = [OTHER_REPO]
        rows, _ = self.collect()
        self.assertIn(OTHER_REPO[-8:], rows)


class LabelTest(unittest.TestCase):
    def test_phase_by_label(self):
        cases = {"research code": "Research", "research web": "Research", "architect": "Spec", "critic": "Spec",
                 "p1 build 1": "Build", "p2 fix 3": "Build", "p1 test 2": "Test", "solo test": "Test",
                 "solo critic": "Test", "merge wave 1": "Merge", "accept 1": "Accept", "Gauss": "Subagents"}
        for label, phase in cases.items():
            self.assertEqual(ledger.codex_phase(label, "Subagents"), phase, label)

    def test_labels(self):
        tag = [f"factory:{STARTED}"]
        self.assertEqual(ledger.codex_label({"id": "x", "thread_source": f"factory:{STARTED}:p1_build_1"}, tag), "p1 build 1")
        self.assertEqual(ledger.codex_label({"id": "x", "thread_source": "factory:other:merge_wave_1"}, tag), "merge wave 1")
        self.assertEqual(ledger.codex_label({"id": "x", "source": spawned("p", "/root/research_code")}), "research code")
        self.assertEqual(ledger.codex_label({"id": "x", "source": spawned("p", None, "Gauss")}), "Gauss")
        self.assertEqual(ledger.codex_label({"id": "x", "thread_source": "factory:20261101T100000Z:auth_api_test_2"}, tag), "auth_api test 2")

    def test_tags_match_driver(self):
        # codex_build.py tags with run_tag, else `started` with only letters and digits.
        self.assertIn("factory:20261101T100000Z", ledger.codex_tags({"started": STARTED}))
        self.assertIn("factory:r42", ledger.codex_tags({"started": STARTED, "run_tag": "r42"}))

    def test_families(self):
        expected = {"gpt-6-astra": "fable", "gpt-6.1-sol": "opus", "gpt-6.1-terra": "sonnet", "gpt-6-luna": "haiku",
                    "gpt-5.4-mini": "haiku", "gpt-5.5": "other", "claude-opus-5-5": "opus", "claude-haiku-5-5": "haiku"}
        for model, slot in expected.items():
            self.assertEqual(ledger.family(model), slot, model)

    def test_unknown_model_is_unpriced(self):
        self.assertIsNone(ledger.codex_cost("gpt-reserve", [(1000, 0, 10)]))
        self.assertIsNone(ledger.codex_cost("gpt-6-solar", [(1000, 0, 10)]))


class PlatformTest(CodexFixture):
    def test_inferred_from_sessions(self):
        self.assertEqual(ledger.detect_platform(self.args(), self.run), "codex")

    def test_run_json_and_override(self):
        self.assertEqual(ledger.detect_platform(self.args(), dict(self.run, platform="claude")), "claude")
        self.assertEqual(ledger.detect_platform(self.args(platform="claude"), self.run), "claude")

    def test_unknown_ids_mean_claude(self):
        self.assertEqual(ledger.detect_platform(self.args(), dict(self.run, sessions=["not-a-codex-thread"])), "claude")


class EndToEndTest(CodexFixture):
    def test_html_and_json(self):
        done = subprocess.run([sys.executable, SCRIPT, "--factory", self.factory, "--title", "Test Ledger"],
                              capture_output=True, text=True, cwd=self.tmp, env=os.environ.copy())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("5 agents", done.stdout)
        page = read(os.path.join(self.factory, "LEDGER.html"))
        self.assertIn("OpenAI API list prices (Standard tier)", page)
        self.assertNotIn("Claude API list prices", page)
        for model in ("gpt-6-astra", "gpt-6-luna", "gpt-6.1-terra", "gpt-reserve"):
            self.assertIn(f"{model}</span>", page)
        self.assertIn('class="p-fable">gpt-6-astra', page)
        data = json.loads(read(os.path.join(self.factory, "ledger.json")))
        self.assertEqual(data["platform"], "codex")
        self.assertEqual(len(data["agents"]), 5)
        # merge wave 1 is unpriced, so the total covers the rest.
        self.assertAlmostEqual(data["estimated_cost_usd"], 0.0415 + 0.049 + 0.15 + 0.015, places=4)

    def test_fast_flag(self):
        self.run["service_tier"] = "fast"
        self.write_run()
        done = subprocess.run([sys.executable, SCRIPT, "--factory", self.factory],
                              capture_output=True, text=True, cwd=self.tmp, env=os.environ.copy())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Fast tier, 2x Standard", read(os.path.join(self.factory, "LEDGER.html")))


if __name__ == "__main__":
    unittest.main()
