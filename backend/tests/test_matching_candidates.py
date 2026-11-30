from copy import deepcopy
from unittest.mock import Mock

import pytest
from pymongo.errors import OperationFailure

from app.services.matching_candidates import MatchingCandidates
from app.services.memory_answer import MemoryAnswerService
from app.services.memory_capture import CaptureError
from app.services.embeddings import EmbeddingError
from app.services.memory_search import MemorySearchError
from app.schemas.matching import MatchDecision
from test_memory_routing import setup_router


def memory(mid, candidate='old'):
    return {'_id': mid, 'user_uid': 'alice', 'lifecycle': 'candidate', 'revision': 2,
        'versions': [{'candidate_id': candidate, 'content': {'text': mid}}]}


def adapter(rows, recent=()):
    versions, search, check = Mock(), Mock(), Mock()
    versions.get_eligible.side_effect = lambda uid, mid: deepcopy(next((r for r in rows if r['_id'] == mid), None))
    search.search.return_value = {'results': [{'memory_id': r['_id'], 'revision': r['revision'],
        'fingerprint': MemoryAnswerService.dependency(r)['fingerprint'], 'score': .8} for r in rows],
        'candidate_count': len(rows), 'rejected_count': 0, 'candidate_cap_reached': False}
    search.embeddings.current_many.return_value = {r['_id']: {} for r in recent}
    return MatchingCandidates(versions, search, {'alice'}, check_index=check), search, versions, check


def test_old_and_recent_candidates_interleave_deduplicate_and_use_latest_version():
    old, recent = memory('old'), memory('recent')
    provider, search, versions, _ = adapter([old, recent], [recent])
    rows, info = provider.select('alice', {'_id': 'incoming', 'text': '新補充'}, [recent])
    assert [r['_id'] for r in rows] == ['old', 'recent']
    assert rows[0]['revision'] == 2 and len(rows[0]['versions']) == 1
    assert info['query_attempts'] == 1 and not info['incomplete']
    search.search.assert_called_once_with('alice', '新補充', limit=5)


@pytest.mark.parametrize('case', ['foreign', 'stale', 'inactive', 'deleted', 'self'])
def test_invalid_hits_and_self_are_not_matching_options(case):
    row = memory('old'); provider, search, versions, _ = adapter([row])
    if case == 'foreign': row['user_uid'] = 'other'
    elif case == 'stale': row['revision'] = 3
    elif case == 'inactive': row['lifecycle'] = 'disabled'
    elif case == 'deleted': versions.get_eligible.side_effect = lambda *args: None
    elif case == 'self': row['versions'][0]['candidate_id'] = 'incoming'
    rows, _ = provider.select('alice', {'_id': 'incoming', 'text': '新補充'}, [])
    assert rows == []


@pytest.mark.parametrize('error', [EmbeddingError('network_error'), MemorySearchError('index_not_ready'),
    OperationFailure('mongodb://private-password@host')])
def test_search_failure_is_safe_and_never_silently_means_new(error):
    provider, search, _, _ = adapter([]); search.search.side_effect = error
    with pytest.raises(CaptureError, match='matching_search_unavailable') as exc:
        provider.select('alice', {'_id': 'incoming', 'text': '新補充'}, [])
    assert 'password' not in str(exc.value) and search.search.call_count == 1


def test_oversized_query_keeps_recent_without_truncation_or_paid_call():
    recent = memory('recent'); provider, search, _, check = adapter([], [recent])
    rows, info = provider.select('alice', {'_id': 'incoming', 'text': '字' * 601}, [recent])
    assert rows == [recent] and info['reason'] == 'query_input_limit' and info['incomplete']
    search.search.assert_not_called(); check.assert_not_called()


def test_missing_recent_vector_keeps_recent_and_marks_comparison_incomplete():
    recent = memory('recent'); provider, search, _, _ = adapter([memory('old')], [recent])
    search.embeddings.current_many.return_value = {}
    rows, info = provider.select('alice', {'_id': 'incoming', 'text': '新補充'}, [recent])
    assert recent['_id'] in [r['_id'] for r in rows]
    assert info['incomplete'] and info['reason'] == 'recent_vectors_missing'


def test_unlisted_uid_never_calls_search():
    provider, search, _, check = adapter([])
    with pytest.raises(CaptureError, match='matching_search_forbidden'):
        provider.select('other', {'_id': 'incoming', 'text': 'private'}, [])
    search.search.assert_not_called(); check.assert_not_called()


def test_permission_checkpoint_after_index_check_prevents_paid_query():
    provider, search, _, check = adapter([])
    allowed = [True]
    check.side_effect = lambda: allowed.__setitem__(0, False)
    def checkpoint():
        if not allowed[0]: raise CaptureError('access_revoked')
    with pytest.raises(CaptureError, match='access_revoked'):
        provider.select('alice', {'_id': 'incoming', 'text': 'private'}, [], checkpoint=checkpoint)
    search.search.assert_not_called()


def test_recheck_rejects_change_before_saving_decision():
    old = memory('old'); provider, search, _, _ = adapter([old])
    expected = deepcopy(old); old['revision'] = 3
    with pytest.raises(CaptureError, match='sources_changed'):
        provider.recheck('alice', [expected])


