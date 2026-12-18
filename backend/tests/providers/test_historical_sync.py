"""
Tests for start_historical_sync on BaseProviderStrategy.

Tests cover:
- Default pull-based implementation (Oura, Whoop, etc.)
- Garmin override (webhook backfill)
- Providers that don't support historical sync (Apple, Google, Samsung)
- HistoricalSyncResult dataclass contract
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from celery import Celery

from app.constants.celery_tasks import CeleryTask
from app.integrations.celery.tasks import sync_vendor_data_task as worker
from app.services.event_record_service import event_record_service
from app.services.providers.apple.strategy import AppleStrategy
from app.services.providers.base_strategy import HistoricalSyncResult
from app.services.providers.garmin.strategy import GarminStrategy
from app.services.providers.oura.strategy import OuraStrategy
from app.services.providers.polar.strategy import PolarStrategy
from app.services.providers.sync_247_result import Sync247Result
from app.services.providers.whoop.strategy import WhoopStrategy
from app.utils.exceptions import UnsupportedProviderError


class TestHistoricalSyncResult:
    """Tests for the HistoricalSyncResult dataclass."""

    def test_all_fields_present(self) -> None:
        result = HistoricalSyncResult(
            task_id="abc-123",
            method="pull_api",
            message="Synced",
            days=90,
            start_date="2026-01-01T00:00:00+00:00",
            end_date="2026-04-01T00:00:00+00:00",
        )
        assert result.task_id == "abc-123"
        assert result.method == "pull_api"
        assert result.message == "Synced"
        assert result.days == 90
        assert result.start_date is not None
        assert result.end_date is not None

    def test_optional_fields_default_to_none(self) -> None:
        result = HistoricalSyncResult(
            task_id="abc-123",
            method="webhook_backfill",
            message="Started",
            days=None,
        )
        assert result.start_date is None
        assert result.end_date is None


class TestPullBasedHistoricalSync:
    """Tests for the default start_historical_sync (pull-based providers)."""

    @patch("app.services.providers.base_strategy.celery_app")
    def test_oura_dispatches_pull_sync(self, mock_celery: MagicMock) -> None:
        """Pull-based provider should dispatch sync_vendor_data with is_historical=True."""
        mock_celery.send_task.return_value = MagicMock(id="task-oura-123")
        user_id = uuid4()

        result = OuraStrategy().start_historical_sync(user_id, days=90)

        assert isinstance(result, HistoricalSyncResult)
        assert result.task_id == "task-oura-123"
        assert result.method == "pull_api"
        assert result.days == 90
        assert result.start_date is not None
        assert result.end_date is not None
        mock_celery.send_task.assert_called_once()
        call_kwargs = mock_celery.send_task.call_args[1]["kwargs"]
        assert call_kwargs["user_id"] == str(user_id)
        assert call_kwargs["providers"] == ["oura"]
        assert call_kwargs["is_historical"] is True

    @patch("app.services.providers.base_strategy.celery_app")
    def test_whoop_dispatches_pull_sync(self, mock_celery: MagicMock) -> None:
        """Another pull-based provider should also use the default implementation."""
        mock_celery.send_task.return_value = MagicMock(id="task-whoop-456")
        user_id = uuid4()

        result = WhoopStrategy().start_historical_sync(user_id, days=30)

        assert result.task_id == "task-whoop-456"
        assert result.method == "pull_api"
        assert result.days == 30
        call_kwargs = mock_celery.send_task.call_args[1]["kwargs"]
        assert call_kwargs["providers"] == ["whoop"]

    @patch("app.services.providers.base_strategy.celery_app")
    def test_respects_days_parameter(self, mock_celery: MagicMock) -> None:
        """The date range should span the requested number of days."""
        mock_celery.send_task.return_value = MagicMock(id="task-123")
        user_id = uuid4()

        result = OuraStrategy().start_historical_sync(user_id, days=7)

        assert result.days == 7
        start = datetime.fromisoformat(result.start_date)
        end = datetime.fromisoformat(result.end_date)
        assert (end - start).days == 7

    @patch("app.services.providers.base_strategy.chain")
    def test_caps_days_at_max_historical_days(self, mock_chain: MagicMock) -> None:
        mock_chain.return_value.apply_async.return_value.id = "task-123"

        result = PolarStrategy().start_historical_sync(uuid4(), days=730)

        assert result.days == 365
        start = datetime.fromisoformat(result.start_date)
        end = datetime.fromisoformat(result.end_date)
        assert (end - start).days == 365

    @patch("app.services.providers.base_strategy.chain")
    def test_large_history_is_sequential_and_recent_first(self, mock_chain: MagicMock) -> None:
        mock_chain.return_value.apply_async.return_value.id = "last-page"
        user_id = uuid4()
        result = OuraStrategy().start_historical_sync(user_id, days=730)
        assert result.task_id == "last-page"
        pages = mock_chain.call_args.args
        assert len(pages) == 25
        expected_end = result.end_date
        for i, page in enumerate(pages):
            assert page.immutable
            assert page.kwargs["user_id"] == str(user_id)
            assert page.kwargs["is_historical"]
            assert page.kwargs["providers"] == ["oura"]
            assert page.kwargs["end_date"] == expected_end
            start = datetime.fromisoformat(page.kwargs["start_date"])
            end = datetime.fromisoformat(page.kwargs["end_date"])
            assert (end - start).days == (30 if i < 24 else 10)
            assert page.options.get("countdown", 0) == (0 if i == 0 else 60 if i < 3 else 300)
            expected_end = page.kwargs["start_date"]
        assert expected_end == result.start_date
        mock_chain.return_value.apply_async.assert_called_once_with()

    def test_celery_executes_each_page_without_injecting_previous_result(self) -> None:
        app = Celery("paging", broker="memory://", backend="cache+memory://", set_as_current=False)
        app.conf.update(task_always_eager=True, task_eager_propagates=True)
        calls: list[dict[str, object]] = []

        def receive(**kwargs: object) -> dict[str, bool]:
            calls.append(kwargs)
            return {"ok": True}

        with (
            patch("app.services.providers.base_strategy.celery_app", app),
            patch.object(app.tasks[CeleryTask.SYNC_VENDOR_DATA.value], "run", receive),
        ):
            result = OuraStrategy().start_historical_sync(uuid4(), days=730)
        assert len(calls) == 25
        assert calls[-1]["start_date"] == result.start_date
        assert all(a["start_date"] == b["end_date"] for a, b in zip(calls, calls[1:], strict=False))

    @pytest.mark.parametrize(
        ("provider", "requested_days", "expected_days", "page_count", "workout_fetches"),
        [("polar", 730, 365, 13, 1), ("polar", 90, 90, 1, 1), ("oura", 95, 95, 4, 4)],
    )
    def test_dispatched_pages_run_undated_workouts_once(
        self, provider: str, requested_days: int, expected_days: int, page_count: int, workout_fetches: int
    ) -> None:
        strategy = PolarStrategy() if provider == "polar" else OuraStrategy()
        assert strategy.workouts is not None
        assert strategy.data_247 is not None
        user_id = uuid4()
        connection = SimpleNamespace(
            provider=provider, provider_user_id=None, last_synced_at=datetime.now(timezone.utc)
        )
        wellness_result = Sync247Result(provider=provider)
        response = (
            [
                {
                    "id": "synthetic-exercise",
                    "start_time": "2026-01-01T12:00:00",
                    "start_time_utc_offset": 0,
                    "duration": "PT30M",
                    "device": "synthetic",
                    "sport": "RUNNING",
                }
            ]
            if provider == "polar"
            else {"data": []}
        )
        app = Celery("history-worker", broker="memory://", set_as_current=False)
        with (
            patch("app.services.providers.base_strategy.celery_app", app),
            patch("app.services.providers.base_strategy.chain") as chain,
            patch.object(app, "send_task") as send_task,
            patch.object(worker, "SessionLocal"),
            patch.object(worker, "UserConnectionRepository") as connections,
            patch.object(worker.ProviderSettingsRepository, "get_all", return_value={}),
            patch.object(worker.ProviderFactory, "get_provider", return_value=strategy),
            patch.object(worker, "_emit_sync_status"),
            patch.object(worker, "try_record_data_types"),
            patch.object(strategy.workouts, "_make_api_request", return_value=response) as fetch,
            patch("app.services.providers.oura.workouts.store_raw_payload"),
            patch.object(strategy.data_247, "load_and_save_all", return_value=wellness_result) as wellness,
            patch.object(event_record_service, "create", side_effect=lambda db, record: record) as write,
            patch.object(event_record_service, "create_detail"),
        ):
            connections.return_value.get_all_active_by_user.return_value = [connection]
            chain.return_value.apply_async.return_value.id = "last-page"
            send_task.return_value.id = "single-page"
            result = strategy.start_historical_sync(user_id, requested_days)

            assert result.days == expected_days
            if page_count == 1:
                chain.assert_not_called()
                send_task.assert_called_once()
                assert result.task_id == "single-page"
                payloads = [send_task.call_args.kwargs["kwargs"]]
            else:
                send_task.assert_not_called()
                chain.assert_called_once()
                chain.return_value.apply_async.assert_called_once_with()
                assert result.task_id == "last-page"
                pages = chain.call_args.args
                assert all(page.immutable for page in pages)
                assert [page.options.get("countdown", 0) for page in pages] == [0, 60, 60] + [300] * (page_count - 3)
                payloads = [page.kwargs for page in pages]

            assert len(payloads) == page_count
            expected_end = result.end_date
            workout_pages: list[int] = []
            for index, payload in enumerate(payloads):
                assert payload["end_date"] == expected_end
                start = datetime.fromisoformat(payload["start_date"])
                end = datetime.fromisoformat(payload["end_date"])
                assert (end - start).days == (expected_days if page_count == 1 else min(30, expected_days - index * 30))
                expected_end = payload["start_date"]
                outcome = worker.sync_vendor_data.apply(kwargs=payload, throw=True).get()
                assert not outcome["errors"]
                provider_result = outcome["providers_synced"][provider]
                assert provider_result["success"]
                if "workouts" in provider_result["params"]:
                    workout_pages.append(index)
                assert wellness.call_count == index + 1
                assert wellness.call_args.kwargs == {"start_time": start, "end_time": end, "is_first_sync": False}
            assert expected_end == result.start_date
            connections.return_value.update_last_synced_at.assert_not_called()
            assert fetch.call_count == workout_fetches
            if provider == "polar":
                assert workout_pages == [0]
                assert write.call_count == 1
                assert fetch.call_args.args[2] == "/v3/exercises"
                outcome = worker.sync_vendor_data.apply(kwargs={"user_id": str(user_id)}, throw=True).get()
                assert not outcome["errors"]
                assert fetch.call_count == 2
                assert write.call_count == 2
                connections.return_value.update_last_synced_at.assert_called_once()
            else:
                assert workout_pages == list(range(page_count))
                assert len({str(call.kwargs["params"]) for call in fetch.call_args_list}) == page_count


class TestGarminHistoricalSync:
    """Tests for Garmin's overridden start_historical_sync."""

    @patch("app.services.providers.garmin.strategy.start_garmin_full_backfill")
    def test_dispatches_backfill_task(self, mock_backfill: MagicMock) -> None:
        """Garmin should dispatch start_garmin_full_backfill, not sync_vendor_data."""
        mock_backfill.delay.return_value = MagicMock(id="task-garmin-789")
        user_id = uuid4()

        result = GarminStrategy().start_historical_sync(user_id, days=90)

        assert isinstance(result, HistoricalSyncResult)
        assert result.task_id == "task-garmin-789"
        assert result.method == "webhook_backfill"
        assert result.days == 30
        start = datetime.fromisoformat(result.start_date)
        end = datetime.fromisoformat(result.end_date)
        assert (end - start).days == 30
        mock_backfill.delay.assert_called_once_with(str(user_id))

    @patch("app.services.providers.garmin.strategy.start_garmin_full_backfill")
    def test_ignores_days_parameter(self, mock_backfill: MagicMock) -> None:
        """Garmin always uses its own 30-day limit regardless of days param."""
        mock_backfill.delay.return_value = MagicMock(id="task-123")
        user_id = uuid4()

        result = GarminStrategy().start_historical_sync(user_id, days=365)

        assert result.days == 30
        mock_backfill.delay.assert_called_once_with(str(user_id))


class TestUnsupportedHistoricalSync:
    """Tests for providers that don't support historical sync."""

    def test_apple_raises_unsupported(self) -> None:
        """SDK-only provider should raise UnsupportedProviderError."""
        user_id = uuid4()

        with pytest.raises(UnsupportedProviderError, match="apple"):
            AppleStrategy().start_historical_sync(user_id, days=90)
