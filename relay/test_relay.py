"""Tests for relay.py. Run: python3 -m unittest discover -s relay  (never spawns agy or touches the network)."""
import io, json, os, subprocess, sys, tempfile, unittest, urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import relay

TOKEN = "zq9-literal-relay-value-0001"  # matches no pattern: only literal redaction can catch it
FAKE_KEY = "AIza" + "x" * 30
INIT = {"event": "init", "conversation_id": "conv-123"}
CLEAN = ["agy", "conversations", "clean", "--yes", "conv-123"]


def done(stdout="", stderr="", code=0):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def ndjson(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


def result(response="hi", status="SUCCESS", **extra):
    return {"event": "result", "status": status, "response": response, **extra}


class ParseTest(unittest.TestCase):
    def test_models_skips_headers_rejects_unsafe_and_dedupes(self):
        text = ("Available models\nID\tNAME\nslug\tName\nmodel\tName\ngemini-x\tGemini X\textra\n-bad\tFlag\n"
                "--model=x\tFlag\nbad slug\tSpace\na;rm\tShell\ngemini-x\tDuplicate\nclaude-y\t\nno-tab-line\n")
        self.assertEqual(relay.parse_models(text),
                         [{"id": "gemini-x", "name": "Gemini X"}, {"id": "claude-y", "name": "claude-y"}])

    def test_models_cap(self):
        found = relay.parse_models("m0\tZero\n" + "".join(f"m{i}\tM {i}\n" for i in range(100)))
        self.assertEqual(len(found), 64)
        self.assertEqual(found[-1]["id"], "m63")

    def test_usage_compacts_to_one_line(self):
        text = ("Quota\nGroup\tWindow\tRemaining\nGemini Models\tWeekly Limit\t41%\n\t5-hour Limit\t39%\n"
                "Claude and GPT\t80%\t75%\n")
        self.assertEqual(relay.parse_usage(text), "Gemini Models: 41% wk / 39% 5h | Claude and GPT: 80% wk / 75% 5h")
        self.assertEqual(relay.parse_usage("nothing here\n"), "")

    def test_usage_cap(self):
        out = relay.parse_usage("".join(f"Group number {i}\t10%\t20%\n" for i in range(100)))
        self.assertEqual(len(out), 500)
        self.assertNotIn("\n", out)

    def test_get_usage_is_never_fatal(self):
        with mock.patch.object(relay.subprocess, "run", return_value=done("G\t1%\t2%", code=1)):
            self.assertEqual(relay.get_agy_usage("agy"), "")
        for error in (OSError("gone"), subprocess.TimeoutExpired("agy", 1)):
            with mock.patch.object(relay.subprocess, "run", side_effect=error):
                self.assertEqual(relay.get_agy_usage("agy"), "")

    def test_prompt_history_and_framing(self):
        prompt = relay.format_prompt("  SYSTEM  ", [{"role": "user", "texts": ["q1"]},
                                                    {"role": "model", "texts": ["a1", "a1b"]},
                                                    {"role": "user", "texts": ["q2"]}])
        order = ["SYSTEM", "=== Conversation so far ===", "[User]\nq1", "[Assistant]\na1\n\na1b",
                 "=== Latest user message ===\n\nq2", "read-only"]
        self.assertTrue(prompt.startswith("SYSTEM\n\n"))
        positions = [prompt.index(part) for part in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("do not invoke any tools", prompt)

    def test_prompt_single_turn_has_no_history(self):
        prompt = relay.format_prompt("S", [{"role": "user", "texts": ["only"]}])
        self.assertNotIn("Conversation so far", prompt)
        self.assertIn("=== Latest user message ===\n\nonly", prompt)


class TurnTest(unittest.TestCase):
    def turn(self, outcome, model="gemini-x", timeout=5):
        """Run one turn against a fake subprocess.run; `outcome` is the turn's CompletedProcess or exception."""
        self.calls = []

        def fake(args, **kw):
            self.calls.append((args, kw))
            if args[1:3] == ["conversations", "clean"]:
                return done()
            self.cwd_was_empty = os.listdir(kw["cwd"]) == []
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with mock.patch.object(relay.subprocess, "run", side_effect=fake):
            return relay.run_agy_turn("agy", model, "PROMPT", timeout)

    def test_happy_path_and_cleanup(self):
        with mock.patch.dict(os.environ, {"AGY_RELAY_TOKEN": TOKEN, "AGY_SYNC_TOKEN": TOKEN}):
            out = self.turn(done("noise\n" + ndjson(INIT, result(duration_seconds=1.5, usage={"tokens": 3}))))
        self.assertEqual(out, {"reply": "hi", "error": "", "duration": 1.5, "usage": {"tokens": 3}})
        args, kw = self.calls[0]
        self.assertEqual(args[:3], ["agy", "--model", "gemini-x"])
        self.assertEqual(json.loads(args[args.index("--settings") + 1]),
                         {"toolPermission": "strict", "allowNonWorkspaceAccess": False})
        self.assertEqual(json.loads(kw["input"]), {"event": "user", "message": {"content": "PROMPT"}})
        self.assertFalse(kw["shell"])
        self.assertFalse(set(relay.TOKEN_ENV) & set(kw["env"]))
        self.assertTrue(self.cwd_was_empty)
        self.assertFalse(os.path.exists(kw["cwd"]))
        self.assertEqual([c[0] for c in self.calls[1:]], [CLEAN])

    def test_nested_event_shape(self):
        out = self.turn(done(ndjson({"type": "init", "init": {"conversationId": "conv-123"}},
                                    {"type": "result", "result": {"status": "SUCCESS", "response": "nested"}})))
        self.assertEqual(out["reply"], "nested")
        self.assertEqual(self.calls[-1][0], CLEAN)

    def test_unsafe_conversation_id_is_not_passed_to_clean(self):
        self.turn(done(ndjson({"event": "init", "conversation_id": "--all"}, result())))
        self.assertEqual(len(self.calls), 1)

    def test_empty_response_surfaces_denied_tool(self):
        out = self.turn(done(ndjson(INIT, result("")), stderr="tool call denied: run_command"))
        self.assertEqual(out["reply"], "")
        self.assertIn("empty response", out["error"])
        self.assertIn("tool call denied: run_command", out["error"])
        self.assertEqual(self.calls[-1][0], CLEAN)

    def test_failure_without_result_event(self):
        out = self.turn(done(code=3))
        self.assertIn("exit 3", out["error"])
        self.assertIn("missing", out["error"])

    def test_invalid_model_never_spawns(self):
        for model in ("-bad", "--dangerously", "a b", "", None, "x" * 129):
            with self.subTest(model=model), mock.patch.object(relay.subprocess, "run") as run:
                with self.assertRaises(ValueError):
                    relay.run_agy_turn("agy", model, "p")
                run.assert_not_called()

    def test_timeout_is_handled_and_cleaned(self):
        out = self.turn(subprocess.TimeoutExpired("agy", 13, output=ndjson(INIT).encode()))
        self.assertEqual((out["reply"], out["error"]), ("", "agy timed out after 5s"))
        self.assertEqual(self.calls[0][1]["timeout"], 5 + relay.KILL_GRACE)
        self.assertEqual(self.calls[-1][0], CLEAN)

    def test_missing_binary(self):
        self.assertIn("cannot run agy", self.turn(FileNotFoundError("agy"))["error"])

    def test_secrets_scrubbed_from_reply_and_errors(self):
        dirty = f"leak {TOKEN} and {FAKE_KEY} end"
        with mock.patch.object(relay, "LITERAL_SECRETS", [TOKEN]):
            reply = self.turn(done(ndjson(INIT, result(dirty))))["reply"]
            from_event = self.turn(done(ndjson(INIT, result("", "ERROR", error={"message": dirty}))))["error"]
            from_stderr = self.turn(done(stderr=dirty, code=1))["error"]
        for text in (reply, from_event, from_stderr):
            self.assertIn("[REDACTED]", text)
            self.assertNotIn(TOKEN, text)
            self.assertNotIn(FAKE_KEY, text)


class PollTest(unittest.TestCase):
    def setUp(self):
        self.now, self.sent, self.replies, self.sleeps = [1000.0], [], [], []
        patcher = mock.patch.object(relay, "log")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.relay = relay.Relay({"host": "vm", "agy_bin": "agy", "role": "pc"},self.call, clock=lambda: self.now[0], sleep=self.sleeps.append)

    def call(self, path, data):
        self.sent.append((path, data))
        reply = self.replies.pop(0) if self.replies else {}
        if isinstance(reply, Exception):
            raise reply
        return reply

    def beat(self):
        self.relay.poll()
        return self.sent[-1][1]

    def test_heartbeat_on_start_change_and_interval(self):
        self.relay.models, self.relay.usage = [{"id": "m", "name": "M"}], "G: 1% wk"
        full = {"role": "pc", "heartbeat": True, "host": "vm", "models": self.relay.models, "usage": "G: 1% wk"}
        idle = {"role": "pc"}
        self.assertEqual(self.beat(), full)
        for _ in range(3):
            self.now[0] += 5
            self.assertEqual(self.beat(), idle)
        self.now[0] = 1119
        self.assertEqual(self.beat(), idle)
        self.now[0] = 1120
        self.assertEqual(self.beat(), full)
        self.relay.usage = "G: 2% wk"
        self.assertEqual(self.beat()["usage"], "G: 2% wk")
        self.assertEqual(self.beat(), idle)

    def test_empty_info_is_omitted_and_check_flag(self):
        self.relay.poll(check=True)
        self.assertEqual(self.sent[-1], ("/api/relay/poll", {"role": "pc", "heartbeat": True, "host": "vm", "check": True}))

    def test_standby_logs_changes_only_and_polls_idle(self):
        standby = {"job": None, "standby": "cloud_online"}
        self.replies = [standby, standby, {"job": None, "standby": "pc_disabled"}, {"job": None}, {"job": None}]
        self.relay.job_at = self.now[0]  # recently active: would otherwise poll fast
        for expected_logs, delay in ((1, 5), (1, 5), (2, 5), (3, 2), (3, 2)):
            self.assertIsNone(self.relay.poll())
            self.assertEqual((relay.log.call_count, self.relay.delay()), (expected_logs, delay))

    def test_failed_heartbeat_is_resent(self):
        self.replies = [OSError("down")]
        self.assertRaises(OSError, self.relay.poll)
        self.assertTrue(self.beat()["heartbeat"])

    def test_adaptive_delay_and_backoff(self):
        with mock.patch.object(self.relay, "refresh_info"), mock.patch.object(self.relay, "run_job") as run_job:
            self.assertFalse(self.relay.cycle())
            self.assertEqual(self.relay.delay(), 5)
            self.replies = [{"job": {"id": "j1"}}]
            self.assertTrue(self.relay.cycle())
            run_job.assert_called_once_with({"id": "j1"})
            self.assertEqual(self.relay.delay(), 2)
            self.now[0] += relay.ACTIVE_WINDOW - 1
            self.assertEqual(self.relay.delay(), 2)
            self.now[0] += 1
            self.assertEqual(self.relay.delay(), 5)
            self.replies = [OSError("down")] * 6
            waits = []
            for _ in range(6):
                self.assertFalse(self.relay.step())
                waits.append(self.relay.delay())
            self.assertEqual(waits, [5, 10, 20, 30, 30, 30])
            self.assertTrue(self.relay.step())
            self.assertEqual(self.relay.delay(), 5)

    def test_info_refresh_interval_and_retry(self):
        with mock.patch.object(relay, "list_agy_models", return_value=[]) as models, \
                mock.patch.object(relay, "get_agy_usage", return_value=""):
            for step, calls in ((0, 1), (59, 1), (1, 2)):
                self.now[0] += step
                self.relay.refresh_info()
                self.assertEqual(models.call_count, calls)
            models.return_value = [{"id": "m", "name": "M"}]
            for step, calls in ((60, 3), (899, 3), (1, 4)):
                self.now[0] += step
                self.relay.refresh_info()
                self.assertEqual(models.call_count, calls)

    def run_job(self, outcome):
        with mock.patch.object(relay, "run_agy_turn", **outcome), mock.patch.object(relay, "get_agy_usage", return_value="U"):
            self.relay.run_job({"id": "j1", "model": "m", "system": "s", "turns": []})

    def test_job_completion_retries_transient_errors(self):
        self.replies = [OSError("down"), {"ok": True}]
        self.run_job({"return_value": {"reply": "r", "error": "", "duration": 2.4}})
        self.assertEqual([p for p, _ in self.sent], ["/api/relay/complete"] * 2)
        self.assertEqual(self.sent[-1][1], {"id": "j1", "role": "pc", "reply": "r", "meta": "Antigravity Plan (PC) · m · 2s", "usage": "U"})
        self.assertEqual(self.sleeps, [1])

    def test_cleanup_runs_after_completion(self):
        order = []
        self.call = lambda path, data: order.append(path) or {"ok": True}
        self.relay.call = self.call
        with mock.patch.object(relay, "clean_conversation", side_effect=lambda agy, cid: order.append(("clean", cid))):
            self.run_job({"return_value": {"reply": "r", "error": "", "duration": 1, "conv_id": "conv-123"}})
        self.assertEqual(order, ["/api/relay/complete", ("clean", "conv-123")])

    def test_cleanup_runs_even_when_completion_crashes(self):
        self.replies = [RuntimeError("boom")]
        with mock.patch.object(relay, "clean_conversation") as clean, self.assertRaises(RuntimeError):
            self.run_job({"return_value": {"reply": "r", "error": "", "duration": 1, "conv_id": "conv-123"}})
        clean.assert_called_once_with("agy", "conv-123")

    def test_deferred_turn_returns_conv_id_without_cleaning(self):
        calls = []
        with mock.patch.object(relay.subprocess, "run", side_effect=lambda a, **kw: calls.append(a) or done(ndjson(INIT, result()))):
            out = relay.run_agy_turn("agy", "m", "p", 5, defer_clean=True)
        self.assertEqual((out["reply"], out["conv_id"], len(calls)), ("hi", "conv-123", 1))

    def claimed(self, ttl_ms, took):
        """Run a job with claim_ttl_ms whose turn takes `took` seconds; returns (turn timeout, usage calls)."""
        seen = {}

        def turn(agy, model, prompt, timeout, defer_clean=False):
            seen["timeout"], seen["defer"] = timeout, defer_clean
            self.now[0] += took
            return {"reply": "r", "error": "", "duration": took, "conv_id": ""}

        self.replies = [{"ok": True}]
        with mock.patch.object(relay, "run_agy_turn", side_effect=turn), \
                mock.patch.object(relay, "get_agy_usage", return_value="U") as usage:
            self.relay.run_job({"id": "j1", "model": "m", "system": "s", "turns": [], "claim_ttl_ms": ttl_ms})
        self.assertTrue(seen["defer"])
        return seen["timeout"], usage.call_count

    def test_claim_ttl_caps_timeout_and_skips_late_usage(self):
        self.assertEqual(self.claimed(240000, 10), (180, 1))  # default --timeout already fits
        self.relay.timeout = 600
        self.assertEqual(self.claimed(240000, 10), (205, 1))  # slow --timeout is capped
        self.assertEqual(self.claimed(20000, 1), (15, 1))  # floor
        self.assertEqual(self.claimed(240000, 180), (205, 0))  # >= 75% of the claim used: skip usage
        self.relay.timeout = 180
        self.assertEqual(self.claimed(None, 500), (180, 1))  # old Worker: no budget, unchanged behaviour

    def test_job_crash_is_reported_and_4xx_not_retried(self):
        self.replies = [urllib.error.HTTPError("u", 409, "no", {}, io.BytesIO())]
        self.run_job({"side_effect": ValueError("invalid model id")})
        self.assertEqual(len(self.sent), 1)
        self.assertIn("invalid model id", self.sent[0][1]["error"])
        self.assertNotIn("reply", self.sent[0][1])

    def test_health_heartbeat_on_model_probe_failure_and_recovery(self):
        self.replies = [{"job": None}, {"job": None}]
        with mock.patch.object(relay, "list_agy_models", side_effect=RuntimeError("not signed in")), \
                mock.patch.object(relay, "get_agy_usage", return_value=""):
            self.relay.refresh_info()
            self.relay.poll()
        self.assertFalse(self.sent[-1][1]["healthy"])
        self.assertIn("not signed in", self.sent[-1][1]["health_error"])
        self.now[0] += 100
        with mock.patch.object(relay, "list_agy_models", return_value=[{"id": "m", "name": "M"}]), \
                mock.patch.object(relay, "get_agy_usage", return_value=""):
            self.relay.refresh_info()
            self.relay.poll()
        self.assertTrue(self.sent[-1][1]["healthy"])

    def test_log_swallows_oserror(self):
        bad = mock.Mock()
        bad.write.side_effect = PermissionError("locked")
        bad.encoding = "utf-8"
        with mock.patch.object(relay.sys, "stdout", bad):
            relay.log("should not raise")


class LockTest(unittest.TestCase):
    def test_single_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "relay.lock"
            first = relay.acquire_lock(path)
            self.assertIsNotNone(first)
            self.assertIsNone(relay.acquire_lock(path))
            relay.release_lock(first)
            again = relay.acquire_lock(path)
            self.assertIsNotNone(again)
            relay.release_lock(again)


class ConfigTest(unittest.TestCase):
    def load(self, cfg, env=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            return relay.load_config(path, env=env or {})

    def test_https_required_except_localhost(self):
        for url in ("https://bridge.example.com/", "http://127.0.0.1:8787", "http://localhost:8787"):
            with self.subTest(url=url):
                self.assertEqual(self.load({"worker_url": url, "relay_token": "t"})["worker_url"], url.rstrip("/"))
        for url in ("http://bridge.example.com", "http://127.0.0.1.example.com", "http://localhost@example.com",
                    "ftp://localhost", "bridge.example.com", ""):
            with self.subTest(url=url), self.assertRaises(SystemExit):
                self.load({"worker_url": url, "relay_token": "t"})

    def test_role_default_and_overrides(self):
        self.assertEqual((relay.default_role("nt"), relay.default_role("posix")), ("pc", "cloud"))
        base = {"worker_url": "https://bridge.example.com", "sync_token": "t"}
        self.assertEqual(self.load(base)["role"], relay.default_role())
        for role in relay.ROLES:
            self.assertEqual(self.load({**base, "role": role})["role"], role)
        self.assertEqual(self.load({**base, "role": "pc"}, {"AGY_RELAY_ROLE": "cloud"})["role"], "cloud")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(base), encoding="utf-8")
            self.assertEqual(relay.load_config(path, env={"AGY_RELAY_ROLE": "cloud"}, role="pc")["role"], "pc")
        with self.assertRaises(SystemExit):
            self.load({**base, "role": "laptop"})

    def test_token_required_and_env_overrides(self):
        base = {"worker_url": "https://bridge.example.com", "sync_token": "from-file", "host": "h" * 100}
        cfg = self.load(base)
        self.assertEqual((cfg["token"], cfg["host"]), ("from-file", "h" * 80))
        self.assertEqual(self.load(base, {"AGY_RELAY_TOKEN": "from-env"})["token"], "from-env")
        with self.assertRaises(SystemExit):
            self.load({"worker_url": "https://bridge.example.com"})


if __name__ == "__main__":
    unittest.main()
