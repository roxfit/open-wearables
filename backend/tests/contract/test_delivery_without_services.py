"""Execute actual delivery functions with infrastructure doubles.

Run directly with Python's unittest runner; no running database/Redis required.
The DB-backed repository tests remain in the ordinary pytest suite.
"""

# Standalone unittest coverage intentionally has no pytest dependency.
# ruff: noqa: PT009, PT027
from __future__ import annotations

import ast
import logging
import types
import unittest
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]


def function(path: str, name: str, namespace: dict) -> object:
    tree = ast.parse((ROOT / path).read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
    node.decorator_list = []
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, node], type_ignores=[]))
    exec(compile(module, path, "exec"), namespace)
    return namespace[name]


class DeliveryContractTest(unittest.TestCase):
    def test_broker_failure_keeps_durable_event(self) -> None:
        calls = []
        persist = Mock(side_effect=lambda *args: calls.append("persist"))
        broker = Mock(side_effect=lambda *args: (calls.append("broker"), (_ for _ in ()).throw(OSError()))[-1])
        dispatch = function(
            "app/services/outgoing_webhooks/events.py",
            "_dispatch",
            {
                "svix_service": types.SimpleNamespace(is_enabled=lambda: True),
                "persist": persist,
                "current_app": types.SimpleNamespace(send_task=broker),
                "logger": logging.getLogger("test"),
            },
        )
        dispatch("sleep.created", {"data": {"user_id": "id"}})
        self.assertEqual(calls, ["persist", "broker"])

    def test_storage_failure_never_claims_enqueue_success(self) -> None:
        broker = Mock()
        dispatch = function(
            "app/services/outgoing_webhooks/events.py",
            "_dispatch",
            {
                "svix_service": types.SimpleNamespace(is_enabled=lambda: True),
                "persist": Mock(side_effect=RuntimeError("database down")),
                "current_app": types.SimpleNamespace(send_task=broker),
                "logger": logging.getLogger("test"),
            },
        )
        with self.assertRaises(RuntimeError):
            dispatch("sleep.created", {"data": {"user_id": "id"}})
        broker.assert_not_called()

    def test_unreachable_svix_returns_failure_for_retry(self) -> None:
        class ConnectError(Exception):
            pass

        send = function(
            "app/services/outgoing_webhooks/svix.py",
            "send",
            {
                "is_enabled": lambda: True,
                "_client": types.SimpleNamespace(
                    message=types.SimpleNamespace(create=Mock(side_effect=ConnectError()))
                ),
                "MessageIn": lambda **kw: kw,
                "httpx": types.SimpleNamespace(ConnectError=ConnectError),
                "HttpError": type("HttpError", (Exception,), {}),
                "logger": logging.getLogger("test"),
            },
        )
        self.assertIsNone(send("sleep.created", "developer", {}))

    def test_outbox_removes_only_successfully_sent_rows(self) -> None:
        row1 = types.SimpleNamespace(event_type="sleep.created", payload={}, channels=[], idempotency_key="one")
        row2 = types.SimpleNamespace(event_type="sleep.created", payload={}, channels=[], idempotency_key="two")
        repository = types.SimpleNamespace(claim=Mock(side_effect=[row1, row2, None]), finish=Mock())
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        deliver = Mock(side_effect=[RuntimeError("Svix down"), {"sent": 1}])
        drain = function(
            "app/integrations/celery/tasks/webhook_outbox_task.py",
            "drain_webhook_outbox",
            {
                "SessionLocal": lambda: session,
                "repository": repository,
                "svix": types.SimpleNamespace(is_enabled=lambda: True),
                "deliver_event": deliver,
            },
        )
        self.assertEqual(drain(), 1)
        self.assertEqual(repository.finish.call_args_list[0].args[:2], (session, row1))
        self.assertIsInstance(repository.finish.call_args_list[0].args[2], RuntimeError)
        self.assertEqual(repository.finish.call_args_list[1].args, (session, row2))


class WorkoutDetailContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.details = types.SimpleNamespace(
            segments=[{"lap": 1}],
            hr_zones=None,
            power_zones=None,
            moving_time_seconds=60,
            average_speed=None,
            distance=None,
            energy_burned=None,
            heart_rate_max=150,
            total_elevation_gain=None,
        )
        self.record = types.SimpleNamespace(
            id="workout",
            data_source_id="source",
            detail=self.details,
            type="running",
            external_id="vendor",
            start_datetime="start",
            end_datetime="end",
            zone_offset=None,
            duration_seconds=None,
        )
        self.source = types.SimpleNamespace(user_id="owner")
        self.service = types.SimpleNamespace(
            crud=types.SimpleNamespace(get_record_with_details=lambda *args: self.record),
            data_source_repo=types.SimpleNamespace(get=lambda *args: self.source),
            _map_source=lambda source: {"provider": "polar"},
            _resolve_avg_hr=lambda *args: {},
        )
        self.get_detail = function(
            "app/services/event_record_service.py",
            "get_workout_detailed",
            {
                "WorkoutDetails": types.SimpleNamespace,
                "WORKOUTS_WITH_PACE": ["running"],
                "WorkoutDetailed": lambda **kwargs: kwargs,
            },
        )

    def test_partial_workout_preserves_details_without_inventing_pace(self) -> None:
        result = self.get_detail(self.service, None, "owner", "workout")
        self.assertIsNone(result["avg_pace_sec_per_km"])
        self.assertEqual(result["segments"], [{"lap": 1}])
        self.assertEqual(result["external_id"], "vendor")
        self.details.distance = 1000
        self.assertIsNone(self.get_detail(self.service, None, "owner", "workout")["avg_pace_sec_per_km"])

    def test_another_users_workout_is_not_returned(self) -> None:
        self.assertIsNone(self.get_detail(self.service, None, "other", "workout"))


if __name__ == "__main__":
    unittest.main()