def setup_retrieved_router():
    records, repo, matcher, router, incoming, old, plans = setup_router()
    clones = []
    for i in range(5):
        clone = {**deepcopy(old), '_id': f'{i:064x}'}
        repo.rows[clone['_id']] = clone; clones.append(clone)
    repo.recent = lambda uid: clones  # The original target is outside the recent five.
    search = Mock()
    search.search.return_value = {'results': [{'memory_id': old['_id'], 'revision': old['revision'],
        'fingerprint': MemoryAnswerService.dependency(old)['fingerprint'], 'score': .9}],
        'candidate_count': 1, 'rejected_count': 0, 'candidate_cap_reached': False}
    search.embeddings.current_many.return_value = {r['_id']: {} for r in clones}
    router.candidates = MatchingCandidates(router.versions, search, {'alice'})
    return repo, matcher, router, incoming, old, plans, search


def test_real_route_finds_older_memory_and_preserves_identity_history_and_replay():
    repo, matcher, router, incoming, old, plans, search = setup_retrieved_router()
    candidate = incoming['memories'][0]
    result = router.route('alice', incoming['_id'], candidate['_id'])
    assert result['action'] == 'supplement' and result['memory_id'] == old['_id'] and result['revision'] == 2
    assert len(repo.rows[old['_id']]['versions']) == 2
    assert matcher.decide.call_args.args[1][0]['memory_id'] == old['_id']
    assert len(matcher.decide.call_args.args[1]) <= 5
    assert next(iter(plans.rows.values()))['selection']['retrieval']['semantic_count'] == 1
    router.candidates = None  # Turning off the feature must still replay its saved decision.
    assert router.route('alice', incoming['_id'], candidate['_id'])['reused'] is True
    assert search.search.call_count == matcher.decide.call_count == 1


def test_existing_legacy_plan_replays_even_after_search_is_enabled():
    _, _, matcher, router, incoming, _, _ = setup_router()
    candidate = incoming['memories'][0]; router.route('alice', incoming['_id'], candidate['_id'])
    candidate_provider = Mock(); candidate_provider.enabled_for.return_value = True
    router.candidates = candidate_provider
    assert router.route('alice', incoming['_id'], candidate['_id'])['reused']
    candidate_provider.select.assert_not_called(); assert matcher.decide.call_count == 1


def test_search_failure_does_not_create_route_plan_or_memory():
    repo, matcher, router, incoming, _, plans, search = setup_retrieved_router()
    before = deepcopy(repo.rows); search.search.side_effect = EmbeddingError('network_error')
    with pytest.raises(CaptureError, match='matching_search_unavailable'):
        router.route('alice', incoming['_id'], incoming['memories'][0]['_id'])
    assert repo.rows == before and not plans.rows
    matcher.decide.assert_not_called()


def test_incomplete_comparison_does_not_certify_new():
    repo, matcher, router, incoming, old, plans, search = setup_retrieved_router()
    matcher.decide.return_value = MatchDecision(action='new', memory_id=None, merged=None)
    result = router.route('alice', incoming['_id'], incoming['memories'][0]['_id'])
    assert result['action'] == 'uncertain' and result['memory_id'] != old['_id']
    assert repo.rows[old['_id']]['revision'] == 1


def test_stopped_after_search_prevents_match_call_and_plan_creation():
    _, matcher, router, incoming, _, plans, search = setup_retrieved_router()
    active = [True]; original = search.search.return_value
    def query(*args, **kwargs):
        active[0] = False
        return original
    search.search.side_effect = query
    def checkpoint():
        if not active[0]: raise CaptureError('interrupted')
    with pytest.raises(CaptureError, match='interrupted'):
        router.route('alice', incoming['_id'], incoming['memories'][0]['_id'], checkpoint=checkpoint)
    matcher.decide.assert_not_called(); assert not plans.rows


def test_matching_settings_default_off_and_explicit_account_intersection():
    from app.core.config import Settings
    assert not Settings().memory_matching_search_enabled
    settings = Settings(admin_uid='admin', ai_allowed_uids=frozenset({'test', 'ai-only'}),
        atlas_chat_allowed_uids=frozenset({'test', 'atlas-only'}),
        memory_matching_search_allowed_uids=frozenset({'test', 'ai-only', 'atlas-only'}))
    assert settings.matching_user_uids == {'admin', 'test'}


def test_pipeline_attaches_candidates_only_when_enabled():
    from app.core.config import Settings
    from app.services.memory_worker import build_pipeline
    db = {name: Mock() for name in ('records', 'analyses', 'content_types', 'memories', 'memory_routes', 'memory_embeddings')}
    _, router = build_pipeline(db, Settings(admin_uid='admin'))
    assert router.candidates is None
    _, router = build_pipeline(db, Settings(admin_uid='admin', memory_matching_search_enabled=True))
    assert router.candidates.enabled_for('admin')
    assert not router.candidates.enabled_for('other')
    db['memory_embeddings'].aggregate.assert_not_called()
