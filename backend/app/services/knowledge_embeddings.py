"""Explicit knowledge vectors only: original answer spans, no tree/LLM summarization."""
import hashlib
from datetime import datetime, timezone
from uuid import UUID

from app.repositories.knowledge import identifier
from app.repositories.knowledge_embedding_jobs import SPLIT_VERSION
from app.services.answer_provenance import parse_answer
from app.services.embeddings import DIMENSIONS, MAX_INPUT_BYTES, MODEL, PROFILE, EmbeddingError, normalize
from app.services.memory_capture import digest
from app.services.memory_embeddings import MemoryEmbeddingService

class KnowledgeEmbeddingError(ValueError):
    pass


def split_passage(text):
    """Return lossless codepoint offsets; only entirely whitespace chunks are omitted."""
    if not isinstance(text, str) or not text.strip():
        raise KnowledgeEmbeddingError('invalid_input')
    try: text.encode('utf-8')
    except UnicodeError: raise KnowledgeEmbeddingError('invalid_input') from None
    start = 0
    while start < len(text):
        size, end, boundary = 0, start, None
        for pos in range(start, len(text)):
            amount = len(text[pos].encode('utf-8'))
            if size + amount > MAX_INPUT_BYTES: break
            size += amount
            end = pos + 1
            if text[pos] in '。！？.!?\n': boundary = end
        if end < len(text) and boundary is not None: end = boundary
        if end <= start: raise KnowledgeEmbeddingError('invalid_input')
        chunk = text[start:end]
        if chunk.strip(): yield start, end, chunk
        start = end


class KnowledgeEmbeddingService:
    def __init__(self, knowledge, repository, embedder):
        self.knowledge, self.repository, self.embedder = knowledge, repository, embedder

    def snapshot(self, uid, request_id):
        if not isinstance(uid, str) or not uid.strip(): raise KnowledgeEmbeddingError('owner_required')
        try:
            if str(UUID(request_id)) != request_id: raise ValueError()
            row = self.knowledge.eligible_item(uid, request_id)
            if (row.get('user_uid') != uid or row.get('deleted_at') is not None
                    or row['_id'] != identifier(uid, request_id) or row['request_id'] != request_id):
                raise ValueError()
            snapshot = row['snapshot']
            fingerprint = digest({**snapshot, 'created_at': snapshot['created_at'].isoformat()})
            if fingerprint != row['source_fingerprint']: raise ValueError()
            answer = parse_answer(snapshot['answer'], snapshot.get('processing'))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise KnowledgeEmbeddingError('source_unavailable') from None
        parts = []
        for index, passage in enumerate(answer.passages):
            for start, end, text in split_passage(passage.text):
                metadata = {'user_uid': uid, 'knowledge_id': row['_id'], 'request_id': request_id,
                    'source_fingerprint': fingerprint, 'passage_index': index, 'start': start, 'end': end,
                    'basis': passage.basis, 'split_version': SPLIT_VERSION,
                    'text_hash': hashlib.sha256(text.encode()).hexdigest(), 'profile': PROFILE,
                    'task': 'RETRIEVAL_DOCUMENT', 'model': MODEL, 'dimensions': DIMENSIONS}
                metadata['_id'] = digest(['knowledge-embedding-v1', metadata])
                parts.append((metadata, text))
        if not parts or len(parts) > 100: raise KnowledgeEmbeddingError('input_limit')
        return row, parts

    def recheck(self, uid, request_id, expected):
        try: current = self.snapshot(uid, request_id)[1]
        except KnowledgeEmbeddingError: raise KnowledgeEmbeddingError('sources_changed') from None
        if current != expected: raise KnowledgeEmbeddingError('sources_changed')

    @staticmethod
    def validate(document, metadata):
        try: return MemoryEmbeddingService.validate(document, metadata)
        except (ValueError, TypeError, KeyError):
            raise KnowledgeEmbeddingError('invalid_cache') from None

    def plan(self, uid, request_id):
        row, parts = self.snapshot(uid, request_id)
        cached = {doc['_id']: doc for doc in self.repository.get_many(uid, [m['_id'] for m, _ in parts])
                  if doc.get('user_uid') == uid}
        actions = []
        for metadata, _ in parts:
            doc = cached.get(metadata['_id'])
            if doc is not None: self.validate(doc, metadata)
            actions.append({**metadata, 'action': 'reuse' if doc is not None else 'generate'})
        self.recheck(uid, request_id, parts)
        return {'knowledge_id': row['_id'], 'request_id': request_id, 'chunks': actions,
            'planned_provider_calls_max': sum(a['action'] == 'generate' for a in actions)}

    def save(self, uid, request_id, *, max_calls=5, checkpoint=lambda: None):
        if type(max_calls) is not int or not 0 <= max_calls <= 20:
            raise KnowledgeEmbeddingError('invalid_budget')
        checkpoint()
        _, parts = self.snapshot(uid, request_id)
        cached = {doc['_id']: doc for doc in self.repository.get_many(uid, [m['_id'] for m, _ in parts])
                  if doc.get('user_uid') == uid}
        for metadata, _ in parts:
            if metadata['_id'] in cached: self.validate(cached[metadata['_id']], metadata)
        if sum(m['_id'] not in cached for m, _ in parts) > max_calls:
            raise KnowledgeEmbeddingError('call_budget_exceeded')
        generated = 0
        for metadata, text in parts:
            checkpoint()
            self.recheck(uid, request_id, parts)
            if metadata['_id'] in cached: continue
            result = self.embedder.document(text)
            generated += 1
            if (result.profile != PROFILE or result.task != 'RETRIEVAL_DOCUMENT'
                    or result.text_hash != metadata['text_hash']):
                raise KnowledgeEmbeddingError('embedding_mismatch')
            vector = list(normalize(list(result.vector)))
            self.recheck(uid, request_id, parts)
            checkpoint()
            saved = self.repository.create_once({**metadata, 'vector': vector, 'created_at': datetime.now(timezone.utc)})
            self.validate(saved, metadata)
            self.recheck(uid, request_id, parts)
        return {'chunk_count': len(parts), 'generated_count': generated, 'reused_count': len(parts)-generated}

    def current_many(self, uid, request_ids):
        if (not uid or len(request_ids) > 30 or len(set(request_ids)) != len(request_ids)):
            raise KnowledgeEmbeddingError('invalid_batch')
        expected = {}
        for rid in request_ids:
            try: expected[rid] = self.snapshot(uid, rid)[1]
            except KnowledgeEmbeddingError as exc:
                if str(exc) != 'source_unavailable': raise
        by_id = {m['_id']: m for parts in expected.values() for m, _ in parts}
        cached = self.repository.get_many(uid, list(by_id)) if by_id else []
        output = {}
        for doc in cached:
            metadata = by_id.get(doc.get('_id'))
            if metadata is None or doc.get('user_uid') != uid: continue
            try: self.validate(doc, metadata)
            except (KnowledgeEmbeddingError, EmbeddingError): continue
            output[doc['_id']] = doc
        for rid, parts in expected.items(): self.recheck(uid, rid, parts)
        return output
