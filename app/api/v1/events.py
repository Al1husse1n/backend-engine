from uuid import uuid4

from fastapi import APIRouter, Depends, Header, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.v1.dependencies import get_authenticated_business_id
from app.db import get_db
from app.errors import AppError
from app.models import Event
from app.schemas import EventPayload, EventRequest, EventSuccessResponse
from app.services.events.registry import (
    assert_idempotent_match,
    idempotent_event_id,
    normalize_idempotency_key,
    validate_event_request,
)

router = APIRouter()


def _persistence_error() -> AppError:
    return AppError(
        "PERSISTENCE_ERROR",
        "Failed to save event.",
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


def _event_response(event: Event, message: str) -> EventSuccessResponse:
    return EventSuccessResponse(
        event=EventPayload(
            id=event.id,
            event_type=event.event_type,
            data=dict(event.data),
        ),
        message=message,
    )


@router.post(
    "/events",
    status_code=status.HTTP_201_CREATED,
    response_model=EventSuccessResponse,
)
def create_event(
    payload: EventRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    business_id: str = Depends(get_authenticated_business_id),
) -> EventSuccessResponse:
    payload.business_id = business_id
    cleaned_key = normalize_idempotency_key(idempotency_key)
    handler, clean_business_id, clean_language, normalized = validate_event_request(payload)

    event_id = (
        idempotent_event_id(clean_business_id, cleaned_key)
        if cleaned_key is not None
        else f"event_{uuid4()}"
    )

    if cleaned_key is not None:
        try:
            existing = db.get(Event, event_id)
        except Exception as exc:
            db.rollback()
            raise _persistence_error() from exc
        if existing is not None:
            assert_idempotent_match(
                existing,
                business_id=clean_business_id,
                event_type=handler.event_type,
                language=clean_language,
                data=normalized,
            )
            return _event_response(existing, handler.success_message(existing.data))

    event = Event(
        id=event_id,
        business_id=clean_business_id,
        event_type=handler.event_type,
        language=clean_language,
        data=normalized,
    )
    message = handler.success_message(normalized)
    event_payload = EventPayload(
        id=event.id,
        event_type=event.event_type,
        data=dict(event.data),
    )

    try:
        db.add(event)
        db.flush()
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if cleaned_key is not None:
            try:
                existing = db.get(Event, event_id)
            except Exception as lookup_exc:
                db.rollback()
                raise _persistence_error() from lookup_exc
            if existing is not None:
                assert_idempotent_match(
                    existing,
                    business_id=clean_business_id,
                    event_type=handler.event_type,
                    language=clean_language,
                    data=normalized,
                )
                return _event_response(existing, handler.success_message(existing.data))
        raise _persistence_error() from exc
    except Exception as exc:
        db.rollback()
        raise _persistence_error() from exc

    return EventSuccessResponse(
        event=event_payload,
        message=message,
    )
