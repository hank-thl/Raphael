"""Offline mixed-answer integration: real provenance, fake provider and Atlas."""
from copy import deepcopy
import hashlib
import json
from unittest.mock import Mock
from uuid import uuid4

from bson import ObjectId
import pytest

from app.core.config import Settings, get_settings
from app.services.answer_provenance import conversation_snapshot, snapshot_fingerprint
from app.services.chat_answer import ChatAnswerService, build_chat_answerer
from app.services.embeddings import EmbeddingResult, EmbeddingError, DIMENSIONS
from app.services.knowledge_embeddings import KnowledgeEmbeddingService
from app.services.memory_answer import MemoryAnswerService, AnswerError
from app.services.mixed_answer import MixedChatAnswerService
from test_answer_provenance import ctx, turn, bookmark, mixed_turn, answer
from test_knowledge_embeddings import Cache


@pytest.fixture
def mixed(monkeypatch):
    turns, bookmarks, source, item, reader, conversations, knowledge = ctx()
    reader.memories.recent.side_effect = lambda uid: iter([])
    knowledge.repository.page = Mock(side_effect=lambda *args: [deepcopy(row)
        for row in bookmarks.rows.values() if row.get('deleted_at') is None])
    provider = Mock()
    vector = (1.0,) + (0.0,) * (DIMENSIONS-1)
    provider.document.side_effect = lambda text: EmbeddingResult(vector, hashlib.sha256(text.encode()).hexdigest(), 'RETRIEVAL_DOCUMENT')
    provider.query.side_effect = lambda text: EmbeddingResult(vector, hashlib.sha256(text.encode()).hexdigest(), 'RETRIEVAL_QUERY')
    cache = Cache()
    embeddings = KnowledgeEmbeddingService(knowledge, cache, provider)
    embeddings.save('alice', source['request_id'])
    provider.reset_mock()
    search = Mock()
    search.search_with_embedding.return_value = {'results': [{'knowledge_id': item['_id'], 'passage_index': 0,
        'source_fingerprint': item['source_fingerprint']}], 'covered_chunk_ids': list(cache.rows),
        'candidate_count': 1, 'candidate_cap_reached': False}
    personal_embeddings, personal_search = Mock(), Mock()
    personal_embeddings.current_many.return_value = {}
    personal_search.search_with_embedding.return_value = {'results': [], 'covered_inputs': [],
        'candidate_count': 0, 'candidate_cap_reached': False}
    model = Mock(model='test-model')
    model.generate.return_value = answer([{'knowledge_id': item['_id'], 'passage_index': 0}], basis='knowledge')
    legacy = ChatAnswerService(reader, model, personal_embeddings, personal_search, Mock(),
        owner='alice', enabled=True, fallback_on_missing=True)
    service = MixedChatAnswerService(legacy, knowledge, embeddings, search, provider, owner='alice')
    monkeypatch.setattr('app.services.mixed_answer.check_index', Mock())
    monkeypatch.setattr('app.services.mixed_answer.check_knowledge_index', Mock())
    return locals()


def add_personal(c):
    record_id = ObjectId()
    content = {'text': '上陶藝課很開心', 'kind': ['event', 'emotion'], 'topics': ['心情'],
        'status': 'occurred', 'time_text': None, 'evidence': {'type': 'explicit', 'sources': [
            {'record_id': str(record_id), 'quote': '上陶藝課很開心'}]}}
    memory = {'_id': 'a'*64, 'user_uid': 'alice', 'lifecycle': 'candidate', 'revision': 1,
        'versions': [{'revision': 1, 'content': content}]}
    from app.repositories.records import utc_now
    c['reader'].memories.recent.side_effect = lambda uid: iter([memory])
    c['reader'].memories.collection.find.return_value = [memory]
    c['reader'].capture.records.find.return_value = [{'_id': record_id, 'created_at': utc_now()}]
    dep = MemoryAnswerService.dependency(memory)
    c['personal_embeddings'].current_many.return_value = {memory['_id']: dep}
    c['personal_search'].search_with_embedding.return_value.update(results=[dep], covered_inputs=[dep], candidate_count=1)
    return memory


