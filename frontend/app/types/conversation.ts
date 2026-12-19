import type { SummarySource } from './topic-summary'
import type { KnowledgeReference } from './knowledge-reference'

export interface ConversationTurn {
  id: string
  request_id: string
  question: string
  state: 'running' | 'succeeded' | 'failed' | 'invalid'
  answer: { passages: { text: string; basis: 'explicit' | 'contextual' | 'inferred' | 'limitation' | 'general' | 'knowledge'; sources: SummarySource[]; knowledge_sources?: KnowledgeReference[] }[]; insufficient_information: boolean } | null
  error: string | null
  retrieval_mode?: 'atlas' | 'direct' | null
  created_at: string
  updated_at: string
}
export interface ConversationPage { items: ConversationTurn[]; next_cursor: string | null }
