import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "integrations" / "hooks" / "auto_check.py"


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rg-hook-")
        self.repo = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "test@example.invalid"], check=True)
        (self.repo / "calc.py").write_text("def value(): return 1\n")
        (self.repo / "test_calc.py").write_text("from calc import value\ndef test_value(): assert value() == 1\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "baseline"], check=True)
        self.session = self.repo.name

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, phase, agent="codex", **fields):
        payload = {"session_id": self.session, "cwd": str(self.repo),
                   "hook_event_name": "UserPromptSubmit" if phase == "start" else "Stop", **fields}
        p = subprocess.run([sys.executable, str(HOOK), "--agent", agent, "--phase", phase],
                           input=json.dumps(payload), text=True, capture_output=True, check=True)
        return json.loads(p.stdout)

    def test_only_changed_code_runs_and_only_once(self):
        self.hook("start")
        self.assertEqual(self.hook("stop"), {})
        (self.repo / "README.md").write_text("documentation\n")
        self.assertEqual(self.hook("stop"), {})
        (self.repo / "calc.py").write_text("def value(): return 1 + 0\n")
        result = self.hook("stop")
        self.assertIn("Regression Guard (FAST): PASS", result["reason"])
        self.assertEqual(self.hook("stop"), {})
        self.assertEqual(self.hook("stop", stop_hook_active=True), {})

    def test_preexisting_dirty_code_does_not_run(self):
        (self.repo / "calc.py").write_text("def value(): return 1 + 0\n")
        self.hook("start", agent="claude")
        self.assertEqual(self.hook("stop", agent="claude"), {})
        (self.repo / "calc.py").write_text("def value(): return 0\n")
        result = self.hook("stop", agent="claude")
        self.assertIn("Regression Guard (FAST): FAIL", result["hookSpecificOutput"]["additionalContext"])

    def test_no_tests_is_unknown(self):
        (self.repo / "test_calc.py").unlink()
        self.hook("start")
        (self.repo / "calc.py").write_text("def value(): return 2\n")
        result = self.hook("stop")
        self.assertIn("Regression Guard (FAST): UNKNOWN", result["reason"])

    def test_the_hook_runs_fast_and_targeted_stays_manual(self):
        # A consumer's test: FAST (hook) leaves it out, manual TARGETED selects it.
        (self.repo / "report.py").write_text("from calc import value\ndef total(): return value()\n")
        (self.repo / "test_report.py").write_text("from report import total\ndef test_total(): assert total() == 1\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "consumer"], check=True)
        self.hook("start", agent="claude")
        (self.repo / "calc.py").write_text("def value(): return 1 + 0\n")
        message = self.hook("stop", agent="claude")["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(message.startswith("Regression Guard (FAST): PASS"), message)
        self.assertIn("executed: 1\n  - test_calc.py\n", message)     # test_report.py: not run
        self.assertIn("run a manual TARGETED check", message)
        manual = subprocess.run([sys.executable, "-B", str(HOOK.parents[2] / "scripts" / "run.py"), "check",
                                 "--repo", str(self.repo), "--mode", "targeted", "--timeout", "60", "--compact"],
                                capture_output=True, text=True, timeout=90)
        self.assertTrue(manual.stdout.startswith("Regression Guard: PASS"), manual.stdout)
        self.assertIn("executed: 2\n", manual.stdout)
        self.assertIn("  test_report.py: changed test or Python import/name relationship", manual.stdout)

    def test_an_exhausted_budget_is_incomplete_never_pass(self):
        (self.repo / "test_calc.py").write_text(
            "import time\nfrom calc import value\ndef test_value():\n    time.sleep(30)\n    assert value() == 1\n")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qam", "slow"], check=True)
        self.hook("start")
        (self.repo / "calc.py").write_text("def value(): return 1 + 0\n")
        env = {**os.environ, "REGRESSION_GUARD_TIMEOUT": "5"}
        payload = {"session_id": self.session, "cwd": str(self.repo), "hook_event_name": "Stop"}
        p = subprocess.run([sys.executable, str(HOOK), "--agent", "codex", "--phase", "stop"], env=env,
                           input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=60)
        reason = json.loads(p.stdout)["reason"]
        self.assertTrue(reason.startswith("Regression Guard (FAST): INCOMPLETE"), reason)
        self.assertNotIn("PASS", reason.splitlines()[0])
