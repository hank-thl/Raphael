"""Explicit bookmarks of currently valid saved answers. No model calls or capture jobs."""
from app.services.memory_capture import digest
from app.repositories.knowledge_jobs import KnowledgeJobs
from app.services.knowledge_reading import current_tree, SAFE_ERRORS


class KnowledgeService:
    def __init__(self, repository, conversations):
        self.repository, self.conversations = repository, conversations

    def source(self, uid, request_id):
        row = self.conversations.repository.get(uid, request_id)
        if row is None or row.get('user_uid') != uid:
            raise ValueError('source_unavailable')
        public = self.conversations.public(uid, [row])
        if not public or public[0]['state'] != 'succeeded' or public[0]['answer'] is None:
            raise ValueError('source_unavailable')
        # Preserve original passage basis and exact citations, without reclassifying them.
        snapshot = {key: row.get(key) for key in ('question', 'answer', 'processing', 'created_at',
            'inputs', 'record_inputs', 'source_record_id')}
        # Datetimes are serialized explicitly; do not expose database metadata to clients.
        fingerprint = digest({**snapshot, 'created_at': snapshot['created_at'].isoformat()})
        return snapshot, fingerprint

    def status(self, uid, request_id):
        row = self.repository.get(uid, request_id)
        if row is None or row.get('deleted_at') is not None:
            return {'saved': False}
        _, fingerprint = self.source(uid, request_id)
        saved = row['source_fingerprint'] == fingerprint
        return {'saved': saved}

    def save(self, uid, request_id):
        snapshot, fingerprint = self.source(uid, request_id)
        existing = self.repository.get(uid, request_id)
        if existing and existing['source_fingerprint'] != fingerprint:
            raise ValueError('source_conflict')
        row = self.repository.save(uid, request_id, snapshot, fingerprint)
        KnowledgeJobs(self.repository.collection).enqueue(row)
        # Fresh validation after the write. No stale answer content is returned.
        return self.status(uid, request_id)

    def remove(self, uid, request_id):
        # Allow removing a bookmark even after its source becomes invalid.
        self.repository.remove(uid, request_id)
        return {'saved': False}

    def eligible_item(self, uid, request_id):
        row = self.repository.get(uid, request_id)
        if not row or row.get('user_uid') != uid or row.get('deleted_at') is not None:
            raise ValueError('source_unavailable')
        _, fingerprint = self.source(uid, request_id)
        if fingerprint != row['source_fingerprint']: raise ValueError('source_unavailable')
        return row

    def item(self, uid, request_id, model):
        row = self.eligible_item(uid, request_id)
        tree = current_tree(row, model)
        job = row.get('reading_processing', {})
        return {'id': row['_id'], 'request_id': row['request_id'], 'created_at': row['created_at'],
            'question': row['snapshot']['question'], 'answer': row['snapshot']['answer'],
            'processing': row['snapshot'].get('processing'), 'reading_tree': tree,
            'reading_state': 'succeeded' if tree else ('failed' if job.get('state') == 'succeeded' else job.get('state', 'not_requested')),
            'generated_at': row.get('reading_tree', {}).get('generated_at') if tree else None,
            'reading_error': job.get('error') if job.get('error') in SAFE_ERRORS else None}

    def page(self, uid, limit, cursor, model, *, topic=None, unclassified=False):
        from app.repositories.conversations import encode_cursor
        rows = self.repository.page(uid, limit, cursor)
        items = []
        for row in rows[:limit]:
            try: item = self.item(uid, row['request_id'], model)
            except ValueError: continue
            names = item['reading_tree']['topics'] if item['reading_tree'] else []
            if topic is not None and topic not in names: continue
            if unclassified and names: continue
            items.append(item)
        return {'items': items, 'next_cursor': encode_cursor(rows[limit-1]) if len(rows) > limit else None}

    def request_reading(self, uid, request_id, model):
        row = self.eligible_item(uid, request_id)
        if current_tree(row, model): return {'queued': False}
        jobs = KnowledgeJobs(self.repository.collection)
        jobs.expire(uid)
        row = self.eligible_item(uid, request_id)
        return {'queued': jobs.enqueue(row, retry=True) is not None}
