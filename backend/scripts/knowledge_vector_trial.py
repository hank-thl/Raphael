"""Shared setup for admin-only explicit knowledge vector trials, never a web endpoint."""
from app.repositories.analyses import AnalysesRepository
from app.repositories.conversations import ConversationsRepository
from app.repositories.knowledge import KnowledgeRepository
from app.repositories.knowledge_embeddings import KnowledgeEmbeddingsRepository
from app.repositories.memories import MemoriesRepository
from app.services.conversations import ConversationService
from app.services.embeddings import GeminiEmbedder
from app.services.knowledge import KnowledgeService
from app.services.knowledge_embeddings import KnowledgeEmbeddingService, KnowledgeEmbeddingError
from app.services.memory_answer import MemoryAnswerService
from app.services.memory_capture import MemoryCaptureService
from app.services.memory_versions import MemoryVersionsService


class CountedEmbedder:
    def __init__(self, embedder, budget):
        self.embedder, self.budget, self.attempts = embedder, budget, 0

    def call(self, kind, text):
        if self.attempts >= self.budget: raise KnowledgeEmbeddingError('call_budget_exceeded')
        self.attempts += 1
        return getattr(self.embedder, kind)(text)

    def document(self, text): return self.call('document', text)
    def query(self, text): return self.call('query', text)


def build(db, settings, *, budget=0):
    reader = MemoryVersionsService(MemoryCaptureService(db['records'], AnalysesRepository(db['analyses']), None, ''),
        MemoriesRepository(db['memories']))
    knowledge = KnowledgeService(KnowledgeRepository(db['knowledge_items']),
        ConversationService(ConversationsRepository(db['conversations']), MemoryAnswerService(reader, None)))
    repository = KnowledgeEmbeddingsRepository(db['knowledge_embeddings'])
    embedder = CountedEmbedder(GeminiEmbedder(settings.gemini_api_key), budget)
    return knowledge, KnowledgeEmbeddingService(knowledge, repository, embedder), repository, embedder


def safe_reason(exc):
    from app.services.embeddings import EmbeddingError
    from app.services.knowledge_search import KnowledgeSearchError
    safe = {'source_unavailable', 'sources_changed', 'owner_required', 'invalid_cache', 'invalid_input',
        'input_limit', 'not_configured', 'database_unavailable', 'call_budget_exceeded', 'embedding_mismatch',
        'index_not_ready', 'index_definition_mismatch', 'invalid_search_result', 'invalid_limit'}
    if isinstance(exc, EmbeddingError): return exc.reason
    if isinstance(exc, (KnowledgeEmbeddingError, KnowledgeSearchError)) and str(exc) in safe: return str(exc)
    return 'storage_or_validation_failed'
