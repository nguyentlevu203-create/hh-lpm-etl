#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only preflight gates for the CEO Daily individual email send.

All three gates must PASS before any CEO email (dry-run, validate-only or real
send) may proceed. There is no override flag: --force in the sender only
bypasses the duplicate-send guard.

ETL_GATE (etl.batch_runs, read-only session)
    For each critical job run by run_daily_all.ps1, the LATEST batch (max
    batch_id) must be status='success', rows_loaded > 0 and started_at on/after
    00:00 (UTC+7) of report_date + 1, i.e. the load ran after the report day
    closed. The same test is applied twice: as of now (ETL_GATE) and as of the
    package's generated_at (PACKAGE_GATE), so a package built on a stale DB
    fails even if a later ETL run succeeded. Why "latest" and not "any success": a failed Shopee/TikTok/MT-GT run
    rolls back its own batch row (begin_batch shares the data transaction), so
    a failure often leaves no row at all; the time window is what turns
    "last success = 25/10" into FAIL for report 28/10. The Shopee COGS gate
    commits a 'failed' row, which also fails this check.
    started_at == finished_at in practice (both are now() of the load
    transaction); it is the data cutoff. batch_runs records no per-source
    business cutoff ("multiple_files" for SHOPEE/TIKTOK/MTGT).

PACKAGE_GATE
    Package must be exactly outbox/packages/ceo_daily_pnl_package_v4_7_9_<DATE>.json,
    metadata.report_date == requested date, data_quality.can_send is True,
    data_quality.status in {PASS, WARNING}, no data_quality.errors, and the
    ETL test above passing as of metadata.generated_at.

WORKBOOK_GATE
    The workbook has no machine-readable report date, so it is locked to the
    current naming convention "Báo cáo ngày DD-MM-YYYY.xlsx" for the requested
    date, and must not be older than the package it was rendered from.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
# Vietnam has no DST; the DuLieu DB TimeZone is Asia/Bangkok (UTC+7).
REPORT_TZ = timezone(timedelta(hours=7))

# Exactly the jobs written by the critical steps of run_daily_all.ps1
# (source_system, job_name as passed to etl_common.begin_batch).
CRITICAL_ETL_JOBS = (
    ("NHANH", "nhanh_orders"),
    ("NHANH", "nhanh_ads"),
    ("SHOPEE", "shopee_etl"),
    ("TIKTOK", "tiktok_etl"),
    ("MTGT", "mtgt_etl"),
)
PACKAGE_VERSION = "v4.7.9"
PACKAGE_RELATIVE = "outbox/packages/ceo_daily_pnl_package_v4_7_9_{date}.json"
ALLOWED_DQ_STATUSES = {"PASS", "WARNING"}
WORKBOOK_NAME = "Báo cáo ngày {ddmmyyyy}.xlsx"

PASS = "PASS"
FAIL = "FAIL"


def parse_report_date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"report date must be YYYY-MM-DD, got {value!r}") from exc


def freshness_window_start(report_date: date) -> datetime:
    nxt = report_date + timedelta(days=1)
    return datetime(nxt.year, nxt.month, nxt.day, tzinfo=REPORT_TZ)


def canonical_package_path(report_date: str, root: Optional[Path] = None) -> Path:
    return (root or REPO_ROOT) / PACKAGE_RELATIVE.format(date=report_date)


def _aware(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=REPORT_TZ)


