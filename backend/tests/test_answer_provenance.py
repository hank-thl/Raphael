from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from bson import ObjectId
from app.schemas.answer_v3 import VERSION, MixedAnswer
from app.services.answer_provenance import conversation_snapshot, snapshot_fingerprint, parse_answer, record_fingerprint
from app.services.source_graph import SourceGraph
from app.services.conversations import ConversationService
from app.services.knowledge import KnowledgeService
from app.services.memory_capture import digest
from app.repositories.records import utc_now
from app.repositories.conversations import ConversationsRepository, identifier as turn_id
from app.repositories.knowledge import KnowledgeRepository, identifier as kid
from test_conversations import Collection as TurnsCollection
from test_knowledge import Collection as BookmarksCollection
from app.services.retrieval_context import mixed_retrieval_context, retrieval_context


def answer(refs=(), *, basis='general', sources=()):
    return {'passages': [{'text': '有來源的內容', 'basis': basis, 'sources': list(sources),
        'knowledge_sources': list(refs)}], 'insufficient_information': False}


def turn(uid='alice', *, mixed=False):
    rid = str(uuid4())
    content = answer()
    if not mixed: del content['passages'][0]['knowledge_sources']
    return {'_id': turn_id(uid, rid), 'request_id': rid, 'user_uid': uid, 'question': '問題',
        'answer': content, 'state': 'succeeded', 'inputs': [], 'created_at': utc_now(), 'updated_at': utc_now(),
        'processing': {'version': VERSION if mixed else 'memory-answer-v2', 'model': 'test'}}


def ctx():
    turns, bookmarks = TurnsCollection(), BookmarksCollection()
    source = turn(); turns.rows.append(source)
    snap = conversation_snapshot(source)
    item = {'_id': kid('alice', source['request_id']), 'user_uid': 'alice', 'request_id': source['request_id'],
        'snapshot': snap, 'source_fingerprint': snapshot_fingerprint(snap), 'deleted_at': None, 'created_at': utc_now()}
    bookmarks.rows[item['_id']] = item
    reader = Mock(); reader.memories.collection.find.return_value = []
    reader.get_eligible_many.side_effect = lambda uid, rows: rows
    reader.capture.records.find.return_value = []
    reader.capture.records.find_one.return_value = None
    conversation = ConversationService(ConversationsRepository(turns), Mock(reader=reader, answer_version=VERSION), KnowledgeRepository(bookmarks))
    knowledge = KnowledgeService(KnowledgeRepository(bookmarks), conversation)
    return turns, bookmarks, source, item, reader, conversation, knowledge


def mixed_turn(item, *, basis='general', indexes=None):
    row = turn(mixed=True)
    row['answer'] = answer([{'knowledge_id': item['_id'], 'passage_index': 0}], basis=basis)
    row['knowledge_inputs'] = [{'knowledge_id': item['_id'], 'source_fingerprint': item['source_fingerprint'],
        'passage_indexes': [0] if indexes is None else indexes}]
    return row


def bookmark(turn_row, bookmarks):
    snap = conversation_snapshot(turn_row)
    row = {'_id': kid('alice', turn_row['request_id']), 'user_uid': 'alice', 'request_id': turn_row['request_id'],
        'source_fingerprint': snapshot_fingerprint(snap), 'snapshot': snap, 'deleted_at': None, 'created_at': utc_now()}
    bookmarks.rows[row['_id']] = row
    return row


def test_v2_fingerprint_and_parsing_unchanged():
    _, _, source, item, _, _, knowledge = ctx()
    expected = {key: source.get(key) for key in ('question','answer','processing','created_at','inputs','record_inputs','source_record_id')}
    assert conversation_snapshot(source) == expected
    assert knowledge.source('alice', source['request_id'])[1] == item['source_fingerprint']
    assert 'knowledge_sources' not in parse_answer(source['answer'], source['processing']).model_dump()['passages'][0]


def test_v3_general_can_cite_knowledge_and_history_retains_kind():
    turns, _, _, item, _, conversations, _ = ctx()
    row = mixed_turn(item); turns.rows.append(row)
    assert conversations.public('alice', [row])[0]['answer']['passages'][0]['knowledge_sources'][0]['knowledge_id'] == item['_id']
    assert row['knowledge_inputs'][0]['source_fingerprint'] == item['source_fingerprint']


