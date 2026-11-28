"""Budget arithmetic. Pure; no I/O.

Usage of a scope is what was already spent plus the worst-case cost reserved
for the call being admitted (business-rules §10).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from core.governance.domain.enums import BudgetScope

# day and month caps are recurring: one budget row applies to every UTC day or
# month and is stored with this scope_id.
GLOBAL_SCOPE_ID = "global"

# Percent of the cap at which an event is recorded (50) and the founder is
# alerted (80). At more than 100 the call is blocked.
THRESHOLDS = (50, 80)


@dataclass(frozen=True)
class BudgetAssessment:
    exceeded: bool
    crossed: tuple[int, ...]


def assess(cap: Decimal, spent: Decimal, reserve: Decimal) -> BudgetAssessment:
    projected = spent + reserve
    if projected > cap:
        return BudgetAssessment(exceeded=True, crossed=THRESHOLDS)
    crossed = tuple(t for t in THRESHOLDS if projected * 100 >= cap * t)
    return BudgetAssessment(exceeded=False, crossed=crossed)


def day_window(now: datetime) -> tuple[datetime, datetime]:
    """[start, end) of the UTC day containing now."""
    start = now.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return start, start + timedelta(days=1)


def month_window(now: datetime) -> tuple[datetime, datetime]:
    """[start, end) of the UTC month containing now."""
    start = now.astimezone(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    if start.month == 12:
        return start, start.replace(year=start.year + 1, month=1)
    return start, start.replace(month=start.month + 1)


def period_key(scope: BudgetScope, now: datetime) -> str | None:
    """Identifies the current period of a recurring scope; None for the others."""
    utc = now.astimezone(timezone.utc)
    if scope is BudgetScope.DAY:
        return utc.strftime("%Y-%m-%d")
    if scope is BudgetScope.MONTH:
        return utc.strftime("%Y-%m")
    return None
