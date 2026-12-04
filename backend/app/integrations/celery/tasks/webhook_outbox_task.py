from celery import shared_task

from app.database import SessionLocal
from app.integrations.celery.tasks.emit_webhook_event_task import deliver_event
from app.repositories import webhook_outbox_repository as repository
from app.services.outgoing_webhooks import svix


@shared_task(name="app.integrations.celery.tasks.webhook_outbox_task.drain_webhook_outbox")
def drain_webhook_outbox() -> int:
    if not svix.is_enabled():
        return 0
    sent = 0
    for _ in range(100):
        with SessionLocal() as db:
            row = repository.claim(db)
            if row is None:
                break
            try:
                result = deliver_event(
                    row.event_type, row.payload, channels=row.channels, idempotency_key=row.idempotency_key
                )
                if result["sent"] == 0:
                    raise RuntimeError("No webhook applications available")
            except Exception as exc:
                repository.finish(db, row, exc)
            else:
                repository.finish(db, row)
                sent += 1
    return sent
