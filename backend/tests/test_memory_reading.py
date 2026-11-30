from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from bson import ObjectId

from app.services.memory_reading import MemoryReadingService
from scripts.backfill_memory_readings import main, plan


@pytest.fixture
def ctx():
    rid = str(ObjectId())
    content = {'text': '原本文字', 'evidence': {'sources': [{'record_id': rid, 'quote': '原話'}]}}
    row = {'_id': 'a' * 64, 'user_uid': 'owner', 'revision': 1, 'lifecycle': 'candidate',
        'versions': [{'revision': 1, 'content': content}]}
    reader = Mock(); reader.get_eligible.return_value = row
    reader.get_eligible_many.side_effect = lambda uid, rows: rows
    reader.capture.records.find.return_value = [{'_id': ObjectId(rid), 'user_uid': 'owner',
        'deleted_at': None, 'content': '完整原話', 'created_at': datetime.now(timezone.utc)}]
    reader.memories.collection.update_one.return_value.matched_count = 1
    provider = Mock(); provider.generate.return_value = {'items': [{'memory_id': row['_id'], 'title': '主題',
        'nodes': [{'node_id': 1, 'parent_id': None, 'text': '內容：原話', 'source_record_ids': [rid]}]}]}
    return MemoryReadingService(reader, provider, 'gemini-test'), reader, provider, row


def test_save_only_derivative_cache_then_reuse_without_paid_call(ctx):
    service, reader, provider, row = ctx
    before = deepcopy(row)
    assert service.save('owner', [row])[0]['state'] == 'saved'
    query, update = reader.memories.collection.update_one.call_args.args
    assert query['user_uid'] == 'owner' and query['_id'] == row['_id']
    assert query['revision'] == 1 and query['versions'] == row['versions']
    assert set(update) == {'$set'} and set(update['$set']) == {'reading_tree'}
    assert row == before and provider.generate.call_count == 1
    row['reading_tree'] = update['$set']['reading_tree']
    assert service.save('owner', [row])[0]['state'] == 'reused'
    assert provider.generate.call_count == 1
    assert reader.memories.collection.update_one.call_count == 1


@pytest.mark.parametrize('field,value', [('revision', 2), ('prompt_version', 'old'), ('model', 'other'),
    ('fingerprint', 'wrong'), ('tree', {'title': 'bad', 'nodes': []})])
def test_changed_revision_prompt_model_or_corrupt_tree_not_reused(ctx, field, value):
    service, reader, _, row = ctx
    service.save('owner', [row])
    row['reading_tree'] = reader.memories.collection.update_one.call_args.args[1]['$set']['reading_tree']
    row['reading_tree'][field] = value
    assert not service.current(row)


def test_changed_source_after_generation_prevents_write(ctx):
    service, reader, provider, row = ctx
    def response(*args):
        reader.get_eligible.return_value = None
        return provider.generate.return_value
    provider.generate.side_effect = response
    with pytest.raises(ValueError, match='sources_changed'):
        service.save('owner', [row])
    reader.memories.collection.update_one.assert_not_called()


def test_cas_conflict_does_not_retry(ctx):
    service, reader, provider, row = ctx
    reader.memories.collection.update_one.return_value.matched_count = 0
    with pytest.raises(ValueError, match='sources_changed'):
        service.save('owner', [row])
    assert provider.generate.call_count == reader.memories.collection.update_one.call_count == 1


@pytest.mark.parametrize('case', ['foreign', 'deleted', 'budget'])
def test_bad_input_stops_before_provider(ctx, case):
    service, reader, provider, row = ctx
    if case == 'foreign': row['user_uid'] = 'other'
    elif case == 'deleted': reader.capture.records.find.return_value = []
    else: reader.capture.records.find.return_value[0]['content'] = '原話' * 20000
    with pytest.raises(ValueError): service.save('owner', [row])
    provider.generate.assert_not_called()
    reader.memories.collection.update_one.assert_not_called()


def test_plan_is_readonly_and_has_stable_cursor(ctx):
    service, reader, provider, row = ctx
    extra = {**row, '_id': 'b' * 64}
    reader.memories.collection.find.return_value.sort.return_value.limit.return_value = [row, extra]
    rows, result = plan(reader, service, 'owner', 1)
    assert rows == [row] and result['next_after_memory_id'] == row['_id']
    assert result['more_memories_outside_batch'] and result['planned_provider_calls_max'] == 1
    provider.generate.assert_not_called()
    reader.memories.collection.update_one.assert_not_called()


def test_offline_default_and_explicit_save_gate(monkeypatch, capsys):
    connection = Mock(); monkeypatch.setattr('scripts.backfill_memory_readings.DatabaseConnection', connection)
    assert main([]) == 0
    connection.assert_not_called()
    with pytest.raises(SystemExit): main(['--save'])
