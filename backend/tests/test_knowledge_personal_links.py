"""A correct archive hit must retain access to its original personal evidence."""
from copy import deepcopy
import json
from uuid import uuid4

from bson import ObjectId
import pytest

from app.repositories.records import utc_now
from app.services.answer_provenance import conversation_snapshot, snapshot_fingerprint
from app.services.memory_answer import MemoryAnswerService, AnswerError
from test_answer_provenance import answer, mixed_turn
from test_mixed_answer import mixed, add_personal


def setup_links(c, *, linked_text=None):
    memory = add_personal(c)
    if linked_text is not None: memory['versions'][0]['content']['text'] = linked_text
    records = list(c['reader'].capture.records.find.return_value)
    memories = [memory]
    for ch in 'bcdef':
        row = deepcopy(memory)
        row['_id'] = ch*64
        content = row['versions'][0]['content']
        content.update(text='專案介面測試完成', topics=['專案'])
        record_id = ObjectId()
        content['evidence']['sources'] = [{'record_id': str(record_id), 'quote': '專案介面測試完成'}]
        records.append({'_id': record_id, 'created_at': utc_now()})
        memories.append(row)
    c['reader'].memories.recent.side_effect = lambda uid: iter(memories)
    c['reader'].memories.collection.find.side_effect = lambda query: [row for row in memories
        if row['user_uid'] == query['user_uid'] and row['_id'] in query['_id']['$in']]
    c['reader'].capture.records.find.side_effect = lambda query: [row for row in records if row['_id'] in query['_id']['$in']]
    dependencies = [MemoryAnswerService.dependency(row) for row in memories]
    c['personal_embeddings'].current_many.return_value = {r['memory_id']: r for r in dependencies}
    c['personal_search'].search_with_embedding.return_value.update(
        results=dependencies[1:], covered_inputs=dependencies, candidate_count=6)
    source = c['source']
    source['inputs'] = [dependencies[0]]
    source['answer'] = {'passages': [{'text': '你曾提到陶藝課讓你很開心。', 'basis': 'explicit',
        'sources': [{'memory_id': memory['_id'], 'revision': 1}]}], 'insufficient_information': False}
    refresh_archive(c)
    return memory, memories


def refresh_archive(c):
    snapshot = conversation_snapshot(c['source'])
    c['item'].update(snapshot=snapshot, source_fingerprint=snapshot_fingerprint(snapshot))
    c['search'].search_with_embedding.return_value['results'][0]['source_fingerprint'] = c['item']['source_fingerprint']
    c['embeddings'].save('alice', c['source']['request_id'])
    c['search'].search_with_embedding.return_value['covered_chunk_ids'] = list(c['cache'].rows)
    c['provider'].reset_mock()


def test_five_unrelated_hits_plus_archive_link_supply_original_personal_memory(mixed):
    c = mixed; memory, _ = setup_links(c)
    result = c['service'].generate('alice', '我的情況跟收藏有什麼關係？')
    payload = json.loads(c['model'].generate.call_args.args[0])
    assert len(payload['memories']) == 6
    assert {row['memory_id'] for row in payload['memories']} == {ch*64 for ch in 'abcdef'}
    assert payload['knowledge'][0]['personal_sources'] == [{'memory_id': memory['_id'], 'revision': 1}]
    assert result['retrieval']['linked_memory_ids'] == [memory['_id']]
    assert result['retrieval']['knowledge_memory_links'] == [{
        'knowledge_id': c['item']['_id'], 'passage_index': 0, 'memory_id': memory['_id'], 'revision': 1}]
    assert MemoryAnswerService.dependency(memory) in result['inputs']
    c['provider'].query.assert_called_once(); c['provider'].document.assert_not_called()
    c['model'].generate.assert_called_once()
    assert c['personal_search'].search_with_embedding.call_args.kwargs == {}  # default top five unchanged


