"""Mixed citations: AI archives are not personal Record evidence."""
from typing import Literal
from pydantic import Field
from app.schemas.extraction import StrictModel
from app.schemas.memory_answer import AnswerPassage, MemoryAnswer

VERSION = 'memory-answer-v3'


class KnowledgeReference(StrictModel):
    knowledge_id: str = Field(pattern=r'^[a-f0-9]{64}$')
    passage_index: int = Field(ge=0, le=9)


class MixedPassage(AnswerPassage):
    basis: Literal['explicit', 'contextual', 'inferred', 'limitation', 'general', 'knowledge']
    knowledge_sources: list[KnowledgeReference] = Field(max_length=20)


class MixedAnswer(StrictModel):
    passages: list[MixedPassage] = Field(min_length=1, max_length=10)
    insufficient_information: bool

    def validate_sources(self, memories, knowledge):
        allowed = {}
        for item in knowledge:
            for index in item['passage_indexes']:
                passages = item['snapshot']['answer']['passages']
                if type(index) is not int or not 0 <= index < len(passages): raise ValueError('Invalid knowledge input')
                allowed[(item['_id'], index)] = passages[index]
        for passage in self.passages:
            refs = [(ref.knowledge_id, ref.passage_index) for ref in passage.knowledge_sources]
            if len(set(refs)) != len(refs) or any(ref not in allowed for ref in refs):
                raise ValueError('Invalid knowledge citations')
            if passage.basis == 'knowledge':
                if not refs or passage.sources: raise ValueError('Archive claims require knowledge citations only')
            else:
                # Personal claims still require direct personal evidence, even if
                # the quoted AI answer itself previously referred to a Memory.
                MemoryAnswer(passages=[AnswerPassage.model_validate(passage.model_dump(exclude={'knowledge_sources'}))],
                    insufficient_information=self.insufficient_information).validate_sources(memories)
            if passage.basis == 'general' and any(allowed[ref]['basis'] != 'general' for ref in refs):
                raise ValueError('Personal AI interpretation cannot become general knowledge')
        if not memories and not self.insufficient_information and any(
                p.basis not in {'knowledge', 'general', 'limitation'} for p in self.passages):
            raise ValueError('Personal evidence required')
