from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock
from types import SimpleNamespace
from app.core.security import get_current_user
from uuid import uuid4

import pytest
from pymongo.errors import DuplicateKeyError, OperationFailure

from app.api.knowledge import get_knowledge_service
from app.core.config import get_settings
from app.main import app
from app.repositories.knowledge import KnowledgeRepository
from app.repositories.records import utc_now
from app.services.knowledge import KnowledgeService
from test_records import context as record_context, login_as, write_headers


class Collection:
    def __init__(self): self.rows = {}
    def find_one(self, query):
        row = self.rows.get(query['_id'])
        return deepcopy(row) if row and all(row.get(k) == v for k, v in query.items()) else None
    def find_one_and_update(self, query, update, *, upsert=False, **kwargs):
        row = self.find_one(query)
        if row is None:
            if not upsert: return None
            if query['_id'] in self.rows: raise DuplicateKeyError('duplicate')
            row = {**deepcopy(query), **deepcopy(update.get('$setOnInsert', {}))}
        row.update(deepcopy(update['$set']))
        self.rows[row['_id']] = row
        return deepcopy(row)


def fixture():
    collection = Collection()
    conversations = Mock()
    row = {'user_uid': 'alice', 'question': '什麼是習慣？', 'created_at': utc_now(),
        'answer': {'passages': [
            {'text': '一般知識', 'basis': 'general', 'sources': []},
            {'text': '個人觀察', 'basis': 'inferred', 'sources': [{'memory_id': 'a'*64, 'revision': 1}]}],
            'insufficient_information': False}, 'inputs': [], 'processing': {'model': 'gemini-test'}}
    conversations.repository.get.side_effect = lambda uid, rid: deepcopy(row) if uid == row['user_uid'] else None
    conversations.public.side_effect = lambda uid, rows: [{'state': 'succeeded', 'answer': row['answer']}]
    return collection, conversations, row, KnowledgeService(KnowledgeRepository(collection), conversations)


def test_save_preserves_full_answer_basis_citations_and_model_idempotently():
    collection, conversations, row, service = fixture()
    rid = str(uuid4())
    assert service.status('alice', rid) == {'saved': False}
    assert service.save('alice', rid) == {'saved': True}
    assert service.save('alice', rid) == {'saved': True}
    assert len(collection.rows) == 1
    saved = next(iter(collection.rows.values()))
    assert saved['snapshot']['answer'] == row['answer']
    assert saved['snapshot']['processing'] == row['processing']
    assert saved['origin'] == 'ai_answer' and saved['verification'] == 'unverified'
    assert saved['user_uid'] == 'alice'
    conversations.ask.assert_not_called()
    conversations.answerer.generate.assert_not_called()


def test_cancel_is_idempotent_and_restore_reuses_original_snapshot():
    collection, conversations, row, service = fixture()
    rid = str(uuid4())
    service.save('alice', rid)
    before = deepcopy(next(iter(collection.rows.values())))
    assert service.remove('alice', rid) == {'saved': False}
    assert service.remove('alice', rid) == {'saved': False}
    assert not service.status('alice', rid)['saved']
    assert service.save('alice', rid)['saved']
    after = next(iter(collection.rows.values()))
    assert after['created_at'] == before['created_at'] and after['snapshot'] == before['snapshot']
    assert row['answer'] == before['snapshot']['answer']


@pytest.mark.parametrize('state', ['running', 'failed', 'invalid'])
def test_invalid_source_cannot_be_saved_or_reported_saved(state):
    collection, conversations, _, service = fixture()
    conversations.public.side_effect = None
    conversations.public.return_value = [{'state': state, 'answer': None}]
    with pytest.raises(ValueError, match='source_unavailable'): service.save('alice', str(uuid4()))
    assert not collection.rows


def test_cross_owner_cannot_read_save_or_remove_another_bookmark():
    collection, _, _, service = fixture()
    rid = str(uuid4()); service.save('alice', rid)
    assert service.status('bob', rid) == {'saved': False}
    with pytest.raises(ValueError, match='source_unavailable'): service.save('bob', rid)
    assert service.remove('bob', rid) == {'saved': False}
    assert service.status('alice', rid)['saved']


