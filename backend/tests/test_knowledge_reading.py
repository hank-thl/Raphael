from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from app.schemas.knowledge_tree import KnowledgeTree, PROMPT_VERSION, CONTRACT_VERSION
from app.repositories.knowledge_jobs import KnowledgeJobs, pending
from app.repositories.records import utc_now
from app.services.knowledge_reading import process_knowledge_job, current_tree
from app.services.gemini import GeminiError
from test_knowledge import fixture, api
from test_records import context as record_context, login_as, write_headers


def tree():
    return {'title': '收藏內容', 'topics': ['學習'], 'nodes': [
        {'node_id': 1, 'parent_id': None, 'text': '概念：一般知識', 'source_passage_indexes': [0]},
        {'node_id': 2, 'parent_id': None, 'text': '觀察：個人解讀', 'source_passage_indexes': [1]}]}


def context():
    collection, conversations, source, service = fixture()
    request_id = str(uuid4()); service.save('alice', request_id)
    row = deepcopy(next(iter(collection.rows.values())))
    row['reading_processing'].update(state='running', token='token')
    jobs = Mock(); jobs.touch.return_value = True
    extractor = Mock(model='gemini-test'); extractor.generate.return_value = tree()
    return collection, conversations, service, row, jobs, extractor


def test_worker_generates_once_and_cites_answer_passages_without_record_ids():
    import json
    _, _, service, row, jobs, extractor = context()
    process_knowledge_job(jobs, service, extractor, row, topics=lambda: ['學習'])
    extractor.generate.assert_called_once()
    payload = json.loads(extractor.generate.call_args.args[0])
    assert payload['answer'] == row['snapshot']['answer'] and payload['existing_topics'] == ['學習']
    output = jobs.finish.call_args.kwargs
    assert output['tree'] == tree() and output['model'] == 'gemini-test'
    assert 'source_record_ids' not in str(output['tree'])


@pytest.mark.parametrize('mutation', ['missing_passage', 'duplicate_refs', 'parent', 'cycle', 'deep', 'empty_topic'])
def test_tree_structure_and_passage_references_rejected(mutation):
    _, _, service, row, jobs, extractor = context()
    value = tree()
    if mutation == 'missing_passage': value['nodes'][0]['source_passage_indexes'] = [8]
    if mutation == 'duplicate_refs': value['nodes'][0]['source_passage_indexes'] = [0, 0]
    if mutation == 'parent': value['nodes'][0]['parent_id'] = 20
    if mutation == 'cycle': value['nodes'][0]['parent_id'] = 1
    if mutation == 'deep':
        value['nodes'] = [{'node_id': n, 'parent_id': n-1 if n > 1 else None,
                          'text': '細節：內容', 'source_passage_indexes': [0]} for n in range(1, 6)]
    if mutation == 'empty_topic': value['topics'] = [' ']
    extractor.generate.return_value = value
    process_knowledge_job(jobs, service, extractor, row)
    assert jobs.finish.call_args.kwargs == {'error': 'invalid_tree'}


@pytest.mark.parametrize('guard', ['stopped', 'revoked', 'lease', 'source'])
def test_guard_before_provider_prevents_paid_call(guard):
    _, conversations, service, row, jobs, extractor = context()
    if guard == 'lease': jobs.touch.return_value = False
    if guard == 'source': conversations.public.side_effect = lambda *args: [{'state': 'invalid', 'answer': None}]
    process_knowledge_job(jobs, service, extractor, row,
        stopped=lambda: guard == 'stopped', authorized=lambda: guard != 'revoked')
    extractor.generate.assert_not_called()
    assert 'tree' not in jobs.finish.call_args.kwargs


@pytest.mark.parametrize('change', ['deleted', 'source_invalid', 'cancelled_and_restored'])
def test_changes_during_generation_prevent_tree_write(change):
    collection, conversations, service, row, jobs, extractor = context()
    def generate(*args):
        if change == 'deleted': service.remove('alice', row['request_id'])
        elif change == 'source_invalid':
            conversations.public.side_effect = lambda *args: [{'state': 'invalid', 'answer': None}]
        else:
            service.remove('alice', row['request_id']); service.save('alice', row['request_id'])
            jobs.touch.return_value = False  # Original token cannot claim a restored pending job.
        return tree()
    extractor.generate.side_effect = generate
    process_knowledge_job(jobs, service, extractor, row)
    assert 'tree' not in jobs.finish.call_args.kwargs
    extractor.generate.assert_called_once()


def test_network_failure_has_no_automatic_retry():
    _, _, service, row, jobs, extractor = context()
    extractor.generate.side_effect = GeminiError('network_error')
    process_knowledge_job(jobs, service, extractor, row)
    extractor.generate.assert_called_once()
    assert jobs.finish.call_args.kwargs == {'error': 'network_error'}


def test_large_input_no_provider_call():
    collection, conversations, service, row, jobs, extractor = context()
    # Supply a deliberately oversized but eligible snapshot to isolate input budget.
    row['snapshot']['answer']['passages'][0]['text'] = 'x' * 18001
    service.eligible_item = Mock(return_value=row)
    process_knowledge_job(jobs, service, extractor, row)
    extractor.generate.assert_not_called()
    assert jobs.finish.call_args.kwargs == {'error': 'input_limit'}


