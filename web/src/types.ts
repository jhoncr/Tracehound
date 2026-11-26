export type ChunkType = "prose" | "log";

export interface MatchedSnippet {
  chunk_index: number;
  total_chunks: number;
  chunk_type: ChunkType;
  text: string;
  score: number;
}

export interface SearchHitGroup {
  parent_doc_id: string;
  source_type: string;
  external_id: string;
  title: string;
  url: string;
  updated_at: string;
  score: number;
  metadata: Record<string, unknown>;
  snippets: MatchedSnippet[];
}

export interface SearchResponse {
  query: string;
  took_ms: number;
  total_returned: number;
  results: SearchHitGroup[];
}

export interface SearchRequestPayload {
  query: string;
  source_types?: string[] | null;
  filters?: Record<string, string | string[]>;
  date_from?: string | null;
  date_to?: string | null;
  limit?: number;
  group_by_doc?: boolean;
  group_size?: number;
}

export interface SourceStatus {
  source_name: string;
  last_run_status: string;
  last_success_at: string | null;
  last_error: string | null;
  doc_count: number;
  chunk_count: number;
  dlq_count: number;
}

export interface SourcesResponse {
  active_collection: string;
  embedding_model: string;
  llm_enabled: boolean;
  reranker_enabled?: boolean;
  sources: SourceStatus[];
}

export interface AnswerRequestPayload {
  query: string;
  source_types?: string[] | null;
  filters?: Record<string, string | string[]>;
  date_from?: string | null;
  date_to?: string | null;
  limit?: number;
  stream: boolean;
}

export interface AnswerCitation {
  index: number;
  parent_doc_id: string;
  title: string;
  url: string;
  source_type: string;
  chunk_index: number;
}

export type AnswerStreamEvent =
  | {
      type: "citations";
      model: string;
      citations: AnswerCitation[];
    }
  | {
      type: "delta";
      text: string;
    }
  | {
      type: "error";
      message: string;
    }
  | {
      type: "done";
    };

export interface DocumentChunk {
  chunk_index: number;
  total_chunks: number;
  chunk_type: ChunkType;
  text: string;
  title: string;
  source_type: string;
  url: string;
}

export interface DocumentContextResponse {
  parent_doc_id: string;
  chunks: DocumentChunk[];
}

export type FeedbackSignal = "thumbs_up" | "thumbs_down" | "click";

export interface FeedbackPayload {
  query: string;
  signal: FeedbackSignal;
  parent_doc_id?: string | null;
  comment?: string | null;
}

export interface DLQItem {
  id: number;
  source_name: string;
  parent_doc_id: string;
  error_message: string;
  retry_count: number;
  next_retry_at: string | null;
  updated_at: string | null;
}

export interface DLQResponse {
  collection: string;
  items: DLQItem[];
}

export interface DLQRetryRequest {
  source?: string | null;
  parent_doc_ids?: string[] | null;
}

export interface DLQRetryResponse {
  retried: number;
}

export interface ModelHealthStatus {
  ok: boolean;
  provider: string;
  model: string;
  endpoint: string;
  model_found: boolean | null;
  latency_ms: number | null;
  detail: string;
}

export interface ModelsHealthResponse {
  ok: boolean;
  embedding: ModelHealthStatus | null;
  llm: ModelHealthStatus | null;
  reranker: ModelHealthStatus | null;
}

export interface SyncTriggerResponse {
  status?: string;
  sync_request_id?: number;
  source?: string;
  full_backfill?: boolean;
}

export type RecencyOption = "any" | "24h" | "7d" | "30d" | "90d";

export interface MetadataFilters {
  component: string;
  status: string;
  author: string;
}

export type ActiveTab = "search" | "admin";
