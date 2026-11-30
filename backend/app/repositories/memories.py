"""One logical memory with immutable embedded revisions; optimistic concurrency."""
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from app.repositories.embedding_jobs import pending_embedding
from app.repositories.reading_jobs import pending_reading


class VersionConflict(ValueError):
    pass


class MemoriesRepository:
    def __init__(self, collection):
        self.collection = collection

    def get(self, uid, identifier):
        return self.collection.find_one({'_id': identifier, 'user_uid': uid})

    def recent(self, uid):
        return self.collection.find({'user_uid': uid, 'lifecycle': 'candidate'}).sort(
            [('updated_at', -1), ('_id', -1)])

    def create_once(self, document):
        document = {**document, 'embedding_processing': pending_embedding(document['revision']),
                    'reading_processing': pending_reading(document['revision'])}
        try:
            self.collection.insert_one(document)
            return document
        except DuplicateKeyError:
            existing = self.get(document['user_uid'], document['_id'])
            if existing is None:
                raise VersionConflict('memory_conflict') from None
            return existing

    def append(self, uid, identifier, expected_revision, version):
        updated = self.collection.find_one_and_update(
            {'_id': identifier, 'user_uid': uid, 'revision': expected_revision},
            {'$push': {'versions': version}, '$inc': {'revision': 1},
             '$set': {'updated_at': version['created_at'],
                      'embedding_processing': pending_embedding(expected_revision + 1),
                      'reading_processing': pending_reading(expected_revision + 1)}},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise VersionConflict('revision_conflict')
        return updated