def test_cache_reuse_and_model_prompt_fingerprint_invalidation():
    collection, _, service, row, jobs, extractor = context()
    cached = {'tree': tree(), 'source_fingerprint': row['source_fingerprint'], 'model': 'gemini-test',
        'prompt_version': PROMPT_VERSION, 'contract_version': CONTRACT_VERSION, 'generated_at': utc_now()}
    collection.rows[row['_id']]['reading_tree'] = cached
    process_knowledge_job(jobs, service, extractor, row)
    extractor.generate.assert_not_called()
    assert jobs.finish.call_args.kwargs['tree'] == tree()
    for key in ['model', 'source_fingerprint', 'prompt_version', 'contract_version']:
        bad = deepcopy(row); bad['reading_tree'] = {**cached, key: 'different'}
        assert current_tree(bad, 'gemini-test') is None


def test_jobs_claim_and_finish_are_fingerprint_token_and_lease_guarded():
    _, _, _, row, _, _ = context()
    collection = Mock(); collection.update_one.return_value.matched_count = 1
    jobs = KnowledgeJobs(collection)
    jobs.claim('alice')
    query, update = collection.find_one_and_update.call_args.args
    assert query['user_uid'] == 'alice' and query['deleted_at'] is None
    assert query['reading_processing.state'] == 'pending'
    assert update['$inc']['reading_processing.attempts'] == 1
    assert jobs.finish(row, tree=tree(), model='test')
    query, update = collection.update_one.call_args.args
    assert query['source_fingerprint'] == row['source_fingerprint'] and query['snapshot'] == row['snapshot']
    assert query['reading_processing.token'] == 'token' and query['deleted_at'] is None
    assert '$gt' in query['reading_processing.lease_until']
    assert update['$set']['reading_processing.state'] == 'succeeded'
    jobs.expire('alice')
    assert collection.update_many.call_args.args[1]['$set']['reading_processing.error'] == 'interrupted'


@pytest.mark.parametrize('state', ['pending', 'running'])
def test_enqueue_does_not_reset_live_job(state):
    _, _, _, row, _, _ = context(); row['reading_processing']['state'] = state
    collection = Mock()
    assert KnowledgeJobs(collection).enqueue(row, retry=True) is None
    collection.find_one_and_update.assert_not_called()


def test_legacy_and_failed_jobs_only_enqueue_explicitly():
    _, _, _, row, _, _ = context()
    collection = Mock(); jobs = KnowledgeJobs(collection)
    del row['reading_processing']
    jobs.enqueue(row, retry=True)
    query, update = collection.find_one_and_update.call_args.args
    assert query['reading_processing'] is None and update['$set']['reading_processing']['state'] == 'pending'
    row['reading_processing'] = {'state': 'failed', 'attempts': 2}
    assert jobs.enqueue(row) is None
    jobs.enqueue(row, retry=True)
    assert collection.find_one_and_update.call_args.args[1]['$set']['reading_processing']['attempts'] == 2


def test_detail_revalidates_and_retains_original_basis_and_quotes():
    collection, conversations, service, row, _, _ = context()
    item = service.item('alice', row['request_id'], 'gemini-test')
    assert item['answer'] == row['snapshot']['answer'] and item['reading_state'] == 'pending'
    conversations.public.side_effect = lambda *a: [{'state': 'invalid', 'answer': None}]
    with pytest.raises(ValueError): service.item('alice', row['request_id'], 'gemini-test')


def test_pagination_advances_past_invalid_items_without_exposing_content():
    collection, conversations, service, row, _, _ = context()
    service.repository.page = Mock(return_value=[row, {**row, '_id': 'f'*64}])
    conversations.public.side_effect = lambda *a: [{'state': 'invalid', 'answer': None}]
    page = service.page('alice', 1, None, 'gemini-test')
    assert page['items'] == [] and page['next_cursor']


@pytest.mark.parametrize('path,method', [('/knowledge', 'GET'), ('/knowledge/{id}/item', 'GET'), ('/knowledge/{id}/reading', 'POST')])
def test_new_api_paths_scope_account_and_csrf(api, path, method):
    client, _, service = api; login_as(client)
    rid = str(uuid4()); path = path.format(id=rid)
    service.page.return_value = {'items': [], 'next_cursor': None}
    service.item.return_value = {'question': 'valid'}
    service.request_reading.return_value = {'queued': True}
    if method == 'POST': assert client.post(path).status_code == 403
    response = client.request(method, path, headers=write_headers(client))
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert client.request(method, path, headers={**write_headers(client), 'X-Raphael-Account': 'other'}).status_code == 409


def test_topic_filter_and_unclassified_are_based_on_valid_tree():
    collection, _, service, row, _, _ = context()
    service.repository.page = Mock(return_value=[row])
    assert not service.page('alice', 10, None, 'gemini-test', topic='學習')['items']
    assert service.page('alice', 10, None, 'gemini-test', unclassified=True)['items']
    collection.rows[row['_id']]['reading_tree'] = {'tree': tree(), 'model': 'gemini-test',
        'source_fingerprint': row['source_fingerprint'], 'prompt_version': PROMPT_VERSION,
        'contract_version': CONTRACT_VERSION}
    assert service.page('alice', 10, None, 'gemini-test', topic='學習')['items']
    assert not service.page('alice', 10, None, 'gemini-test', unclassified=True)['items']
    assert not service.page('alice', 10, None, 'gemini-test', topic='旅行')['items']


def test_cancellation_invalidates_token_and_restoration_only_queues_new_job():
    collection, _, service, row, _, _ = context()
    collection.rows[row['_id']]['reading_processing'] = {'state': 'running', 'token': 'old', 'attempts': 1}
    service.remove('alice', row['request_id'])
    assert collection.rows[row['_id']]['reading_processing'] == {'state': 'cancelled'}
    service.save('alice', row['request_id'])
    restored = collection.rows[row['_id']]
    assert restored['reading_processing']['state'] == 'pending'
    assert 'token' not in restored['reading_processing']
