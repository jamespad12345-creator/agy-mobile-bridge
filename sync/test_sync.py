import argparse, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.brain = Path(tmp.name)

    def transcript(self, records, cid="conv-1"):
        path = self.brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r) for r in records) + '\n{"partial', encoding="utf-8")
        return path

    def test_parse_transcript(self):
        ts = "2026-01-01T00:00:00Z"
        rec = lambda i, t, **kw: {"step_index": i, "type": t, "created_at": ts, **kw}
        msgs = sync.parse_transcript(self.transcript([
            rec(0, "USER_INPUT", content="hi"),
            rec(1, "GENERIC", content="noise"),
            rec(2, "PLANNER_RESPONSE", thinking="secret plan", tool_calls=[{"name": "x"}]),
            rec(3, "PLANNER_RESPONSE", content="hello", thinking="hmm"),
            rec(4, "USER_INPUT", content="  "),
            rec(5, "USER_INPUT", content="x" * (sync.MSG_CAP + 50)),
        ]))
        self.assertEqual([(m["id"], m["role"]) for m in msgs], [("conv-1:0", "user"), ("conv-1:3", "assistant"), ("conv-1:5", "user")])
        self.assertEqual(msgs[1]["content"], "hello")
        self.assertEqual(msgs[0]["created_at"], "2026-01-01T00:00:00.000Z")
        self.assertLess(len(msgs[2]["content"]), sync.MSG_CAP + 20)

    def test_checkpoint_extraction(self):
        key = "AIza" + "A1" * 18
        summary = "summary " + key + " " + "y" * (sync.MSG_CAP + 100)
        path = self.transcript([
            {"step_index": 0, "type": "USER_INPUT", "content": "hi"},
            {"step_index": 1, "type": "CHECKPOINT", "created_at": "2026-01-01T00:00:00Z", "content": summary},
        ])
        msg = sync.parse_transcript(path)[1]
        self.assertEqual((msg["id"], msg["role"]), ("conv-1:1", "checkpoint"))
        self.assertGreater(len(msg["content"]), sync.MSG_CAP)  # uses CHECKPOINT_CAP, not MSG_CAP
        self.assertIn("[REDACTED]", msg["content"])
        self.assertNotIn(key, msg["content"])

    def test_checkpoint_truncated_uses_full_transcript(self):
        cut = lambda step, **kw: {"step_index": step, "type": "CHECKPOINT", "content": f"short {step}",
                                  "truncated_fields": ["content"], **kw}
        path = self.transcript([cut(1), cut(2), cut(3, content=""),
                                {"step_index": 4, "type": "CHECKPOINT", "content": "complete"}])
        contents = lambda: [m["content"] for m in sync.parse_transcript(path)]
        self.assertEqual(contents(), ["short 1", "short 2", "complete"])  # no full transcript yet

        key = "ghp_" + "a1" * 18
        full = [{"step_index": 1, "type": "CHECKPOINT", "content": f"full one {key}"},
                {"step_index": 3, "type": "CHECKPOINT", "content": "full three"},
                {"step_index": 4, "type": "CHECKPOINT", "content": "must not replace untruncated"}]
        path.with_name(sync.FULL_TRANSCRIPT).write_text("\n".join(map(json.dumps, full)), encoding="utf-8")
        self.assertEqual(contents(), ["full one [REDACTED]", "short 2", "full three", "complete"])

    def test_full_transcript_change_triggers_reparse(self):
        path = self.transcript([{"step_index": 1, "type": "CHECKPOINT", "content": "short", "truncated_fields": ["content"]}])
        cache = {}
        first = sync.build_payload("conv-1", path, {}, cache)
        self.assertEqual(first["messages"][0]["content"], "short")
        path.with_name(sync.FULL_TRANSCRIPT).write_text(
            json.dumps({"step_index": 1, "type": "CHECKPOINT", "content": "the full summary"}), encoding="utf-8")
        second = sync.build_payload("conv-1", path, {}, cache, first["content_hash"])
        self.assertEqual(second["messages"][0]["content"], "the full summary")

    def test_max_turns(self):
        self.assertEqual(sync.MAX_TURNS, 500)
        records = [{"step_index": i, "type": "PLANNER_RESPONSE", "content": f"m{i}"} for i in range(sync.MAX_TURNS + 7)]
        msgs = sync.parse_transcript(self.transcript(records))
        self.assertEqual(len(msgs), 500)
        self.assertEqual((msgs[0]["content"], msgs[-1]["content"]), ("m7", "m506"))

    def test_scrub_secrets(self):
        pem = lambda kind: f"-----BEGIN {kind}PRIVATE KEY-----\nMIIabc\n-----END {kind}PRIVATE KEY-----"
        for secret in ("AIza" + "A1" * 18, "sk-" + "a1" * 12, "ghp_" + "a1" * 18, "Bearer abc.def-ghi==",
                       pem("RSA "), pem(""), "x-antigravity-csrf-token: 1234-abcd",
                       '"x-antigravity-csrf-token": "1234-abcd"', "API_KEY='" + "z9" * 10 + "'"):
            with self.subTest(secret=secret):
                out = sync.scrub_secrets(f"before {secret} after")
                self.assertIn("[REDACTED]", out)
                self.assertNotIn(secret, out)
                self.assertTrue(out.startswith("before "))
        self.assertEqual(sync.scrub_secrets("task-management-system-design"), "task-management-system-design")

    def test_scrub_new_patterns(self):
        cases = [  # (text, secret value that must vanish)
            ("password=hunter2hunter2", "hunter2hunter2"),
            ("Token: 'abcd1234efgh'", "abcd1234efgh"),
            ('"sync_token": "s3cr3t-v4lue-xyz"', "s3cr3t-v4lue-xyz"),
            ("PASSPHRASE = correct-horse-battery", "correct-horse-battery"),
            ("client_secret:zzzzyyyyxxxx", "zzzzyyyyxxxx"),
            ("sk_live_51Habc123XYZ", "sk_live_51Habc123XYZ"),
            ("SK_TEST_abcDEF987", "SK_TEST_abcDEF987"),
            ("AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
            ("xoxb-1234-5678-abcdEFGH", "xoxb-1234-5678-abcdEFGH"),
            ("XOXP-99-aa-bb", "XOXP-99-aa-bb"),
            ("https://admin:p4ss@db.example.com/x", "admin:p4ss"),
            ("bearer abc.def-ghi==", "abc.def-ghi=="),
            ("BEARER xyz123", "xyz123"),
        ]
        for text, value in cases:
            with self.subTest(text=text):
                out = sync.scrub_secrets(f"before {text} after")
                self.assertIn("[REDACTED]", out)
                self.assertNotIn(value, out)
                self.assertTrue(out.startswith("before "))
        self.assertEqual(sync.scrub_secrets("https://admin:p4ss@db.example.com/x"), "https://[REDACTED]@db.example.com/x")
        for benign in ("https://example.com:8080/path?a=b@c", "tokens are fine", "password: short"):
            self.assertEqual(sync.scrub_secrets(benign), benign)

    def test_scrub_runtime_literal_sync_token(self):
        tok = "Zq9-literal-sync-tok"
        self.assertEqual(sync.scrub_secrets(f"x {tok} y", [tok]), "x [REDACTED] y")
        with mock.patch.object(sync, "LITERAL_SECRETS", []):
            self.assertIn(tok, sync.clean(f"saw {tok}", 100))
            cfg = self.brain / "config.json"
            cfg.write_text(json.dumps({"worker_url": "https://w.example", "sync_token": tok}), encoding="utf-8")
            with mock.patch.object(sync, "run_cycle"), mock.patch.object(sync, "STATE_FILE", self.brain / ".sync_state.json"):
                self.assertEqual(sync.main(["--once", "--config", str(cfg)]), 0)
            self.assertEqual(sync.clean(f"saw {tok} in transcript", 100), "saw [REDACTED] in transcript")

    def test_write_mobile_handoff(self):
        msg = {"id": "m1", "role": "user", "content": "from phone", "created_at": "2026-01-01T00:00:00.000Z"}
        self.assertEqual(sync.write_mobile_handoff(self.brain, "conv-1", [msg]), ["m1"])
        self.assertEqual(sync.write_mobile_handoff(self.brain, "conv-1", [msg, {**msg, "id": "m2"}]), ["m1", "m2"])
        text = (self.brain / "conv-1" / sync.HANDOFF).read_text(encoding="utf-8")
        self.assertEqual(text.count("<!-- msg:m1 -->"), 1)
        self.assertEqual(text.count("<!-- msg:m2 -->"), 1)
        with self.assertRaises(ValueError):
            sync.write_mobile_handoff(self.brain, "../evil", [msg])

    def test_incremental_hash_skip(self):
        rec = {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-01-01T00:00:00Z", "content": "hi"}
        state, sent = {"hashes": {}, "meta": {}}, []
        build = lambda records: sync.build_payload("conv-1", self.transcript(records), {}, {})
        self.assertEqual(sync.push_changed([build([rec])], state, sent.append), 1)
        self.assertEqual(sync.push_changed([build([rec])], state, sent.append), 0)
        self.assertEqual(sync.push_changed([build([rec, {**rec, "step_index": 1, "content": "more"}])], state, sent.append), 1)
        self.assertEqual(len(sent), 2)

    def test_failed_push_is_retried(self):
        def boom(_):
            raise OSError("offline")
        state = {"hashes": {}}
        self.assertEqual(sync.push_changed([{"id": "a", "content_hash": "h"}], state, boom), 0)
        self.assertEqual(state["hashes"], {})

    def test_lock_contention_exits_cleanly(self):
        cfg = self.brain / "config.json"
        cfg.write_text(json.dumps({"worker_url": "https://w.example", "sync_token": "t0k3n-abcdef"}), encoding="utf-8")
        with mock.patch.object(sync, "STATE_FILE", self.brain / ".sync_state.json"), \
                mock.patch.object(sync, "LITERAL_SECRETS", []), \
                mock.patch.object(sync, "run_cycle") as cycle, mock.patch.object(sync, "log") as log:
            held = sync.acquire_lock()
            self.assertIsNotNone(held)
            self.assertTrue((self.brain / ".sync.lock").exists())
            try:
                self.assertIsNone(sync.acquire_lock())  # second handle in contention
                for mode in ("--once", "--watch"):
                    with self.subTest(mode=mode):
                        self.assertEqual(sync.main([mode, "--config", str(cfg)]), 0)
                cycle.assert_not_called()
                self.assertIn("another sync instance", log.call_args[0][0])
                self.assertEqual(sync.main(["--dry-run", "--config", str(cfg)]), 0)  # dry run needs no lock
                self.assertEqual(cycle.call_count, 1)
            finally:
                sync.release_lock(held)
            self.assertEqual(sync.main(["--once", "--config", str(cfg)]), 0)  # free again -> runs
            self.assertEqual(cycle.call_count, 2)
            again = sync.acquire_lock()  # main released its lock
            self.assertIsNotNone(again)
            sync.release_lock(again)

    def test_save_state_atomic(self):
        path = self.brain / ".sync_state.json"
        stale = self.brain / ".sync_state.stale.tmp"
        stale.write_text("garbage", encoding="utf-8")
        sync.save_state({"hashes": {"a": "1"}}, path)
        sync.save_state({"hashes": {"a": "2"}, "meta": {}}, path)
        self.assertEqual(sync.load_state(path)["hashes"], {"a": "2"})
        self.assertEqual(stale.read_text(encoding="utf-8"), "garbage")  # untouched, no collision
        self.assertEqual(sorted(p.name for p in self.brain.glob("*.tmp")), [stale.name])
        with mock.patch.object(sync.os, "replace", side_effect=OSError("locked")):
            with self.assertRaises(OSError):
                sync.save_state({"hashes": {"a": "3"}}, path)
        self.assertEqual(sync.load_state(path)["hashes"], {"a": "2"})  # old state intact
        self.assertEqual(sorted(p.name for p in self.brain.glob("*.tmp")), [stale.name])  # failed temp removed

    def test_unchanged_artifacts_not_reread(self):
        rec = {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-01-01T00:00:00Z", "content": "hi"}
        self.transcript([rec])
        art = self.brain / "conv-1" / "plan.md"
        art.write_text("plan v1", encoding="utf-8")
        pushed = []
        call = lambda path, data=None: pushed.append(data) or {} if path.endswith("/push") else {}
        cfg, cache = {"worker_url": "https://w.example"}, {}
        with mock.patch.object(sync, "BRAIN", self.brain), mock.patch.object(sync, "STATE_FILE", self.brain / ".sync_state.json"), \
                mock.patch.object(sync, "list_conversations", return_value={}), \
                mock.patch.object(sync, "read_artifact", wraps=sync.read_artifact) as reads, \
                mock.patch.object(sync, "scan_transcript", wraps=sync.scan_transcript) as scans:
            sync.run_cycle(cfg, call, cache)
            self.assertEqual((len(pushed), reads.call_count, scans.call_count), (1, 1, 1))
            sync.run_cycle(cfg, call, cache)
            (self.brain / "conv-1" / sync.HANDOFF).write_text("# handoff", encoding="utf-8")  # ignored by signature
            sync.run_cycle(cfg, call, cache)
            self.assertEqual((len(pushed), reads.call_count, scans.call_count), (1, 1, 1))  # nothing re-read
            art.write_text("plan v2 - longer", encoding="utf-8")
            sync.run_cycle(cfg, call, cache)
            self.assertEqual((len(pushed), reads.call_count, scans.call_count), (2, 2, 1))  # artifact only
            self.assertEqual(pushed[-1]["conversations"][0]["artifacts"][0]["content"], "plan v2 - longer")

    def test_discover_caps_pinned(self):
        for i in range(6):
            t = self.transcript([{"type": "USER_INPUT", "content": "x"}], f"c{i}")
            os.utime(t, (1000 + i, 1000 + i))
        meta = {f"c{i}": {"pinned": True} for i in range(6)}
        got = [cid for cid, _ in sync.discover(self.brain, meta, max_recent=1, max_pinned=3)]
        self.assertEqual(got, ["c5", "c4", "c3"])

    def test_user_input_cleaning(self):
        raw = ("<USER_REQUEST>\nfix the <b>login</b> bug\n</USER_REQUEST>\n"
               "<ADDITIONAL_METADATA>\nThe current local time is 2026-01-01T00:00:00Z.\n"
               "/grill-me is a [Slash Command]:\n<GRILL_ME>\ninterview blob\n</GRILL_ME>\n"
               "<SKILL>\nskill blob\n</SKILL>\n</ADDITIONAL_METADATA>\n"
               "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` from None to "
               "Gemini 3.1 Pro (High). No need to comment.\n</USER_SETTINGS_CHANGE>")
        path = self.transcript([{"step_index": 0, "type": "USER_INPUT", "content": raw}])
        content = sync.parse_transcript(path)[0]["content"]
        self.assertEqual(content, "fix the <b>login</b> bug\n[[meta: /grill-me · Model: Gemini 3.1 Pro (High)]]")
        self.assertEqual(sync.derive_title([{"role": "user", "content": content}]), "fix the <b>login</b> bug")
        self.assertEqual(sync.format_user_input("hello\n<ADDITIONAL_METADATA>\nnoise\n</ADDITIONAL_METADATA>"), "hello")
        self.assertEqual(sync.build_payload("conv-1", path, {}, {})["fmt"], sync.FMT)

    def test_subagent_filtering(self):
        reply = {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "working"}
        ask = {"step_index": 0, "type": "USER_INPUT", "content": "hi"}
        for cid, rec in (("user", ask), ("idle", reply), ("fresh", reply), ("running", reply), ("child", ask)):
            path = self.transcript([rec], cid)
            if cid != "fresh":
                os.utime(path, (1000, 1000))
        meta = {"running": {"running": True}, "child": {"is_subagent": True}}
        prune = []
        got = {cid for cid, _ in sync.discover(self.brain, meta, max_recent=1, prune=prune)}
        self.assertEqual(got, {"user", "fresh", "running"})  # active subagents don't use up max_recent
        self.assertEqual(sorted(prune), ["child", "idle"])

        sent = []
        call = lambda path, data=None: sent.append(data) or {} if path.endswith("/push") else {}
        cfg, cache = {"worker_url": "https://w.example"}, {}
        state_file = self.brain / ".sync_state.json"
        sync.save_state({"hashes": {}, "meta": {"idle": {"running": True}, "child": {"is_subagent": True}},
                         "worker_url": cfg["worker_url"]}, state_file)
        with mock.patch.object(sync, "BRAIN", self.brain), mock.patch.object(sync, "STATE_FILE", state_file), \
                mock.patch.object(sync, "list_conversations", return_value={}), mock.patch.object(sync, "log"):
            sync.run_cycle(cfg, call, cache)
            sync.run_cycle(cfg, call, cache)
        prunes = [sorted(d["prune_ids"]) for d in sent if "prune_ids" in d]
        self.assertEqual(prunes, [["child", "idle", "running"]])  # sent once; cached "running" is ignored
        self.assertEqual({d["conversations"][0]["id"] for d in sent if "conversations" in d}, {"user", "fresh"})

    def test_pinned_subagent_not_pruned(self):
        reply = {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "working"}
        for cid in ("pinned-sub", "mobile-sub", "plain-sub"):
            os.utime(self.transcript([reply], cid), (1000, 1000))  # idle subagents
        meta = {"pinned-sub": {"is_subagent": True, "pinned": True}, "mobile-sub": {"mobile": True},
                "plain-sub": {"is_subagent": True}}
        prune = []
        got = {cid for cid, _ in sync.discover(self.brain, meta, max_recent=0, prune=prune)}
        self.assertEqual(prune, ["plain-sub"])
        self.assertEqual(got, {"pinned-sub", "mobile-sub"})  # kept via pinned slots

    def watch(self, states, on_sleep=lambda n: None, **patches):
        """Run --watch --when-open for len(states) ticks on a fake clock; returns the sleep durations."""
        clock, sleeps = [0.0], []

        def sleep(secs):
            sleeps.append(secs)
            clock[0] += secs
            on_sleep(len(sleeps))
            if len(sleeps) == len(states):
                raise KeyboardInterrupt

        args = argparse.Namespace(watch=True, when_open=True, dry_run=False)
        with mock.patch.multiple(sync, is_antigravity_running=mock.Mock(side_effect=states), BRAIN=self.brain,
                                 log=mock.DEFAULT, **patches), \
                mock.patch.object(sync.time, "sleep", sleep), \
                mock.patch.object(sync.time, "monotonic", lambda: clock[0]):
            self.assertEqual(sync.loop({}, None, args), 0)
        return sleeps

    def test_when_open_final_sync_on_close(self):
        cycle, pull = mock.Mock(return_value=True), mock.Mock()
        sleeps = self.watch([True, True, False, False], run_cycle=cycle, pull_replies=pull)
        self.assertEqual(sleeps, [5, 5, 60, 60])
        self.assertEqual(cycle.call_count, 2)  # startup + open -> closed
        pull.assert_not_called()

    def test_when_open_closed_is_idle(self):
        cycle, pull, sig = mock.Mock(return_value=True), mock.Mock(), mock.Mock(return_value={})
        sleeps = self.watch([False] * 10, run_cycle=cycle, pull_replies=pull, local_signature=sig)
        self.assertEqual(sleeps, [60] * 10)
        self.assertEqual((cycle.call_count, sig.call_count, pull.call_count), (1, 2, 0))  # startup only

    def test_when_open_syncs_on_change_and_pulls_every_minute(self):
        path = self.transcript([{"type": "USER_INPUT", "content": "hi"}])

        def on_sleep(n):
            if n == 2:
                (self.brain / "conv-1" / sync.HANDOFF).write_text("x", encoding="utf-8")  # ignored
            if n == 4:
                path.write_text("changed transcript", encoding="utf-8")

        cycle, pull = mock.Mock(return_value=True), mock.Mock()
        # 30 ticks of 5 s: syncs at t=0 and t=20; pulls at t=80 and t=140.
        self.watch([True] * 30, on_sleep, run_cycle=cycle, pull_replies=pull)
        self.assertEqual((cycle.call_count, pull.call_count), (2, 2))

    def test_when_open_failed_sync_retries_each_minute(self):
        cycle = mock.Mock(side_effect=OSError("offline"))
        self.watch([True] * 25, run_cycle=cycle, pull_replies=mock.Mock())
        self.assertEqual(cycle.call_count, 3)  # t=0, 60, 120 - not every tick

    def test_run_cycle_read_error_returns_false(self):
        self.transcript([{"step_index": 0, "type": "USER_INPUT", "content": "hi"}])
        call, cache = mock.Mock(return_value={}), {}
        with mock.patch.multiple(sync, BRAIN=self.brain, STATE_FILE=self.brain / ".sync_state.json", log=mock.DEFAULT,
                                 list_conversations=mock.Mock(return_value={}),
                                 build_payload=mock.Mock(side_effect=OSError("locked"))):
            self.assertIs(sync.run_cycle({"worker_url": "https://w.example"}, call, cache), False)
        self.assertTrue(cache[":read_err"])
        self.assertNotIn("/api/sync/push", [c.args[0] for c in call.call_args_list])  # nothing pushed or recorded

    def test_when_open_read_error_retries_next_tick(self):
        def cycle(cfg, call, cache):
            if cycle.calls == 0:
                cache[":read_err"] = True
            cycle.calls += 1
            return cycle.calls > 1
        cycle.calls = 0
        self.watch([True] * 5, run_cycle=cycle, pull_replies=mock.Mock(), local_signature=mock.Mock(return_value={"a": 1}))
        self.assertEqual(cycle.calls, 2)  # t=0 read failed -> retried at t=5, not after a minute

    def test_when_open_debounces_streaming(self):
        v, synced = [0], []

        def on_sleep(n):
            if n <= 4:
                v[0] = n  # changes on ticks t=5..20, then quiet

        cycle = mock.Mock(side_effect=lambda *a: synced.append(v[0]) or True)
        self.watch([True] * 10, on_sleep, run_cycle=cycle, pull_replies=mock.Mock(),
                   local_signature=lambda *a: {"v": v[0]})
        self.assertEqual(synced, [0, 3, 4])  # startup, t=15 (BURST_SECS cap), t=25 (quiet for a tick)

    def test_when_open_requires_watch(self):
        with mock.patch.object(sys, "stderr"), self.assertRaises(SystemExit):
            sync.main(["--when-open"])

    def test_is_antigravity_running_spawns_nothing(self):
        with mock.patch.object(subprocess, "Popen") as popen, mock.patch.object(os, "system") as system:
            self.assertIsInstance(sync.is_antigravity_running(), bool)
            if os.name == "nt":
                me = frozenset(Path(p).name.lower() for p in (sys.executable, sys._base_executable))
                for names, expected in ((me, True), (frozenset({"no-such-process.exe"}), False)):
                    with mock.patch.object(sync, "AGY_PROCESSES", names):
                        self.assertIs(sync.is_antigravity_running(), expected)
        popen.assert_not_called()
        system.assert_not_called()


if __name__ == "__main__":
    unittest.main()
