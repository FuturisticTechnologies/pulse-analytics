import json

import pandas as pd

from etl.alerts import build_alert
from etl.quality.checks import QualityReport

COLUMNS = ["status", "severity", "table_name", "check_name"]


def _report(rows):
    return QualityReport(run_id="r1", results=pd.DataFrame(rows, columns=COLUMNS))


def test_clean_run_raises_no_alert():
    report = _report([("pass", "error", "gold", "revenue_not_negative")])
    assert build_alert("r1", aborted=False, report=report) is None


def test_error_failure_is_listed_and_warning_is_not():
    report = _report([
        ("fail", "error", "silver", "orders_unique"),
        ("fail", "warning", "bronze", "customers_email_not_null"),
    ])
    alert = build_alert("r1", aborted=False, report=report)
    assert alert.failed_checks == ("silver.orders_unique",)


def test_abort_alerts_even_without_a_report():
    alert = build_alert("r1", aborted=True, report=None)
    assert alert.reason == "pipeline aborted"
    assert alert.failed_checks == ()


def test_line_is_parseable_json():
    alert = build_alert("r1", aborted=True, report=None)
    assert alert.line().startswith("ALERT ")
    assert json.loads(alert.line()[len("ALERT "):])["run_id"] == "r1"

def test_owner_is_read_from_environment(monkeypatch):
    monkeypatch.setenv("PULSE_ALERT_OWNER", "data-platform-rota")
    alert = build_alert("r1", aborted=True, report=None)
    assert alert.owner == "data-platform-rota"
    assert json.loads(alert.line()[len("ALERT "):])["owner"] == "data-platform-rota"

def test_owner_is_empty_when_unset(monkeypatch):
    monkeypatch.delenv("PULSE_ALERT_OWNER", raising=False)
    alert = build_alert("r1", aborted=True, report=None)
    assert alert.owner == ""

def test_subject_names_run_reason_and_owner(monkeypatch):
    monkeypatch.setenv("PULSE_ALERT_OWNER", "data-platform-rota")
    alert = build_alert("r1", aborted=True, report=None)
    assert alert.subject() == (
        "[PulseAnalytics] run r1: pipeline aborted (owner: data-platform-rota)"
    )

def test_subject_flags_an_unowned_alert(monkeypatch):
    monkeypatch.delenv("PULSE_ALERT_OWNER", raising=False)
    alert = build_alert("r1", aborted=True, report=None)
    assert "(owner: UNOWNED)" in alert.subject()

def test_abort_with_error_failures_still_lists_them():
    report = _report([("fail", "error", "gold", "fct_sales_grain")])
    alert = build_alert("r1", aborted=True, report=report)
    assert alert.reason == "pipeline aborted"
    assert alert.failed_checks == ("gold.fct_sales_grain",)

def test_owner_whitespace_is_trimmed(monkeypatch):
    monkeypatch.setenv("PULSE_ALERT_OWNER", "  data-platform-rota \n")
    alert = build_alert("r1", aborted=True, report=None)
    assert alert.owner == "data-platform-rota"

def test_empty_quality_run_raises_no_alert():
    report = _report([])
    assert build_alert("r1", aborted=False, report=report) is None

def test_abort_with_only_warnings_lists_no_checks():
    report = _report([("fail", "warning", "bronze", "customers_email_not_null")])
    alert = build_alert("r1", aborted=True, report=report)
    assert alert.reason == "pipeline aborted"
    assert alert.failed_checks == ()