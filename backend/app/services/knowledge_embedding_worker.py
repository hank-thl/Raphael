"""One bounded bookmark job; source and lease checked before every document call/write."""
from app.services.embeddings import EmbeddingError
from app.services.knowledge_embeddings import KnowledgeEmbeddingError

SAFE_ERRORS = {'interrupted', 'access_revoked', 'source_unavailable', 'sources_changed', 'input_limit',
    'call_budget_exceeded', 'invalid_cache', 'network_error', 'read_timeout', 'connect_timeout',
    'rate_limited', 'configuration_rejected', 'not_configured', 'provider_unavailable'}


def process_knowledge_embedding_job(jobs, service, row, *, stopped=lambda: False, authorized=lambda: True):
    def checkpoint():
        if stopped(): raise KnowledgeEmbeddingError('interrupted')
        if not authorized(): raise KnowledgeEmbeddingError('access_revoked')
        if not jobs.touch(row): raise KnowledgeEmbeddingError('job_no_longer_active')
    try:
        checkpoint()
        fresh, _ = service.snapshot(row['user_uid'], row['request_id'])
        if fresh['source_fingerprint'] != row['source_fingerprint']:
            raise KnowledgeEmbeddingError('sources_changed')
        result = service.save(row['user_uid'], row['request_id'], max_calls=5, checkpoint=checkpoint)
        checkpoint()
        jobs.finish(row, result=result)
    except (EmbeddingError, KnowledgeEmbeddingError) as exc:
        reason = exc.reason if isinstance(exc, EmbeddingError) else str(exc)
        jobs.finish(row, error=reason if reason in SAFE_ERRORS else 'embedding_failed')
    except Exception:
        jobs.finish(row, error='embedding_failed')
