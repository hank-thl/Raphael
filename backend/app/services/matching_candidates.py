"""Bounded recent + semantic candidates for new-message matching, never a merge decision."""
from itertools import zip_longest

from pymongo.errors import PyMongoError

from app.services.embeddings import MAX_INPUT_BYTES, EmbeddingError
from app.services.memory_answer import MemoryAnswerService
from app.services.memory_capture import CaptureError
from app.services.memory_embeddings import MemoryEmbeddingError
from app.services.memory_search import MemorySearchError

SELECTION_VERSION = 'matching-retrieval-v1'


class MatchingCandidates:
    def __init__(self, versions, search, allowed_uids, *, check_index=lambda: None):
        self.versions, self.search = versions, search
        self.allowed_uids, self.check_index = frozenset(allowed_uids), check_index

    def enabled_for(self, uid):
        return uid in self.allowed_uids

    @staticmethod
    def is_self(memory, candidate_id):
        return any(v['candidate_id'] == candidate_id for v in memory['versions'])

    def select(self, uid, candidate, recent, *, checkpoint=lambda: None):
        if not self.enabled_for(uid):
            raise CaptureError('matching_search_forbidden')
        checkpoint()
        info = {'version': SELECTION_VERSION, 'query_attempts': 0, 'recent_count': len(recent),
            'semantic_count': 0, 'incomplete': False, 'reason': None}
        semantic = []
        text = candidate['text']
        if len(text.encode('utf-8')) > MAX_INPUT_BYTES:
            info.update(incomplete=True, reason='query_input_limit')
        else:
            try:
                self.check_index()
                checkpoint()
                info['query_attempts'] = 1
                result = self.search.search(uid, text, limit=5)
                checkpoint()
                info.update(candidate_count=result['candidate_count'], rejected_count=result['rejected_count'])
                if result.get('candidate_cap_reached') or result['rejected_count'] or not result['results']:
                    info.update(incomplete=True, reason='search_coverage_incomplete')
                for hit in result['results']:
                    memory = self.versions.get_eligible(uid, hit['memory_id'])
                    if (memory is None or memory.get('user_uid') != uid or memory.get('lifecycle') != 'candidate'
                            or memory['revision'] != hit['revision']
                            or MemoryAnswerService.dependency(memory)['fingerprint'] != hit['fingerprint']):
                        info.update(incomplete=True, reason='candidate_changed')
                        continue
                    if not self.is_self(memory, candidate['_id']):
                        semantic.append(memory)
                # Recent memories need not have a vector yet. Keep them, but do not
                # mistake incomplete vector coverage for proof of a new event.
                if recent:
                    cached = self.search.embeddings.current_many(uid, [m['_id'] for m in recent])
                    if len(cached) < len(recent):
                        info.update(incomplete=True, reason='recent_vectors_missing')
            except (EmbeddingError, MemoryEmbeddingError, MemorySearchError, PyMongoError):
                raise CaptureError('matching_search_unavailable') from None
        merged, seen = [], set()
        for pair in zip_longest(semantic, recent):
            for memory in pair:
                if memory is not None and memory['_id'] not in seen and not self.is_self(memory, candidate['_id']):
                    seen.add(memory['_id']); merged.append(memory)
        info['semantic_count'] = len(semantic)
        info['pool'] = [{'memory_id': m['_id'], 'revision': m['revision'],
            'recent': any(r['_id'] == m['_id'] for r in recent),
            'semantic': any(r['_id'] == m['_id'] for r in semantic)} for m in merged]
        return merged, info

    def recheck(self, uid, memories):
        for expected in memories:
            current = self.versions.get_eligible(uid, expected['_id'])
            if (current is None or current.get('user_uid') != uid or current.get('lifecycle') != 'candidate'
                    or MemoryAnswerService.dependency(current) != MemoryAnswerService.dependency(expected)):
                raise CaptureError('sources_changed')
