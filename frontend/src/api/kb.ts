import { api } from "./client";

export type KbLang = "ru" | "kk" | "en";
export type DocStatus = "draft" | "active" | "archived";

/** Which half of the knowledge base an entry lives in.
 *  `qa` — «Вопрос — ответ»: the model picks the entry by its name and
 *  reads it whole. `document` — «Документы»: long texts the bot looks
 *  through for the relevant part. Moving an entry between the two is a
 *  plain PATCH of this field. */
export type KbSection = "qa" | "document";

export interface KbDocument {
  id: number;
  title: string;
  /** English name the bot matches against; never shown to a customer. */
  search_name: string | null;
  section: KbSection;
  category: string | null;
  language: KbLang;
  status: DocStatus;
  version: number;
  is_searchable: boolean;
  valid_until: string | null;
  index_state: string;
  index_error: string | null;
  chunk_count: number;
  updated_at: string;
}

export interface KbDocumentDetail extends KbDocument {
  body: string;
  created_at: string;
}

/** Result of a paid panel action: the updated entry and what the click
 *  cost, because every paid button in this panel says its price. */
export interface SearchNameResult {
  item: KbDocumentDetail;
  cost_kzt: string;
}

export const listDocuments = (params?: { section?: KbSection; status?: string }) => {
  const query = new URLSearchParams();
  if (params?.section) query.set("section", params.section);
  if (params?.status) query.set("status", params.status);
  const suffix = query.toString();
  return api<{ items: KbDocument[] }>(
    "GET",
    `/api/kb/documents${suffix ? `?${suffix}` : ""}`,
  );
};

export const getDocument = (id: number) =>
  api<KbDocumentDetail>("GET", `/api/kb/documents/${id}`);

export const createDocument = (payload: {
  title: string;
  body: string;
  section: KbSection;
  search_name?: string | null;
  category?: string | null;
  language?: KbLang;
  status?: DocStatus;
  is_searchable?: boolean;
  valid_until?: string | null;
}) => api<KbDocumentDetail>("POST", "/api/kb/documents", payload);

export const updateDocument = (
  id: number,
  payload: Partial<{
    title: string;
    search_name: string | null;
    section: KbSection;
    body: string;
    category: string | null;
    language: KbLang;
    status: DocStatus;
    is_searchable: boolean;
    valid_until: string | null;
  }>,
) => api<KbDocumentDetail>("PATCH", `/api/kb/documents/${id}`, payload);

export const deleteDocument = (id: number) =>
  api<void>("DELETE", `/api/kb/documents/${id}`);

export const reindexDocument = (id: number) =>
  api<KbDocumentDetail>("POST", `/api/kb/documents/${id}/reindex`, {});

/** Paid: the model writes the English «Название для поиска». The owner
 *  sees the result in the field and may overwrite it by hand. */
export const generateSearchName = (id: number) =>
  api<SearchNameResult>("POST", `/api/kb/documents/${id}/search-name`, {});

export const listChunks = (id: number) =>
  api<{
    items: {
      id: number;
      chunk_index: number;
      content: string;
      token_count: number;
      embedding_model: string;
    }[];
  }>("GET", `/api/kb/documents/${id}/chunks`);

export const documentLog = (id: number) =>
  api<{
    items: {
      step: string;
      status: string;
      detail: string | null;
      tokens_used: number;
      created_at: string;
    }[];
  }>("GET", `/api/kb/documents/${id}/log`);

export interface SearchHit {
  chunk_id: number;
  document_id: number;
  title: string;
  content: string;
  score: number;
}

export interface SearchResult {
  faq_hit: string | null;
  faq_language_miss: boolean;
  detected_language: KbLang;
  hits: SearchHit[];
}

export const searchPreview = (query: string) =>
  api<SearchResult>("POST", "/api/kb/search", { query });
