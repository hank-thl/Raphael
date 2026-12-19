"""AI-answer trees cite answer passages, never fabricated personal Record IDs."""
from pydantic import Field
from app.schemas.extraction import StrictModel
from app.services.topics import normalize_topics

PROMPT_VERSION = 'knowledge-tree-v1-zh'
CONTRACT_VERSION = 'knowledge-tree-v1'


class KnowledgeNode(StrictModel):
    node_id: int = Field(ge=1, le=20)
    parent_id: int | None
    text: str = Field(min_length=1, max_length=1200)
    source_passage_indexes: list[int] = Field(min_length=1, max_length=10)


class KnowledgeTree(StrictModel):
    title: str = Field(min_length=1, max_length=160)
    topics: list[str] = Field(min_length=1, max_length=8)
    nodes: list[KnowledgeNode] = Field(min_length=1, max_length=20)

    def validate_passages(self, answer):
        self.topics = normalize_topics(self.topics)
        if not self.title.strip(): raise ValueError('invalid_tree')
        depths = {}
        for node in self.nodes:
            refs = node.source_passage_indexes
            if (node.node_id in depths or not node.text.strip() or len(set(refs)) != len(refs)
                    or any(i < 0 or i >= len(answer['passages']) for i in refs)):
                raise ValueError('invalid_tree')
            if node.parent_id is not None and node.parent_id not in depths:
                raise ValueError('invalid_tree')
            depth = depths.get(node.parent_id, 0) + 1
            if depth > 4: raise ValueError('invalid_tree')
            depths[node.node_id] = depth
