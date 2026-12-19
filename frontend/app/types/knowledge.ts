import type { ConversationTurn } from './conversation'
export interface KnowledgeNode {
  node_id: number
  parent_id: number | null
  text: string
  source_passage_indexes: number[]
}
export interface KnowledgeTree { title: string; topics: string[]; nodes: KnowledgeNode[] }
export interface KnowledgeItem {
  id: string
  request_id: string
  created_at: string
  question: string
  answer: NonNullable<ConversationTurn['answer']>
  processing: { model?: string } | null
  reading_tree: KnowledgeTree | null
  reading_state: string
  generated_at: string | null
}
export interface KnowledgePage { items: KnowledgeItem[]; next_cursor: string | null }
