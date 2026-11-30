"""Bounded context and source safety, without network calls."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from bson import ObjectId
import pytest
from app.services.memory_capture import CaptureError
from test_memory_capture import setup_case

class Cursor:
    def __init__(self, rows): self.rows = rows
    def sort(self, fields):
        for key, direction in reversed(fields): self.rows.sort(key=lambda r: r[key], reverse=direction == -1)
        return self
    def limit(self, count): return self.rows[:count]

def case():
    records, analyses, classifier, target, service = setup_case()
    stamp = datetime(2026, 11, 30, tzinfo=timezone.utc)
    records.rows[ObjectId(target)]['created_at'] = stamp
    prior, queries = [], []
    for n in range(4):
        rid = records.add(content=f'前文{n}')
        records.rows[ObjectId(rid)]['created_at'] = stamp - timedelta(minutes=4-n)
        prior.append(rid)
    def find(query):
        queries.append(query)
        return Cursor([deepcopy(r) for r in records.rows.values()
            if r['user_uid'] == query['user_uid'] and r['deleted_at'] is None
            and (r['created_at'], r['_id']) < (stamp, ObjectId(target))])
    records.find = find
    service.recent_context = True
    return records, analyses, classifier, target, service, prior, queries

def test_three_earlier_messages_chronological_and_cached_without_second_model_call():
    _, _, model, target, service, prior, queries = case()
    doc, _ = service.capture('alice', target)
    assert [r.record_id for r in model.analyze.call_args.args[1].context] == prior[-3:]
    assert doc['context_record_ids'] == prior[-3:]
    assert queries[0]['user_uid'] == 'alice' and queries[0]['deleted_at'] is None
    assert '$or' in queries[0]
    assert service.capture('alice', target)[1]
    model.analyze.assert_called_once()

def test_explicit_empty_context_bypasses_selection():
    _, _, model, target, service, _, queries = case()
    service.capture('alice', target, [])
    assert not model.analyze.call_args.args[1].context and not queries

@pytest.mark.parametrize('kind', ['owner', 'deleted', 'future'])
def test_ineligible_sources_excluded(kind):
    records, _, model, target, service, prior, _ = case()
    row = records.rows[ObjectId(prior[-1])]
    if kind == 'owner': row['user_uid'] = 'bob'
    if kind == 'deleted': row['deleted_at'] = datetime.now(timezone.utc)
    if kind == 'future': row['created_at'] += timedelta(days=1)
    service.capture('alice', target)
    assert prior[-1] not in [r.record_id for r in model.analyze.call_args.args[1].context]

@pytest.mark.parametrize('length,expected_count', [(4001, 0), (3000, 1)])
def test_budget_preserves_complete_contiguous_messages(length, expected_count):
    records, _, model, target, service, prior, _ = case()
    records.rows[ObjectId(prior[-1])]['content'] = '長' * length
    records.rows[ObjectId(prior[-2])]['content'] = '文' * 1001
    service.capture('alice', target)
    assert len(model.analyze.call_args.args[1].context) == expected_count

def test_deletion_during_generation_prevents_save():
    records, analyses, model, target, service, prior, _ = case()
    result = model.analyze.return_value
    def generate(*args):
        records.rows[ObjectId(prior[-1])]['deleted_at'] = datetime.now(timezone.utc)
        return result
    model.analyze.side_effect = generate
    with pytest.raises(CaptureError): service.capture('alice', target)
    assert not analyses.rows
