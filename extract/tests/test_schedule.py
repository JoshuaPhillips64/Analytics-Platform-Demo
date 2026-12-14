"""The daily call plan (pure: no network, no DB)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from extract import schedule
from extract.schedule import LastCall, Task, Universe

COMPANIES = tuple(f"C{i:02d}" for i in range(20))
UNIVERSE = Universe(companies=COMPANIES, benchmarks=("SPY",))
TUESDAY = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
MONDAY = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)


def _all_fresh(now: datetime) -> dict[tuple[str, str], LastCall]:
    """Every rotating item fetched an hour ago: nothing is due."""
    calls = {}
    for task in schedule._rotation_targets(UNIVERSE):
        calls[(task.endpoint, task.target)] = LastCall(now - timedelta(hours=1), "ok")
    return calls


def test_universe_from_the_seed_has_20_companies_and_spy():
    universe = schedule.load_universe()
    assert len(universe.companies) == 20
    assert universe.benchmarks == ("SPY",)
    assert "JNJ" not in universe.companies  # inactive
    assert universe.price_symbols[0] == "SPY"


def test_trading_day_run_fetches_every_price_first_and_stays_in_budget():
    tasks = schedule.plan(TUESDAY, UNIVERSE, {})
    assert len(tasks) == schedule.DAILY_BUDGET - schedule.RESERVE
    assert [t.endpoint for t in tasks[:21]] == ["prices"] * 21
    assert tasks[0] == Task("prices", "SPY")
    # The 3 spare calls go to the rotation, earnings first when nothing has run.
    assert [t.endpoint for t in tasks[21:]] == ["earnings"] * 3


def test_monday_skips_prices_and_spends_the_budget_on_the_rotation():
    tasks = schedule.plan(MONDAY, UNIVERSE, {})
    assert all(t.endpoint != "prices" for t in tasks)
    assert len(tasks) == 24


def test_nothing_due_means_no_rotation_calls():
    tasks = schedule.plan(MONDAY, UNIVERSE, _all_fresh(MONDAY))
    assert tasks == []
    tasks = schedule.plan(TUESDAY, UNIVERSE, _all_fresh(TUESDAY))
    assert len(tasks) == 21 and all(t.endpoint == "prices" for t in tasks)


def test_most_overdue_goes_first():
    calls = _all_fresh(MONDAY)
    calls[("news", "C05")] = LastCall(MONDAY - timedelta(days=8), "ok")  # 1.14x overdue
    calls[("overview", "C07")] = LastCall(MONDAY - timedelta(days=42), "ok")  # 2x overdue
    calls[("earnings", "C01")] = LastCall(MONDAY - timedelta(days=13), "ok")  # not yet due
    tasks = schedule.plan(MONDAY, UNIVERSE, calls)
    assert tasks == [Task("overview", "C07"), Task("news", "C05")]


def test_premium_only_endpoints_back_off_for_a_month():
    calls = _all_fresh(MONDAY)
    calls[("news", "C03")] = LastCall(MONDAY - timedelta(days=10), "premium")
    assert schedule.plan(MONDAY, UNIVERSE, calls) == []
    calls[("news", "C03")] = LastCall(MONDAY - timedelta(days=31), "premium")
    assert schedule.plan(MONDAY, UNIVERSE, calls) == [Task("news", "C03")]


def test_soft_limit_is_retried_on_the_normal_interval():
    calls = _all_fresh(MONDAY)
    calls[("earnings", "C02")] = LastCall(MONDAY - timedelta(days=15), "soft")
    assert schedule.plan(MONDAY, UNIVERSE, calls) == [Task("earnings", "C02")]


def test_weekly_rotation_need_fits_the_weekly_spare_capacity():
    # 25 on Monday + (25 - 1 reserve - 21 prices) on each of 5 other runs.
    capacity = (schedule.DAILY_BUDGET - schedule.RESERVE) + 5 * (
        schedule.DAILY_BUDGET - schedule.RESERVE - len(UNIVERSE.price_symbols)
    )
    need = sum(
        (len(schedule.ECONOMIC_INDICATORS) if ep == "economic" else len(COMPANIES)) * 7 / days
        for ep, days in schedule.REFRESH_DAYS.items()
    )
    assert need < capacity, (need, capacity)


def test_news_window_starts_at_the_last_good_fetch_capped_at_30_days():
    now = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
    assert schedule.news_since(now - timedelta(days=7), now) == "20261208T0600"
    assert schedule.news_since(None, now) == "20261115T0600"
    assert schedule.news_since(now - timedelta(days=90), now) == "20261115T0600"
