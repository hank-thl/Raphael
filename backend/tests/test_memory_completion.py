from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from bson import ObjectId

from app.services.memory_completion import MemoryCompletionService
from app.repositories.reading_jobs import pending_reading, ReadingJobsRepository
from app.repositories.records import RecordsRepository
from app.services.chat import ChatService
from test_memory_reading import ctx


@pytest.fixture
def completion(ctx):
    readings, reader, provider, memory = ctx
    reader.memories.collection.find.return_value = [memory]
    record = {'_id': ObjectId(), 'user_uid': 'owner', 'content': '原話', 'created_at': datetime.now(timezone.utc),
        'deleted_at': None, 'ai_processing': {'state': 'succeeded', 'attempts': 1, 'error': None,
            'routing': [{'memory_id': memory['_id'], 'revision': 1}]}}
    return MemoryCompletionService(reader, 'gemini-test'), record, memory, readings, reader, provider


@pytest.mark.parametrize('state', ['pending', 'running'])
def test_capture_success_waits_for_reading_tree_without_mutating_capture(completion, state):
    service, record, memory, _, reader, provider = completion
    memory['reading_processing'] = {**pending_reading(1), 'state': state}
    before = deepcopy(record)
    result = service.statuses('owner', [record])[str(record['_id'])]
    assert result.state == 'running' and result.error is None
    assert record == before and record['ai_processing']['state'] == 'succeeded'
    reader.memories.collection.update_one.assert_not_called(); provider.generate.assert_not_called()


def test_valid_tree_means_complete_without_waiting_for_embedding(completion):
    service, record, memory, readings, reader, provider = completion
    readings.save('owner', [memory])
    memory['reading_tree'] = reader.memories.collection.update_one.call_args.args[1]['$set']['reading_tree']
    memory['embedding_processing'] = {'state': 'pending'}
    result = service.statuses('owner', [record])[str(record['_id'])]
    assert result.state == 'succeeded'
    assert provider.generate.call_count == 1  # Only the fixture save, not the status read.


@pytest.mark.parametrize('case', ['failed', 'missing', 'finished_without_cache', 'source_deleted', 'foreign'])
def test_tree_failure_or_unavailable_never_reports_capture_as_complete(completion, case):
    service, record, memory, _, reader, provider = completion
    if case == 'failed': memory['reading_processing'] = {**pending_reading(1), 'state': 'failed'}
    elif case == 'finished_without_cache': memory['reading_processing'] = {**pending_reading(1), 'state': 'succeeded'}
    elif case == 'source_deleted': reader.get_eligible_many.side_effect = lambda uid, rows: []
    elif case == 'foreign': memory['user_uid'] = 'other'
    assert service.statuses('owner', [record])[str(record['_id'])].state == 'failed'
    provider.generate.assert_not_called()


def test_all_split_memories_must_be_ready_and_reads_are_batched(completion):
    service, record, memory, _, reader, _ = completion
    second = {**deepcopy(memory), '_id': 'b' * 64, 'reading_processing': pending_reading(1)}
    record['ai_processing']['routing'].append({'memory_id': second['_id'], 'revision': 1})
    reader.memories.collection.find.return_value = [memory, second]
    rows = [{**deepcopy(record), '_id': ObjectId()} for _ in range(20)]
    result = service.statuses('owner', rows)
    assert all(status.state != 'succeeded' for status in result.values())
    reader.memories.collection.find.assert_called_once()
    query = reader.memories.collection.find.call_args.args[0]
    assert query['user_uid'] == 'owner' and set(query['_id']['$in']) == {memory['_id'], second['_id']}


def test_no_memory_output_and_incomplete_capture_do_not_query_readings(completion):
    service, record, _, _, reader, _ = completion
    for state in ['pending', 'running', 'failed', 'not_requested', 'succeeded']:
        row = {**record, 'ai_processing': {'state': state, 'attempts': 1, 'routing': []}}
        assert service.statuses('owner', [row])[str(row['_id'])].state == state
    reader.memories.collection.find.assert_not_called()


def test_foreign_record_is_rejected_before_loading(completion):
    service, record, _, _, reader, _ = completion
    with pytest.raises(ValueError, match='owner_mismatch'):
        service.statuses('other', [record])
    reader.memories.collection.find.assert_not_called()


