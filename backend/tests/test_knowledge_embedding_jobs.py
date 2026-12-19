from copy import deepcopy
import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.repositories.knowledge_embedding_jobs import KnowledgeEmbeddingJobs
from app.services.embeddings import EmbeddingError, PROFILE
from app.services.knowledge_embedding_worker import process_knowledge_embedding_job
from test_knowledge_embeddings import ctx
from test_knowledge import fixture


def context():
    values = ctx()
    collection, _, _, _, _, _, _, service = values
    row = deepcopy(next(iter(collection.rows.values())))
    row['embedding_processing'] = {'state': 'running', 'token': 'token', 'attempts': 1}
    jobs = Mock(); jobs.touch.return_value = True
    return values, row, jobs, service


def test_new_save_only_enqueues_allowlisted_admin_and_cancellation_blocks_old_job():
    collection, _, _, knowledge = fixture()
    rid = str(uuid4()); knowledge.save('alice', rid)
    assert 'embedding_processing' not in next(iter(collection.rows.values()))
    knowledge.embedding_uids = frozenset({'alice'})
    knowledge.save('alice', rid)
    row = next(iter(collection.rows.values()))
    assert row['embedding_processing']['state'] == 'pending'
    row['embedding_processing'].update(state='running', token='old', attempts=1)
    knowledge.save('alice', rid)
    assert next(iter(collection.rows.values()))['embedding_processing']['token'] == 'old'
    knowledge.remove('alice', rid)
    assert next(iter(collection.rows.values()))['embedding_processing'] == {'state': 'cancelled'}
    knowledge.save('alice', rid)
    assert next(iter(collection.rows.values()))['embedding_processing']['state'] == 'pending'
    assert 'token' not in next(iter(collection.rows.values()))['embedding_processing']


def test_worker_generates_once_then_reuses_original_paragraphs():
    values, row, jobs, service = context(); provider = values[-2]
    process_knowledge_embedding_job(jobs, service, row)
    assert provider.document.call_count == 2
    assert jobs.finish.call_args.kwargs['result']['generated_count'] == 2
    process_knowledge_embedding_job(jobs, service, row)
    assert provider.document.call_count == 2
    assert jobs.finish.call_args.kwargs['result']['reused_count'] == 2
    provider.query.assert_not_called()


@pytest.mark.parametrize('guard', ['stop', 'revoked', 'token', 'source', 'fingerprint'])
def test_guard_before_provider_no_paid_call(guard):
    values, row, jobs, service = context()
    collection, conversations, _, rid, knowledge, cache, provider, _ = values
    if guard == 'token': jobs.touch.return_value = False
    if guard == 'source': knowledge.remove('alice', rid)
    if guard == 'fingerprint': row['source_fingerprint'] = 'f'*64
    process_knowledge_embedding_job(jobs, service, row,
        stopped=lambda: guard == 'stop', authorized=lambda: guard != 'revoked')
    provider.document.assert_not_called(); assert not cache.rows
    assert 'error' in jobs.finish.call_args.kwargs


def test_cancel_restore_during_call_old_token_cannot_insert_vector():
    values, row, jobs, service = context()
    _, _, _, rid, knowledge, cache, provider, _ = values
    original = provider.document.side_effect
    def document(text):
        result = original(text)
        knowledge.remove('alice', rid); knowledge.save('alice', rid)
        jobs.touch.return_value = False
        return result
    provider.document.side_effect = document
    process_knowledge_embedding_job(jobs, service, row)
    provider.document.assert_called_once(); assert not cache.rows
    assert 'result' not in jobs.finish.call_args.kwargs


@pytest.mark.parametrize('reason', ['network_error', 'rate_limited', 'read_timeout'])
def test_provider_failure_never_retries(reason):
    values, row, jobs, service = context(); provider = values[-2]
    provider.document.side_effect = EmbeddingError(reason)
    process_knowledge_embedding_job(jobs, service, row)
    provider.document.assert_called_once()
    assert jobs.finish.call_args.kwargs == {'error': reason}


def test_oversized_bookmark_stops_before_any_paid_call():
    values, row, jobs, service = context()
    from app.services.answer_provenance import snapshot_fingerprint
    collection, _, source, _, _, _, provider, _ = values
    for passage in source['answer']['passages']: passage['text'] = '知識' * 1000
    saved = next(iter(collection.rows.values()))
    saved['snapshot']['answer'] = deepcopy(source['answer'])
    saved['source_fingerprint'] = snapshot_fingerprint(saved['snapshot'])
    row.update(snapshot=deepcopy(saved['snapshot']), source_fingerprint=saved['source_fingerprint'])
    assert service.plan('alice', row['request_id'])['planned_provider_calls_max'] > 5
    process_knowledge_embedding_job(jobs, service, row)
    provider.document.assert_not_called()
    assert jobs.finish.call_args.kwargs == {'error': 'call_budget_exceeded'}


def test_unknown_private_error_is_not_persisted():
    values, row, jobs, service = context()
    values[-2].document.side_effect = RuntimeError('mongodb://private-password')
    process_knowledge_embedding_job(jobs, service, row)
    assert jobs.finish.call_args.kwargs == {'error': 'embedding_failed'}
    assert 'private' not in str(jobs.finish.call_args)


