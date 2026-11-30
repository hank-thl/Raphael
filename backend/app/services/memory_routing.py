"""Explicit routing orchestration; no public API or private-data trigger."""
from app.schemas.extraction import ExtractionResult
from app.schemas.matching import MatchDecision
from app.services.memory_capture import evidence_snapshots, CaptureError, digest, snapshots
from app.services.memory_matching import MATCH_VERSION
from app.services.matching_candidates import SELECTION_VERSION


class MemoryRoutingService:
    def __init__(self, capture, versions, matcher, plans, candidates=None):
        self.capture, self.versions, self.matcher, self.plans = capture, versions, matcher, plans
        self.candidates = candidates

    def recent(self, uid, candidate_id):
        selected = []
        for row in self.versions.memories.recent(uid):
            memory = self.versions.get_eligible(uid, row['_id'])
            if memory is None:
                continue
            # Do not match an incoming candidate back to itself on retries.
            if any(v['candidate_id'] == candidate_id for v in memory['versions']):
                continue
            selected.append(memory)
            if len(selected) == 5:
                break
        return selected

    def route(self, uid, analysis_id, candidate_id, *, checkpoint=lambda: None):
        checkpoint()
        analysis, candidate = self.versions.candidate(uid, analysis_id, candidate_id)
        key = digest([MATCH_VERSION, uid, analysis_id, candidate_id])
        plan = self.plans.get(uid, key)
        retrieval_key = digest([SELECTION_VERSION, key])
        if plan is None:
            plan = self.plans.get(uid, retrieval_key)
            if plan is not None:
                key = retrieval_key
        retrieved = self.candidates is not None and self.candidates.enabled_for(uid)
        if plan is None:
            memories = self.recent(uid, candidate_id)
            retrieval = None
            if retrieved:
                key = retrieval_key
                checkpoint()
                memories, retrieval = self.candidates.select(uid, candidate, memories, checkpoint=checkpoint)
                checkpoint()
            source_ids = {row['record_id'] for row in evidence_snapshots(analysis)[1:]}
            if len(source_ids) > 5:
                raise CaptureError('matching_context_limit')
            options, selected, skipped = [], [], 0
            for memory in memories:
                if len(selected) == 5:
                    if retrieved:
                        skipped += 1
                    continue
                latest = memory['versions'][-1]
                required = {source['record_id'] for source in latest['content']['evidence']['sources']}
                combined = (source_ids | required) - {analysis['target_record_id']}
                if len(combined) > 5:
                    # Keep evidence complete. Do not let unrelated multi-source
                    # candidates abort an otherwise valid incoming analysis.
                    skipped += 1
                    continue
                options.append({'memory_id': memory['_id'], 'revision': memory['revision'],
                                'content': latest['content']})
                selected.append(memory)
                source_ids = combined
            selection = {'version': 'matching-source-budget-v1', 'considered_count': len(memories),
                         'included_count': len(selected), 'skipped_count': skipped,
                         'context_record_count': len(source_ids)}
            if retrieval is not None:
                selection['retrieval'] = retrieval
            memories = selected
            data = self.capture.load(uid, analysis['target_record_id'], sorted(source_ids), analysis['timezone'])
            decision = (self.matcher.decide(candidate, options, snapshots(data), data.target.record_id)
                        if options else MatchDecision(action='new', memory_id=None, merged=None))
            decision = MatchDecision.model_validate(decision.model_dump())
            checkpoint()
            if retrieved:
                self.candidates.recheck(uid, memories)
            if (skipped or (retrieval is not None and retrieval['incomplete'])) and decision.action == 'new':
                # Missing comparisons do not establish that this is a new event.
                decision = MatchDecision(action='uncertain', memory_id=None, merged=None,
                    decision_note='候選檢索或完整來源預算未涵蓋所有比較，先保留為獨立候選。')
            expected_revision = None
            result = None
            if decision.action == 'supplement':
                target = next((row for row in memories if row['_id'] == decision.memory_id), None)
                if target is None:
                    raise CaptureError('invalid_matching_target')
                old_ids = {s['record_id'] for s in target['versions'][-1]['content']['evidence']['sources']}
                new_ids = {s.record_id for s in decision.merged.evidence.sources}
                incoming_ids = {s['record_id'] for s in candidate['evidence']['sources']}
                if (not old_ids < new_ids or not new_ids <= old_ids | incoming_ids
                        or decision.merged.evidence.type == 'inferred'):
                    raise CaptureError('invalid_supplement_evidence')
                # Selection options are not evidence dependencies of the saved memory.
                data = self.capture.load(uid, analysis['target_record_id'],
                    sorted(new_ids - {analysis['target_record_id']}), analysis['timezone'])
                result = ExtractionResult(content_type=analysis['analysis']['content_type'], memory_action='extract',
                    context_required=True, context_record_ids=[r.record_id for r in data.context], items=[decision.merged])
                result.validate_sources(data)
                expected_revision = target['revision']
            checkpoint()
            plan = self.plans.create_once({'_id': key, 'user_uid': uid, 'match_version': MATCH_VERSION,
                'selection': selection,
                'decision': decision.model_dump(), 'expected_revision': expected_revision,
                'sources': snapshots(data), 'timezone': data.timezone,
                'result': result.model_dump() if result else None, 'content_type_id': analysis['content_type_id']})
        # Replays apply the persisted decision, not a new model judgment.
        self.versions.candidate(uid, analysis_id, candidate_id)
        checkpoint()
        decision = MatchDecision.model_validate(plan['decision'])
        if decision.action != 'supplement':
            memory = self.versions.create(uid, analysis_id, candidate_id)
            if self.versions.get_eligible(uid, memory['_id']) is None:
                raise CaptureError('memory_no_longer_eligible')
            return {'action': decision.action, 'memory_id': memory['_id'], 'revision': memory['revision']}
        source_ids = [row['record_id'] for row in plan['sources']]
        data = self.capture.load(uid, source_ids[0], source_ids[1:], plan['timezone'])
        if snapshots(data) != plan['sources']:
            raise CaptureError('sources_changed')
        merged_analysis = self.capture.persist(uid, data, ExtractionResult.model_validate(plan['result']),
            plan['content_type_id'], digest([key, 'merged']),
            {**analysis['processing'], 'matching_version': MATCH_VERSION})
        checkpoint()
        memory, reused = self.versions.supplement(uid, decision.memory_id, plan['expected_revision'],
            merged_analysis['_id'], merged_analysis['memories'][0]['_id'])
        if self.versions.get_eligible(uid, memory['_id']) is None:
            raise CaptureError('memory_no_longer_eligible')
        return {'action': 'supplement', 'memory_id': memory['_id'], 'revision': memory['revision'], 'reused': reused}
