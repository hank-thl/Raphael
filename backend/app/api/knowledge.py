"""Explicit AI answer bookmarks; UID and answer text never come from the client."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pymongo.errors import PyMongoError

from app.api.conversations import account, get_conversation_service
from app.core.ai_access import require_ai_user
from app.core.security import require_csrf
from app.db import get_database
from app.repositories.knowledge import KnowledgeRepository
from app.services.knowledge import KnowledgeService

router = APIRouter(prefix='/knowledge', tags=['knowledge'])


def get_knowledge_service(request: Request, conversations=Depends(get_conversation_service)):
    return KnowledgeService(KnowledgeRepository(get_database(request)['knowledge_items']), conversations)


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
