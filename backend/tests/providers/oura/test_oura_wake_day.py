"""Exercise the actual ROXFIT-facing summary after repeated Oura imports."""

from datetime import datetime
from logging import getLogger
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.services.providers.oura.data_247 import Oura247Data
from app.services.providers.oura.strategy import OuraStrategy
from app.services.summaries_service import SummariesService
from tests.factories import UserFactory

pytestmark = pytest.mark.usefixtures("oura_overnight_sleep")


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-12-31T23:59:00Z", "2027-01-01T07:00:00Z"),
        ("2027-01-01T00:00:00Z", "2027-01-01T07:00:00Z"),
        ("2027-01-01T00:01:00Z", "2027-01-01T07:00:00Z"),
        ("2026-12-31T22:00:00+11:00", "2027-01-01T06:00:00+11:00"),
        ("2026-12-31T22:00:00-08:00", "2027-01-01T06:00:00-08:00"),
        ("2026-12-31T16:00:00-01:00", "2027-01-01T00:30:00Z"),
        ("2026-12-31T16:00:00+00:00", "2027-01-01T00:30:00+01:00"),
    ],
)
def test_oura_daily_summary_uses_local_wake_date(db: Session, start: str, end: str) -> None:
    user_id = uuid4()
    UserFactory(id=user_id)
    adapter = OuraStrategy().data_247
    assert isinstance(adapter, Oura247Data)
    night = {
        "id": "night",
        "type": "long_sleep",
        "bedtime_start": start,
        "bedtime_end": end,
        "light_sleep_duration": 18000,
        "deep_sleep_duration": 3600,
        "rem_sleep_duration": 1800,
    }
    for hour in (16, 17):
        with patch.object(adapter, "_paginate", return_value=[night]):
            raw = adapter.get_sleep_data(
                db,
                user_id,
                datetime.fromisoformat(f"2027-01-01T{hour}:00:00Z"),
                datetime.fromisoformat(f"2027-01-01T{hour}:30:00Z"),
            )
        assert adapter.save_sleep_data(db, user_id, adapter.normalize_sleeps(raw, user_id)) == 1
        db.expire_all()
        page = SummariesService(log=getLogger(__name__)).get_sleep_summaries(
            db,
            user_id,
            datetime.fromisoformat("2026-12-31T00:00:00Z"),
            datetime.fromisoformat("2027-01-02T00:00:00Z"),
            cursor=None,
            limit=10,
        )
        assert [(str(row.date), row.duration_minutes) for row in page.data] == [("2027-01-01", 390)]


def test_split_oura_night_has_one_wake_day_per_athlete(db: Session) -> None:
    adapter = OuraStrategy().data_247
    assert isinstance(adapter, Oura247Data)
    first = {
        "id": "part-1",
        "type": "long_sleep",
        "bedtime_start": "2026-12-31T22:00:00Z",
        "bedtime_end": "2027-01-01T02:30:00Z",
        "light_sleep_duration": 14400,
    }
    second = {
        "id": "part-2",
        "type": "long_sleep",
        "bedtime_start": "2027-01-01T03:00:00Z",
        "bedtime_end": "2027-01-01T06:30:00Z",
        "light_sleep_duration": 10800,
    }
    users = [uuid4(), uuid4()]
    for uid in users:
        UserFactory(id=uid)
    for index, uid in enumerate(users):
        part = dict(second, light_sleep_duration=10800 - index * 600)
        for rows in ([first, part], [part, first]):
            assert adapter.save_sleep_data(db, uid, adapter.normalize_sleeps(rows, uid)) == 2
    db.expire_all()
    for index, uid in enumerate(users):
        page = SummariesService(log=getLogger(__name__)).get_sleep_summaries(
            db,
            uid,
            datetime.fromisoformat("2026-12-31T00:00:00Z"),
            datetime.fromisoformat("2027-01-02T00:00:00Z"),
            cursor=None,
            limit=10,
        )
        assert [(str(row.date), row.duration_minutes) for row in page.data] == [("2027-01-01", 420 - index * 10)]
