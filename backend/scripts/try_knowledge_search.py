"""One admin-only, read-only Atlas knowledge search. Private results, no answer generation."""
import argparse
import json
from time import perf_counter
from uuid import uuid4

from app.core.config import get_settings
from app.db import DatabaseConnection
from app.services.embeddings import PROFILE
from app.services.knowledge_search import INDEX_FILE, INDEX_NAME, KnowledgeSearchService, check_index
from app.services.knowledge_embeddings import KnowledgeEmbeddingError
from scripts.evaluate_memory_retrieval import PRIVATE_DIR, checkpoint
from scripts.knowledge_vector_trial import build, safe_reason


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--question', default='我之前收藏過哪些重點？')
    parser.add_argument('--run', action='store_true')
    args = parser.parse_args(argv)
    report = {'index': INDEX_NAME, 'collection': 'knowledge_embeddings', 'profile': PROFILE,
        'database_written': False, 'automatic_retry': False, 'planned_provider_calls_max': 1}
    if not args.run:
        print(json.dumps({**report, 'mode': 'offline', 'database_accessed': False,
            'provider_call_attempts': 0, 'index_definition_file': str(INDEX_FILE)})); return 0
    connection = None; provider = None; started = perf_counter()
    try:
        settings = get_settings()
        if not all((settings.admin_uid, settings.mongodb_uri, settings.gemini_api_key)):
            raise KnowledgeEmbeddingError('not_configured')
        connection = DatabaseConnection(settings); connection.open(); db = connection.database
        if db is None: raise KnowledgeEmbeddingError('database_unavailable')
        collection = db['knowledge_embeddings']; check_index(collection)
        _, embeddings, _, provider = build(db, settings, budget=1)
        output = KnowledgeSearchService(collection, embeddings, provider).search(settings.admin_uid, args.question)
        path = PRIVATE_DIR / f'knowledge-search-{uuid4().hex}.json'
        checkpoint(path, {**report, 'question': args.question, **output})
        print(json.dumps({**report, 'state': 'succeeded', 'report': str(path),
            'provider_call_attempts': provider.attempts, 'candidate_count': output['candidate_count'],
            'rejected_count': output['rejected_count'], 'result_count': len(output['results']),
            'candidate_cap_reached': output['candidate_cap_reached'], 'relevance_verified': False,
            'elapsed_ms': round((perf_counter()-started)*1000)}))
        return 0
    except Exception as exc:
        print(json.dumps({**report, 'state': 'failed', 'reason': safe_reason(exc),
            'provider_call_attempts': provider.attempts if provider else 0})); return 1
    finally:
        if connection is not None: connection.close()


if __name__ == '__main__': raise SystemExit(main())
