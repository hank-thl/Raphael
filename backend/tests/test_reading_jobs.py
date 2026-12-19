from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import pytest
from pymongo.errors import DuplicateKeyError

from app.core.config import Settings, get_settings
from app.repositories.memories import MemoriesRepository
from app.repositories.reading_jobs import ReadingJobsRepository, pending_reading
from app.services.reading_worker import process_reading_job
from app.services.memory_tree_preview import PROMPT_VERSION, CONTRACT_VERSION
from test_memory_reading import ctx


def test_new_memory_and_supplement_enqueue_reading_in_same_atomic_write():
    collection = Mock(); repo = MemoriesRepository(collection)
    original = {'_id': 'id', 'user_uid': 'owner', 'revision': 1, 'versions': []}
    row = repo.create_once(original)
    assert row['reading_processing']['state'] == 'pending' and row['reading_processing']['revision'] == 1
    assert 'reading_processing' not in original
    assert collection.insert_one.call_args.args[0] == row
    repo.append('owner', 'id', 1, {'created_at': 'now'})
    query, update = collection.find_one_and_update.call_args.args
    assert query['revision'] == 1 and query['user_uid'] == 'owner'
    assert update['$set']['reading_processing']['revision'] == 2
    assert update['$set']['reading_processing']['state'] == 'pending'
    assert update['$push']['versions'] == {'created_at': 'now'}


def test_duplicate_memory_does_not_reset_existing_job():
    collection = Mock(); collection.insert_one.side_effect = DuplicateKeyError('duplicate')
    existing = {'_id': 'id', 'reading_processing': {'state': 'succeeded'}}
    collection.find_one.return_value = existing
    assert MemoriesRepository(collection).create_once({'_id': 'id', 'user_uid': 'owner', 'revision': 1}) == existing
    collection.update_one.assert_not_called()


def test_claim_and_writes_are_owner_revision_prompt_token_and_lease_scoped():
    collection = Mock(); jobs = ReadingJobsRepository(collection); jobs.claim('owner')
    query, update = collection.find_one_and_update.call_args.args
    assert query['user_uid'] == 'owner' and query['reading_processing.state'] == 'pending'
    assert query['$expr']['$eq'] == ['$revision', '$reading_processing.revision']
    assert query['reading_processing.prompt_version'] == PROMPT_VERSION
    assert update['$inc'] == {'reading_processing.attempts': 1}
    row = {'_id': 'id', 'user_uid': 'owner', 'revision': 2, 'reading_processing': {'token': 'secret'}}
    jobs.touch(row)
    query = collection.update_one.call_args.args[0]
    assert query['revision'] == query['reading_processing.revision'] == 2
    assert query['reading_processing.token'] == 'secret' and '$gt' in query['reading_processing.lease_until']
    jobs.finish(row, 'succeeded', reused=False)
    assert collection.update_one.call_args.args[1]['$set']['reading_processing.state'] == 'succeeded'


def test_expiry_and_manual_retry_never_automatically_call_provider():
    collection = Mock(); jobs = ReadingJobsRepository(collection); jobs.expire('owner', 'id')
    query, update = collection.update_many.call_args.args
    assert query['_id'] == 'id' and query['user_uid'] == 'owner'
    assert update['$set']['reading_processing.state'] == 'failed'
    row = {'_id': 'id', 'revision': 2, 'versions': [], 'reading_processing': {'state': 'failed', 'attempts': 3}}
    jobs.enqueue('owner', row, retry=True)
    query, update = collection.find_one_and_update.call_args.args
    assert query['reading_processing.state'] == 'failed' and query['reading_processing.revision'] == 2
    assert update['$set']['reading_processing']['attempts'] == 3
    jobs.enqueue('owner', row)
    assert collection.find_one_and_update.call_args.args[0]['reading_processing'] == {'$exists': False}


def test_real_reading_worker_success_and_cache_write_guard(ctx):
    service, reader, provider, memory = ctx
    row = {**deepcopy(memory), 'reading_processing': {'token': 'claim'}}
    jobs = Mock(); jobs.touch.return_value = True
    jobs.running_query.return_value = {'reading_processing.token': 'claim', 'reading_processing.state': 'running'}
    process_reading_job(jobs, service, row)
    assert jobs.finish.call_args.args == (row, 'succeeded')
    assert jobs.finish.call_args.kwargs['reused'] is False
    query = reader.memories.collection.update_one.call_args.args[0]
    assert query['reading_processing.token'] == 'claim'
    assert provider.generate.call_count == 1 and memory['revision'] == 1


@pytest.mark.parametrize('guard', ['stop', 'revoked', 'token_lost', 'deleted', 'new_revision'])
def test_bad_job_never_sends_private_input_to_provider(ctx, guard):
    service, reader, provider, memory = ctx
    row = {**deepcopy(memory), 'reading_processing': {'token': 'claim'}}
    jobs = Mock(); jobs.touch.return_value = guard != 'token_lost'
    if guard == 'deleted': reader.get_eligible.return_value = None
    if guard == 'new_revision': memory['revision'] = 2
    process_reading_job(jobs, service, row, stopped=lambda: guard == 'stop', authorized=lambda: guard != 'revoked')
    provider.generate.assert_not_called(); reader.memories.collection.update_one.assert_not_called()
    assert jobs.finish.call_args.args[1] == 'failed'


