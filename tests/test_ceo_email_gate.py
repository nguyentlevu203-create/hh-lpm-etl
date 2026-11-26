# -*- coding: utf-8 -*-
"""CEO Daily email safety gates (no SMTP, no DB, no real recipients).

Python part: scripts/send_ceo_daily_excel_individual.py + ceo_send_preflight.py
with connect_smtp and the etl.batch_runs reader replaced by fakes, in a temp
repo root. Wrapper part: run_send_ceo_daily_individual.ps1 copied byte-for-byte
into a sandbox with a python.cmd shim (records calls, returns set exit codes).

Run:  .venv\\Scripts\\python -m unittest tests.test_ceo_email_gate -v
"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import ceo_send_preflight as preflight  # noqa: E402
import send_ceo_daily_excel_individual as sender  # noqa: E402

DATE = "2026-10-28"
TZ = timezone(timedelta(hours=7))
FRESH = datetime(2026, 10, 29, 9, 0, tzinfo=TZ)
GENERATED_AT = "2026-10-29T10:00:00"
STALE = datetime(2026, 10, 25, 9, 0, tzinfo=TZ)


def batch(job, started, status="success", rows_loaded=100, batch_id=None):
    return {"batch_id": batch_id or int(started.timestamp()) // 10 + len(job[1]), "source_system": job[0], "job_name": job[1],
            "status": status, "source_file": "multiple_files", "started_at": started, "finished_at": started,
            "rows_read": rows_loaded, "rows_loaded": rows_loaded, "rows_error": 0, "error_message": None}


def fresh_rows(**override):
    rows = []
    for i, job in enumerate(preflight.CRITICAL_ETL_JOBS):
        rows.append(batch(job, FRESH + timedelta(minutes=i), batch_id=1000 + i))
    return rows


class FakeSMTP:
    def __init__(self):
        self.sent = []
        self.closed = False

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.sent.append((msg["To"], list(to_addrs)))

    def quit(self):
        self.closed = True

    def close(self):
        self.closed = True


class SenderGateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ceo_gate_test_"))
        self.pkg = self.root / "outbox" / "packages" / f"ceo_daily_pnl_package_v4_7_9_{DATE}.json"
        self.xlsx = self.root / "outbox" / "reports" / "Báo cáo ngày 28-10-2026.xlsx"
        self.recipients = self.root / "recipients.csv"
        self.recipients.write_text("name,email,enabled\nA,a@example.invalid,1\nB,b@example.invalid,1\n", encoding="utf-8")
        self.write_package()
        self.write_workbook(self.xlsx)
        self.etl_rows = fresh_rows()
        self.smtp_connects = 0
        self.smtp = FakeSMTP()
        self._saved = (preflight.REPO_ROOT, preflight.fetch_etl_batches, sender.connect_smtp)
        preflight.REPO_ROOT = self.root
        preflight.fetch_etl_batches = lambda report_date, lookback_days=30: list(self.etl_rows)

        def fake_connect():
            self.smtp_connects += 1
            return self.smtp, "sender@example.invalid"
        sender.connect_smtp = fake_connect

    def tearDown(self):
        preflight.REPO_ROOT, preflight.fetch_etl_batches, sender.connect_smtp = self._saved
        shutil.rmtree(self.root, ignore_errors=True)

    def write_package(self, **dq_override):
        meta = {"report_date": DATE, "package_version": "v4.7.9", "generated_at": GENERATED_AT}
        dq = {"status": "WARNING", "can_send": True, "errors": [], "warnings": []}
        dq.update(dq_override)
        meta.update(dq.pop("_meta", {}))
        self.pkg.parent.mkdir(parents=True, exist_ok=True)
        self.pkg.write_text(json.dumps({"metadata": meta, "data_quality": dq, "target_progress": {"total": {}}}), encoding="utf-8")
        if self.xlsx.exists():  # keep workbook newer than package
            os.utime(self.xlsx, None)

    def write_workbook(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        wb.active.title = sender.EXPECTED_SHEETS[0]
        for name in sender.EXPECTED_SHEETS[1:]:
            wb.create_sheet(name)
        wb.save(path)
        st = self.pkg.stat().st_mtime
        os.utime(path, (st + 5, st + 5))

    def run_sender(self, *extra, package="default", xlsx=None):
        argv = ["send", "--date", DATE, "--xlsx", str(xlsx or self.xlsx), "--recipients", str(self.recipients),
                "--delay-seconds", "0", "--eml-out-dir", str(self.root / "eml"), "--log-path", str(self.root / "log.jsonl")]
        if package == "default":
            argv += ["--package", str(self.pkg)]
        elif package:
            argv += ["--package", str(package)]
        argv += list(extra)
        old = sys.argv
        sys.argv = argv
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    code = sender.main()
                except sender.SendError as exc:
                    print(f"ERROR: {exc}")
                    code = 2
        finally:
            sys.argv = old
        return code, out.getvalue()

    def assert_blocked(self, *extra, **kw):
        code, out = self.run_sender(*extra, **kw)
        self.assertNotEqual(code, 0, out)
        self.assertEqual(self.smtp_connects, 0, "SMTP must not be called")
        self.assertEqual(self.smtp.sent, [])
        return out

    # Case 1: Shopee stale -> blocked
    def test_stale_shopee_blocks(self):
        self.etl_rows = [r for r in fresh_rows() if r["source_system"] != "SHOPEE"] + [batch(("SHOPEE", "shopee_etl"), STALE, batch_id=900)]
        out = self.assert_blocked()
        self.assertIn("ETL_GATE=FAIL", out)
        self.assertIn("SHOPEE/shopee_etl", out)

    def test_shopee_failed_after_success_blocks(self):
        self.etl_rows = fresh_rows() + [batch(("SHOPEE", "shopee_etl"), FRESH + timedelta(hours=2), status="failed", rows_loaded=0, batch_id=2000)]
        self.assertIn("ETL_GATE=FAIL", self.assert_blocked())

    def test_shopee_missing_batch_blocks(self):
        self.etl_rows = [r for r in fresh_rows() if r["source_system"] != "SHOPEE"]
        self.assertIn("no batch", self.assert_blocked())

    def test_empty_load_blocks(self):
        self.etl_rows = [dict(r, rows_loaded=0) if r["source_system"] == "TIKTOK" else r for r in fresh_rows()]
        self.assertIn("rows_loaded=0", self.assert_blocked())

    def test_package_built_on_stale_db_blocks_even_if_etl_now_fresh(self):
        shopee = ("SHOPEE", "shopee_etl")
        self.etl_rows = [r for r in fresh_rows() if r["source_system"] != "SHOPEE"] + [
            batch(shopee, STALE, batch_id=900),
            batch(shopee, datetime(2026, 10, 29, 12, 0, tzinfo=TZ), batch_id=3000),  # after package generated_at
        ]
        out = self.assert_blocked()
        self.assertIn("ETL_GATE=PASS", out)
        self.assertIn("PACKAGE_GATE=FAIL", out)
        self.assertIn("built on stale/failed ETL SHOPEE", out)

    def test_etl_state_unreadable_blocks(self):
        def boom(report_date, lookback_days=30):
            raise RuntimeError("db down")
        preflight.fetch_etl_batches = boom
        self.assertIn("ETL_GATE=FAIL", self.assert_blocked())

    # Case 2: ETL fresh, package can_send=false / ERROR -> blocked
    def test_package_can_send_false_blocks(self):
        self.write_package(status="ERROR", can_send=False, errors=["Top20 SHOPEE coverage 95.0%"])
        out = self.assert_blocked()
        self.assertIn("ETL_GATE=PASS", out)
        self.assertIn("PACKAGE_GATE=FAIL", out)

    def test_package_status_error_blocks_even_if_can_send_true(self):
        self.write_package(status="ERROR", can_send=True)
        self.assertIn("data_quality.status='ERROR'", self.assert_blocked())

    def test_package_can_send_missing_blocks(self):
        self.write_package(can_send=None)
        self.assertIn("can_send=None", self.assert_blocked())

    # Case 3: all PASS -> production path reaches mock SMTP, one recipient per message
    def test_all_pass_sends_via_mock_smtp_individually(self):
        code, out = self.run_sender()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.smtp_connects, 1)
        self.assertEqual(self.smtp.sent, [("a@example.invalid", ["a@example.invalid"]), ("b@example.invalid", ["b@example.invalid"])])
        for gate in ("ETL_GATE=PASS", "PACKAGE_GATE=PASS", "WORKBOOK_GATE=PASS"):
            self.assertIn(gate, out)

    # Case 4: package missing / not passed / non-canonical -> blocked
    def test_package_missing_blocks(self):
        self.pkg.unlink()
        self.assert_blocked()

    def test_package_not_passed_blocks(self):
        self.assertIn("package not provided", self.assert_blocked(package=None))

    def test_non_canonical_package_path_blocks(self):
        other = self.root / "elsewhere.json"
        shutil.copyfile(self.pkg, other)
        self.assertIn("package path must be", self.assert_blocked(package=other))

    # Case 5: report date mismatch -> blocked
    def test_package_report_date_mismatch_blocks(self):
        self.write_package(_meta={"report_date": "2026-10-27"})
        self.assertIn("report_date mismatch", self.assert_blocked())

    def test_workbook_name_for_other_date_blocks(self):
        wrong = self.root / "outbox" / "reports" / "Báo cáo ngày 27-10-2026.xlsx"
        self.write_workbook(wrong)
        self.assertIn("WORKBOOK_GATE=FAIL", self.assert_blocked(xlsx=wrong))

    def test_workbook_older_than_package_blocks(self):
        st = self.pkg.stat().st_mtime
        os.utime(self.xlsx, (st - 60, st - 60))
        self.assertIn("older than the package", self.assert_blocked())

    # Case 6: --force never bypasses gates
    def test_force_does_not_bypass_package_gate(self):
        self.write_package(status="ERROR", can_send=False)
        self.assert_blocked("--force")

    def test_force_does_not_bypass_etl_gate(self):
        self.etl_rows = [r for r in fresh_rows() if r["source_system"] != "SHOPEE"] + [batch(("SHOPEE", "shopee_etl"), STALE, batch_id=900)]
        self.assert_blocked("--force")

    def test_force_still_only_skips_duplicate_guard(self):
        self.assertEqual(self.run_sender()[0], 0)
        code, out = self.run_sender()
        self.assertEqual(code, 0)
        self.assertIn("SKIP DUPLICATE", out)
        sent_before = len(self.smtp.sent)
        code, out = self.run_sender("--force")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.smtp.sent), sent_before + 2)

    # Case 7: validate-only / dry-run -> gates run, never SMTP
    def test_validate_only_and_dry_run_no_smtp(self):
        for mode in ("--validate-only", "--dry-run"):
            with self.subTest(mode=mode):
                code, out = self.run_sender(mode)
                self.assertEqual(code, 0, out)
                self.assertIn("ETL_GATE=PASS", out)
                self.assertEqual(self.smtp_connects, 0)

    def test_validate_only_and_dry_run_still_blocked_by_gates(self):
        self.write_package(status="ERROR", can_send=False)
        for mode in ("--validate-only", "--dry-run"):
            with self.subTest(mode=mode):
                self.assertIn("PACKAGE_GATE=FAIL", self.assert_blocked(mode))

    def test_preview_unsafe_writes_eml_without_smtp_even_if_gates_fail(self):
        self.write_package(status="ERROR", can_send=False)
        code, out = self.run_sender("--preview-unsafe")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.smtp_connects, 0)
        emls = list((self.root / "eml_UNSAFE_PREVIEW").rglob("*.eml"))
        self.assertEqual(len(emls), 2)
        self.assertFalse((self.root / "eml").exists())

    # Case 8 (sender side): SMTP failure -> non-zero exit
    def test_smtp_send_failure_exit_nonzero(self):
        def fail(msg, from_addr=None, to_addrs=None):
            raise OSError("smtp refused")
        self.smtp.send_message = fail
        code, out = self.run_sender()
        self.assertEqual(code, 1, out)


# ---------------------------------------------------------------------------
# Wrapper (PowerShell) tests
# ---------------------------------------------------------------------------
WRAPPER = ROOT / "run_send_ceo_daily_individual.ps1"
FAKE_PYTHON = r'''
import os, sys, json
args = sys.argv[1:]
step = {"ceo_send_preflight.py": "PREFLIGHT", "send_ceo_daily_excel_individual.py": "SENDER"}.get(os.path.basename(args[0]) if args else "", "OTHER")
with open(os.environ["FAKE_TRACE"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps([step] + args[1:]) + "\n")
sys.exit(int(os.environ.get("FAKE_EXIT_" + step, "0")))
'''
SHIM = '@echo off\r\n"%FAKE_REAL_PY%" "%FAKE_HANDLER%" %*\r\nexit /b %ERRORLEVEL%\r\n'


def run_wrapper(params, exits=None, with_package=True):
    sb = Path(tempfile.mkdtemp(prefix="ceo_wrapper_test_"))
    try:
        shutil.copyfile(WRAPPER, sb / WRAPPER.name)
        assert hashlib.sha256((sb / WRAPPER.name).read_bytes()).digest() == hashlib.sha256(WRAPPER.read_bytes()).digest()
        (sb / "scripts").mkdir()
        for name in ("send_ceo_daily_excel_individual.py", "ceo_send_preflight.py"):
            (sb / "scripts" / name).write_text("# placeholder, never executed (python is shimmed)\n", encoding="utf-8")
        (sb / "config").mkdir()
        (sb / "config" / "ceo_daily_email_recipients.csv").write_text("name,email,enabled\n", encoding="utf-8")
        (sb / "outbox" / "packages").mkdir(parents=True)
        if with_package:
            (sb / "outbox" / "packages" / f"ceo_daily_pnl_package_v4_7_9_{DATE}.json").write_text("{}", encoding="utf-8")
        (sb / "other.json").write_text("{}", encoding="utf-8")
        (sb / "report.xlsx").write_bytes(b"PK")
        fb = sb / "fakebin"
        fb.mkdir()
        (fb / "python.cmd").write_text(SHIM, encoding="ascii")
        (sb / "handler.py").write_text(FAKE_PYTHON, encoding="utf-8")
        trace = sb / "trace.txt"
        trace.write_text("", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FAKE_EXIT_", "SMTP_", "GMAIL_"))}
        env.update({"PATH": str(fb) + os.pathsep + env.get("PATH", ""), "FAKE_REAL_PY": sys.executable,
                    "FAKE_HANDLER": str(sb / "handler.py"), "FAKE_TRACE": str(trace)})
        for step, code in (exits or {}).items():
            env["FAKE_EXIT_" + step] = str(code)
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(sb / WRAPPER.name),
               "-ReportDate", DATE, "-XlsxPath", ".\\report.xlsx"] + params
        proc = subprocess.run(cmd, cwd=str(sb), env=env, capture_output=True, timeout=120)
        calls = [json.loads(l) for l in trace.read_text(encoding="utf-8").splitlines() if l]
        return proc.returncode, calls, proc.stdout.decode("utf-8", "replace")
    finally:
        shutil.rmtree(sb, ignore_errors=True)


@unittest.skipUnless(sys.platform == "win32" and shutil.which("powershell.exe"), "needs Windows PowerShell")
class WrapperGateTests(unittest.TestCase):
    def steps(self, calls):
        return [c[0] for c in calls]

    def test_all_pass_calls_preflight_then_sender_with_canonical_package(self):
        code, calls, out = run_wrapper([])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.steps(calls), ["PREFLIGHT", "SENDER"])
        sender_args = calls[1]
        self.assertIn("--package", sender_args)
        self.assertTrue(sender_args[sender_args.index("--package") + 1].endswith(f"ceo_daily_pnl_package_v4_7_9_{DATE}.json"))

    def test_missing_package_blocks_before_any_python(self):
        code, calls, out = run_wrapper([], with_package=False)
        self.assertNotEqual(code, 0, out)
        self.assertEqual(calls, [])

    def test_non_canonical_package_blocks(self):
        code, calls, out = run_wrapper(["-PackagePath", ".\\other.json"])
        self.assertNotEqual(code, 0, out)
        self.assertEqual(calls, [])

    def test_preflight_fail_blocks_sender(self):
        for extra in ([], ["-Force"], ["-DryRun"], ["-ValidateOnly"]):
            with self.subTest(extra=extra):
                code, calls, out = run_wrapper(extra, exits={"PREFLIGHT": 3})
                self.assertNotEqual(code, 0, out)
                self.assertEqual(self.steps(calls), ["PREFLIGHT"])

    # Case 8 (wrapper side): sender exit != 0 -> wrapper exit != 0
    def test_sender_failure_propagates(self):
        code, calls, out = run_wrapper([], exits={"SENDER": 2})
        self.assertNotEqual(code, 0, out)
        self.assertEqual(self.steps(calls), ["PREFLIGHT", "SENDER"])

    def test_force_is_forwarded_only_as_duplicate_flag(self):
        code, calls, out = run_wrapper(["-Force"])
        self.assertEqual(code, 0, out)
        self.assertIn("--force", calls[1])
        self.assertIn("--package", calls[1])

    def test_preview_unsafe_forwards_flag_even_if_preflight_fails(self):
        code, calls, out = run_wrapper(["-PreviewUnsafe"], exits={"PREFLIGHT": 3})
        self.assertEqual(code, 0, out)
        self.assertEqual(self.steps(calls), ["PREFLIGHT", "SENDER"])
        self.assertIn("--preview-unsafe", calls[1])


if __name__ == "__main__":
    unittest.main()