@pytest.mark.parametrize('change', ['cancel', 'answer', 'foreign', 'snapshot', 'fingerprint', 'missing', 'unknown_passage', 'not_supplied'])
def test_invalid_or_unsupplied_knowledge_hidden_in_history(change):
    turns, bookmarks, source, item, _, conversations, _ = ctx()
    row = mixed_turn(item); turns.rows.append(row)
    if change == 'cancel': item['deleted_at'] = utc_now()
    if change == 'answer': source['answer']['passages'][0]['text'] = 'changed'
    if change == 'foreign': item['user_uid'] = 'bob'
    if change == 'snapshot': item['snapshot']['question'] = 'tampered'
    if change == 'fingerprint': row['knowledge_inputs'][0]['source_fingerprint'] = 'f'*64
    if change == 'missing': bookmarks.rows.clear()
    if change == 'unknown_passage': row['answer']['passages'][0]['knowledge_sources'][0]['passage_index'] = 9
    if change == 'not_supplied': row['knowledge_inputs'] = []
    public = conversations.public('alice', [row])[0]
    assert public['state'] == 'invalid' and public['answer'] is None


def test_cancelled_original_personal_source_invalidates_entire_chain():
    turns, _, source, item, reader, conversations, _ = ctx()
    record = {'_id': ObjectId(), 'user_uid': 'alice', 'deleted_at': None, 'content': '原文', 'created_at': utc_now()}
    source['source_record_id'] = str(record['_id'])
    source['record_inputs'] = [{'record_id': str(record['_id']), 'fingerprint': record_fingerprint(record)}]
    item['snapshot'] = conversation_snapshot(source); item['source_fingerprint'] = snapshot_fingerprint(item['snapshot'])
    row = mixed_turn(item); turns.rows.append(row)
    reader.capture.records.find_one.return_value = record
    assert conversations.public('alice', [row])[0]['state'] == 'succeeded'
    reader.capture.records.find_one.return_value = None
    assert conversations.public('alice', [row])[0]['state'] == 'invalid'


def test_cycle_detected_without_unbounded_service_recursion():
    _, _, source, item, _, conversations, _ = ctx()
    source.update(answer=answer([{'knowledge_id': item['_id'], 'passage_index': 0}]),
        knowledge_inputs=[{'knowledge_id': item['_id'], 'source_fingerprint': item['source_fingerprint'], 'passage_indexes': [0]}])
    source['processing']['version'] = VERSION
    with pytest.raises(ValueError, match='source_cycle'): conversations.source_graph().knowledge('alice', item['_id'])


def test_deep_chain_and_node_budget_fail_closed():
    turns, bookmarks, _, item, _, conversations, _ = ctx()
    for _ in range(4):
        row = mixed_turn(item); turns.rows.append(row); item = bookmark(row, bookmarks)
    with pytest.raises(ValueError, match='source_depth_limit'): conversations.source_graph().knowledge('alice', item['_id'])
    simple = mixed_turn(next(iter(bookmarks.rows.values())))
    with pytest.raises(ValueError, match='source_node_limit'): conversations.source_graph(max_nodes=2).conversation('alice', simple)


def test_memoization_does_not_bypass_depth_limit_for_shared_nodes():
    turns, bookmarks, _, first, _, conversations, _ = ctx()
    row = mixed_turn(first); turns.rows.append(row); second = bookmark(row, bookmarks)
    root = mixed_turn(first)
    root['knowledge_inputs'].append({'knowledge_id': second['_id'], 'source_fingerprint': second['source_fingerprint'], 'passage_indexes': [0]})
    with pytest.raises(ValueError, match='source_depth_limit'):
        conversations.source_graph(max_depth=4).conversation('alice', root)
    assert conversations.source_graph().conversation('alice', root)['answer']


@pytest.mark.parametrize('basis', ['explicit', 'contextual', 'inferred'])
def test_archive_alone_cannot_prove_personal_claim(basis):
    _, _, _, item, _, conversations, _ = ctx()
    row = mixed_turn(item, basis=basis)
    with pytest.raises(ValueError): conversations.source_graph().conversation('alice', row)


def test_archived_ai_interpretation_can_be_quoted_as_archive_not_general_fact():
    _, _, _, item, _, _, _ = ctx()
    view = {**item, 'passage_indexes': [0]}
    view['snapshot']['answer']['passages'][0]['basis'] = 'inferred'
    refs = [{'knowledge_id': item['_id'], 'passage_index': 0}]
    MixedAnswer.model_validate(answer(refs, basis='knowledge')).validate_sources([], [view])
    with pytest.raises(ValueError): MixedAnswer.model_validate(answer(refs, basis='general')).validate_sources([], [view])


def test_v3_bookmark_uses_bounded_shared_validator_and_fingerprint_tracks_dependencies():
    turns, bookmarks, _, first, _, conversations, knowledge = ctx()
    row = mixed_turn(first); turns.rows.append(row)
    knowledge.save('alice', row['request_id'])
    saved = knowledge.eligible_item('alice', row['request_id'])
    assert saved['snapshot']['knowledge_inputs'] == row['knowledge_inputs']
    first['deleted_at'] = utc_now()
    with pytest.raises(ValueError): knowledge.eligible_item('alice', row['request_id'])


