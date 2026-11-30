"""One explicit reading-tree job attempt; no automatic paid retries."""
from app.services.gemini import GeminiError
from app.services.memory_answer import MemoryAnswerService


def process_reading_job(jobs, service, row, stopped=lambda: False, authorized=lambda: True):
    def checkpoint():
        if stopped():
            raise ValueError('interrupted')
        if not authorized():
            raise ValueError('access_revoked')
        if not jobs.touch(row):
            raise ValueError('job_no_longer_active')
    try:
        checkpoint()
        expected = {row['_id']: MemoryAnswerService.dependency(row)}
        result = service.save(row['user_uid'], [row], expected_snapshot=expected,
            checkpoint=checkpoint, write_guard=lambda: jobs.running_query(row))
        checkpoint()
        jobs.finish(row, 'succeeded', reused=result[0]['state'] == 'reused')
    except Exception as exc:
        known = {'interrupted', 'access_revoked', 'job_no_longer_active', 'sources_changed', 'input_limit',
            'invalid_result', 'not_configured', 'rate_limited', 'connect_timeout', 'read_timeout',
            'timeout', 'network_error', 'configuration_rejected', 'provider_unavailable', 'invalid_response'}
        reason = exc.reason if isinstance(exc, GeminiError) else str(exc)
        jobs.finish(row, 'failed', error=reason if reason in known else 'reading_failed')
