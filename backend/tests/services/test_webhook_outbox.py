from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy.orm import Session

from app.models.webhook_outbox import WebhookOutbox
from app.repositories import webhook_outbox_repository as repository
from tests.factories import UserFactory


def test_replay_deduplicates_pending_events(db: Session) -> None:
    user = UserFactory()
    db.flush()
    payload = {"data": {"user_id": str(user.id)}}
    identity = str(uuid4())
    repository.enqueue(db, identity, "sleep.created", payload, [], "sleep.one")
    repository.enqueue(db, identity, "sleep.created", payload, [], "sleep.one")
    assert db.query(WebhookOutbox).filter_by(id=identity).count() == 1


def test_failed_delivery_is_retained_and_success_is_deleted(db: Session) -> None:
    user = UserFactory()
    db.flush()
    identity = str(uuid4())
    repository.enqueue(db, identity, "sleep.created", {"data": {"user_id": str(user.id)}}, [], "sleep.two")
    row = db.get(WebhookOutbox, identity)
    assert row is not None
    repository.finish(db, row, RuntimeError("delivery failed"))
    assert row.attempts == 1
    assert row.next_attempt_at > datetime.now(timezone.utc)
    repository.finish(db, row)
    assert db.get(WebhookOutbox, identity) is None