def test_two_searches_share_exactly_one_query_and_one_answer(mixed):
    c = mixed; add_personal(c)
    result = c['service'].generate('alice', '我之前收藏什麼？')
    assert result['retrieval']['mode'] == 'atlas'
    assert result['retrieval']['knowledge_coverage_complete'] is True
    c['provider'].query.assert_called_once(); c['provider'].document.assert_not_called()
    c['model'].generate.assert_called_once()
    assert c['search'].search_with_embedding.call_args.args[2] is c['personal_search'].search_with_embedding.call_args.args[2]
    assert c['search'].search_with_embedding.call_args.kwargs['limit'] == 2
    payload = json.loads(c['model'].generate.call_args.args[0])
    assert payload['knowledge'][0]['basis'] == 'general' and len(payload['memories']) == 1
    assert 'user_uid' not in json.dumps(payload) and 'snapshot' not in json.dumps(payload)
    assert result['knowledge_inputs'][0]['source_fingerprint'] == c['item']['source_fingerprint']


def test_missing_personal_vectors_direct_and_knowledge_still_one_query(mixed):
    c = mixed; add_personal(c)
    c['personal_embeddings'].current_many.return_value = {}
    result = c['service'].generate('alice', '問題')
    assert result['retrieval']['mode'] == 'direct'
    c['personal_search'].search_with_embedding.assert_not_called()
    assert len(json.loads(c['model'].generate.call_args.args[0])['memories']) == 1
    c['provider'].query.assert_called_once(); c['model'].generate.assert_called_once()


@pytest.mark.parametrize('change', ['missing_vector', 'not_indexed', 'cap'])
def test_missing_knowledge_coverage_is_explicit_and_never_generates_documents(mixed, change):
    c = mixed
    if change == 'missing_vector': c['cache'].rows.clear()
    if change == 'not_indexed': c['search'].search_with_embedding.return_value['covered_chunk_ids'] = []
    if change == 'cap': c['search'].search_with_embedding.return_value['candidate_cap_reached'] = True
    result = c['service'].generate('alice', '問題')
    assert not result['retrieval']['knowledge_coverage_complete']
    assert json.loads(c['model'].generate.call_args.args[0])['knowledge_coverage_complete'] is False
    c['provider'].document.assert_not_called()


@pytest.mark.parametrize('where', ['query', 'personal', 'knowledge', 'index'])
def test_search_failures_no_retry_or_second_answer(mixed, where, monkeypatch):
    c = mixed
    if where == 'query': c['provider'].query.side_effect = EmbeddingError('network_error')
    elif where == 'personal': c['personal_search'].search_with_embedding.side_effect = EmbeddingError('network_error')
    elif where == 'knowledge': c['search'].search_with_embedding.side_effect = EmbeddingError('network_error')
    else:
        from app.services.knowledge_search import KnowledgeSearchError
        monkeypatch.setattr('app.services.mixed_answer.check_knowledge_index', Mock(side_effect=KnowledgeSearchError('index_not_ready')))
    with pytest.raises(AnswerError, match='retrieval_unavailable'): c['service'].generate('alice', '問題')
    assert c['provider'].query.call_count <= 1
    c['model'].generate.assert_not_called()


@pytest.mark.parametrize('change', ['cancel', 'snapshot', 'original_answer', 'personal'])
def test_change_during_answer_discards_result(mixed, change):
    c = mixed
    if change == 'personal': add_personal(c)
    original = deepcopy(c['model'].generate.return_value)
    def generate(*args, **kwargs):
        if change == 'cancel': c['item']['deleted_at'] = c['item']['created_at']
        elif change == 'snapshot': c['item']['snapshot']['question'] = 'changed'
        elif change == 'original_answer': c['source']['answer']['passages'][0]['text'] = 'changed'
        else: c['reader'].memories.collection.find.return_value = []
        return original
    c['model'].generate.side_effect = generate
    with pytest.raises(AnswerError, match='sources_changed'): c['service'].generate('alice', '問題')
    c['model'].generate.assert_called_once()


@pytest.mark.parametrize('change', ['unknown_id', 'not_supplied', 'personal_without_memory', 'inferred_to_general'])
def test_invalid_citations_and_laundering_rejected(mixed, change):
    c = mixed
    passage = c['model'].generate.return_value['passages'][0]
    if change == 'unknown_id': passage['knowledge_sources'][0]['knowledge_id'] = 'f'*64
    elif change == 'not_supplied': c['search'].search_with_embedding.return_value['results'] = []
    elif change == 'personal_without_memory': passage['basis'] = 'explicit'
    else:
        c['source']['answer']['passages'][0]['basis'] = 'limitation'
        c['source']['answer']['insufficient_information'] = True
        snap = conversation_snapshot(c['source'])
        c['item'].update(snapshot=snap, source_fingerprint=snapshot_fingerprint(snap))
        c['search'].search_with_embedding.return_value['results'][0]['source_fingerprint'] = c['item']['source_fingerprint']
        passage['basis'] = 'general'
    with pytest.raises(AnswerError, match='invalid_answer'): c['service'].generate('alice', '問題')