@pytest.mark.parametrize('guard', ['revoked', 'token_lost', 'new_revision'])
def test_changes_during_generation_prevent_cache_write(ctx, guard):
    service, reader, provider, memory = ctx
    row = {**deepcopy(memory), 'reading_processing': {'token': 'claim'}}
    jobs = Mock(); jobs.touch.return_value = True
    active = [True]
    def generate(*args):
        if guard == 'revoked': active[0] = False
        elif guard == 'token_lost': jobs.touch.return_value = False
        else: memory['revision'] = 2
        return provider.generate.return_value
    provider.generate.side_effect = generate
    process_reading_job(jobs, service, row, authorized=lambda: active[0])
    assert provider.generate.call_count == 1
    reader.memories.collection.update_one.assert_not_called()
    assert jobs.finish.call_args.args[1] == 'failed'


def test_error_does_not_leak_or_change_analysis_or_embedding(ctx):
    service, reader, provider, memory = ctx
    provider.generate.side_effect = RuntimeError('mongodb://secret-password@host')
    row = {**deepcopy(memory), 'reading_processing': {'token': 'claim'}}
    jobs = Mock(); jobs.touch.return_value = True
    process_reading_job(jobs, service, row)
    assert jobs.finish.call_args.kwargs['error'] == 'reading_failed'
    assert 'secret' not in str(jobs.finish.call_args)
    reader.memories.collection.update_one.assert_not_called()


def test_reading_only_worker_ignores_disabled_user_and_does_not_analyze_or_embed(monkeypatch):
    from app.services import memory_worker
    analysis, reading = Mock(), Mock()
    monkeypatch.setattr(memory_worker, 'MemoryJobsRepository', lambda records: analysis)
    monkeypatch.setattr(memory_worker, 'ReadingJobsRepository', lambda memories: reading)
    monkeypatch.setattr(memory_worker, 'build_pipeline', lambda db, settings: (Mock(), Mock()))
    settings = Settings(admin_uid='owner', ai_allowed_uids=frozenset({'disabled'}), memory_reading_enabled=True)
    access = Mock(); access.find_one.return_value = {'enabled': False}
    worker = memory_worker.MemoryWorker({'records': Mock(), 'memories': Mock(), 'access_users': access, 'knowledge_items': Mock(), 'conversations': Mock()}, settings)
    reading.claim.return_value = {'_id': 'memory', 'user_uid': 'owner'}
    def process(jobs, service, row, stopped, authorized):
        assert row['user_uid'] == 'owner' and authorized()
        worker.stop_event.set()
    monkeypatch.setattr(memory_worker, 'process_reading_job', process)
    worker.run()
    reading.claim.assert_called_once_with('owner'); analysis.claim.assert_not_called()


def test_reading_flag_defaults_off_and_accepts_explicit_enable(monkeypatch):
    monkeypatch.delenv('MEMORY_READING_ENABLED', raising=False); get_settings.cache_clear()
    try:
        assert get_settings().memory_reading_enabled is False
        monkeypatch.setenv('MEMORY_READING_ENABLED', 'true'); get_settings.cache_clear()
        assert get_settings().memory_reading_enabled is True
    finally: get_settings.cache_clear()


def test_current_cache_reuse_completes_job_without_another_model_call(ctx):
    service, reader, provider, memory = ctx
    service.save('owner', [memory])
    memory['reading_tree'] = reader.memories.collection.update_one.call_args.args[1]['$set']['reading_tree']
    row = {**deepcopy(memory), 'reading_processing': {'token': 'claim'}}
    jobs = Mock(); jobs.touch.return_value = True
    process_reading_job(jobs, service, row)
    assert provider.generate.call_count == 1  # Only the earlier manual save.
    assert jobs.finish.call_args.kwargs['reused'] is True


def test_japanese_source_is_sent_unchanged_and_japanese_tree_saved(ctx):
    import json
    service, reader, provider, memory = ctx
    raw = '来年四月ごろ留学のビサを申し込む'
    content = memory['versions'][-1]['content']
    content['text'] = raw; content['evidence']['sources'][0]['quote'] = raw
    reader.capture.records.find.return_value[0]['content'] = raw
    provider.generate.return_value['items'][0]['title'] = '留学ビザの申請'
    provider.generate.return_value['items'][0]['nodes'][0]['text'] = '時期：原文では来年四月ごろ'
    row = {**deepcopy(memory), 'reading_processing': {'token': 'claim'}}
    jobs = Mock(); jobs.touch.return_value = True; jobs.running_query.return_value = {}
    process_reading_job(jobs, service, row)
    payload = json.loads(provider.generate.call_args.args[0])
    assert payload['items'][0]['original_records'][0]['content'] == raw
    saved = reader.memories.collection.update_one.call_args.args[1]['$set']['reading_tree']
    assert saved['tree']['title'] == '留学ビザの申請'
    assert content['text'] == raw
