"""Regression coverage for Oura overnight sessions on short polling windows."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.models import EventRecord, SeriesSample
from app.schemas.enums import SeriesType, get_series_type_id
from app.services.providers.oura.data_247 import Oura247Data
from app.services.providers.oura.strategy import OuraStrategy
from app.utils.config_utils import EnvironmentType
from tests.factories import UserFactory

pytestmark = pytest.mark.usefixtures("oura_overnight_sleep")


class TestOuraSleepWindow:
    @pytest.fixture
    def data_247(self) -> Oura247Data:
        data = OuraStrategy().data_247
        assert isinstance(data, Oura247Data)
        return data

    def test_same_day_poll_recovers_overnight_sleep_once(self, data_247: Oura247Data, db: Session) -> None:
        user_id = uuid4()
        UserFactory(id=user_id)
        start = datetime(2024, 2, 1, 7, tzinfo=timezone.utc)
        end = datetime(2024, 2, 1, 8, tzinfo=timezone.utc)
        night = {
            "id": "overnight",
            "bedtime_start": "2024-01-31T22:00:00+00:00",
            "bedtime_end": "2024-02-01T06:00:00+00:00",
            "type": "long_sleep",
            "time_in_bed": 28800,
            "hrv": {"timestamp": "2024-02-01T01:00:00Z", "interval": 300, "items": [45, 47]},
        }
        previous_nap = {
            "id": "prior-nap",
            "bedtime_start": "2024-01-31T13:00:00Z",
            "bedtime_end": "2024-01-31T13:20:00Z",
            "type": "late_nap",
        }
        with patch.object(data_247, "_paginate", return_value=[previous_nap, night]) as fetch:
            raw = data_247.get_sleep_data(db, user_id, start, end)
        fetch.assert_called_once_with(
            db, user_id, "/v2/usercollection/sleep", {"start_date": "2024-01-31", "end_date": "2024-02-01T23:59:59"}
        )
        assert raw == [night]
        for _ in range(2):
            data_247.save_sleep_data(db, user_id, data_247.normalize_sleeps(raw, user_id))

        assert db.query(EventRecord).filter(EventRecord.category == "sleep").count() == 1
        hrv = get_series_type_id(SeriesType.heart_rate_variability_rmssd)
        assert db.query(SeriesSample).filter(SeriesSample.series_type_definition_id == hrv).count() == 2

    def test_same_day_poll_keeps_naps_and_local_wake_dates(self, data_247: Oura247Data) -> None:
        start = datetime(2024, 2, 1, 13, tzinfo=timezone.utc)
        end = datetime(2024, 2, 1, 14, tzinfo=timezone.utc)
        rows = [
            {"bedtime_start": "2024-01-31T21:00:00+10:00", "bedtime_end": "2024-02-01T06:00:00+10:00"},
            {"bedtime_start": "2024-02-01T13:00:00Z", "bedtime_end": "2024-02-01T13:15:00Z", "type": "sleep"},
        ]
        with patch.object(data_247, "_paginate", return_value=rows):
            assert data_247.get_sleep_data(MagicMock(), uuid4(), start, end) == rows

    def test_multi_day_sleep_backfill_keeps_its_requested_window(self, data_247: Oura247Data) -> None:
        start = datetime(2024, 1, 25, tzinfo=timezone.utc)
        end = datetime(2024, 2, 1, tzinfo=timezone.utc)
        with patch.object(data_247, "_paginate", return_value=[]) as fetch:
            assert data_247.get_sleep_data(MagicMock(), uuid4(), start, end) == []
        assert fetch.call_args.args[-1] == {"start_date": "2024-01-25", "end_date": "2024-02-01T23:59:59"}

    @pytest.mark.parametrize("production", [True, False])
    def test_unflagged_or_production_import_preserves_original_behaviour(
        self, data_247: Oura247Data, db: Session, monkeypatch: pytest.MonkeyPatch, production: bool
    ) -> None:
        if production:
            monkeypatch.setattr(settings, "environment", EnvironmentType.PRODUCTION)
        else:
            monkeypatch.setattr(settings, "oura_overnight_sleep_enabled", False)
        assert not settings.use_oura_overnight_sleep
        uid = uuid4()
        UserFactory(id=uid)
        now = datetime(2024, 2, 1, 8, tzinfo=timezone.utc)
        rows = [
            {
                "id": "before",
                "type": "long_sleep",
                "bedtime_start": "2024-01-31T17:00:00-01:00",
                "bedtime_end": "2024-02-01T01:00:00Z",
                "light_sleep_duration": 7200,
            }
        ]
        with patch.object(data_247, "_paginate", return_value=rows) as fetch:
            assert data_247.get_sleep_data(db, uid, now, now) == rows
        assert fetch.call_args.args[-1]["start_date"] == "2024-02-01"
        target = "app.repositories.event_record_repository.EventRecordRepository.find_sleep_session_for_update"
        with patch(target) as lookup:
            assert data_247.save_sleep_data(db, uid, data_247.normalize_sleeps(rows, uid)) == 1
            lookup.assert_not_called()
        assert db.query(EventRecord).filter_by(external_id="before").one().zone_offset == "-01:00"
