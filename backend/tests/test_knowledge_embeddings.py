"""Synthetic source, vector and Atlas results; never real Gemini/Atlas."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from app.repositories.knowledge import identifier
from app.repositories.knowledge_embeddings import KnowledgeEmbeddingsRepository
from app.repositories.records import utc_now
from app.services.embeddings import DIMENSIONS, EmbeddingResult, EmbeddingError, MAX_INPUT_BYTES, PROFILE
from app.services.knowledge_embeddings import KnowledgeEmbeddingService, KnowledgeEmbeddingError, split_passage, SPLIT_VERSION
from app.services.knowledge_search import KnowledgeSearchService, KnowledgeSearchError, search_pipeline, check_index, INDEX_FILE
from app.services.memory_capture import digest
from test_knowledge import fixture

VECTOR = [1.0] + [0.0] * (DIMENSIONS-1)


class Cache:
    def __init__(self): self.rows = {}; self.writes = 0
    def get_many(self, uid, ids):
        return [deepcopy(row) for key, row in self.rows.items() if key in ids and row['user_uid'] == uid]
    def create_once(self, doc):
        self.writes += 1
        return deepcopy(self.rows.setdefault(doc['_id'], deepcopy(doc)))


def ctx():
    collection, conversations, source, knowledge = fixture()
    rid = str(uuid4()); knowledge.save('alice', rid)
    cache = Cache(); provider = Mock()
    provider.document.side_effect = lambda text: EmbeddingResult(tuple(VECTOR), hashlib.sha256(text.encode()).hexdigest(), 'RETRIEVAL_DOCUMENT')
    provider.query.side_effect = lambda text: EmbeddingResult(tuple(VECTOR), hashlib.sha256(text.encode()).hexdigest(), 'RETRIEVAL_QUERY')
    return collection, conversations, source, rid, knowledge, cache, provider, KnowledgeEmbeddingService(knowledge, cache, provider)


@pytest.mark.parametrize('text', ['漢字'*1400, '日本語。'*800, 'ภาษาไทย '*500, '🙂'*1200, 'a. b? c! '*500, 'x'*4000])
def test_utf8_split_is_lossless_and_bounded(text):
    chunks = list(split_passage(text))
    assert ''.join(chunk for _, _, chunk in chunks) == text
    for start, end, chunk in chunks:
        assert text[start:end] == chunk and len(chunk.encode()) <= MAX_INPUT_BYTES


def test_chunking_omits_only_whitespace_without_inventing_text():
    text = ' ' * 2000 + '這是內容。' + '\n' * 2000
    chunks = list(split_passage(text))
    assert all(text[start:end] == chunk for start, end, chunk in chunks)
    covered = {pos for start, end, _ in chunks for pos in range(start, end)}
    assert all(char.isspace() or pos in covered for pos, char in enumerate(text))


def test_preview_no_provider_then_save_and_reuse_without_tree_dependency():
    collection, _, _, rid, _, cache, provider, service = ctx()
    plan = service.plan('alice', rid)
    assert plan['planned_provider_calls_max'] == 2
    provider.document.assert_not_called(); assert cache.writes == 0
    result = service.save('alice', rid)
    assert result == {'chunk_count': 2, 'generated_count': 2, 'reused_count': 0}
    assert {row['basis'] for row in cache.rows.values()} == {'general', 'inferred'}
    for row in cache.rows.values():
        assert 'memory_id' not in row and row['knowledge_id'] == identifier('alice', rid)
    next(iter(collection.rows.values()))['reading_tree'] = {'tree': 'changed display'}
    assert service.save('alice', rid, max_calls=0)['reused_count'] == 2
    assert provider.document.call_count == 2


def test_budget_failure_before_any_paid_call_or_write():
    _, _, _, rid, _, cache, provider, service = ctx()
    with pytest.raises(KnowledgeEmbeddingError, match='call_budget_exceeded'): service.save('alice', rid, max_calls=1)
    provider.document.assert_not_called(); assert not cache.rows


@pytest.mark.parametrize('change', ['cancelled', 'foreign', 'invalid_answer', 'tampered_snapshot'])
def test_ineligible_source_never_generates(change):
    collection, conversations, _, rid, knowledge, cache, provider, service = ctx()
    row = next(iter(collection.rows.values()))
    if change == 'cancelled': knowledge.remove('alice', rid)
    if change == 'foreign': row['user_uid'] = 'bob'
    if change == 'invalid_answer': conversations.public.side_effect = lambda *a: [{'state': 'invalid', 'answer': None}]
    if change == 'tampered_snapshot': row['snapshot']['answer']['passages'][0]['text'] = 'changed'
    with pytest.raises(KnowledgeEmbeddingError, match='source_unavailable'): service.save('alice', rid)
    provider.document.assert_not_called(); assert not cache.rows


def test_cancel_during_generation_prevents_insert_and_never_retries():
    _, _, _, rid, knowledge, cache, provider, service = ctx()
    original = provider.document.side_effect
    def generate(text):
        result = original(text); knowledge.remove('alice', rid); return result
    provider.document.side_effect = generate
    with pytest.raises(KnowledgeEmbeddingError, match='sources_changed'): service.save('alice', rid)
    assert provider.document.call_count == 1 and not cache.rows


def test_partial_network_failure_retains_only_completed_cache_for_explicit_resume():
    _, _, _, rid, _, cache, provider, service = ctx()
    original = provider.document.side_effect
    count = [0]
    def generate(text):
        count[0] += 1
        if count[0] == 2: raise EmbeddingError('network_error')
        return original(text)
    provider.document.side_effect = generate
    with pytest.raises(EmbeddingError): service.save('alice', rid)
    assert len(cache.rows) == 1 and provider.document.call_count == 2
    provider.document.side_effect = original
    assert service.save('alice', rid)['reused_count'] == 1
    assert provider.document.call_count == 3


@pytest.mark.parametrize('change', ['zero', 'not_normalized', 'metadata'])
def test_invalid_cache_not_silently_replaced_or_used(change):
    _, _, _, rid, _, cache, provider, service = ctx(); service.save('alice', rid)
    row = next(iter(cache.rows.values()))
    if change == 'zero': row['vector'] = [0.0]*DIMENSIONS
    if change == 'not_normalized': row['vector'] = [2.0]+[0.0]*(DIMENSIONS-1)
    if change == 'metadata': row['source_fingerprint'] = 'wrong'
    with pytest.raises((KnowledgeEmbeddingError, EmbeddingError)): service.plan('alice', rid)
    assert provider.document.call_count == 2


def search_ctx():
    values = ctx(); _, _, _, rid, _, cache, provider, service = values
    service.save('alice', rid)
    hits = [{k: v for k, v in doc.items() if k not in {'vector','created_at'}} | {'score': 0.9-i*0.01}
        for i, doc in enumerate(cache.rows.values())]
    atlas = Mock(); atlas.aggregate.return_value = hits
    return values, atlas, hits, KnowledgeSearchService(atlas, service, provider)


def test_search_original_text_and_basis_only_after_source_validation():
    values, atlas, _, search = search_ctx()
    _, _, source, _, _, _, provider, _ = values
    result = search.search('alice', '習慣是什麼？')
    assert [r['text'] for r in result['results']] == [p['text'] for p in source['answer']['passages']]
    assert result['results'][1]['basis'] == 'inferred' and result['results'][1]['sources']
    assert result['relevance_verified'] is False
    provider.query.assert_called_once()
    stage = atlas.aggregate.call_args.args[0][0]['$vectorSearch']
    assert stage['filter']['user_uid'] == {'$eq': 'alice'} and stage['exact'] is True


@pytest.mark.parametrize('change', ['foreign', 'stale', 'profile', 'position', 'cancelled'])
def test_stale_foreign_or_cancelled_hits_are_not_returned(change):
    values, atlas, hits, search = search_ctx()
    _, _, _, rid, knowledge, _, _, _ = values
    if change == 'cancelled': knowledge.remove('alice', rid)
    else:
        field = {'foreign': 'user_uid', 'stale': 'source_fingerprint', 'profile': 'profile', 'position': 'start'}[change]
        for hit in hits: hit[field] = 'wrong' if change != 'position' else 999
    assert search.search('alice', '問題')['results'] == []


def test_multiple_chunks_of_same_passage_are_deduplicated():
    values = ctx(); collection, _, source, rid, _, cache, provider, service = values
    source['answer']['passages'][0]['text'] = '學習'*1000
    row = next(iter(collection.rows.values())); row['snapshot']['answer'] = deepcopy(source['answer'])
    row['source_fingerprint'] = digest({**row['snapshot'], 'created_at': row['snapshot']['created_at'].isoformat()})
    service.save('alice', rid)
    hits = [{k: v for k, v in doc.items() if k not in {'vector','created_at'}} | {'score': .9}
        for doc in cache.rows.values()]
    atlas = Mock(); atlas.aggregate.return_value = hits
    result = KnowledgeSearchService(atlas, service, provider).search('alice', '學習')
    assert len(result['results']) == 2
    assert len({r['passage_index'] for r in result['results']}) == 2


def test_index_definition_and_readiness_checked_without_creating_index():
    collection = Mock(); collection.list_search_indexes.return_value = []
    with pytest.raises(KnowledgeSearchError, match='index_not_ready'): check_index(collection)
    collection.list_search_indexes.return_value = [{'queryable': True, 'status': 'READY', 'type': 'vectorSearch',
        'latestDefinition': json.loads(INDEX_FILE.read_text())}]
    check_index(collection)
    collection.create_search_index.assert_not_called()
    collection.list_search_indexes.return_value[0]['latestDefinition']['fields'][0]['numDimensions'] = 12
    with pytest.raises(KnowledgeSearchError, match='index_definition_mismatch'): check_index(collection)


def test_change_during_cache_read_aborts_without_results():
    values, _, _, search = search_ctx()
    _, _, _, rid, knowledge, cache, _, _ = values
    original = cache.get_many
    def read(uid, ids):
        rows = original(uid, ids); knowledge.remove('alice', rid); return rows
    cache.get_many = read
    with pytest.raises(KnowledgeEmbeddingError, match='sources_changed'): search.search('alice', '問題')


def test_wrong_query_embedding_not_accepted_and_no_atlas_call():
    values, atlas, _, search = search_ctx()
    provider = values[-2]
    provider.query.side_effect = None
    provider.query.return_value = EmbeddingResult(tuple(VECTOR), 'wrong', 'RETRIEVAL_QUERY')
    with pytest.raises(KnowledgeSearchError, match='embedding_mismatch'): search.search('alice', '問題')
    atlas.aggregate.assert_not_called()


def test_repository_duplicate_insert_keeps_original_immutable_document():
    from pymongo.errors import DuplicateKeyError
    collection = Mock(); collection.insert_one.side_effect = DuplicateKeyError('duplicate')
    collection.find_one.return_value = {'_id': 'id', 'user_uid': 'alice', 'original': True}
    repo = KnowledgeEmbeddingsRepository(collection)
    assert repo.create_once({'_id': 'id', 'user_uid': 'alice'})['original']
    assert repo.write_attempted and repo.inserted_count == 0


@pytest.mark.parametrize('module', ['save_knowledge_embeddings', 'try_knowledge_search'])
def test_cli_default_offline_no_database_or_provider(monkeypatch, capsys, module):
    from importlib import import_module
    script = import_module('scripts.'+module)
    monkeypatch.setattr(script, 'DatabaseConnection', lambda *a: pytest.fail('no DB'))
    assert script.main([]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['database_accessed'] is False and result['provider_call_attempts'] == 0


def test_cancel_after_insert_reports_source_change_and_stored_vector_is_unusable():
    _, _, _, rid, knowledge, cache, provider, service = ctx()
    original = cache.create_once
    def insert(doc):
        result = original(doc); knowledge.remove('alice', rid); return result
    cache.create_once = insert
    with pytest.raises(KnowledgeEmbeddingError, match='sources_changed'): service.save('alice', rid)
    assert len(cache.rows) == 1 and service.current_many('alice', [rid]) == {}
    assert provider.document.call_count == 1


@pytest.mark.parametrize('score', [float('nan'), float('inf'), -0.1, 1.1, True])
def test_invalid_atlas_scores_fail_without_returning_evidence(score):
    _, _, hits, search = search_ctx()
    hits[0]['score'] = score
    with pytest.raises(KnowledgeSearchError, match='invalid_search_result'): search.search('alice', '問題')


def test_save_cli_requires_explicit_record_before_any_database_access(monkeypatch):
    from scripts import save_knowledge_embeddings as script
    monkeypatch.setattr(script, 'DatabaseConnection', lambda *a: pytest.fail('no DB'))
    with pytest.raises(SystemExit): script.main(['--run', '--save'])


def test_search_cli_not_ready_spends_no_provider_call(monkeypatch, capsys):
    from scripts import try_knowledge_search as script
    collection = Mock(); collection.list_search_indexes.return_value = []
    connection = Mock(); connection.database = {'knowledge_embeddings': collection}
    monkeypatch.setattr(script, 'get_settings', lambda: SimpleNamespace(admin_uid='alice', mongodb_uri='test', gemini_api_key='test'))
    monkeypatch.setattr(script, 'DatabaseConnection', lambda *a: connection)
    monkeypatch.setattr(script, 'build', lambda *a, **k: pytest.fail('No provider before index readiness'))
    assert script.main(['--run']) == 1
    output = json.loads(capsys.readouterr().out)
    assert output['reason'] == 'index_not_ready' and output['provider_call_attempts'] == 0
    connection.close.assert_called_once()


def test_save_cli_readonly_preview_without_api_key(monkeypatch, capsys):
    from scripts import save_knowledge_embeddings as script
    connection = Mock(); connection.database = {}
    knowledge = Mock(); rid = str(uuid4()); knowledge.repository.page.return_value = [{'request_id': rid}]
    embeddings = Mock(); embeddings.plan.return_value = {'request_id': rid, 'planned_provider_calls_max': 2}
    repo = SimpleNamespace(inserted_count=0, write_attempted=False)
    provider = SimpleNamespace(attempts=0)
    monkeypatch.setattr(script, 'get_settings', lambda: SimpleNamespace(admin_uid='alice', mongodb_uri='test', gemini_api_key=''))
    monkeypatch.setattr(script, 'DatabaseConnection', lambda *a: connection)
    monkeypatch.setattr(script, 'build', lambda *a, **k: (knowledge, embeddings, repo, provider))
    assert script.main(['--run']) == 0
    output = json.loads(capsys.readouterr().out)
    assert output['mode'] == 'readonly_preview' and output['planned_provider_calls_max'] == 2
    assert output['provider_call_attempts'] == 0 and output['database_written'] is False
    embeddings.save.assert_not_called()