def test_reference_endpoint_service_only_returns_verified_original_passage():
    _, _, _, item, _, _, knowledge = ctx()
    source = knowledge.reference('alice', item['_id'], 0)
    assert source['knowledge_id'] == item['_id'] and source['text'] == item['snapshot']['answer']['passages'][0]['text']
    assert 'inputs' not in source and 'source_fingerprint' not in source
    with pytest.raises(ValueError): knowledge.reference('bob', item['_id'], 0)
    with pytest.raises(ValueError): knowledge.reference('alice', item['_id'], 9)


def test_mixed_context_retains_knowledge_dependencies_and_excludes_cancelled_sources():
    turns, _, _, item, _, conversations, _ = ctx()
    row = mixed_turn(item); turns.rows.append(row)
    result = mixed_retrieval_context('alice', '那怎麼做？', [row], [], conversations.source_graph())
    assert result['knowledge_inputs'] == row['knowledge_inputs']
    assert result['knowledge_views'][0]['_id'] == item['_id']
    assert result['previous'][0]['answer']['passages'][0]['knowledge_sources']
    # Old v2 retrieval does not silently consume the new citation type.
    assert retrieval_context('alice', '追問', [row], [])['previous'] == []
    item['deleted_at'] = utc_now()
    assert not mixed_retrieval_context('alice', '追問', [row], [], conversations.source_graph())['previous']


def test_v3_answer_saved_with_server_bound_inputs_and_no_search_activation():
    turns, _, _, item, _, conversations, _ = ctx()
    row = mixed_turn(item)
    conversations.answerer.generate.return_value = {'answer': MixedAnswer.model_validate(row['answer']),
        'inputs': [], 'knowledge_inputs': row['knowledge_inputs'], 'prompt_version': 'offline-contract-test'}
    result = conversations.ask('alice', str(uuid4()), '提問')
    assert result['state'] == 'succeeded' and result['answer']['passages'][0]['knowledge_sources']
    saved = turns.rows[-1]
    assert saved['processing']['version'] == VERSION and saved['knowledge_inputs'] == row['knowledge_inputs']
    conversations.answerer.generate.assert_called_once()


def test_source_change_during_generation_prevents_successful_save():
    turns, _, _, item, _, conversations, _ = ctx()
    row = mixed_turn(item)
    def generate(*args):
        item['deleted_at'] = utc_now()
        return {'answer': MixedAnswer.model_validate(row['answer']), 'inputs': [], 'knowledge_inputs': row['knowledge_inputs'],
            'prompt_version': 'offline-contract-test'}
    conversations.answerer.generate.side_effect = generate
    result = conversations.ask('alice', str(uuid4()), '問題')
    assert result['state'] == 'failed' and result['answer'] is None
    conversations.answerer.generate.assert_called_once()


def test_personal_evidence_and_knowledge_can_coexist_without_relabeling_memory():
    _, _, _, item, _, conversations, _ = ctx()
    memory = {'_id': 'a'*64, 'user_uid': 'alice', 'revision': 1, 'versions': [{
        'revision': 1, 'content': {'evidence': {'type': 'explicit'}}}]}
    value = answer([{'knowledge_id': item['_id'], 'passage_index': 0}], basis='contextual',
        sources=[{'memory_id': memory['_id'], 'revision': 1}])
    MixedAnswer.model_validate(value).validate_sources([memory], [{**item, 'passage_indexes': [0]}])
    memory['versions'][0]['content']['evidence']['type'] = 'inferred'
    with pytest.raises(ValueError): MixedAnswer.model_validate(value).validate_sources([memory], [{**item, 'passage_indexes': [0]}])


def test_invalid_version_and_duplicate_citations_are_rejected():
    _, _, _, item, _, _, _ = ctx()
    refs = [{'knowledge_id': item['_id'], 'passage_index': 0}]*2
    with pytest.raises(ValueError): MixedAnswer.model_validate(answer(refs)).validate_sources([], [{**item, 'passage_indexes': [0]}])
    with pytest.raises(ValueError): parse_answer(answer(), {'version': 'unknown'})
    with pytest.raises(ValueError):
        MixedAnswer.model_validate(answer([{'knowledge_id': item['_id'], 'passage_index': 0, 'user_uid': 'bob'}]))


@pytest.mark.parametrize('malformed', ['raw_id', 'snapshot_date'])
def test_malformed_dependency_fails_closed_without_exposing_internal_errors(malformed):
    turns, _, source, item, _, conversations, _ = ctx()
    root = mixed_turn(item)
    if malformed == 'raw_id':
        source['record_inputs'] = [{'record_id': 'wrong', 'fingerprint': 'f'*64}]
    else: item['snapshot']['created_at'] = 'not-a-date'
    assert conversations.public('alice', [root])[0]['state'] == 'invalid'
