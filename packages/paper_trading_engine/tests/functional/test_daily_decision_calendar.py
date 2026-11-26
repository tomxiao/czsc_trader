"""Pure exchange-calendar tests for pre-execution daily decision eligibility."""

from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from dataflows import BarFrequency, TimeInterval
from paper_trading_engine.equity_runtime import EquityRuntimeAdviceClient, EquityScheduleProvider


def _calendar_provider(zone, signal_day, execution_day, signal_close, execution_close, *,
                       frequency=BarFrequency.DAILY, settings=None, calendar_metadata=None,
                       available_at=None):
    tz = ZoneInfo(zone)
    records = []
    for day, close in ((signal_day, signal_close), (execution_day, execution_close)):
        periods = (
            ((time(9, 30), time(11, 30)), (time(13), close))
            if zone == "Asia/Shanghai"
            else ((time(9, 30), close),)
        )
        records.append(
            {
                "session_date": day,
                "timezone": zone,
                "segments": [
                    {
                        "start": datetime.combine(date.fromisoformat(day), start, tz).isoformat(),
                        "end": datetime.combine(date.fromisoformat(day), end, tz).isoformat(),
                    }
                    for start, end in periods
                ],
            }
        )
    fetched = SimpleNamespace(
        ready=True,
        identity=SimpleNamespace(metadata={"sessions": records, **(calendar_metadata or {})}),
        dataframe=pd.DataFrame(
            {
                "SessionDate": [signal_day, execution_day],
                "AvailableDate": pd.to_datetime(
                    [datetime(2026, 1, 1, tzinfo=timezone.utc), available_at or datetime(2026, 1, 1, tzinfo=timezone.utc)],
                    utc=True),
            }
        ),
    )
    account = {
        "account_id": "test",
        "release_hash": "a" * 64,
        "run_state": "RUNNING",
        "selection_data_cutoff": signal_day,
    }
    store = SimpleNamespace(equity_account_rules=lambda _: SimpleNamespace(
        execution=SimpleNamespace(decision_clock=frequency), timezone=tz))
    client = EquityRuntimeAdviceClient(repo_root=".", store=store, dataflows=None, data_dir=".")
    client.recipe = lambda _: SimpleNamespace(release_hash=account["release_hash"])
    client._calendar_products = lambda *_: {"sessions": fetched}
    definition = SimpleNamespace(execution_policy=SimpleNamespace(settings=settings or {}))
    client._account_release = lambda _: (None, None, SimpleNamespace(definition=definition))
    return EquityScheduleProvider(client, None), account, tz


# Independent risk: PTE05; responsibility-level assertions.
@pytest.mark.parametrize(
    "zone,signal_day,execution_day,signal_close,execution_close,utc_hour",
    [
        ("Asia/Shanghai", "2026-11-05", "2026-11-06", time(15), time(15), 12),
        ("America/New_York", "2026-10-29", "2026-10-30", time(16), time(16), 1),
        ("America/New_York", "2026-11-27", "2026-11-30", time(13), time(16), 23),
    ],
    ids=["PTE05-C03", "PTE05-C04", "PTE05-C05"],
)
def test_daily_decision_uses_actual_previous_close_and_next_trading_session(
    zone, signal_day, execution_day, signal_close, execution_close, utc_hour
):
    provider, account, tz = _calendar_provider(
        zone, signal_day, execution_day, signal_close, execution_close
    )
    closed_at = datetime.combine(date.fromisoformat(signal_day), signal_close, tz)
    eligible = closed_at + timedelta(hours=5)
    assert provider.due_decision(account, eligible - timedelta(microseconds=1)) is None
    task = provider.due_decision(account, eligible)
    assert task.decision_at == eligible
    assert task.decision_at.astimezone(timezone.utc).hour == utc_hour
    expected_interval = TimeInterval(
        datetime.combine(date.fromisoformat(execution_day), time(9, 30), tz),
        datetime.combine(date.fromisoformat(execution_day), execution_close, tz),
    )
    assert task.interval == expected_interval
    assert task.submit_after > task.decision_at
    assert provider.due_decision(account, task.submit_after).task_id == task.task_id
    assert task.submit_before == expected_interval.end
    assert provider.due_decision(account, task.submit_before).task_id == task.task_id
    next_gate = expected_interval.end + timedelta(hours=5)
    assert task.validity.end == next_gate
    assert provider.due_decision(account, next_gate - timedelta(microseconds=1)).task_id == task.task_id
    assert provider.due_decision(account, next_gate) is None
    assert provider.due_decision(dict(account, selection_data_cutoff=execution_day), eligible) is None


def test_PTE05_C02_manual_drive_obeys_close_plus_five_hours():
    from contextlib import nullcontext

    provider, account, zone = _calendar_provider(
        "Asia/Shanghai", "2026-11-05", "2026-11-06", time(15), time(15)
    )
    account.update(health="OK", last_decision_payload=None)
    provider.client.decision_cycle_lock = lambda _: nullcontext()
    provider.client._require_running = lambda _: None
    provider.client.store.virtual_account = lambda _: account
    provider.client.prepare_interval = lambda *a, **kw: pytest.fail("early drive must not prepare")
    with pytest.raises(RuntimeError, match="no executable V5 interval"):
        provider.drive_decision("test", datetime(2026, 11, 5, 19, 59, 59, tzinfo=zone))


@pytest.mark.parametrize("signal_day,execution_day,close_hour,calendar_lag", [
    ("2026-11-25", "2026-11-27", 16, 0),
    ("2026-11-27", "2026-11-30", 13, 0),
    ("2026-11-27", "2026-11-30", 13, 7),
])
def test_futu_opening_half_hour_waits_for_close_buffer_and_confirmed_calendar(
        signal_day, execution_day, close_hour, calendar_lag):
    zone = ZoneInfo("America/New_York")
    close = datetime.combine(date.fromisoformat(signal_day), time(close_hour), zone)
    confirmed = close + timedelta(hours=calendar_lag)
    provider, account, _ = _calendar_provider(
        zone.key, signal_day, execution_day, close.time(), time(13),
        frequency=BarFrequency.M30, settings={"execution_trigger": "interval_target_change_or_zero_fill"},
        calendar_metadata={"source_calendar": "US", "calendar_source": "futu.request_trading_days"},
        available_at=confirmed)
    eligible = max(close + timedelta(hours=5), confirmed)
    opening = datetime.combine(date.fromisoformat(execution_day), time(9, 30), zone)
    assert provider.due_decision(account, eligible - timedelta(microseconds=1)) is None
    task = provider.due_decision(account, eligible)
    assert task.decision_at == eligible and task.submit_after == opening
    assert task.submit_before == opening + timedelta(minutes=30)
    assert provider.due_decision(account, opening).task_id == task.task_id
    following = provider.due_decision(account, task.submit_before)
    assert following.decision_at == following.submit_after == task.submit_before
