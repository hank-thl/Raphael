"""Historical analyses keep audit input while only used sources gate eligibility."""
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import Mock

from bson import ObjectId
import pytest
from app.schemas.extraction import EvidenceSource
from app.services.memory_versions import MemoryVersionsService
from test_memory_capture import setup_case
from test_memory_versions import Memories

@pytest.mark.parametrize('used', [False, True])
@pytest.mark.parametrize('mutation', ['delete', 'edit', 'owner', 'missing'])
def test_single_and_batch_agree_after_context_changes(used, mutation):
    records, analyses, classifier, target, capture = setup_case()
    context = records.add(content='先前工作內容')
    result = classifier.analyze.return_value[0]
    if used:
        result.context_required = True
        result.context_record_ids = [context]
        result.items[0].evidence.type = 'contextual'
        result.items[0].evidence.sources.append(EvidenceSource(record_id=context, quote='先前工作內容'))
    doc, _ = capture.capture('alice', target, [context])
    versions = MemoryVersionsService(capture, Memories())
    memory = versions.create('alice', doc['_id'], doc['memories'][0]['_id'])
    original = deepcopy(analyses.rows)
    row = records.rows[ObjectId(context)]
    if mutation == 'delete': row['deleted_at'] = datetime.now(timezone.utc)
    if mutation == 'edit': row['content'] = 'changed'
    if mutation == 'owner': row['user_uid'] = 'bob'
    if mutation == 'missing': del records.rows[ObjectId(context)]
    analyses.collection = Mock()
    analyses.collection.find.return_value = [deepcopy(doc)]
    def find(query):
        return [deepcopy(row) for row in records.rows.values() if row['user_uid'] == query['user_uid']
                and row['deleted_at'] is None and row['_id'] in query['_id']['$in']]
    records.find = find
    assert (capture.get_eligible('alice', doc['_id']) is not None) == (not used)
    assert (versions.get_eligible('alice', memory['_id']) is not None) == (not used)
    assert bool(versions.get_eligible_many('alice', [memory])) == (not used)
    assert analyses.rows == original  # Read compatibility does not migrate or rewrite DB data.
    assert capture.get_eligible('bob', doc['_id']) is None


def test_declared_context_dependency_is_kept_even_without_quote():
    records, _, classifier, target, capture = setup_case()
    context = records.add(content='提供指涉背景')
    classifier.analyze.return_value[0].context_required = True
    classifier.analyze.return_value[0].context_record_ids = [context]
    doc, _ = capture.capture('alice', target, [context])
    records.rows[ObjectId(context)]['deleted_at'] = datetime.now(timezone.utc)
    assert capture.get_eligible('alice', doc['_id']) is None


def test_target_deletion_still_invalidates_independent_memory():
    records, _, _, target, capture = setup_case()
    context = records.add(content='無關背景')
    doc, _ = capture.capture('alice', target, [context])
    records.rows[ObjectId(target)]['deleted_at'] = datetime.now(timezone.utc)
    assert capture.get_eligible('alice', doc['_id']) is None