def test_record_and_chat_history_snapshots_use_same_composite_status(completion):
    service, record, memory, _, reader, _ = completion
    memory['reading_processing'] = pending_reading(1)
    collection = Mock(); collection.find.return_value.sort.return_value.limit.return_value = [record]
    page = RecordsRepository(collection, completion=service).list('owner', 20, None, include_processing=True)
    assert page.items[0].memory_processing.state == 'running'
    repository = Mock(); repository.page.return_value = [{**record, 'kind': 'record'}]
    repository.get.return_value = record
    chat = ChatService(repository, Mock(), completion=service)
    assert chat.page('owner', 20, None, capture=True, ai=False)['items'][0]['record']['memory_processing']['state'] == 'running'
    assert chat.get('owner', 'request', capture=True, ai=False)['record']['memory_processing']['state'] == 'running'


def test_retry_only_enqueues_unavailable_readings(completion, monkeypatch):
    service, record, memory, _, reader, provider = completion
    memory['reading_processing'] = {**pending_reading(1), 'state': 'failed'}
    jobs = Mock()
    def request(uid, row):
        memory['reading_processing'] = pending_reading(1)
        return memory
    jobs.request.side_effect = request
    monkeypatch.setattr('app.services.memory_completion.ReadingJobsRepository', lambda coll: jobs)
    assert service.retry('owner', record).state == 'running'
    assert record['ai_processing']['state'] == 'succeeded'
    jobs.request.assert_called_once_with('owner', memory); provider.generate.assert_not_called()
    with pytest.raises(ValueError, match='reading_not_retryable'):
        service.retry('owner', record)
    assert jobs.request.call_count == 1


def test_explicit_request_is_cas_scoped_and_never_resets_live_jobs(completion):
    _, _, memory, _, _, _ = completion
    collection = Mock(); jobs = ReadingJobsRepository(collection)
    for state in ['pending', 'running']:
        memory['reading_processing'] = {**pending_reading(1), 'state': state}
        assert jobs.request('owner', memory) is None
    collection.find_one_and_update.assert_not_called()
    memory['reading_processing'] = {**pending_reading(1), 'state': 'failed', 'attempts': 2}
    jobs.request('owner', memory)
    query, update = collection.find_one_and_update.call_args.args
    assert query['user_uid'] == 'owner' and query['revision'] == 1
    assert query['reading_processing'] == memory['reading_processing']
    assert update['$set']['reading_processing']['attempts'] == 2


from test_records import context as record_context, login_as, write_headers


def test_status_and_retry_api_wait_for_tree_and_do_not_retry_capture(completion, record_context, monkeypatch):
    from app.api.memory import get_memory_jobs, get_completion
    from app.main import app
    from test_memory_jobs import enable_owner
    client, _ = record_context; enable_owner()
    service, record, memory, _, reader, provider = completion
    record['user_uid'] = memory['user_uid'] = 'user-a'
    memory['reading_processing'] = pending_reading(1)
    capture = Mock(); capture.get.return_value = record
    app.dependency_overrides[get_memory_jobs] = lambda: capture
    app.dependency_overrides[get_completion] = lambda: service
    login_as(client)
    url = f"/records/{record['_id']}/memory"
    assert client.get(url).json()['state'] == 'running'
    memory['reading_processing']['state'] = 'failed'
    assert client.get(url).json()['state'] == 'failed'
    reading_jobs = Mock()
    def request(uid, row):
        memory['reading_processing'] = pending_reading(1)
        return memory
    reading_jobs.request.side_effect = request
    monkeypatch.setattr('app.services.memory_completion.ReadingJobsRepository', lambda coll: reading_jobs)
    response = client.post(url + '/retry', headers=write_headers(client))
    assert response.status_code == 202 and response.json()['state'] == 'running'
    capture.retry.assert_not_called(); provider.generate.assert_not_called()
    assert record['ai_processing']['state'] == 'succeeded'
    again = client.post(url + '/retry', headers=write_headers(client))
    assert again.status_code == 409 and reading_jobs.request.call_count == 1
