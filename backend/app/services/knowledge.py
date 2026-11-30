"""Explicit bookmarks of currently valid saved answers. No model calls or capture jobs."""
from app.services.memory_capture import digest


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
        self.repository.save(uid, request_id, snapshot, fingerprint)
        # Fresh validation after the write. No stale answer content is returned.
        return self.status(uid, request_id)

    def remove(self, uid, request_id):
        # Allow removing a bookmark even after its source becomes invalid.
        self.repository.remove(uid, request_id)
        return {'saved': False}
