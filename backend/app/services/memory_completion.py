"""User-visible completion includes valid reading trees; capture jobs remain independent."""
import re

from app.repositories.reading_jobs import ReadingJobsRepository, PROMPT_VERSION, CONTRACT_VERSION
from app.schemas.record import MemoryJobStatus, memory_status_response
from app.services.memory_reading import MemoryReadingService


class MemoryCompletionService:
    def __init__(self, reader, model):
        self.reader = reader
        self.readings = MemoryReadingService(reader, None, model)

    def load(self, uid, records):
        ids = set()
        for row in records:
            if row.get('user_uid') != uid:
                raise ValueError('owner_mismatch')
            job = row.get('ai_processing', {})
            if job.get('state') == 'succeeded':
                for route in job.get('routing', []):
                    mid = route.get('memory_id')
                    if isinstance(mid, str) and re.fullmatch('[a-f0-9]{64}', mid):
                        ids.add(mid)
        if len(ids) > 3000:
            raise ValueError('status_limit')
        if not ids:
            return {}
        rows = list(self.reader.memories.collection.find(
            {'user_uid': uid, 'lifecycle': 'candidate', '_id': {'$in': sorted(ids)}}))
        eligible = self.reader.get_eligible_many(uid, rows)
        return {row['_id']: row for row in eligible if row.get('user_uid') == uid and row['_id'] in ids}

    def status(self, row, memories):
        base = memory_status_response(row)
        if base.state != 'succeeded':
            return base
        routes = row['ai_processing'].get('routing', [])
        # skip/context-only/noise legitimately produces no Memory and needs no tree.
        if not routes:
            return base
        waiting, error = False, None
        for route in routes:
            memory = memories.get(route.get('memory_id'))
            if memory is None:
                error = 'memory_unavailable'
                continue
            if self.readings.current(memory):
                continue
            job = memory.get('reading_processing', {})
            current = (job.get('revision') == memory['revision'] and job.get('prompt_version') == PROMPT_VERSION
                and job.get('contract_version') == CONTRACT_VERSION)
            if current and job.get('state') in {'pending', 'running'}:
                waiting = True
            else:
                error = 'reading_failed' if job.get('state') == 'failed' else 'reading_unavailable'
        return MemoryJobStatus(state='failed' if error else 'running' if waiting else 'succeeded',
            attempts=base.attempts, error=error)

    def statuses(self, uid, records):
        memories = self.load(uid, records)
        return {str(row['_id']): self.status(row, memories) for row in records}

    def retry(self, uid, record):
        memories = self.load(uid, [record])
        if self.status(record, memories).state != 'failed':
            raise ValueError('reading_not_retryable')
        ids = {r.get('memory_id') for r in record['ai_processing'].get('routing', [])}
        if any(mid not in memories for mid in ids):
            raise ValueError('memory_unavailable')
        jobs, queued = ReadingJobsRepository(self.reader.memories.collection), 0
        for mid in ids:
            jobs.expire(uid, mid)
            fresh = self.reader.get_eligible(uid, mid)
            if fresh is None or fresh.get('user_uid') != uid:
                raise ValueError('memory_unavailable')
            if not self.readings.current(fresh) and jobs.request(uid, fresh) is not None:
                queued += 1
        if not queued:
            raise ValueError('reading_not_retryable')
        return self.statuses(uid, [record])[str(record['_id'])]


def build_completion(db, settings):
    if not settings.memory_reading_enabled:
        return None  # Preserve opt-out deployments' legacy capture-only display.
    from app.repositories.analyses import AnalysesRepository
    from app.repositories.memories import MemoriesRepository
    from app.services.memory_capture import MemoryCaptureService
    from app.services.memory_versions import MemoryVersionsService
    reader = MemoryVersionsService(MemoryCaptureService(db['records'], AnalysesRepository(db['analyses']), None, ''),
        MemoriesRepository(db['memories']))
    return MemoryCompletionService(reader, settings.gemini_model)
