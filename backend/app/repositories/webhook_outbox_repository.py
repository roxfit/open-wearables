from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.webhook_outbox import WebhookOutbox


def enqueue(
    db: Session,
    identity: str,
    event_type: str,
    payload: dict[str, Any],
    channels: list[str] | None,
    idempotency_key: str | None,
) -> None:
    db.execute(
        insert(WebhookOutbox)
        .values(
            id=identity,
            user_id=UUID(payload["data"]["user_id"]),
            event_type=event_type,
            payload=payload,
            channels=channels,
            idempotency_key=idempotency_key,
            attempts=0,
            next_attempt_at=datetime.now(timezone.utc),
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    db.commit()


def claim(db: Session) -> WebhookOutbox | None:
    return db.scalar(
        select(WebhookOutbox)
        .where(
            WebhookOutbox.next_attempt_at <= datetime.now(timezone.utc),
        )
        .order_by(WebhookOutbox.next_attempt_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    )


def finish(db: Session, row: WebhookOutbox, error: Exception | None = None) -> None:
    if error is None:
        db.delete(row)
    else:
        row.attempts += 1
        row.last_error = type(error).__name__
        row.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=min(3600, 5 * 2 ** min(row.attempts, 10)))
    db.commit()
