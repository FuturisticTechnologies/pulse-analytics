"""Turn a failed pipeline run into an alert record for the owning rota.

Nothing here sends anything. A run that needs attention writes one line
starting with ALERT to stdout, which the scheduler outside this repo can
forward to the action group once a rota exists (PULA-120).
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from etl.quality.checks import QualityReport


@dataclass(frozen=True)
class Alert:
    run_id: str
    reason: str
    failed_checks: tuple[str, ...] = ()

    def line(self) -> str:
        payload = {
            "run_id": self.run_id,
            "reason": self.reason,
            "failed_checks": list(self.failed_checks),
        }
        return "ALERT " + json.dumps(payload, sort_keys=True)


def build_alert(run_id: str, aborted: bool, report: QualityReport | None) -> Alert | None:
    """Return an Alert when the run needs a human, otherwise None.

    Only ERROR-severity failures alert. WARNING checks are recorded and
    surfaced on the dashboard, but they do not wake anyone.
    """
    failed: tuple[str, ...] = ()
    if report is not None and not report.errors.empty:
        failed = tuple(
            f"{row.table_name}.{row.check_name}"
            for row in report.errors.itertuples(index=False)
        )
    if aborted:
        return Alert(run_id, "pipeline aborted", failed)
    if failed:
        return Alert(run_id, "error-severity data-quality checks failed", failed)
    return None