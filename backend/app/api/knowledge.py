"""Explicit AI answer bookmarks; UID and answer text never come from the client."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Query
from pymongo.errors import PyMongoError

from app.api.conversations import account, get_conversation_service
from app.core.ai_access import require_ai_user
from app.core.config import get_settings
from app.repositories.conversations import decode_cursor
from app.core.security import require_csrf
from app.db import get_database
from app.repositories.knowledge import KnowledgeRepository
from app.services.knowledge import KnowledgeService

router = APIRouter(prefix='/knowledge', tags=['knowledge'])


def get_knowledge_service(request: Request, conversations=Depends(get_conversation_service), settings=Depends(get_settings)):
    return KnowledgeService(KnowledgeRepository(get_database(request)['knowledge_items']), conversations,
        embedding_uids=settings.knowledge_user_uids)


def execute(action, uid, request_id):
    try:
        return action(uid, str(request_id))
    except ValueError as exc:
        code = 'source_conflict' if str(exc) == 'source_conflict' else 'source_unavailable'
        raise HTTPException(409 if code == 'source_conflict' else 404, detail={'code': code}) from None
    except PyMongoError:
        raise HTTPException(503, detail={'code': 'storage_unavailable'}) from None


@router.get('/{request_id}')
def status(request_id: UUID, user=Depends(require_ai_user), service=Depends(get_knowledge_service),
    expected: Annotated[str | None, Header(alias='X-Raphael-Account', max_length=128)] = None):
    account(user, expected)
    return execute(service.status, user.uid, request_id)


@router.post('/{request_id}', dependencies=[Depends(require_csrf)])
def save(request_id: UUID, user=Depends(require_ai_user), service=Depends(get_knowledge_service),
    expected: Annotated[str | None, Header(alias='X-Raphael-Account', max_length=128)] = None):
    account(user, expected)
    return execute(service.save, user.uid, request_id)


@router.delete('/{request_id}', dependencies=[Depends(require_csrf)])
def remove(request_id: UUID, user=Depends(require_ai_user), service=Depends(get_knowledge_service),
    expected: Annotated[str | None, Header(alias='X-Raphael-Account', max_length=128)] = None):
    account(user, expected)
    return execute(service.remove, user.uid, request_id)


@router.get('')
def library(user=Depends(require_ai_user), service=Depends(get_knowledge_service),
    limit: Annotated[int, Query(ge=1, le=20)] = 10,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    topic: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    unclassified: bool = False, settings=Depends(get_settings),
    expected: Annotated[str | None, Header(alias='X-Raphael-Account', max_length=128)] = None):
    account(user, expected)
    try:
        boundary = decode_cursor(cursor) if cursor else None
        if topic is not None and unclassified: raise ValueError()
    except ValueError:
        raise HTTPException(400, detail={'code': 'invalid_cursor'}) from None
    return execute(lambda uid, _: service.page(uid, limit, boundary, settings.gemini_model,
        topic=topic, unclassified=unclassified), user.uid, '')


@router.get('/{request_id}/item')
def detail(request_id: UUID, user=Depends(require_ai_user), service=Depends(get_knowledge_service),
    settings=Depends(get_settings),
    expected: Annotated[str | None, Header(alias='X-Raphael-Account', max_length=128)] = None):
    account(user, expected)
    return execute(lambda uid, rid: service.item(uid, rid, settings.gemini_model), user.uid, request_id)


@router.post('/{request_id}/reading', dependencies=[Depends(require_csrf)])
def reading(request_id: UUID, user=Depends(require_ai_user), service=Depends(get_knowledge_service),
    settings=Depends(get_settings),
    expected: Annotated[str | None, Header(alias='X-Raphael-Account', max_length=128)] = None):
    account(user, expected)
    return execute(lambda uid, rid: service.request_reading(uid, rid, settings.gemini_model), user.uid, request_id)


@router.get('/sources/{knowledge_id}/{passage_index}')
def reference(knowledge_id: str, passage_index: int, user=Depends(require_ai_user),
    service=Depends(get_knowledge_service),
    expected: Annotated[str | None, Header(alias='X-Raphael-Account', max_length=128)] = None):
    import re
    account(user, expected)
    if not re.fullmatch('[a-f0-9]{64}', knowledge_id) or not 0 <= passage_index <= 9:
        raise HTTPException(404, detail={'code': 'source_unavailable'})
    return execute(lambda uid, _: service.reference(uid, knowledge_id, passage_index), user.uid, '')
