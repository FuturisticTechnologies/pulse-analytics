"""Turn a failed pipeline run into an alert record for the owning rota.

Nothing here sends anything. A run that needs attention writes one line
starting with ALERT to stdout, which the scheduler outside this repo can
forward to the action group once a rota exists (PULA-120).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass

from etl.quality.checks import QualityReport

ALERT_OWNER_ENV = "PULSE_ALERT_OWNER"


def alert_owner() -> str:
    """The named rota from the environment. Empty until PULA-120 is decided."""
    return os.environ.get(ALERT_OWNER_ENV, "").strip()


@dataclass(frozen=True)
class Alert:
    run_id: str
    reason: str
    failed_checks: tuple[str, ...] = ()
    owner: str = ""

    def line(self) -> str:
        payload = {
            "run_id": self.run_id,
            "reason": self.reason,
            "failed_checks": list(self.failed_checks),
            "owner": self.owner,
        }
        return "ALERT " + json.dumps(payload, sort_keys=True)

    def subject(self) -> str:
     """One line a person can read in a pager or email subject."""
        owner = self.owner or "UNOWNED"
        return f"[PulseAnalytics] run {self.run_id}: {self.reason} (owner: {owner})"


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
    owner = alert_owner()
    if aborted:
        return Alert(run_id, "pipeline aborted", failed, owner)
    if failed:
        return Alert(run_id, "error-severity data-quality checks failed", failed, owner)
    return None