"""Docker profiles: defined only in the user's profiles file, run in an isolated container."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import Repository
from regression_guard.containers import host_path, run_command
from regression_guard.engine import inspect
from regression_guard.process import ProcessResult

PROFILE = """[docker.ci]
image = "example/python:1"
docker = ["docker"]
pythonpath = ["/deps"]
mounts = ["/host/deps:/deps:ro"]
tmpfs = ["/var/lib/app"]
"""
PASS = "1 passed in 0.01s\n"


class DockerEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.repo = Repository()
        self.repo.write("pyproject.toml", '[project]\nname="demo"\nversion="1.0.0"\n')
        self.repo.write("test_probe.py", "def test_ready(): assert True\n")
        self.repo.write(".regression-guard.toml", '[environments."."]\nkind="docker"\nprofile="ci"\n')
        self.repo.commit()
        self.repo.write("test_probe.py", "def test_ready(): assert 1 == 1\n")
        self.profiles = tempfile.TemporaryDirectory()
        self.file = Path(self.profiles.name) / "profiles.toml"
        self.file.write_text(PROFILE, encoding="utf-8")
        # Patch only this fixture's profile source; preserve the native process environment.
        patcher = patch("regression_guard.containers.profiles_file", return_value=self.file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.repo.close()
        self.profiles.cleanup()

    def check(self, answers):
        calls = []

        def fake(command, cwd, budget):
            calls.append(command)
            return answers(command)
        with patch("regression_guard.adapters.python.invoke", side_effect=fake), \
                patch("regression_guard.execution.invoke", side_effect=fake):
            return inspect(self.repo.path, timeout=10, execute=True), calls

    def test_a_defined_profile_runs_each_test_in_an_isolated_read_only_container(self):
        report, calls = self.check(lambda c: ProcessResult(0, "sha256:abc\n" if "inspect" in c else PASS))
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["runners"][0]["environment"]["source"], "docker")
        inspect_call, run = calls
        self.assertEqual(inspect_call[-1], "example/python:1")
        for flag in (["--rm"], ["--network", "none"], ["--read-only"], ["--cap-drop", "ALL"],
                     ["--security-opt", "no-new-privileges"], ["-e", "PYTHONPATH=/src:/deps"],
                     ["--tmpfs", "/var/lib/app"]):
            self.assertTrue(any(run[i:i + len(flag)] == flag for i in range(len(run))), flag)
        mounts = [run[i + 1] for i, item in enumerate(run) if item == "-v"]
        self.assertTrue(all(m.endswith(":ro") for m in mounts) and len(mounts) == 2)
        self.assertEqual(run[run.index("--entrypoint") + 1:][:2], ["timeout", "example/python:1"])
        tail = run[run.index("example/python:1") + 4:]
        self.assertEqual(tail, ["python3", "-m", "pytest", "-p", "no:cacheprovider", "-q",
                                "./test_probe.py"])

    def test_a_failing_test_in_the_container_is_a_test_failure(self):
        report, _ = self.check(lambda c: ProcessResult(0, "sha256:abc\n") if "inspect" in c
                               else ProcessResult(1, "FAILED test_probe.py::test_ready\n1 failed in 0.02s\n"))
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("test_failure", report["reasons"])

    def test_a_missing_dependency_in_the_container_is_an_environment_problem(self):
        output = "E   ModuleNotFoundError: No module named 'zmq'\n1 error during collection\n1 error in 0.1s\n"
        report, _ = self.check(lambda c: ProcessResult(0, "sha256:abc\n") if "inspect" in c
                               else ProcessResult(2, output))
        self.assertIn("environment_unavailable", report["reasons"])
        self.assertNotIn("test_failure", report["reasons"])

    def test_a_missing_image_never_falls_back_to_the_host_python(self):
        report, calls = self.check(lambda c: ProcessResult(1, "No such image"))
        self.assertIn("environment_unavailable", report["reasons"])
        self.assertEqual(len(calls), 1)                    # only the inspection, no runner
        self.assertEqual(report["executed"], [])

    def test_runs_never_pull_and_force_kill_at_the_remaining_deadline(self):
        command = run_command({"image": "example/python:1", "docker": ["docker"],
                               "python": "python3", "pythonpath": [], "mounts": []},
                              self.repo.path, 0.25, ["-m", "pytest"])
        self.assertIn("--pull=never", command)
        self.assertEqual(command[-6:], ["-s", "KILL", "0.250", "python3", "-m", "pytest"])

    def test_repository_cannot_supply_docker_arguments_or_its_own_profile(self):
        for key, value in (("docker", '["docker", "--privileged"]'),
                           ("image", '"other/image"'), ("mounts", '["/:/host:rw"]')):
            with self.subTest(key=key):
                self.repo.write(".regression-guard.toml",
                    '[environments."."]\nkind="docker"\nprofile="ci"\n' + key + '=' + value + '\n')
                with self.assertRaises(ValueError):
                    self.check(lambda c: self.fail("launched"))
        self.repo.write(".regression-guard.toml", '[environments."."]\nkind="docker"\nprofile="ci"\n')
        self.repo.write("profiles.toml", PROFILE)
        self.file.write_text("", encoding="utf-8")
        report, calls = self.check(lambda c: self.fail("launched repository profile"))
        self.assertIn("environment_unavailable", report["reasons"])
        self.assertEqual(calls, [])

    def test_unittest_uses_the_container_without_a_host_fallback(self):
        self.repo.write("test_probe.py", "import unittest\nclass Probe(unittest.TestCase):\n"
                        " def test_ready(self): self.assertTrue(True)\n")
        report, calls = self.check(lambda c: ProcessResult(0, "sha256:abc\n" if "inspect" in c
                                                          else "Ran 1 test in 0.01s\n\nOK\n"))
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["runners"][0]["runner"], "unittest")
        self.assertEqual(calls[-1][-8:], ["-m", "unittest", "discover", "-s", ".", "-p",
                                          "test_probe.py", "-v"])

    def test_undefined_or_unsafe_profiles_are_unavailable_without_launching(self):
        for text in ("", "docker = 1", "docker = []", PROFILE.replace(":ro", ":rw"), PROFILE.replace('image = "example/python:1"',
                                                                        'image = "--privileged"'),
                     PROFILE.replace('"/var/lib/app"', '"/src"')):
            with self.subTest(text=text[:30]):
                self.file.write_text(text, encoding="utf-8")
                report, calls = self.check(lambda c: self.fail("launched"))
                self.assertIn("environment_unavailable", report["reasons"])
                self.assertEqual(calls, [])

    def test_wsl_reaches_windows_paths_through_mnt(self):
        wsl = ["wsl", "-u", "root", "--exec", "docker"]
        self.assertEqual(host_path(Path("D:/example/repo/sub"), wsl), "/mnt/d/example/repo/sub")
        command = run_command({"image": "i", "docker": wsl, "python": "python3", "pythonpath": [],
                               "mounts": [], "tmpfs": []}, Path("C:/x"), 12.7, ["-m", "pytest"])
        self.assertIn("/mnt/c/x:/src:ro", command)
        self.assertEqual(command[-7:], ["i", "-s", "KILL", "12.700", "python3", "-m", "pytest"])


class ProfileFixtureIsolationTests(unittest.TestCase):
    def test_profile_fixture_preserves_inherited_git_configuration(self):
        root = Path(__file__).resolve().parents[1]
        script = """
import subprocess, sys, tempfile, unittest
from pathlib import Path
root = Path.cwd()
sys.path[:0] = [str(root / 'src'), str(root / 'tests')]
from test_docker_environment import DockerEnvironmentTests
result = unittest.TestResult()
DockerEnvironmentTests('test_wsl_reaches_windows_paths_through_mnt').run(result)
assert result.wasSuccessful(), (result.errors, result.failures)
with tempfile.TemporaryDirectory(prefix='rg-profile-cleanup-') as directory:
    probe = subprocess.run(['git', '-C', directory, 'init', '-q'],
                           capture_output=True, text=True)
    assert probe.returncode == 0, probe.stderr
"""
        # An explicit child environment preserves the empty value on Windows.
        # This detects fixture cleanup poisoning later Git calls in the same process.
        environment = {**os.environ, "GIT_CONFIG_COUNT": "1",
                       "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": ""}
        result = subprocess.run([sys.executable, "-c", script], cwd=root, env=environment,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
