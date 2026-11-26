# -*- coding: utf-8 -*-
"""Fail-fast / email-gate tests for run_daily_all.ps1 (no ETL, no DB, no SMTP).

The real run_daily_all.ps1 is copied byte-for-byte into a temp sandbox and run
with Windows PowerShell 5.1. A python.cmd shim placed first on PATH intercepts
every `python ...` call: it only records which step was invoked and returns a
configured exit code. The sandbox has no scripts/ code, so no real ETL, DB
connection or email sender can run.

Run:  .venv\\Scripts\\python -m unittest tests.test_run_daily_all_fail_fast -v
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PS1 = ROOT / "run_daily_all.ps1"

STEP_DB = "DB_CHECK"
STEP_BY_SCRIPT = {
    "nhanh_etl.py": "NHANH",
    "shopee_etl.py": "SHOPEE",
    "tiktok_etl.py": "TIKTOK",
    "mt_gt_etl.py": "MT_GT",
    "send_staff_scorecard_emails.py": "EMAIL_STAFF",
}
ORDER = [STEP_DB, "NHANH", "SHOPEE", "TIKTOK", "MT_GT", "EMAIL_STAFF"]

FAKE_PYTHON = r'''
import os, sys
args = sys.argv[1:]
if args[:1] == ["-c"]:
    step = "DB_CHECK"
else:
    step = {STEP_BY_SCRIPT!r}.get(os.path.basename(args[0]) if args else "", "UNKNOWN:" + " ".join(args))
with open(os.environ["FAKE_TRACE"], "a", encoding="utf-8") as fh:
    fh.write(step + "|DRY_RUN=" + os.environ.get("DRY_RUN", "") + "\n")
sys.exit(int(os.environ.get("FAKE_EXIT_" + step, "0")))
'''.replace("{STEP_BY_SCRIPT!r}", repr(STEP_BY_SCRIPT))

SHIM = '@echo off\r\n"%FAKE_REAL_PY%" "%FAKE_HANDLER%" %*\r\nexit /b %ERRORLEVEL%\r\n'


def run_pipeline(fail_step=None, exit_code=1):
    sandbox = Path(tempfile.mkdtemp(prefix="run_daily_all_test_"))
    try:
        shutil.copyfile(PS1, sandbox / "run_daily_all.ps1")
        assert hashlib.sha256((sandbox / "run_daily_all.ps1").read_bytes()).digest() == hashlib.sha256(PS1.read_bytes()).digest()
        assert not (sandbox / "scripts").exists()
        bin_dir = sandbox / "fakebin"
        bin_dir.mkdir()
        (bin_dir / "python.cmd").write_text(SHIM, encoding="ascii")
        handler = sandbox / "fake_python_handler.py"
        handler.write_text(FAKE_PYTHON, encoding="utf-8")
        trace = sandbox / "trace.txt"
        trace.write_text("", encoding="utf-8")

        env = {k: v for k, v in os.environ.items() if not k.startswith(("FAKE_EXIT_", "SMTP_", "ETL_DB_", "DRY_RUN"))}
        env.update({
            "PATH": str(bin_dir) + os.pathsep + env.get("PATH", ""),
            "FAKE_REAL_PY": sys.executable,
            "FAKE_HANDLER": str(handler),
            "FAKE_TRACE": str(trace),
            # Dummy values only to satisfy the script's env precheck; never used.
            "ETL_DB_PASSWORD": "dummy-test",
            "SMTP_USER": "dummy-test@invalid",
            "SMTP_PASSWORD": "dummy-test",
            "ETL_DB_HOST": "invalid.test",
            "SMTP_HOST": "invalid.test",
        })
        if fail_step:
            env["FAKE_EXIT_" + fail_step] = str(exit_code)
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(sandbox / "run_daily_all.ps1")],
            cwd=str(sandbox), env=env, capture_output=True, timeout=180,
        )
        calls = [line.split("|") for line in trace.read_text(encoding="utf-8").splitlines() if line]
        return proc.returncode, [c[0] for c in calls], dict(calls), proc.stdout.decode("utf-8", "replace")
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


@unittest.skipUnless(sys.platform == "win32" and shutil.which("powershell.exe"), "needs Windows PowerShell")
class RunDailyAllFailFastTests(unittest.TestCase):
    def assert_stopped_at(self, fail_step):
        code, steps, _, out = run_pipeline(fail_step)
        expected = ORDER[: ORDER.index(fail_step) + 1]
        self.assertNotEqual(code, 0, out)
        self.assertEqual(steps, expected, out)
        self.assertNotIn("EMAIL_STAFF", steps, out)
        self.assertIn("PIPELINE FAILED", out)
        return out

    # Test 1: Shopee ETL fails -> TikTok, MT/GT, email NOT run; exit != 0.
    def test_shopee_fail_stops_pipeline_and_no_email(self):
        out = self.assert_stopped_at("SHOPEE")
        self.assertIn("Shopee ETL, exit code 1", out)

    # Test 2: Shopee passes, TikTok fails -> MT/GT and email NOT run.
    def test_tiktok_fail_after_shopee_pass(self):
        out = self.assert_stopped_at("TIKTOK")
        self.assertIn("PASS: Shopee ETL", out)
        self.assertIn("TikTok ETL, exit code 1", out)

    def test_every_critical_step_failure_blocks_email(self):
        for step in ORDER[:-1]:
            with self.subTest(step=step):
                self.assert_stopped_at(step)

    def test_non_one_exit_code_is_caught(self):
        code, steps, _, out = run_pipeline("SHOPEE", exit_code=3)
        self.assertNotEqual(code, 0, out)
        self.assertNotIn("TIKTOK", steps)
        self.assertIn("exit code 3", out)

    # Test 3: all ETLs pass -> email step reached (mocked, nothing sent), exit 0.
    def test_all_pass_reaches_mocked_email(self):
        code, steps, calls, out = run_pipeline()
        self.assertEqual(code, 0, out)
        self.assertEqual(steps, ORDER, out)
        self.assertEqual(calls["EMAIL_STAFF"], "DRY_RUN=0")  # production flag reaches only the fake sender
        self.assertIn("DONE DAILY ETL + GMAIL REPORT", out)

    def test_email_sender_failure_gives_nonzero_exit(self):
        code, steps, _, out = run_pipeline("EMAIL_STAFF")
        self.assertNotEqual(code, 0, out)
        self.assertEqual(steps, ORDER, out)


if __name__ == "__main__":
    unittest.main()