def test_followup_keeps_cited_paragraph_and_uncited_dependencies_without_retrieval_hit(mixed):
    c = mixed
    previous = mixed_turn(c['item'], basis='knowledge')
    c['turns'].rows.append(previous)
    c['search'].search_with_embedding.return_value['results'] = []
    result = c['service'].generate('alice', '那怎麼做？', [previous])
    payload = json.loads(c['model'].generate.call_args.args[0])
    assert len(payload['knowledge']) == 1 and len(payload['previous_conversation']) == 1
    assert result['knowledge_inputs'] == previous['knowledge_inputs']
    assert 'previous_question' in c['provider'].query.call_args.args[0]


def test_long_query_uses_no_query_call_but_preserves_valid_cited_knowledge(mixed):
    c = mixed; previous = mixed_turn(c['item'], basis='knowledge')
    result = c['service'].generate('alice', '問'*700, [previous])
    assert result['retrieval']['reason'] == 'query_context_limit'
    c['provider'].query.assert_not_called(); c['search'].search_with_embedding.assert_not_called()
    assert len(json.loads(c['model'].generate.call_args.args[0])['knowledge']) == 1


def test_budget_drops_fresh_knowledge_not_personal_evidence(mixed, monkeypatch):
    c = mixed; add_personal(c)
    captured = []
    # First inspect realistic personal payload size, then allow that plus a small
    # margin while a long archive paragraph is too large. No content truncation.
    c['model'].generate.return_value = answer()
    c['model'].generate.side_effect = lambda text, *args, **kwargs: captured.append(json.loads(text)) or answer()
    c['source']['answer']['passages'][0]['text'] = '知識' * 1000
    snap = conversation_snapshot(c['source']); c['item'].update(snapshot=snap, source_fingerprint=snapshot_fingerprint(snap))
    c['search'].search_with_embedding.return_value['results'][0]['source_fingerprint'] = c['item']['source_fingerprint']
    monkeypatch.setattr('app.services.mixed_answer.MAX_INPUT_CHARS', 1500)
    result = c['service'].generate('alice', '問題')
    assert captured[0]['knowledge'] == [] and len(captured[0]['memories']) == 1
    assert result['knowledge_inputs'] == [] and not result['retrieval']['knowledge_coverage_complete']


def test_inherited_over_budget_rejects_before_paid_answer(mixed, monkeypatch):
    c = mixed; previous = mixed_turn(c['item'], basis='knowledge')
    monkeypatch.setattr('app.services.mixed_answer.MAX_INPUT_CHARS', 100)
    with pytest.raises(AnswerError, match='input_limit'): c['service'].generate('alice', '問題', [previous])
    c['model'].generate.assert_not_called()


def test_no_bookmarks_uses_same_personal_data_and_no_knowledge_search(mixed):
    c = mixed; c['bookmarks'].rows.clear(); c['model'].generate.return_value = answer()
    result = c['service'].generate('alice', '一般問題')
    c['search'].search_with_embedding.assert_not_called()
    assert result['knowledge_inputs'] == []
    c['model'].generate.assert_called_once()


def test_other_user_uses_legacy_without_knowledge_access(mixed):
    c = mixed; c['legacy'].generate = Mock(return_value={'legacy': True})
    c['knowledge'].repository.page.reset_mock()
    assert c['service'].generate('bob', '問題') == {'legacy': True}
    c['knowledge'].repository.page.assert_not_called(); c['provider'].query.assert_not_called()


def test_conversation_saves_v3_then_can_bookmark_it_and_invalidate_chain(mixed):
    c = mixed
    c['conversations'].answerer = c['service']
    rid = str(uuid4())
    public = c['conversations'].ask('alice', rid, '我之前收藏什麼？')
    assert public['state'] == 'succeeded'
    saved = c['conversations'].repository.get('alice', rid)
    assert saved['processing']['version'] == 'memory-answer-v3'
    assert saved['processing']['prompt_version'] == 'memory-answer-mixed-v3-zh-v2'
    assert saved['knowledge_inputs'][0]['knowledge_id'] == c['item']['_id']
    assert c['knowledge'].save('alice', rid)['saved']
    # Cancelling the original bookmark invalidates both its dependent answer and
    # the newly bookmarked answer, without depending on vector cleanup timing.
    c['item']['deleted_at'] = c['item']['created_at']
    assert c['conversations'].public('alice', [saved])[0]['answer'] is None
    with pytest.raises(ValueError): c['knowledge'].eligible_item('alice', rid)


