from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from core.contracts.governance import BudgetScope
from core.governance.domain.budget import (
    GLOBAL_SCOPE_ID,
    assess,
    day_window,
    month_window,
    period_key,
)

CAP = Decimal("100")


@pytest.mark.parametrize(
    ("spent", "reserve", "exceeded", "crossed"),
    [
        ("0", "0", False, ()),
        ("40", "9.99", False, ()),
        ("40", "10", False, (50,)),  # exactly 50%
        ("70", "9.99", False, (50,)),
        ("70", "10", False, (50, 80)),  # exactly 80%
        ("90", "10", False, (50, 80)),  # exactly 100% is still allowed
        ("90", "10.00000001", True, (50, 80)),
        ("150", "0", True, (50, 80)),
    ],
)
def test_assess(spent, reserve, exceeded, crossed):
    result = assess(CAP, Decimal(spent), Decimal(reserve))
    assert (result.exceeded, result.crossed) == (exceeded, crossed)


def test_reserve_alone_can_exceed_an_unspent_budget():
    assert assess(Decimal("1"), Decimal("0"), Decimal("1.01")).exceeded is True


def test_zero_cap_blocks_any_cost():
    assert assess(Decimal("0"), Decimal("0"), Decimal("0.0001")).exceeded is True


def test_day_window_is_the_utc_day():
    now = datetime(2026, 11, 15, 23, 59, 59, tzinfo=timezone.utc)
    start, end = day_window(now)
    assert start == datetime(2026, 11, 15, tzinfo=timezone.utc)
    assert end == datetime(2026, 11, 16, tzinfo=timezone.utc)


def test_day_window_converts_other_time_zones_to_utc():
    # 01:30 at UTC+3 on the 16th is still the 15th in UTC
    now = datetime(2026, 11, 16, 1, 30, tzinfo=timezone(timedelta(hours=3)))
    assert day_window(now)[0] == datetime(2026, 11, 15, tzinfo=timezone.utc)


def test_month_window():
    start, end = month_window(datetime(2026, 2, 28, 12, tzinfo=timezone.utc))
    assert start == datetime(2026, 2, 1, tzinfo=timezone.utc)
    assert end == datetime(2026, 3, 1, tzinfo=timezone.utc)


def test_month_window_rolls_over_the_year():
    start, end = month_window(datetime(2026, 12, 31, 23, tzinfo=timezone.utc))
    assert start == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert end == datetime(2027, 1, 1, tzinfo=timezone.utc)


def test_period_key():
    now = datetime(2026, 11, 15, 8, tzinfo=timezone.utc)
    assert period_key(BudgetScope.DAY, now) == "2026-11-15"
    assert period_key(BudgetScope.MONTH, now) == "2026-11"
    assert period_key(BudgetScope.RUN, now) is None
    assert GLOBAL_SCOPE_ID == "global"