def test_model_can_now_directly_cite_recovered_personal_evidence(mixed):
    c = mixed; memory, _ = setup_links(c)
    c['model'].generate.return_value = answer([{'knowledge_id': c['item']['_id'], 'passage_index': 0}],
        basis='explicit', sources=[{'memory_id': memory['_id'], 'revision': 1}])
    result = c['service'].generate('alice', '我說過什麼，跟收藏如何對照？')
    assert result['answer'].passages[0].sources[0].memory_id == memory['_id']


def test_same_link_across_paragraphs_or_existing_personal_hit_is_deduplicated(mixed):
    c = mixed; memory, _ = setup_links(c)
    c['source']['answer']['passages'].append(deepcopy(c['source']['answer']['passages'][0]))
    refresh_archive(c)
    hit = deepcopy(c['search'].search_with_embedding.return_value['results'][0]); hit['passage_index'] = 1
    c['search'].search_with_embedding.return_value['results'].append(hit)
    c['personal_search'].search_with_embedding.return_value['results'][0] = MemoryAnswerService.dependency(memory)
    result = c['service'].generate('alice', '問題')
    ids = result['retrieval']['memory_supplied_ids']
    assert ids.count(memory['_id']) == 1 and result['retrieval']['linked_memory_ids'] == []
    assert len(result['retrieval']['knowledge_memory_links']) == 2


def test_inherited_cited_archive_also_restores_its_direct_personal_sources(mixed):
    c = mixed; memory, _ = setup_links(c)
    previous = mixed_turn(c['item'], basis='knowledge')
    c['search'].search_with_embedding.return_value['results'] = []
    result = c['service'].generate('alice', '那個人紀錄呢？', [previous])
    assert memory['_id'] in result['retrieval']['memory_supplied_ids']
    assert result['retrieval']['linked_memory_ids'] == [memory['_id']]


def test_uncited_inherited_archive_is_not_expanded(mixed):
    c = mixed; memory, _ = setup_links(c)
    previous = mixed_turn(c['item']); previous['answer'] = answer()
    c['search'].search_with_embedding.return_value['results'] = []
    c['model'].generate.return_value = answer()
    result = c['service'].generate('alice', '下一題', [previous])
    assert memory['_id'] not in result['retrieval']['memory_supplied_ids']
    assert result['retrieval']['knowledge_memory_links'] == []
    assert result['knowledge_inputs'] == previous['knowledge_inputs']


@pytest.mark.parametrize('change', ['foreign', 'removed', 'missing_revision', 'changed_content'])
def test_invalid_original_personal_source_cannot_be_promoted(mixed, change):
    c = mixed; memory, memories = setup_links(c)
    if change == 'foreign': memory['user_uid'] = 'bob'
    elif change == 'removed': memories.remove(memory)
    elif change == 'missing_revision': memory['versions'][0]['revision'] = 2
    else: memory['versions'][0]['content']['text'] = 'changed since bookmark'
    with pytest.raises(AnswerError): c['service'].generate('alice', '問題')
    c['model'].generate.assert_not_called()


def test_personal_source_removed_after_model_call_invalidates_result(mixed):
    c = mixed; memory, memories = setup_links(c)
    original = c['model'].generate.return_value
    def generate(*args, **kwargs):
        memories.remove(memory)
        return original
    c['model'].generate.side_effect = generate
    with pytest.raises(AnswerError, match='sources_changed'): c['service'].generate('alice', '問題')
    c['model'].generate.assert_called_once()


def test_fresh_archive_over_link_budget_is_dropped_without_losing_original_hits(mixed, monkeypatch):
    c = mixed; memory, _ = setup_links(c)
    monkeypatch.setattr('app.services.mixed_answer.MAX_LINKED_MEMORIES', 0)
    c['model'].generate.return_value = answer()
    result = c['service'].generate('alice', '問題')
    payload = json.loads(c['model'].generate.call_args.args[0])
    assert len(payload['memories']) == 5 and payload['knowledge'] == []
    assert result['retrieval']['knowledge_memory_links'] == []
    assert result['retrieval']['linked_memory_ids'] == [] and result['knowledge_inputs'] == []
    assert not result['retrieval']['knowledge_coverage_complete']


