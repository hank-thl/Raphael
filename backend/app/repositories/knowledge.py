"""Owner-scoped answer bookmarks; never personal Record evidence."""
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.repositories.records import utc_now
from app.services.memory_capture import digest
from app.repositories.knowledge_jobs import pending


def identifier(uid, request_id):
    return digest(['knowledge-bookmark-v1', uid, request_id])


class KnowledgeRepository:
    def __init__(self, collection):
        self.collection = collection

    def get(self, uid, request_id):
        return self.collection.find_one({'_id': identifier(uid, request_id), 'user_uid': uid})

    def get_by_id(self, uid, knowledge_id):
        return self.collection.find_one({'_id': knowledge_id, 'user_uid': uid})

    def save(self, uid, request_id, snapshot, fingerprint):
        now = utc_now()
        query = {'_id': identifier(uid, request_id), 'user_uid': uid, 'source_fingerprint': fingerprint}
        try:
            return self.collection.find_one_and_update(query, {
                '$setOnInsert': {'request_id': request_id, 'origin': 'ai_answer',
                    'verification': 'unverified', 'snapshot': snapshot, 'created_at': now,
                    'reading_processing': pending()},
                '$set': {'deleted_at': None, 'updated_at': now}},
                upsert=True, return_document=ReturnDocument.AFTER)
        except DuplicateKeyError:
            raise ValueError('source_conflict') from None

    def remove(self, uid, request_id):
        return self.collection.find_one_and_update(
            {'_id': identifier(uid, request_id), 'user_uid': uid, 'deleted_at': None},
            {'$set': {'deleted_at': utc_now(), 'updated_at': utc_now(),
                      'reading_processing': {'state': 'cancelled'},
                      'embedding_processing': {'state': 'cancelled'}}},
            return_document=ReturnDocument.AFTER)

    def page(self, uid, limit, cursor=None):
        query = {'user_uid': uid, 'deleted_at': None}
        if cursor is not None:
            stamp, key = cursor
            query['$or'] = [{'created_at': {'$lt': stamp}}, {'created_at': stamp, '_id': {'$lt': key}}]
        return list(self.collection.find(query).sort([('created_at', -1), ('_id', -1)]).limit(limit + 1))