def test_changed_answer_does_not_overwrite_snapshot_or_claim_current_bookmark():
    collection, _, row, service = fixture()
    rid = str(uuid4()); service.save('alice', rid)
    before = deepcopy(collection.rows)
    row['answer']['passages'][0]['text'] = 'new answer'
    assert not service.status('alice', rid)['saved']
    with pytest.raises(ValueError, match='source_conflict'): service.save('alice', rid)
    assert before == collection.rows


def test_source_invalidation_hides_status_but_still_allows_cancellation():
    collection, conversations, _, service = fixture()
    rid = str(uuid4()); service.save('alice', rid)
    conversations.public.side_effect = lambda *args: [{'state': 'invalid', 'answer': None}]
    with pytest.raises(ValueError): service.status('alice', rid)
    assert service.remove('alice', rid) == {'saved': False}
    assert next(iter(collection.rows.values()))['deleted_at'] is not None


def test_duplicate_different_fingerprint_fails_closed_in_repository():
    collection, _, _, service = fixture()
    rid = str(uuid4()); service.save('alice', rid)
    with pytest.raises(ValueError, match='source_conflict'):
        service.repository.save('alice', rid, {}, 'different')


@pytest.fixture
def api(record_context):
    client, records = record_context
    settings = app.dependency_overrides[get_settings]()
    app.dependency_overrides[get_settings] = lambda: replace(settings, admin_uid='user-a')
    service = Mock()
    service.save.return_value = {'saved': True}
    service.status.return_value = {'saved': False}
    service.remove.return_value = {'saved': False}
    app.dependency_overrides[get_knowledge_service] = lambda: service
    return client, records, service


@pytest.mark.parametrize('method', ['GET', 'POST', 'DELETE'])
def test_api_requires_auth_and_ai_permission(api, method):
    client, _, service = api
    rid = str(uuid4())
    assert client.request(method, '/knowledge/'+rid).status_code in {401, 403}
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(uid='user-b')
    login_as(client, 'b')
    assert client.request(method, '/knowledge/'+rid, headers=write_headers(client)).status_code == 403
    assert not service.mock_calls


@pytest.mark.parametrize('method', ['POST', 'DELETE'])
def test_csrf_origin_and_account_enforced(api, method):
    client, _, service = api
    login_as(client); path = '/knowledge/'+str(uuid4())
    assert client.request(method, path).status_code == 403
    headers = write_headers(client)
    assert client.request(method, path, headers={**headers, 'origin': 'https://evil.test'}).status_code == 403
    assert client.request(method, path, headers={**headers, 'X-Raphael-Account': 'bob'}).status_code == 409
    assert not service.mock_calls


def test_api_only_passes_verified_uid_and_request_id_not_client_text(api):
    client, records, service = api
    login_as(client); rid = str(uuid4())
    response = client.post('/knowledge/'+rid, headers=write_headers(client),
        json={'user_uid': 'bob', 'answer': 'forged'})
    assert response.status_code == 200 and response.json() == {'saved': True}
    assert response.headers['cache-control'] == 'no-store'
    service.save.assert_called_once_with('user-a', rid)
    assert not records.rows
    assert client.get('/knowledge/'+rid).json() == {'saved': False}
    service.status.assert_called_once_with('user-a', rid)
    assert client.delete('/knowledge/'+rid, headers=write_headers(client)).status_code == 200


@pytest.mark.parametrize('error,status', [(ValueError('source_unavailable'),404),
    (ValueError('source_conflict'),409), (OperationFailure('secret'),503)])
def test_safe_api_errors(api, error, status):
    client, _, service = api
    login_as(client); service.save.side_effect = error
    response = client.post('/knowledge/'+str(uuid4()), headers=write_headers(client))
    assert response.status_code == status and 'secret' not in response.text


def test_absent_status_uses_only_owner_bookmark_lookup_without_answer_validation():
    _, conversations, _, service = fixture()
    assert service.status('alice', str(uuid4())) == {'saved': False}
    conversations.public.assert_not_called()
    conversations.repository.get.assert_not_called()
