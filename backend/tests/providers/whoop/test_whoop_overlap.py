"""WHOOP incremental pulls, local wake-day summaries and replay safety."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.integrations.celery.tasks.sync_vendor_data_task import sync_vendor_data
from app.models import (
    EventRecord,
    EventRecordAggregate,
    HealthScore,
    ProviderPriority,
    SeriesSample,
    SleepDetails,
    User,
)
from app.schemas.auth import ConnectionStatus
from app.schemas.enums import HealthScoreCategory, ProviderName
from app.schemas.providers.whoop import WhoopWebhookNotificationType
from app.schemas.sync_status import SyncRunContext, SyncScope, SyncSource
from app.services.providers.whoop.data_247 import Whoop247Data
from app.services.providers.whoop.strategy import WhoopStrategy
from app.utils.config_utils import EnvironmentType
from app.utils.context import sync_run_context
from tests.factories import UserConnectionFactory, UserFactory

START = datetime(2026, 12, 25, 22, tzinfo=UTC)
END = START + timedelta(hours=8)


def sleep(start: datetime = START, *, nap: bool = False, zone: str = "+00:00") -> dict[str, Any]:
    minutes = 20 if nap else 480
    return {
        "id": str(uuid4()),
        "start": start.isoformat(),
        "end": (start + timedelta(minutes=minutes)).isoformat(),
        "timezone_offset": zone,
        "nap": nap,
        "score_state": "SCORED",
        "score": {
            "sleep_performance_percentage": 83,
            "stage_summary": {
                "total_in_bed_time_milli": minutes * 60000,
                "total_light_sleep_time_milli": (minutes - 5) * 60000,
                "total_awake_time_milli": 300000,
                "total_slow_wave_sleep_time_milli": 0,
                "total_rem_sleep_time_milli": 0,
            },
        },
    }


@pytest.fixture(autouse=True)
def enable_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "environment", EnvironmentType.TEST)
    monkeypatch.setattr(settings, "whoop_overnight_sleep_enabled", True)


@pytest.fixture
def client() -> Whoop247Data:
    strategy = WhoopStrategy()
    assert isinstance(strategy.data_247, Whoop247Data)
    return strategy.data_247


@pytest.mark.parametrize(
    ("zone", "start", "day"),
    [
        ("+05:30", "2026-12-25T13:00:00Z", 26),
        ("-08:00", "2026-12-25T21:00:00Z", 25),
        ("Z", "2026-12-26T00:01:00Z", 26),
    ],
)
def test_actual_wake_summary_and_score(client: Whoop247Data, db: Session, zone: str, start: str, day: int) -> None:
    uid = UserFactory().id
    item = sleep(datetime.fromisoformat(start), zone=zone)
    with patch.object(client, "_make_api_request", return_value={"records": [item]}):
        client.load_and_save_sleep(db, uid, START - timedelta(days=1), END + timedelta(days=1))
    rows = client.event_record_repo.get_sleep_summaries(
        db, uid, START - timedelta(days=1), END + timedelta(days=1), None, 10, {}, {}
    )
    assert [r["sleep_date"] for r in rows] == [date(2026, 12, day)]
    score = db.query(HealthScore).filter_by(user_id=uid, category=HealthScoreCategory.SLEEP).one()
    assert score.recorded_at == datetime.fromisoformat(item["end"])
    assert score.zone_offset == ("+00:00" if zone == "Z" else zone)


def test_no_duplicate_nap_or_notification_when_retrying_a_late_night(db: Session, client: Whoop247Data) -> None:
    uid = UserFactory().id
    night = sleep()
    nap = sleep(START - timedelta(minutes=35), nap=True)
    with (
        patch("app.services.event_record_service.on_sleep_created") as notice,
        patch.object(client, "_make_api_request") as api,
    ):
        for group in [[nap, night], [night, nap], [night, night, nap]]:
            api.return_value = {"records": group}
            client.load_and_save_sleep(db, uid, START - timedelta(days=1), END)
            assert db.query(EventRecord).count() == 2
            assert sorted(d.sleep_total_duration_minutes for d in db.query(SleepDetails)) == [15, 475]
            assert notice.call_count == 2
            assert db.query(HealthScore).filter_by(user_id=uid, category=HealthScoreCategory.SLEEP).count() == 2


def test_pending_then_scored_then_stale_pending(db: Session, client: Whoop247Data) -> None:
    uid = UserFactory().id
    night = sleep()
    pending = dict(night, score_state="PENDING_SCORE", score=None)
    with patch.object(client, "_make_api_request") as api:
        for item in [pending, night, pending]:
            api.return_value = {"records": [item]}
            client.load_and_save_sleep(db, uid, START, END)
    assert db.query(SleepDetails).one().sleep_total_duration_minutes == 475
    assert db.query(EventRecord).count() == 1
    assert db.query(HealthScore).filter_by(user_id=uid, category=HealthScoreCategory.SLEEP).count() == 1


def test_same_vendor_id_for_two_accounts_is_scoped_to_each_owner(db: Session, client: Whoop247Data) -> None:
    night = sleep()
    owners = [UserFactory().id, UserFactory().id]
    with patch.object(client, "_make_api_request", return_value={"records": [night]}):
        for uid in owners:
            client.load_and_save_sleep(db, uid, START, END)
    ids = [client.event_record_repo.get_by_external_id(db, uid, night["id"], provider="whoop").id for uid in owners]
    assert len(set(ids)) == 2


@pytest.mark.parametrize(
    ("enabled", "incremental", "first", "hours", "expected"),
    [
        (True, True, False, 1, 48),
        (False, True, False, 1, 1),
        (True, False, False, 1, 1),
        (True, True, True, 1, 1),
        (True, True, False, 96, 96),
    ],
)
def test_only_live_sleep_and_recovery_widen(
    db: Session, client: Whoop247Data, enabled: bool, incremental: bool, first: bool, hours: int, expected: int
) -> None:
    uid = UserFactory().id
    sync = SyncRunContext(run_id="test", source=SyncSource.PULL, scope=SyncScope.LIVE, incremental_pull=incremental)
    with (
        patch.object(settings, "whoop_overnight_sleep_enabled", enabled),
        sync_run_context(sync),
        patch.object(client, "_make_api_request", return_value={"records": []}) as api,
    ):
        client.load_and_save_all(db, uid, END - timedelta(hours=hours), END, is_first_sync=first)
    windows = {call.args[2]: call.kwargs["params"] for call in api.call_args_list if call.kwargs.get("params")}
    assert len(api.call_args_list) == 4
    for endpoint in ["/v2/activity/sleep", "/v2/recovery", "/v2/cycle"]:
        assert datetime.fromisoformat(windows[endpoint]["end"]) == END
        width = hours if endpoint == "/v2/cycle" else expected
        assert datetime.fromisoformat(windows[endpoint]["start"]) == END - timedelta(hours=width)


def test_late_sleep_and_recovery_are_both_linked_and_idempotent(db: Session, client: Whoop247Data) -> None:
    uid = UserFactory().id
    night = sleep()
    recovered = {
        "sleep_id": night["id"],
        "created_at": (END + timedelta(minutes=12)).isoformat(),
        "score_state": "SCORED",
        "score": {"resting_heart_rate": 54, "hrv_rmssd_milli": 35, "recovery_score": 71},
    }
    sync = SyncRunContext(run_id="test", source=SyncSource.PULL, scope=SyncScope.LIVE, incremental_pull=True)

    def request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        records = {"/v2/activity/sleep": [night], "/v2/recovery": [recovered]}.get(args[2], [])
        params = kwargs.get("params")
        if records and datetime.fromisoformat(params["start"]) > END:
            return {"records": []}
        return {"records": records}

    with sync_run_context(sync), patch.object(client, "_make_api_request", side_effect=request):
        with patch.object(settings, "whoop_overnight_sleep_enabled", False):
            client.load_and_save_all(db, uid, END + timedelta(hours=10), END + timedelta(hours=11))
        assert db.query(EventRecord).count() == 0
        with patch.object(settings, "whoop_overnight_sleep_enabled", True):
            for hour in (12, 13, 14):
                result = client.load_and_save_all(db, uid, END + timedelta(hours=hour - 1), END + timedelta(hours=hour))
                assert not result.failures
                assert result.outcomes["sleep"].rows_written == int(hour == 12)
                assert db.query(EventRecord).count() == 1
                assert db.query(HealthScore).filter_by(user_id=uid, provider="whoop").count() == 2
                rows = db.query(EventRecordAggregate).all()
                # Session values live in the aggregates only. No second raw sample.
                assert db.query(SeriesSample).count() == 0
                assert len(rows) == 2
                assert all(row.record_id == db.query(EventRecord).one().id and row.count == 1 for row in rows)


def test_a_failed_save_does_not_claim_a_successful_import(db: Session, client: Whoop247Data) -> None:
    uid = UserFactory().id
    with (
        patch.object(
            client,
            "_fetch_paginated",
            side_effect=[([sleep(), dict(sleep(), end=None)], False), ([], False), ([], False)],
        ),
        patch.object(client, "load_and_save_body_measurement", return_value=0),
    ):
        result = client.load_and_save_all(db, uid, START, END)
    assert result.failures["sleep"] == "SleepWriteError"
    assert result.outcomes["sleep"].rows_written == 1
    assert result.outcomes["sleep"].status.value == "partial"
    assert db.query(EventRecord).count() == 1


def test_legacy_bedtime_score_moves_once_and_a_correction_keeps_the_score_id(db: Session, client: Whoop247Data) -> None:
    uid = UserFactory().id
    night = sleep()
    old_id = uuid4()
    db.add(
        HealthScore(
            id=old_id, user_id=uid, provider="whoop", category=HealthScoreCategory.SLEEP, value=83, recorded_at=START
        )
    )
    db.commit()
    with patch.object(client, "_make_api_request") as api:
        for correction in (0, 20, 20):
            wake = END + timedelta(minutes=correction)
            night["end"] = wake.isoformat()
            night["score"]["sleep_performance_percentage"] = 83 if not correction else 88
            api.return_value = {"records": [night]}
            client.load_and_save_sleep(db, uid, START, END + timedelta(days=1))
            row = db.query(HealthScore).filter_by(provider="whoop", user_id=uid).one()
            assert (row.id, row.recorded_at, row.event_record_id) == (old_id, wake, db.query(EventRecord).one().id)
            assert row.value == night["score"]["sleep_performance_percentage"]


@pytest.mark.parametrize("mode", ["live", "explicit", "historical", "first"])
def test_worker_only_widens_automatic_incremental_pulls(db: Session, mode: str) -> None:
    user = UserFactory()
    last = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    connection = UserConnectionFactory(
        user=user,
        provider="whoop",
        status=ConnectionStatus.ACTIVE,
        provider_user_id=None,
        last_synced_at=None if mode == "first" else last,
    )
    strategy = WhoopStrategy()
    with (
        patch("app.integrations.celery.tasks.sync_vendor_data_task.SessionLocal") as session,
        patch("app.services.providers.factory.ProviderFactory.get_provider", return_value=strategy),
        patch.object(settings, "pull_sync_lookback", None),
        patch.object(settings, "whoop_overnight_sleep_enabled", True),
        patch.object(strategy.workouts, "load_data", return_value=0) as workouts,
        patch.object(strategy.data_247, "_make_api_request", return_value={"records": []}) as api,
    ):
        session.return_value.__enter__.return_value = db
        result = sync_vendor_data.apply(
            kwargs={
                "user_id": str(user.id),
                "is_historical": mode == "historical",
                "start_date": last.isoformat() if mode in ("historical", "explicit") else None,
            },
            throw=True,
        ).get()
    assert not result["errors"]
    assert result["providers_synced"][connection.provider]["success"]
    workouts.assert_called_once()
    windows = {call.args[2]: call.kwargs["params"] for call in api.call_args_list if call.kwargs.get("params")}
    sleep_window = windows["/v2/activity/sleep"]
    assert sleep_window == windows["/v2/recovery"]
    if mode == "live":
        assert datetime.fromisoformat(sleep_window["end"]) - datetime.fromisoformat(sleep_window["start"]) == timedelta(
            hours=48
        )
        assert datetime.fromisoformat(windows["/v2/cycle"]["start"]) == last
    else:
        assert sleep_window == windows["/v2/cycle"]


def test_poll_and_webhook_arriving_together(session_factory: Any) -> None:
    uid = uuid4()
    night = sleep()
    gate = Barrier(2, timeout=10)
    with session_factory() as setup:
        # A real commit bypasses the test rollback and creates a provider priority
        # outside the user cascade. Restore the prior global state at teardown.
        had_priority = setup.query(ProviderPriority).filter_by(provider=ProviderName.WHOOP).first() is not None
        setup.add(User(id=uid))
        setup.commit()

    def deliver(webhook: bool) -> int:
        client = WhoopStrategy().data_247
        assert isinstance(client, Whoop247Data)
        with session_factory() as session:
            gate.wait()
            if webhook:
                with patch.object(client, "get_sleep_record", return_value=night):
                    return client.load_single_sleep(session, uid, night["id"])[0]
            with patch.object(client, "_make_api_request", return_value={"records": [night]}):
                return client.load_and_save_sleep(session, uid, START, END)[0]

    try:
        with (
            patch("app.services.event_record_service.on_sleep_created") as notice,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            assert sum(pool.map(deliver, [True, False])) == 1
            assert notice.call_count == 1
        with session_factory() as check:
            assert check.query(HealthScore).filter_by(user_id=uid, provider="whoop").count() == 1
            assert check.query(EventRecord).filter_by(external_id=night["id"]).count() == 1
    finally:
        with session_factory() as cleanup:
            cleanup.query(User).filter_by(id=uid).delete()
            if not had_priority:
                cleanup.query(ProviderPriority).filter_by(provider=ProviderName.WHOOP).delete()
            cleanup.commit()


@pytest.mark.parametrize(("environment", "flag"), [(EnvironmentType.TEST, False), (EnvironmentType.PRODUCTION, True)])
@pytest.mark.parametrize("webhook", [True, False])
def test_trial_guard_keeps_existing_poll_and_webhook_behaviour(
    client: Whoop247Data,
    db: Session,
    environment: EnvironmentType,
    flag: bool,
    webhook: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = UserFactory().id
    night = sleep(zone="+05:30")
    monkeypatch.setattr(settings, "environment", environment)
    monkeypatch.setattr(settings, "whoop_overnight_sleep_enabled", flag)
    assert type(settings).model_fields["whoop_overnight_sleep_enabled"].default is False
    assert not settings.use_whoop_overnight_sleep
    with patch.object(client.event_record_repo, "find_sleep_session_for_update") as lookup:
        if webhook:
            with patch.object(client, "get_sleep_record", return_value=night):
                assert client.load_single_sleep(db, uid, night["id"]) == (1, START)
        else:
            sync = SyncRunContext(run_id="test", source=SyncSource.PULL, scope=SyncScope.LIVE, incremental_pull=True)
            with sync_run_context(sync), patch.object(client, "_make_api_request") as api:
                api.side_effect = lambda *args, **kwargs: {
                    "records": [night] if args[2] == "/v2/activity/sleep" else []
                }
                result = client.load_and_save_all(db, uid, START, END)
                assert not result.failures
                windows = [
                    c.kwargs["params"]
                    for c in api.call_args_list
                    if c.args[2] in ("/v2/activity/sleep", "/v2/recovery")
                ]
                assert len(windows) == 2
                assert all(datetime.fromisoformat(w["start"]) == START for w in windows)
        lookup.assert_not_called()
    session = db.query(EventRecord).filter_by(external_id=night["id"]).one()
    assert str(session.id) == night["id"]
    score = db.query(HealthScore).filter_by(user_id=uid, provider="whoop", category=HealthScoreCategory.SLEEP).one()
    assert score.recorded_at == START
    assert score.event_record_id is None
    assert score.zone_offset is None


def test_recovery_webhook_before_sleep_and_repeat_poll(db: Session) -> None:
    uid = UserFactory().id
    strategy = WhoopStrategy()
    client = strategy.data_247
    assert isinstance(client, Whoop247Data)
    night = dict(sleep(), cycle_id=12345)
    recovery = {
        "sleep_id": night["id"],
        "created_at": (END + timedelta(minutes=12)).isoformat(),
        "score_state": "SCORED",
        "score": {"resting_heart_rate": 54, "hrv_rmssd_milli": 35, "recovery_score": 71},
    }
    with (
        patch.object(client, "get_sleep_record", return_value=night),
        patch.object(client, "get_recovery_record", return_value=recovery),
        patch.object(client, "load_closed_cycle"),
        patch.object(client, "_make_api_request") as api,
        patch("app.services.event_record_service.on_sleep_created") as notice,
    ):
        for kind in (
            WhoopWebhookNotificationType.RECOVERY_UPDATED,
            WhoopWebhookNotificationType.SLEEP_UPDATED,
            WhoopWebhookNotificationType.RECOVERY_UPDATED,
        ):
            strategy.webhooks._handle_updated(db, kind, uid, night["id"])
            assert db.query(SeriesSample).count() == 0
            assert db.query(EventRecord).count() == 1
        api.assert_not_called()
        api.return_value = {"records": [recovery]}
        client.load_and_save_recovery(db, uid, START, END + timedelta(hours=1))
        assert notice.call_count == 1
    assert db.query(HealthScore).filter_by(user_id=uid, provider="whoop").count() == 2
    assert db.query(EventRecordAggregate).filter_by(record_id=db.query(EventRecord).one().id).count() == 2


def test_invalid_recovery_time_does_not_generate_new_measurements(client: Whoop247Data) -> None:
    with pytest.raises(ValueError, match="Invalid WHOOP recovery time"):
        client.normalize_recovery({"score_state": "SCORED", "created_at": "invalid"}, uuid4())


def test_enabling_trial_corrects_existing_session_and_score_without_republishing(
    client: Whoop247Data, db: Session
) -> None:
    uid = UserFactory().id
    night = sleep(zone="+05:30")
    with (
        patch("app.services.event_record_service.on_sleep_created") as notice,
        patch.object(client, "_make_api_request", return_value={"records": [night]}),
    ):
        with patch.object(settings, "whoop_overnight_sleep_enabled", False):
            client.load_and_save_sleep(db, uid, START, END)
        original = db.query(EventRecord).filter_by(external_id=night["id"]).one().id
        scores = db.query(HealthScore).filter_by(user_id=uid, category=HealthScoreCategory.SLEEP, provider="whoop")
        old_id = scores.one().id
        assert scores.one().recorded_at == START
        for wanted in (1, 0):
            assert client.load_and_save_sleep(db, uid, START, END) == (wanted, False)
            row = scores.one()
            assert (row.id, row.event_record_id, row.recorded_at, row.zone_offset) == (old_id, original, END, "+05:30")
            assert db.query(EventRecord).one().id == original
            assert db.query(SleepDetails).one().sleep_total_duration_minutes == 475
        assert notice.call_count == 1