def test_claim_completion_and_expiration_keep_owner_fingerprint_lease_guards():
    values, row, _, _ = context()
    collection = Mock(); collection.update_one.return_value.matched_count = 0
    jobs = KnowledgeEmbeddingJobs(collection)
    jobs.claim('alice')
    query, update = collection.find_one_and_update.call_args.args
    assert query['user_uid'] == 'alice' and query['deleted_at'] is None
    assert query['embedding_processing.profile'] == PROFILE
    assert query['embedding_processing.state'] == 'pending'
    assert update['$inc']['embedding_processing.attempts'] == 1
    assert jobs.finish(row, result={'chunk_count': 2}) is False
    query = collection.update_one.call_args.args[0]
    assert query['source_fingerprint'] == row['source_fingerprint'] and query['snapshot'] == row['snapshot']
    assert query['embedding_processing.token'] == 'token' and '$gt' in query['embedding_processing.lease_until']
    jobs.expire('alice')
    query, update = collection.update_many.call_args.args
    assert query['user_uid'] == 'alice'
    assert update['$set']['embedding_processing.state'] == 'failed'
    assert update['$set']['embedding_processing.error'] == 'interrupted'


@pytest.mark.parametrize('state', ['pending', 'running', 'failed', 'succeeded'])
def test_no_automatic_retry_of_existing_jobs(state):
    _, row, _, _ = context(); collection = Mock()
    row['embedding_processing']['state'] = state
    jobs = KnowledgeEmbeddingJobs(collection)
    assert jobs.enqueue(row) is None
    if state in {'pending', 'running'}: assert jobs.enqueue(row, retry=True) is None
    else:
        jobs.enqueue(row, retry=True)
        assert collection.find_one_and_update.call_args.args[1]['$set']['embedding_processing']['attempts'] == 1


def test_worker_processes_only_admin_increment_when_other_capture_flags_off(monkeypatch):
    from app.services import memory_worker, knowledge_embedding_worker
    jobs = Mock(); analysis = Mock(); service = Mock()
    monkeypatch.setattr(memory_worker, 'MemoryJobsRepository', lambda *a: analysis)
    monkeypatch.setattr(memory_worker, 'build_pipeline', lambda *a: (Mock(), Mock()))
    monkeypatch.setattr('app.repositories.knowledge_embedding_jobs.KnowledgeEmbeddingJobs', lambda *a: jobs)
    monkeypatch.setattr('app.services.knowledge_embeddings.KnowledgeEmbeddingService', lambda *a: service)
    db = {name: Mock() for name in ('records', 'conversations', 'knowledge_items', 'knowledge_embeddings', 'access_users')}
    db['access_users'].find_one.return_value = {'enabled': True}
    settings = Settings(admin_uid='alice', ai_allowed_uids=frozenset({'bob'}), knowledge_chat_enabled=True)
    worker = memory_worker.MemoryWorker(db, settings)
    jobs.claim.return_value = {'user_uid': 'alice'}
    def process(jobs_arg, service_arg, row, **kwargs):
        assert jobs_arg is jobs and service_arg is service and kwargs['authorized']()
        worker.stop_event.set()
    monkeypatch.setattr(knowledge_embedding_worker, 'process_knowledge_embedding_job', process)
    worker.run()
    jobs.claim.assert_called_once_with('alice'); analysis.claim.assert_not_called()


def test_status_cli_default_is_offline_and_enqueue_needs_explicit_target(monkeypatch, capsys):
    from scripts import knowledge_embedding_jobs as cli
    monkeypatch.setattr(cli, 'DatabaseConnection', lambda *a: pytest.fail('no database'))
    assert cli.main([]) == 0
    assert json.loads(capsys.readouterr().out)['provider_calls'] == 0
    with pytest.raises(SystemExit): cli.main(['--enqueue'])
    with pytest.raises(SystemExit): cli.main(['--run', '--enqueue'])


def test_status_cli_does_not_write_or_expose_private_job_token(monkeypatch, capsys):
    from scripts import knowledge_embedding_jobs as cli
    row = {'_id': 'a'*64, 'request_id': str(uuid4()), 'embedding_processing': {
        'state': 'failed', 'token': 'private-token', 'error': 'private-password'}}
    knowledge, embeddings = Mock(), Mock()
    knowledge.repository.page.return_value = [row]
    embeddings.plan.return_value = {'planned_provider_calls_max': 2}
    connection = Mock(database={})
    monkeypatch.setattr(cli, 'get_settings', lambda: Settings(admin_uid='alice', mongodb_uri='test'))
    monkeypatch.setattr(cli, 'DatabaseConnection', lambda *a: connection)
    monkeypatch.setattr(cli, 'build', lambda *a, **kw: (knowledge, embeddings, None, None))
    assert cli.main(['--run']) == 0
    text = capsys.readouterr().out
    assert 'private' not in text and json.loads(text)['database_written'] is False
    embeddings.save.assert_not_called()
    connection.close.assert_called_once()