# ---------------------------------------------------------------------------
# ETL gate
# ---------------------------------------------------------------------------
def fetch_etl_batches(report_date: str, lookback_days: int = 30) -> List[Dict[str, Any]]:
    """Recent etl.batch_runs rows of the critical jobs, from a READ ONLY session.

    Rows from lookback_days before the freshness window are enough to find the
    latest batch both now and as of the package build time; a job with no row
    in that range is treated as missing (FAIL)."""
    import psycopg2
    from psycopg2.extras import RealDictCursor

    password = os.getenv("ETL_DB_PASSWORD")
    if not password:
        raise RuntimeError("Missing ETL_DB_PASSWORD; cannot verify ETL freshness, CEO send blocked.")
    conn = psycopg2.connect(
        dbname=os.getenv("ETL_DB_NAME", "DuLieu"), user=os.getenv("ETL_DB_USER", "postgres"), password=password,
        host=os.getenv("ETL_DB_HOST", "localhost"), port=os.getenv("ETL_DB_PORT", "5433"),
    )
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT batch_id, source_system, job_name, status, source_file,
                       started_at, finished_at, rows_read, rows_loaded, rows_error, error_message
                FROM etl.batch_runs
                WHERE (source_system, job_name) IN %s
                  AND started_at >= %s
                ORDER BY batch_id
                """,
                (tuple(CRITICAL_ETL_JOBS), freshness_window_start(parse_report_date(report_date)) - timedelta(days=lookback_days)),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.rollback()
        conn.close()


def evaluate_etl_gate(rows: Iterable[Mapping[str, Any]], report_date: str, as_of: Optional[datetime] = None) -> Dict[str, Any]:
    """Judge the latest batch per critical job (max batch_id), optionally only
    among batches started at or before ``as_of`` (the package build time)."""
    window = freshness_window_start(parse_report_date(report_date))
    by_job: Dict[Any, Mapping[str, Any]] = {}
    for r in rows:
        if as_of is not None and (_aware(r.get("started_at")) is None or _aware(r.get("started_at")) > as_of):
            continue
        key = (r["source_system"], r["job_name"])
        if key not in by_job or int(r["batch_id"]) > int(by_job[key]["batch_id"]):
            by_job[key] = r
    steps = []
    for job in CRITICAL_ETL_JOBS:
        r = by_job.get(job)
        reasons = []
        if r is None:
            reasons.append("no batch")
        else:
            if r.get("status") != "success":
                reasons.append(f"latest batch status={r.get('status')}")
            started = _aware(r.get("started_at"))
            if started is None or started < window:
                reasons.append(f"stale: started_at {started} < {window.isoformat()}")
            if int(r.get("rows_loaded") or 0) <= 0:
                reasons.append("rows_loaded=0")
        steps.append({
            "step": f"{job[0]}/{job[1]}",
            "latest_batch_id": r.get("batch_id") if r else None,
            "status": r.get("status") if r else None,
            "source_file": r.get("source_file") if r else None,
            "started_at": str(r.get("started_at")) if r else None,
            "finished_at": str(r.get("finished_at")) if r else None,
            "rows_loaded": r.get("rows_loaded") if r else None,
            "fresh_window_start": window.isoformat(),
            "fresh_for_report_date": not reasons,
            "reasons": reasons,
        })
    return {
        "gate": PASS if all(s["fresh_for_report_date"] for s in steps) else FAIL,
        "as_of": as_of.isoformat() if as_of else None,
        "steps": steps,
    }


# ---------------------------------------------------------------------------
# Package gate
# ---------------------------------------------------------------------------
def load_package_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def evaluate_package_gate(package_path: Optional[Path], report_date: str, etl_rows: Optional[Sequence[Mapping[str, Any]]],
                          root: Optional[Path] = None, package: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    expected = canonical_package_path(report_date, root)
    reasons: List[str] = []
    out: Dict[str, Any] = {"expected_path": str(expected), "path": str(package_path) if package_path else None}
    if not package_path:
        reasons.append("package not provided")
    elif Path(package_path).resolve() != expected.resolve():
        reasons.append(f"package path must be {expected}")
    elif not expected.exists():
        reasons.append("package file missing")
    if not reasons and package is None:
        try:
            package = load_package_json(expected)
        except Exception as exc:
            reasons.append(f"cannot parse package JSON: {exc}")
    if package is not None and not reasons:
        meta = package.get("metadata") or {}
        dq = package.get("data_quality") or {}
        out.update({"report_date": meta.get("report_date"), "package_version": meta.get("package_version"),
                    "generated_at": meta.get("generated_at"), "dq_status": dq.get("status"), "can_send": dq.get("can_send")})
        if meta.get("report_date") != report_date:
            reasons.append(f"report_date mismatch: package={meta.get('report_date')} requested={report_date}")
        if meta.get("package_version") != PACKAGE_VERSION:
            reasons.append(f"package_version={meta.get('package_version')} expected {PACKAGE_VERSION}")
        if dq.get("can_send") is not True:
            reasons.append(f"data_quality.can_send={dq.get('can_send')!r}")
        if dq.get("status") not in ALLOWED_DQ_STATUSES:
            reasons.append(f"data_quality.status={dq.get('status')!r}")
        if dq.get("errors"):
            reasons.append(f"data_quality.errors: {' | '.join(str(e) for e in dq['errors'][:5])}")
        generated = _aware(meta.get("generated_at")) if meta.get("generated_at") else None
        if generated is None:
            reasons.append("metadata.generated_at missing")
        elif etl_rows is None:
            reasons.append("ETL state unreadable: cannot prove the package was built on a fresh load")
        else:
            # The package must have been built on data that was fresh for this
            # report date: as of generated_at every critical job's latest batch
            # was a fresh success.
            at_build = evaluate_etl_gate(etl_rows, report_date, as_of=generated)
            out["etl_at_build"] = at_build
            for s in at_build["steps"]:
                if not s["fresh_for_report_date"]:
                    reasons.append(f"built on stale/failed ETL {s['step']} as of {generated.isoformat()}: {'; '.join(s['reasons'])}")
    out.update({"gate": PASS if not reasons else FAIL, "reasons": reasons})
    return out


# ---------------------------------------------------------------------------
# Workbook gate
# ---------------------------------------------------------------------------
def expected_workbook_name(report_date: str) -> str:
    return WORKBOOK_NAME.format(ddmmyyyy=parse_report_date(report_date).strftime("%d-%m-%Y"))


def evaluate_workbook_gate(xlsx_path: Optional[Path], report_date: str, package_path: Optional[Path]) -> Dict[str, Any]:
    expected = expected_workbook_name(report_date)
    reasons: List[str] = []
    if not xlsx_path or not Path(xlsx_path).exists():
        reasons.append("workbook missing")
    else:
        name = unicodedata.normalize("NFC", Path(xlsx_path).name)
        if name != unicodedata.normalize("NFC", expected):
            reasons.append(f"workbook name {name!r} != {expected!r}")
        if package_path and Path(package_path).exists() and Path(xlsx_path).stat().st_mtime < Path(package_path).stat().st_mtime:
            reasons.append("workbook is older than the package (re-render the workbook from this package)")
    return {"gate": PASS if not reasons else FAIL, "expected_name": expected,
            "path": str(xlsx_path) if xlsx_path else None, "reasons": reasons}


# ---------------------------------------------------------------------------
def run_preflight(report_date: str, package_path: Optional[Path], xlsx_path: Optional[Path],
                  root: Optional[Path] = None, etl_rows: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    parse_report_date(report_date)
    rows: Optional[List[Mapping[str, Any]]]
    try:
        rows = list(etl_rows) if etl_rows is not None else fetch_etl_batches(report_date)
        etl = evaluate_etl_gate(rows, report_date)
    except Exception as exc:  # unreadable ETL state is a FAIL, never a PASS
        rows = None
        etl = {"gate": FAIL, "steps": [], "reasons": [f"ETL state unreadable: {exc}"]}
    package = evaluate_package_gate(package_path, report_date, rows, root=root)
    workbook = evaluate_workbook_gate(xlsx_path, report_date, package_path)
    ok = all(g["gate"] == PASS for g in (etl, package, workbook))
    return {"ETL_GATE": etl["gate"], "PACKAGE_GATE": package["gate"], "WORKBOOK_GATE": workbook["gate"],
            "ok": ok, "etl": etl, "package": package, "workbook": workbook}


def print_gate_summary(result: Mapping[str, Any], stream=None) -> None:
    stream = stream or sys.stdout
    for name in ("ETL_GATE", "PACKAGE_GATE", "WORKBOOK_GATE"):
        print(f"{name}={result[name]}", file=stream)
    for s in result["etl"].get("steps", []):
        print(f"  ETL {s['step']}: batch={s['latest_batch_id']} status={s['status']} started_at={s['started_at']} "
              f"finished_at={s['finished_at']} fresh={s['fresh_for_report_date']} {'; '.join(s['reasons'])}", file=stream)
    for key in ("etl", "package", "workbook"):
        for reason in result[key].get("reasons", []):
            print(f"  {key.upper()} FAIL: {reason}", file=stream)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only CEO Daily email preflight (ETL freshness + package + workbook).")
    ap.add_argument("--date", required=True)
    ap.add_argument("--package", default="")
    ap.add_argument("--xlsx", default="")
    args = ap.parse_args(argv)
    result = run_preflight(args.date, Path(args.package) if args.package else None, Path(args.xlsx) if args.xlsx else None)
    print_gate_summary(result)
    print("PREFLIGHT=" + (PASS if result["ok"] else FAIL))
    return 0 if result["ok"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