def test_fresh_archive_and_its_large_link_are_dropped_together_on_character_limit(mixed, monkeypatch):
    c = mixed; memory, _ = setup_links(c, linked_text='長篇個人紀錄'*1000)
    monkeypatch.setattr('app.services.mixed_answer.MAX_INPUT_CHARS', 6000)
    c['model'].generate.return_value = answer()
    result = c['service'].generate('alice', '問題')
    payload = json.loads(c['model'].generate.call_args.args[0])
    assert len(payload['memories']) == 5 and payload['knowledge'] == []
    assert memory['_id'] not in result['retrieval']['memory_supplied_ids']
    assert result['retrieval']['knowledge_memory_links'] == []
    c['model'].generate.assert_called_once()


def test_required_followup_archive_over_link_budget_fails_before_paid_answer(mixed, monkeypatch):
    c = mixed; setup_links(c)
    previous = mixed_turn(c['item'], basis='knowledge')
    c['search'].search_with_embedding.return_value['results'] = []
    monkeypatch.setattr('app.services.mixed_answer.MAX_LINKED_MEMORIES', 0)
    with pytest.raises(AnswerError, match='input_limit'): c['service'].generate('alice', '追問', [previous])
    c['model'].generate.assert_not_called()


def test_inferred_memory_remains_inferred_even_if_ai_archive_paraphrases_it(mixed):
    c = mixed; memory, _ = setup_links(c)
    memory['versions'][0]['content']['evidence']['type'] = 'inferred'
    c['source']['inputs'] = [MemoryAnswerService.dependency(memory)]
    c['source']['answer']['passages'][0]['basis'] = 'inferred'
    refresh_archive(c)
    c['personal_embeddings'].current_many.return_value[memory['_id']] = MemoryAnswerService.dependency(memory)
    c['personal_search'].search_with_embedding.return_value['covered_inputs'][0] = MemoryAnswerService.dependency(memory)
    c['model'].generate.return_value = answer(basis='explicit', sources=[{'memory_id': memory['_id'], 'revision': 1}])
    with pytest.raises(AnswerError, match='invalid_answer'): c['service'].generate('alice', '問題')


def test_exact_executed_query_and_links_survive_readonly_diagnostics(mixed, monkeypatch):
    from scripts import inspect_answer_inputs as cli
    from unittest.mock import Mock
    c = mixed; setup_links(c)
    c['conversations'].answerer = c['service']
    rid = str(uuid4()); c['conversations'].ask('alice', rid, '原始問題')
    exact_query = c['provider'].query.call_args.args[0]
    c['provider'].reset_mock(); c['model'].reset_mock()
    db = {name: Mock() for name in ('conversations', 'records', 'analyses', 'memories')}
    db['knowledge_items'] = c['bookmarks']
    db['conversations'].find_one.side_effect = lambda query, **kw: c['turns'].find_one(query)
    db['memories'].find.side_effect = c['reader'].memories.collection.find.side_effect
    # The diagnostic additionally checks literal raw quotations.
    def raw_records(query):
        return [{'user_uid': 'alice', 'content': '上陶藝課很開心 專案介面測試完成', **row}
                for row in c['reader'].capture.records.find.side_effect(query)]
    db['records'].find.side_effect = raw_records
    monkeypatch.setattr(cli, 'MemoryVersionsService', lambda *a: c['reader'])
    result = cli.inspect(db, 'alice', question='原始問題', request_id=rid)
    assert result['retrieval']['query_text'] == exact_query
    assert result['retrieval']['knowledge_memory_links'][0]['memory_id'] == 'a'*64
    assert next(r for r in result['memory_inputs'] if r['memory_id'] == 'a'*64)['supplied_to_model']
    assert result['processing']['prompt_version'] == 'memory-answer-mixed-v3-zh-v2'
    c['provider'].query.assert_not_called(); c['model'].generate.assert_not_called()
