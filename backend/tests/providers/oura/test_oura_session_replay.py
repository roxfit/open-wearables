"""Keep separately identified evening naps and overnight sessions stable across retries."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.models import EventRecord, ProviderPriority, SeriesSample, SleepDetails, User
from app.schemas.enums import ProviderName, SeriesType, get_series_type_id
from app.services.providers.oura.data_247 import Oura247Data
from app.services.providers.oura.strategy import OuraStrategy
from tests.factories import UserFactory

pytestmark = pytest.mark.usefixtures("oura_overnight_sleep")


@pytest.mark.parametrize("night_first", [False, True])
@pytest.mark.parametrize(("nap_start", "nap_end"), [("21:14", "21:54"), ("22:17", "22:57"), ("22:20", "23:00")])
def test_oura_evening_nap_and_night_survive_repeated_delivery(
    db: Session, night_first: bool, nap_start: str, nap_end: str
) -> None:
    user_id = uuid4()
    UserFactory(id=user_id)
    adapter = OuraStrategy().data_247
    assert isinstance(adapter, Oura247Data)
    nap = {
        "id": "nap-1",
        "type": "sleep",
        "bedtime_start": f"2025-03-17T{nap_start}:00Z",
        "bedtime_end": f"2025-03-17T{nap_end}:00Z",
        "light_sleep_duration": 1800,
    }
    night = {
        "id": "main-1",
        "type": "long_sleep",
        "bedtime_start": "2025-03-17T22:57:00Z",
        "bedtime_end": "2025-03-18T06:57:00Z",
        "light_sleep_duration": 15000,
        "deep_sleep_duration": 6000,
        "rem_sleep_duration": 6000,
        "hrv": {"timestamp": "2025-03-18T01:00:00Z", "interval": 300, "items": [45, None, 47]},
    }
    pair = [night, nap] if night_first else [nap, night]
    expected = {"nap-1": (True, 30), "main-1": (False, 450)}
    for inputs in (pair, [night], list(reversed(pair)), pair, [dict(night, deep_sleep_duration=5700)]):
        if len(inputs) == 1 and inputs[0]["deep_sleep_duration"] == 5700:
            expected["main-1"] = (False, 445)
        assert adapter.save_sleep_data(db, user_id, adapter.normalize_sleeps(inputs, user_id)) == len(inputs)
        db.expire_all()
        rows = db.query(EventRecord, SleepDetails).join(SleepDetails, SleepDetails.record_id == EventRecord.id).all()
        assert len(rows) == 2
        assert {r.external_id: (d.is_nap, d.sleep_total_duration_minutes) for r, d in rows} == expected
        hrv = get_series_type_id(SeriesType.heart_rate_variability_rmssd)
        assert db.query(SeriesSample).filter(SeriesSample.series_type_definition_id == hrv).count() == 2


def test_concurrent_first_delivery_creates_one_oura_session(session_factory: Any) -> None:
    uid = uuid4()
    night = {
        "id": str(uuid4()),
        "type": "long_sleep",
        "bedtime_start": "2024-01-31T22:00:00Z",
        "bedtime_end": "2024-02-01T06:00:00Z",
        "light_sleep_duration": 18000,
    }
    gate = Barrier(2, timeout=10)
    with session_factory() as setup:
        # The two real commits bypass the db fixture's rollback. The first source
        # also creates a global provider priority, which has no user cascade.
        had_priority = setup.query(ProviderPriority).filter_by(provider=ProviderName.OURA).first() is not None
        setup.add(User(id=uid))
        setup.commit()

    def deliver() -> int:
        adapter = OuraStrategy().data_247
        assert isinstance(adapter, Oura247Data)
        with session_factory() as session:
            data = adapter.normalize_sleeps([night], uid)
            gate.wait()
            return adapter.save_sleep_data(session, uid, data)

    try:
        with (
            patch("app.services.event_record_service.on_sleep_created") as notice,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(deliver) for _ in range(2)]
            assert [job.result() for job in futures] == [1, 1]
            assert notice.call_count == 1
        with session_factory() as check:
            assert check.query(EventRecord).filter_by(external_id=night["id"]).count() == 1
    finally:
        with session_factory() as cleanup:
            cleanup.query(User).filter_by(id=uid).delete()
            if not had_priority:
                cleanup.query(ProviderPriority).filter_by(provider=ProviderName.OURA).delete()
            cleanup.commit()
