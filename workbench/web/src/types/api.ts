/**
 * Step-0 Version-Locked Gateway Wire Contracts (TRD §7.1).
 *
 * Canonical TypeScript mirror of `workbench_gateway/schemas.py`.
 * Re-exports the locked HTTP request/response types from `contracts.ts` under
 * both the TRD §7.1 canonical names and existing Workbench names.
 */

export type {
  GatewayCatalogResponse as CatalogResponse,
  GatewayCatalogResponse,
  ModelCapabilityOverride,
  RoomTemplate,
  OrgSkill,
  OrgSkillFileEntry,
  OrgMcpServer,
  SearchSourceInfo,
  SearchCapabilitiesResponse,
  SearchQueryRequest as NormalizedSearchRequest,
  SearchQueryRequest,
  SearchSnippet,
  SearchHit,
  SearchQueryResponse as NormalizedSearchResponse,
  SearchQueryResponse,
  DocumentChunk,
  DocumentContextResponse as NormalizedDocumentResponse,
  DocumentContextResponse,
  SearchAnswerRequest,
  SearchAnswerCitation,
  SearchAnswerResponse,
  SearchFeedbackRequest,
} from "./contracts";

export type SearchAnswerStreamEvent =
  | { event: "citations"; citations: import("./contracts").SearchAnswerCitation[] }
  | { event: "delta"; text: string }
  | { event: "error"; detail: string }
  | { event: "done"; ok: boolean; answer?: string; model?: string; took_ms?: number };
