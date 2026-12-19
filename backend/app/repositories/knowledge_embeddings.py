"""Separate immutable knowledge cache, reusing the owner-scoped cache readers."""
from pymongo.errors import DuplicateKeyError
from app.repositories.memory_embeddings import MemoryEmbeddingsRepository


class KnowledgeEmbeddingsRepository(MemoryEmbeddingsRepository):
    def __init__(self, collection):
        super().__init__(collection)
        self.write_attempted = False
        self.inserted_count = 0

    def create_once(self, document):
        self.write_attempted = True
        try:
            self.collection.insert_one(document)
            self.inserted_count += 1
        except DuplicateKeyError:
            pass
        return self.get(document['user_uid'], document['_id'])
