import type { SummarySource } from './topic-summary'
export interface KnowledgeReference { knowledge_id: string; passage_index: number }
export interface KnowledgeSource extends KnowledgeReference {
  request_id: string
  question: string
  text: string
  basis: string
  sources: SummarySource[]
  knowledge_sources: KnowledgeReference[]
}