def test_unchanged_budget_still_rejects_too_many_personal_memories(mixed):
    c = mixed; memory = add_personal(c)
    c['reader'].memories.recent.side_effect = lambda uid: iter([memory]*51)
    with pytest.raises(AnswerError, match='input_limit'): c['service'].generate('alice', '問題')
    c['provider'].query.assert_not_called(); c['model'].generate.assert_not_called()


def test_uncited_inherited_knowledge_is_tracked_but_not_supplied_as_new_evidence(mixed):
    c = mixed; previous = mixed_turn(c['item'])
    previous['answer'] = answer()  # prior answer didn't cite its original input
    c['search'].search_with_embedding.return_value['results'] = []
    c['model'].generate.return_value = answer()
    result = c['service'].generate('alice', '追問', [previous])
    assert result['knowledge_inputs'] == previous['knowledge_inputs']
    assert result['retrieval']['knowledge_supplied'] == []
    assert json.loads(c['model'].generate.call_args.args[0])['knowledge'] == []


def test_actual_usage_is_captured_without_extra_call(mixed):
    c = mixed; original = c['model'].generate.return_value
    def generate(text, schema, instruction, *, usage_callback):
        usage_callback({'promptTokenCount': 123, 'totalTokenCount': 200})
        return original
    c['model'].generate.side_effect = generate
    result = c['service'].generate('alice', '問題')
    assert result['retrieval']['answer_usage']['promptTokenCount'] == 123
    c['model'].generate.assert_called_once()


@pytest.mark.parametrize('cancel', [False, True])
def test_v3_input_inspection_reads_fresh_sources_without_provider_calls(mixed, monkeypatch, cancel):
    from scripts import inspect_answer_inputs as cli
    c = mixed; c['conversations'].answerer = c['service']
    rid = str(uuid4()); c['conversations'].ask('alice', rid, '收藏診斷')
    c['provider'].reset_mock(); c['model'].reset_mock()
    if cancel: c['item']['deleted_at'] = c['item']['created_at']
    db = {name: Mock() for name in ('conversations', 'records', 'analyses', 'memories')}
    db['knowledge_items'] = c['bookmarks']
    db['conversations'].find_one.side_effect = lambda query, **kw: c['turns'].find_one(query)
    db['memories'].find.return_value = []
    monkeypatch.setattr(cli, 'MemoryVersionsService', lambda *a: c['reader'])
    result = cli.inspect(db, 'alice', question='收藏診斷', request_id=rid)
    if cancel:
        assert result['error'] == 'sources_changed' and result['answer'] is None
        assert '有來源的內容' not in json.dumps(result, ensure_ascii=False)
    else:
        paragraph = result['knowledge_inputs'][0]['passages'][0]
        assert paragraph['supplied_to_model'] and paragraph['cited']
        assert paragraph['text'] == c['source']['answer']['passages'][0]['text']
        assert result['retrieval']['query_calls'] == 1 and result['provider_calls'] == 0
    c['provider'].query.assert_not_called(); c['model'].generate.assert_not_called()


def test_factory_flag_default_off_and_admin_only(monkeypatch):
    reader = Mock(); db = {key: Mock() for key in ('conversations', 'memory_embeddings', 'knowledge_items', 'knowledge_embeddings')}
    assert type(build_chat_answerer(reader, db, Settings())) is MemoryAnswerService
    service = build_chat_answerer(reader, db, Settings(admin_uid='alice', knowledge_chat_enabled=True))
    assert isinstance(service, MixedChatAnswerService) and service.owner == 'alice'
    assert not service.legacy.enabled
    assert Settings(admin_uid='alice', ai_allowed_uids=frozenset({'bob'}), knowledge_chat_enabled=True).knowledge_user_uids == {'alice'}


def test_environment_flag_is_explicit_default_false(monkeypatch):
    monkeypatch.delenv('KNOWLEDGE_CHAT_ENABLED', raising=False); get_settings.cache_clear()
    assert not get_settings().knowledge_chat_enabled
    monkeypatch.setenv('KNOWLEDGE_CHAT_ENABLED', 'true'); get_settings.cache_clear()
    assert get_settings().knowledge_chat_enabled
    get_settings.cache_clear()
