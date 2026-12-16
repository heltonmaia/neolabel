import { api } from './client';

export type ItemStatus = 'pending' | 'in_progress' | 'done' | 'reviewed';

export interface Item {
  id: number;
  project_id: number;
  payload: Record<string, unknown>;
  status: ItemStatus;
  created_at: string;
  assigned_to: number | null;
  review_note?: string | null;
}

export interface Annotation {
  id: number;
  item_id: number;
  annotator_id: number;
  value: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface ItemDetail extends Item {
  annotation: Annotation | null;
}

export async function bulkUpload(projectId: number, items: { payload: Record<string, unknown> }[]) {
  const { data } = await api.post<{ created: number }>(
    `/projects/${projectId}/items/bulk`,
    { items },
  );
  return data;
}

export async function listItems(projectId: number, limit = 500, offset = 0) {
  const { data } = await api.get<{ total: number; items: Item[] }>(
    `/projects/${projectId}/items`,
    { params: { limit, offset } },
  );
  return data;
}

// Pages through every item in the project. Used by the project page (so the
// assignee dropdown sees all distinct annotators) and by the annotator
// Prev/Next navigator (so it can walk the full queue). The backend caps each
// page at 500 (le=500), so we loop until we've accumulated `total`.
export async function listAllItems(projectId: number) {
  const PAGE = 500;
  const first = await listItems(projectId, PAGE, 0);
  const items = [...first.items];
  while (items.length < first.total) {
    const next = await listItems(projectId, PAGE, items.length);
    if (next.items.length === 0) break;
    items.push(...next.items);
  }
  return { total: first.total, items };
}

export async function getItem(id: number) {
  const { data } = await api.get<ItemDetail>(`/items/${id}`);
  return data;
}

// The pose page sends one save at a time per frame, so one that never gets an
// answer (a dropped connection) would hold back every later edit of the frame.
// Past this limit it counts as failed and the newest pose goes next.
const SAVE_TIMEOUT_MS = 20_000;

export async function saveAnnotation(itemId: number, value: Record<string, unknown>) {
  const { data } = await api.put<Annotation>(
    `/items/${itemId}/annotation`,
    { value },
    { timeout: SAVE_TIMEOUT_MS },
  );
  return data;
}

export async function deleteItem(itemId: number) {
  await api.delete(`/items/${itemId}`);
}

export async function clearAnnotation(itemId: number) {
  await api.delete(`/items/${itemId}/annotation`);
}

export type ReviewAction = 'approve' | 'unapprove' | 'send_back';

export async function reviewItem(
  itemId: number,
  action: ReviewAction,
  note?: string,
) {
  const { data } = await api.post<Item>(`/items/${itemId}/review`, {
    action,
    note: note ?? null,
  });
  return data;
}

export async function approveAllDone(projectId: number, sourceVideo?: string) {
  const { data } = await api.post<{ approved: number }>(
    `/projects/${projectId}/items/approve-all-done`,
    null,
    { params: sourceVideo ? { source_video: sourceVideo } : undefined },
  );
  return data;
}

export type OutlierKind = 'lr_swap' | 'out_of_image' | 'impossible_anatomy';

export interface Outlier {
  kind: OutlierKind;
  summary: string;          // human-readable, ready to display
  details: Record<string, unknown>;
}

export interface OutlierItem extends Item {
  outliers: Outlier[];
}

export interface OutlierScope {
  sourceVideo?: string;
  // A specific annotator id, or 'unassigned' to scan only unassigned items.
  // Omit both to scan every annotated item.
  assignedTo?: number | 'unassigned';
}

export async function findOutliers(projectId: number, scope: OutlierScope = {}) {
  const params: Record<string, string | number | boolean> = {};
  if (scope.sourceVideo) params.source_video = scope.sourceVideo;
  if (scope.assignedTo === 'unassigned') params.unassigned = true;
  else if (typeof scope.assignedTo === 'number') params.assigned_to = scope.assignedTo;
  const { data } = await api.get<{ items: OutlierItem[]; checks_run: string[] }>(
    `/projects/${projectId}/items/outliers`,
    { params },
  );
  return data;
}

export async function deleteAnnotatedItems(projectId: number) {
  const { data } = await api.post<{ deleted: number }>(
    `/projects/${projectId}/items/delete-annotated`,
  );
  return data;
}

// Direct-link helper for the streaming text formats only. ZIP formats
// (yolo/bundle/yolo_split) must go through `downloadExport` so auth headers
// and the split-config query params are applied — do not widen this union.
export function exportUrl(projectId: number, format: 'json' | 'jsonl' | 'csv') {
  return `/projects/${projectId}/export?format=${format}`;
}
