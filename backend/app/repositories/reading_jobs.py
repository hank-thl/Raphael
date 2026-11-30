"""Revision-bound reading jobs stored atomically beside each Memory."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from pymongo import ReturnDocument

from app.services.memory_tree_preview import PROMPT_VERSION, CONTRACT_VERSION

LEASE_SECONDS = 600


def now_utc():
    return datetime.now(timezone.utc)


def pending_reading(revision):
    return {'state': 'pending', 'revision': revision, 'prompt_version': PROMPT_VERSION,
        'contract_version': CONTRACT_VERSION, 'attempts': 0, 'error': None, 'updated_at': now_utc()}


class ReadingJobsRepository:
    def __init__(self, collection):
        self.collection = collection

    def claim(self, uid):
        now = now_utc()
        return self.collection.find_one_and_update(
            {'user_uid': uid, 'lifecycle': 'candidate', 'reading_processing.state': 'pending',
             'reading_processing.prompt_version': PROMPT_VERSION,
             'reading_processing.contract_version': CONTRACT_VERSION,
             '$expr': {'$eq': ['$revision', '$reading_processing.revision']}},
            {'$set': {'reading_processing.state': 'running', 'reading_processing.token': uuid4().hex,
                'reading_processing.lease_until': now + timedelta(seconds=LEASE_SECONDS),
                'reading_processing.error': None, 'reading_processing.updated_at': now},
             '$inc': {'reading_processing.attempts': 1}},
            sort=[('reading_processing.updated_at', 1), ('_id', 1)], return_document=ReturnDocument.AFTER)

    def running_query(self, row):
        return {'_id': row['_id'], 'user_uid': row['user_uid'], 'lifecycle': 'candidate',
            'revision': row['revision'], 'reading_processing.revision': row['revision'],
            'reading_processing.prompt_version': PROMPT_VERSION, 'reading_processing.contract_version': CONTRACT_VERSION,
            'reading_processing.state': 'running', 'reading_processing.token': row['reading_processing']['token'],
            'reading_processing.lease_until': {'$gt': now_utc()}}

    def touch(self, row):
        return self.collection.update_one(self.running_query(row), {'$set': {
            'reading_processing.lease_until': now_utc() + timedelta(seconds=LEASE_SECONDS),
            'reading_processing.updated_at': now_utc()}}).matched_count == 1

    def finish(self, row, state, *, error=None, reused=None):
        return self.collection.update_one(self.running_query(row), {'$set': {
            'reading_processing.state': state, 'reading_processing.error': error,
            'reading_processing.reused': reused, 'reading_processing.updated_at': now_utc()}}).matched_count == 1

    def expire(self, uid, memory_id=None):
        query = {'user_uid': uid, 'reading_processing.state': 'running',
            'reading_processing.lease_until': {'$lte': now_utc()}}
        if memory_id is not None:
            query['_id'] = memory_id
        self.collection.update_many(query, {'$set': {
            'reading_processing.state': 'failed', 'reading_processing.error': 'interrupted',
            'reading_processing.updated_at': now_utc()}})

    def enqueue(self, uid, row, *, retry=False):
        query = {'_id': row['_id'], 'user_uid': uid, 'lifecycle': 'candidate',
            'revision': row['revision'], 'versions': row['versions']}
        if retry:
            query['reading_processing.state'] = 'failed'
            query['reading_processing.revision'] = row['revision']
            query['reading_processing'] = row.get('reading_processing')
        else:
            query['reading_processing'] = {'$exists': False}
        pending = pending_reading(row['revision'])
        if retry:
            pending['attempts'] = row['reading_processing'].get('attempts', 0)
        return self.collection.find_one_and_update(query,
            {'$set': {'reading_processing': pending}}, return_document=ReturnDocument.AFTER)

    def request(self, uid, row):
        """Explicit UI retry for a missing/failed/unusable finished tree, never a live job."""
        old = row.get('reading_processing')
        if isinstance(old, dict) and old.get('state') in {'pending', 'running'}:
            return None
        pending = pending_reading(row['revision'])
        if isinstance(old, dict):
            pending['attempts'] = old.get('attempts', 0)
        return self.collection.find_one_and_update(
            {'_id': row['_id'], 'user_uid': uid, 'lifecycle': 'candidate', 'revision': row['revision'],
             'versions': row['versions'], 'reading_processing': old},
            {'$set': {'reading_processing': pending}}, return_document=ReturnDocument.AFTER)
