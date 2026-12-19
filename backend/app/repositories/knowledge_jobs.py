"""Leased per-bookmark tree jobs; cancellation invalidates the running token."""
from datetime import timedelta
from uuid import uuid4
from pymongo import ReturnDocument

from app.repositories.records import utc_now
from app.schemas.knowledge_tree import PROMPT_VERSION, CONTRACT_VERSION


def pending(attempts=0):
    return {'state': 'pending', 'attempts': attempts, 'error': None,
        'prompt_version': PROMPT_VERSION, 'contract_version': CONTRACT_VERSION, 'updated_at': utc_now()}


class KnowledgeJobs:
    def __init__(self, collection): self.collection = collection

    def enqueue(self, row, *, retry=False):
        old = row.get('reading_processing')
        if old and old.get('state') not in ({'failed', 'cancelled', 'succeeded'} if retry else {'cancelled'}): return None
        return self.collection.find_one_and_update(
            {'_id': row['_id'], 'user_uid': row['user_uid'], 'deleted_at': None,
             'source_fingerprint': row['source_fingerprint'], 'reading_processing': old},
            {'$set': {'reading_processing': pending((old or {}).get('attempts', 0))}},
            return_document=ReturnDocument.AFTER)

    def claim(self, uid):
        now = utc_now()
        return self.collection.find_one_and_update(
            {'user_uid': uid, 'deleted_at': None, 'reading_processing.state': 'pending',
             'reading_processing.prompt_version': PROMPT_VERSION, 'reading_processing.contract_version': CONTRACT_VERSION},
            {'$set': {'reading_processing.state': 'running', 'reading_processing.token': uuid4().hex,
                'reading_processing.lease_until': now + timedelta(seconds=600), 'reading_processing.updated_at': now},
             '$inc': {'reading_processing.attempts': 1}},
            sort=[('reading_processing.updated_at', 1), ('_id', 1)], return_document=ReturnDocument.AFTER)

    def guard(self, row):
        return {'_id': row['_id'], 'user_uid': row['user_uid'], 'deleted_at': None,
            'source_fingerprint': row['source_fingerprint'], 'snapshot': row['snapshot'],
            'reading_processing.state': 'running', 'reading_processing.token': row['reading_processing']['token'],
            'reading_processing.prompt_version': PROMPT_VERSION, 'reading_processing.contract_version': CONTRACT_VERSION,
            'reading_processing.lease_until': {'$gt': utc_now()}}

    def touch(self, row):
        return self.collection.update_one(self.guard(row), {'$set': {
            'reading_processing.lease_until': utc_now() + timedelta(seconds=600)}}).matched_count == 1

    def finish(self, row, *, tree=None, model=None, error=None):
        values = {'reading_processing.state': 'failed' if error else 'succeeded',
            'reading_processing.error': error, 'reading_processing.updated_at': utc_now()}
        if tree is not None:
            values['reading_tree'] = {'tree': tree, 'source_fingerprint': row['source_fingerprint'],
                'prompt_version': PROMPT_VERSION, 'contract_version': CONTRACT_VERSION,
                'model': model, 'generated_at': utc_now()}
        return self.collection.update_one(self.guard(row), {'$set': values}).matched_count == 1

    def expire(self, uid):
        self.collection.update_many({'user_uid': uid, 'deleted_at': None, 'reading_processing.state': 'running',
            'reading_processing.lease_until': {'$lte': utc_now()}}, {'$set': {
            'reading_processing.state': 'failed', 'reading_processing.error': 'interrupted'}})
