"""Leased AI-bookmark embedding jobs; no automatic paid retries."""
from datetime import timedelta
from uuid import uuid4
from pymongo import ReturnDocument

from app.repositories.records import utc_now
from app.services.embeddings import PROFILE

# Kept here to avoid a repository/service import cycle with KnowledgeRepository.
SPLIT_VERSION = 'knowledge-passages-utf8-v1'


class KnowledgeEmbeddingJobs:
    def __init__(self, collection):
        self.collection = collection

    def enqueue(self, row, *, retry=False):
        old = row.get('embedding_processing')
        states = {'failed', 'cancelled', 'succeeded'} if retry else {'cancelled'}
        if old and old.get('state') not in states: return None
        pending = {'state': 'pending', 'attempts': (old or {}).get('attempts', 0), 'error': None,
            'profile': PROFILE, 'split_version': SPLIT_VERSION, 'updated_at': utc_now()}
        return self.collection.find_one_and_update({'_id': row['_id'], 'user_uid': row['user_uid'],
            'deleted_at': None, 'source_fingerprint': row['source_fingerprint'], 'embedding_processing': old},
            {'$set': {'embedding_processing': pending}}, return_document=ReturnDocument.AFTER)

    def claim(self, uid):
        now = utc_now()
        return self.collection.find_one_and_update({'user_uid': uid, 'deleted_at': None,
            'embedding_processing.state': 'pending', 'embedding_processing.profile': PROFILE,
            'embedding_processing.split_version': SPLIT_VERSION}, {'$set': {
                'embedding_processing.state': 'running', 'embedding_processing.token': uuid4().hex,
                'embedding_processing.lease_until': now + timedelta(seconds=600),
                'embedding_processing.updated_at': now}, '$inc': {'embedding_processing.attempts': 1}},
            sort=[('embedding_processing.updated_at', 1), ('_id', 1)], return_document=ReturnDocument.AFTER)

    def guard(self, row):
        return {'_id': row['_id'], 'user_uid': row['user_uid'], 'deleted_at': None,
            'source_fingerprint': row['source_fingerprint'], 'snapshot': row['snapshot'],
            'embedding_processing.state': 'running', 'embedding_processing.token': row['embedding_processing']['token'],
            'embedding_processing.profile': PROFILE, 'embedding_processing.split_version': SPLIT_VERSION,
            'embedding_processing.lease_until': {'$gt': utc_now()}}

    def touch(self, row):
        return self.collection.update_one(self.guard(row), {'$set': {
            'embedding_processing.lease_until': utc_now() + timedelta(seconds=600)}}).matched_count == 1

    def finish(self, row, *, result=None, error=None):
        return self.collection.update_one(self.guard(row), {'$set': {
            'embedding_processing.state': 'failed' if error else 'succeeded',
            'embedding_processing.error': error, 'embedding_processing.result': result,
            'embedding_processing.updated_at': utc_now()}}).matched_count == 1

    def expire(self, uid):
        self.collection.update_many({'user_uid': uid, 'deleted_at': None, 'embedding_processing.state': 'running',
            'embedding_processing.lease_until': {'$lte': utc_now()}}, {'$set': {
            'embedding_processing.state': 'failed', 'embedding_processing.error': 'interrupted',
            'embedding_processing.updated_at': utc_now()}})
