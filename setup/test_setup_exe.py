"""Tests for AgyBridgeSetup.exe (builds it if missing or stale): py -m unittest discover -s setup"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SETUP = Path(__file__).resolve().parent
ROOT = SETUP.parent
EXE = ROOT / "AgyBridgeSetup.exe"
KEYS = {"repo_root", "python", "agy", "config", "sync_task", "relay_task", "tray"}
MARKER = "leakcanary-7f3a9c1e5b2d4860"


@unittest.skipUnless(os.name == "nt", "Windows only")
class SetupExeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = SETUP / "AgyBridgeSetup.cs"
        if not EXE.exists() or EXE.stat().st_mtime < source.stat().st_mtime:
            res = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                  str(SETUP / "build-exe.ps1")], capture_output=True, text=True, errors="replace", timeout=180)
            if res.returncode:
                raise RuntimeError("build failed:\n" + res.stdout + res.stderr)

    def check(self, *extra):
        """Run --check; return (parsed JSON, raw text of the file plus both streams)."""
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "status.json"
            res = subprocess.run([str(EXE), "--check", *extra, "--out", str(out)],
                                 capture_output=True, text=True, errors="replace", timeout=90)
            self.assertEqual(res.returncode, 0)
            raw = out.read_text(encoding="utf-8")
        return json.loads(raw), raw + res.stdout + res.stderr

    def fake_repo(self, folder, content):
        (Path(folder) / "sync").mkdir()
        (Path(folder) / "sync" / "config.json").write_text(content, encoding="utf-8-sig")

    def test_exe_exists(self):
        self.assertTrue(EXE.is_file())

    def test_check_real_repo(self):
        data, raw = self.check()
        self.assertLessEqual(KEYS, set(data))
        self.assertEqual(os.path.normcase(data["repo_root"].rstrip("\\")), os.path.normcase(str(ROOT)))
        config = ROOT / "sync" / "config.json"
        if config.is_file():
            token = str(json.loads(config.read_text(encoding="utf-8-sig")).get("sync_token") or "")
            if len(token) >= 8:
                self.assertFalse(token in raw, "sync_token leaked")  # assertNotIn would print it

    def test_tokens_never_leak(self):
        for url in ("https://bridge.example.invalid/?t=" + MARKER, "https://u:%s@example.invalid" % MARKER,
                    "https://example.invalid/" + MARKER, MARKER):
            with self.subTest(url=url), tempfile.TemporaryDirectory() as folder:
                self.fake_repo(folder, json.dumps({"worker_url": url, "sync_token": MARKER}))
                data, raw = self.check("--repo", folder)
                self.assertTrue(data["config"]["exists"])
                self.assertTrue(data["config"]["has_token"])
                self.assertNotIn(MARKER, raw)

    def test_invalid_json_does_not_leak(self):
        with tempfile.TemporaryDirectory() as folder:
            self.fake_repo(folder, '{"sync_token": "%s" oops' % MARKER)
            data, raw = self.check("--repo", folder)
            self.assertTrue(data["config"]["exists"])
            self.assertFalse(data["config"]["valid_json"])
            self.assertNotIn(MARKER, raw)

    def test_empty_repo(self):
        with tempfile.TemporaryDirectory() as folder:
            data, _ = self.check("--repo", folder)
        self.assertLessEqual(KEYS, set(data))
        self.assertFalse(data["config"]["exists"])
        self.assertFalse(data["config"]["has_token"])


if __name__ == "__main__":
    unittest.main()
