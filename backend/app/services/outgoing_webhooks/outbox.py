import hashlib
import json
from typing import Any

from app.database import SessionLocal
from app.repositories import webhook_outbox_repository as repository


def persist(event_type: str, payload: dict[str, Any], channels: list[str] | None, idempotency_key: str | None) -> None:
    identity = hashlib.sha256(json.dumps([event_type, idempotency_key, payload], sort_keys=True).encode()).hexdigest()
    with SessionLocal() as db:
        repository.enqueue(db, identity, event_type, payload, channels, idempotency_key)
