# Alert rota decision (PULA-120)

PULA-120 is blocked on an organisational decision. This page records it
so the technical work can start. Fill in the blanks; leave a line blank
until it is agreed.

## Owner

- Named rota or person: ____________________
- Set as `alert_owner` in the prod environment file, and as `PULSE_ALERT_OWNER` for the scheduler.

## Response expectation

- Acknowledge within: ______ (for example, 30 minutes in working hours)
- Resolve or hand over within: ______

## What is worth waking someone for

- [ ] Pipeline run aborted (`ALERT` reason: pipeline aborted)
- [ ] ERROR-severity data-quality check failed (`ALERT` reason: error-severity)
- [ ] API returns 5xx (existing `api_failures` alert)
- [ ] Other: ____________________

WARNING-severity checks never page anyone. They stay on the dashboard.

## Decided

- Date: ______
- Decided by: ______

## Escalation

If the owner does not acknowledge within the response expectation above, the
alert goes to: ____________________ (second line).

Record any change to this section here, not in chat.

## Review

Review this decision every six months, or sooner if the rota changes.

- Next review due: ______
- Last reviewed by: ______