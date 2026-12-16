import { useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { me } from '@/api/auth';
import { getProject } from '@/api/projects';
import {
  deleteItem,
  getItem,
  listAllItems,
  reviewItem,
  saveAnnotation,
  type Item,
  type ItemDetail,
} from '@/api/items';
import { frameUrl } from '@/lib/frameUrl';
import BabyAvatar from '@/components/BabyAvatar';
import RodentAvatar from '@/components/RodentAvatar';
import { useConfirm } from '@/components/ui/ConfirmDialog';
import {
  ORDERINGS,
  getSchemaBundle,
  type Keypoint,
  type KeypointValue,
  type OrderMode,
  type PoseSchema,
} from '@/lib/keypoints';

const ORDER_STORAGE_KEY = 'pose.orderMode';
const REVIEW_MODE_STORAGE_KEY = 'pose.reviewMode';
const ORDER_LABEL: Record<OrderMode, string> = {
  top: 'Top → bottom',
  left: 'Left contour',
  right: 'Right contour',
};

type KeypointsMap = Record<number, KeypointValue | null>;

// Captured from <img> onLoad. We can't derive these from imgRef.current
// during render: setting a ref doesn't trigger a re-render, and naturalW/H
// are 0 until the image actually loads — which would collapse the SVG
// viewBox and hide all keypoints (the bug this state fixes).
type ImgDims = {
  naturalW: number;
  naturalH: number;
};

type DragState =
  | { mode: 'single'; id: number; moved: boolean }
  | {
      mode: 'group';
      id: number;
      moved: boolean;
      startClientX: number;
      startClientY: number;
      snapshot: KeypointsMap;
      imgW: number;
      imgH: number;
      rectW: number;
      rectH: number;
    };

function emptyKeypoints(schemaKps: Keypoint[]): KeypointsMap {
  const m: KeypointsMap = {};
  for (const kp of schemaKps) m[kp.id] = null;
  return m;
}

function translateAll(
  snapshot: KeypointsMap,
  dx: number,
  dy: number,
  schemaKps: Keypoint[],
): KeypointsMap {
  const next: KeypointsMap = {};
  for (const kp of schemaKps) {
    const v = snapshot[kp.id];
    next[kp.id] = v ? [Math.round(v[0] + dx), Math.round(v[1] + dy), v[2]] : null;
  }
  return next;
}

// Clamp a translation so the bounding box of all placed keypoints stays
// fully inside the image — the whole pose shifts together instead of
// individual points being clipped, which would distort the skeleton.
function clampGroupDelta(
  snapshot: KeypointsMap,
  dx: number,
  dy: number,
  imgW: number,
  imgH: number,
): { dx: number; dy: number } {
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const v of Object.values(snapshot)) {
    if (!v) continue;
    if (v[0] < minX) minX = v[0];
    if (v[0] > maxX) maxX = v[0];
    if (v[1] < minY) minY = v[1];
    if (v[1] > maxY) maxY = v[1];
  }
  if (minX === Infinity) return { dx: 0, dy: 0 };
  return {
    dx: Math.max(-minX, Math.min(imgW - maxX, dx)),
    dy: Math.max(-minY, Math.min(imgH - maxY, dy)),
  };
}

// Shape of the ['items', projectId] query — shared with ProjectDetailPage.
type ItemsCache = { total: number; items: Item[] };

// Copy what the server now says about one item into the cached list, without
// re-reading the list. Hands back the same object when nothing differs.
function withItemState(list: ItemsCache | undefined, fresh: Item): ItemsCache | undefined {
  if (!list) return list;
  const at = list.items.findIndex((i) => i.id === fresh.id);
  if (at < 0) return list;
  const row = list.items[at];
  if (
    row.status === fresh.status &&
    row.assigned_to === fresh.assigned_to &&
    (row.review_note ?? null) === (fresh.review_note ?? null)
  ) {
    return list;
  }
  const items = list.items.slice();
  items[at] = {
    ...row,
    status: fresh.status,
    assigned_to: fresh.assigned_to,
    review_note: fresh.review_note,
  };
  return { ...list, items };
}

export default function PoseAnnotatePage() {
  const { id, itemId } = useParams();
  const projectId = Number(id);
  const currentItemId = Number(itemId);
  const qc = useQueryClient();
  const navigate = useNavigate();

  const projectQ = useQuery({
    queryKey: ['project', projectId],
    queryFn: () => getProject(projectId),
  });
  const itemQ = useQuery({
    queryKey: ['item', currentItemId],
    queryFn: () => getItem(currentItemId),
  });
  const itemsQ = useQuery({
    queryKey: ['items', projectId],
    queryFn: () => listAllItems(projectId),
  });
  const meQ = useQuery({ queryKey: ['me'], queryFn: me });

  // The list is the Prev/Next queue. It used to be re-read after every
  // keypoint save; once per frame is enough to keep the queue in step with
  // what an admin assigns or takes away meanwhile.
  const listedForRef = useRef(currentItemId);
  useEffect(() => {
    if (listedForRef.current === currentItemId) return;
    listedForRef.current = currentItemId;
    qc.invalidateQueries({ queryKey: ['items', projectId] });
  }, [currentItemId, projectId, qc]);

  const schema: PoseSchema = (projectQ.data?.keypoint_schema ?? 'infant') as PoseSchema;
  const bundle = useMemo(() => getSchemaBundle(schema), [schema]);
  const schemaKps = bundle.keypoints;
  const N = schemaKps.length;

  const [currentKp, setCurrentKp] = useState(0);
  const [keypoints, setKeypoints] = useState<KeypointsMap>(() => emptyKeypoints(schemaKps));
  // Keypoints the annotator explicitly marked as "out of frame" — they're
  // saved as [0,0,0]/v=0 (the COCO encoding for "not in image") plus a
  // parallel `out_of_frame` boolean array on the annotation value, so the
  // backend can tell them apart from "not yet labeled".
  const [outOfFrame, setOutOfFrame] = useState<Set<number>>(() => new Set());
  // The frame that `keypoints` / `outOfFrame` belong to. This component does
  // NOT remount when you walk to the next frame: the URL param changes first
  // and the pose follows once the frame has been read. In between, the state
  // above is still the previous frame's, and since every save sends the whole
  // pose, one write in that gap put it on the new frame. So nothing is drawn
  // and nothing may be written until `ready`.
  const [openItemId, setOpenItemId] = useState<number | null>(null);
  const ready = openItemId === currentItemId;
  const [orderMode, setOrderMode] = useState<OrderMode>(() => {
    const saved = typeof window !== 'undefined' ? localStorage.getItem(ORDER_STORAGE_KEY) : null;
    return saved && saved in ORDERINGS ? (saved as OrderMode) : 'top';
  });
  const sequence = bundle.orderings[orderMode];

  useEffect(() => {
    localStorage.setItem(ORDER_STORAGE_KEY, orderMode);
  }, [orderMode]);

  // Don't reset imgDims when the item changes — the <img> onLoad will
  // overwrite it once the new image is decoded. An earlier version reset
  // here, which raced with onLoad: for cached images the load event fires
  // very fast (possibly before this effect would run), so setImgDims(null)
  // would clobber the dims set by onLoad and the SVG stayed hidden. All
  // frames in a pose project are 640x640, so leaving the previous dims in
  // place for a frame is invisible.
  const [imgDims, setImgDims] = useState<ImgDims | null>(null);
  type SavePayload = { itemId: number; kps: KeypointsMap; oof: Set<number> };
  const historyRef = useRef<{ kps: KeypointsMap; oof: Set<number> }[]>([]);
  const imgRef = useRef<HTMLImageElement>(null);
  const draggingRef = useRef<DragState | null>(null);
  const nudgeTimerRef = useRef<number | null>(null);
  // The nudge whose debounced save has not been sent yet. It holds the pose
  // and its frame, so it cannot pick up another frame's when the timer fires.
  const pendingNudgeRef = useRef<{ timer: number; payload: SavePayload } | null>(null);
  // Guards against rapid-fire clicks / keyboard repeat on Prev/Next: we
  // skip a nav if one was fired within the last ~120ms. Keeps the view
  // from queueing up a backlog of URL changes that can render out of order.
  const navLockRef = useRef(0);
  const goTo = (targetId: number) => {
    const now = Date.now();
    if (now - navLockRef.current < 120) return;
    navLockRef.current = now;
    navigate(`/projects/${projectId}/annotate/${targetId}`);
  };

  // Keyboard cursor position (as 0-1 percent of image)
  const [cursor, setCursor] = useState<{ x: number; y: number }>({ x: 0.5, y: 0.5 });
  const [keyboardMode, setKeyboardMode] = useState(false);

  const confirm = useConfirm();

  // Review-queue mode: when on, the cohort below is also restricted to
  // status='done' items, so admin/owner walks only items pending approval.
  // After approve/send-back the item leaves this set, so we auto-advance to
  // the next one — see handleApprove / handleSendBack below.
  const [reviewMode, setReviewMode] = useState<boolean>(() => {
    return typeof window !== 'undefined'
      && localStorage.getItem(REVIEW_MODE_STORAGE_KEY) === '1';
  });
  useEffect(() => {
    localStorage.setItem(REVIEW_MODE_STORAGE_KEY, reviewMode ? '1' : '0');
  }, [reviewMode]);

  const items = itemsQ.data?.items ?? [];
  // Cohort: items sharing the current item's assignee. Prev/Next walks only
  // within this cohort so navigating an annotator's queue never silently
  // crosses into another annotator's items (or admin sees what the assignee
  // would see). Treat null/undefined as "unassigned" — same group.
  const cohortAssignee = itemQ.data?.assigned_to ?? null;
  const cohort = useMemo(
    () => items.filter((i) => {
      if ((i.assigned_to ?? null) !== cohortAssignee) return false;
      if (reviewMode && i.status !== 'done') return false;
      return true;
    }),
    [items, cohortAssignee, reviewMode],
  );
  const idx = useMemo(
    () => cohort.findIndex((i) => i.id === currentItemId),
    [cohort, currentItemId],
  );
  const prev = idx > 0 ? cohort[idx - 1] : null;
  const next = idx >= 0 && idx < cohort.length - 1 ? cohort[idx + 1] : null;

  // Kept warm so the "Copy previous pose" button can act instantly.
  const prevItemQ = useQuery({
    queryKey: ['item', prev?.id],
    queryFn: () => getItem(prev!.id),
    enabled: !!prev,
  });

  // Warm the browser's image cache with the next frame, so moving on costs
  // one small request instead of two in a row. The image only: a frame opens
  // on a copy read after it was opened (see `fetched` below), so prefetching
  // the item itself would not save that request.
  const nextFrameUrl = next
    ? frameUrl(next.payload as { image_url?: string; frame_rev?: number })
    : null;
  const preloadRef = useRef<HTMLImageElement | null>(null);
  useEffect(() => {
    if (!nextFrameUrl) return;
    const img = new Image();
    img.src = nextFrameUrl;
    preloadRef.current = img; // held until it has loaded
  }, [nextFrameUrl]);

  // Autosave fires on every edit and the canvas draws from local state, so a
  // failed save looks exactly like a successful one: the dots stay put and the
  // annotator moves on. The realistic trigger is this app's own admin flow —
  // reassigning a video out from under someone with a frame open makes
  // `_require_item_access` 404 every later save. 401 at least logs them out via
  // the axios interceptor; 404/500/offline used to produce nothing at all.
  // Hence a sticky banner, and a retry.
  //
  // `unsavedRef` holds, per frame, the newest pose the server has not
  // confirmed. Per frame, because the annotator keeps working after a failure:
  // a single "last payload" was overwritten by the next frame's save, so Retry
  // re-sent that one and dropped the pose that had actually failed. Newest,
  // because a save carries the whole pose: once a later one exists, an older
  // one that fails no longer matters, and re-sending it would undo work.
  const unsavedRef = useRef(new Map<number, SavePayload>());
  const [saveErrors, setSaveErrors] = useState<Record<number, string>>({});

  const save = useMutation({
    mutationFn: (payload: SavePayload) => {
      const arr: KeypointValue[] = schemaKps.map(
        (kp) => payload.kps[kp.id] ?? ([0, 0, 0] as KeypointValue),
      );
      const oofArr = schemaKps.map((kp) => payload.oof.has(kp.id));
      return saveAnnotation(payload.itemId, {
        keypoints: arr,
        out_of_frame: oofArr,
      });
    },
    onSuccess: (_data, payload) => {
      if (unsavedRef.current.get(payload.itemId) === payload) {
        unsavedRef.current.delete(payload.itemId);
        setSaveErrors(({ [payload.itemId]: _saved, ...rest }) => rest);
      }
      // A save can move the item along (pending → in_progress → done, or
      // reviewed → done), and the review queue filters on that. Re-read this
      // one item and copy its state into the cached list. Invalidating
      // ['items', projectId] here re-read the whole project on every
      // keypoint: 17 times per frame.
      const asked = Date.now();
      void qc
        .invalidateQueries({ queryKey: ['item', payload.itemId], refetchType: 'all' })
        .then(() => {
          const state = qc.getQueryState<ItemDetail>(['item', payload.itemId]);
          const fresh = state?.data;
          // If the re-read failed, what is cached predates the save: leave
          // the list as it is rather than write an older state over it.
          if (!fresh || state.dataUpdatedAt < asked) return;
          qc.setQueryData<ItemsCache>(['items', projectId], (list) => withItemState(list, fresh));
        });
    },
    onError: (e, payload) => {
      if (unsavedRef.current.get(payload.itemId) !== payload) return;
      const res = (e as { response?: { data?: { detail?: string }; status?: number } })?.response;
      const message =
        res?.data?.detail ??
        (res?.status === 404
          ? 'This frame is no longer assigned to you — an admin may have reassigned it.'
          : 'Could not reach the server.');
      setSaveErrors((cur) => ({ ...cur, [payload.itemId]: message }));
    },
  });

  // One save at a time per frame. Requests sent together may reach the server
  // in any order, and as each carries the whole pose, an older one landing
  // last undid the newer. An edit made while a save is on its way waits in
  // `unsavedRef`; when that save settles, only the newest pose goes next.
  // The entry is the running chain, so `allSaved` can wait for it.
  const savingRef = useRef(new Map<number, Promise<void>>());

  function send(payload: SavePayload) {
    const { itemId } = payload;
    unsavedRef.current.set(itemId, payload);
    if (savingRef.current.has(itemId)) return;
    const run = async () => {
      let sent: SavePayload | undefined;
      let newest: SavePayload | undefined = payload;
      while (newest && newest !== sent) {
        sent = newest;
        // onSuccess drops the entry, onError keeps it for Retry.
        await save.mutateAsync(sent).catch(() => {});
        newest = unsavedRef.current.get(itemId);
      }
      savingRef.current.delete(itemId);
    };
    savingRef.current.set(itemId, run());
  }

  /** Wait for this frame's saves; false if its newest pose did not make it. */
  async function allSaved(itemId: number): Promise<boolean> {
    await savingRef.current.get(itemId);
    return !unsavedRef.current.has(itemId);
  }

  // Every edit is saved through here.
  function persist(kps: KeypointsMap, oof: Set<number>) {
    // A nudge still waiting for its timer is already part of this pose, and
    // would overwrite it with the older one.
    if (pendingNudgeRef.current) {
      clearTimeout(pendingNudgeRef.current.timer);
      pendingNudgeRef.current = null;
    }
    send({ itemId: currentItemId, kps, oof });
  }

  function flushNudge() {
    const pending = pendingNudgeRef.current;
    if (!pending) return;
    clearTimeout(pending.timer);
    pendingNudgeRef.current = null;
    send(pending.payload);
  }

  // Leaving a frame, for another one or for another page: send a waiting nudge
  // now. And drop a dialog opened on that frame — its answer would be applied
  // to a frame that is no longer on screen (the browser's Back button works
  // while it is open).
  useEffect(() => {
    confirm.close();
    return () => flushNudge();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentItemId]);

  // Curation: admin or project owner can approve / send back. Only meaningful
  // when the item is at least 'done' — partial work isn't reviewable.
  const canReview = !!meQ.data && !!projectQ.data && (
    meQ.data.role === 'admin' || meQ.data.id === projectQ.data.owner_id
  );
  const isAdmin = meQ.data?.role === 'admin';

  // Optimistic item-delete from the annotator view: matches the cache shape
  // ProjectDetailPage uses, so its cards refresh immediately when we return.
  // After delete, jump to the next item in the cohort (or previous, or back
  // to the project page) so an admin cleaning bad images stays in flow.
  const removeItem = useMutation({
    mutationFn: (id: number) => deleteItem(id),
    onMutate: async (id) => {
      const key = ['items', projectId];
      await qc.cancelQueries({ queryKey: key });
      const prev = qc.getQueryData<ItemsCache>(key);
      if (prev) {
        qc.setQueryData<ItemsCache>(key, {
          total: Math.max(0, prev.total - 1),
          items: prev.items.filter((i) => i.id !== id),
        });
      }
      return { prev };
    },
    onError: (_e, _id, ctx) => {
      if (ctx?.prev) qc.setQueryData(['items', projectId], ctx.prev);
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ['items', projectId] }),
  });
  function handleDeleteItem() {
    const ix = cohort.findIndex((i) => i.id === currentItemId);
    const nextTargetId =
      ix >= 0 && ix < cohort.length - 1
        ? cohort[ix + 1].id
        : ix > 0
          ? cohort[ix - 1].id
          : null;
    confirm.ask({
      title: 'Delete image?',
      message: `Item #${currentItemId} and any annotation on it will be permanently removed. This cannot be undone.`,
      confirmLabel: 'Delete image',
      tone: 'danger',
      onConfirm: () =>
        removeItem.mutate(currentItemId, {
          onSuccess: () => {
            if (nextTargetId !== null) {
              navigate(`/projects/${projectId}/annotate/${nextTargetId}`);
            } else {
              navigate(`/projects/${projectId}`);
            }
          },
        }),
    });
  }
  const [showSendBack, setShowSendBack] = useState(false);
  const [reviewNoteInput, setReviewNoteInput] = useState('');
  //
  // Any save puts the item back to done / in_progress, so one landing after
  // the review silently undid it. Hence the wait; and when the save failed
  // there is no review either: it would approve a pose other than the one on
  // screen. The "Not saved" pill is already up in that case.
  const reviewMut = useMutation({
    mutationFn: async (p: {
      itemId: number;
      action: 'approve' | 'unapprove' | 'send_back';
      note?: string;
    }) => {
      flushNudge();
      const edited = unsavedRef.current.has(p.itemId);
      if (!(await allSaved(p.itemId))) throw new Error('The last edit is not saved');
      // The save itself has just undone the approval; asking again is a 409.
      if (edited && p.action === 'unapprove') return;
      await reviewItem(p.itemId, p.action, p.note);
    },
    onSuccess: (_data, { itemId: reviewedId }) => {
      qc.invalidateQueries({ queryKey: ['items', projectId] });
      qc.invalidateQueries({ queryKey: ['item', reviewedId] });
      setShowSendBack(false);
      setReviewNoteInput('');
    },
  });
  // Reset the send-back form when navigating items.
  useEffect(() => {
    setShowSendBack(false);
    setReviewNoteInput('');
  }, [currentItemId]);

  // The Approve button toggles: 'done' -> 'reviewed' -> 'done' -> ...
  // Auto-advance only fires for forward-progress actions (approve, send-back),
  // never for unapprove — that's a correction, the user wants to stay on
  // the item to verify or re-review.
  function handleApprove() {
    const isUnapprove = itemQ.data?.status === 'reviewed';
    const action: 'approve' | 'unapprove' = isUnapprove ? 'unapprove' : 'approve';
    let nextTargetId: number | null = null;
    if (!isUnapprove) {
      const ix = cohort.findIndex((i) => i.id === currentItemId);
      if (ix >= 0 && ix < cohort.length - 1) nextTargetId = cohort[ix + 1].id;
    }
    reviewMut.mutate(
      { itemId: currentItemId, action },
      {
        onSuccess: () => {
          if (reviewMode && nextTargetId !== null) {
            navigate(`/projects/${projectId}/annotate/${nextTargetId}`);
          }
        },
      },
    );
  }
  function handleSendBack(note?: string) {
    const ix = cohort.findIndex((i) => i.id === currentItemId);
    const nextTargetId =
      ix >= 0 && ix < cohort.length - 1 ? cohort[ix + 1].id : null;
    reviewMut.mutate(
      { itemId: currentItemId, action: 'send_back', note },
      {
        onSuccess: () => {
          if (reviewMode && nextTargetId !== null) {
            navigate(`/projects/${projectId}/annotate/${nextTargetId}`);
          }
        },
      },
    );
  }

  // Open the frame: put its saved annotation (if any) on the canvas.
  // Template reuse is now manual — see copyPreviousPose below.
  //
  // `isFetchedAfterMount` turns true once the item has been read since this
  // frame became the current one. The cached copy from an earlier visit is
  // not enough: it may predate someone else's change or a save of ours that
  // was still on its way, and the next edit would write it back. (It also
  // turns true when that read fails, and then the cached copy has to do.)
  const fetched =
    !!projectQ.data && itemQ.data?.id === currentItemId && itemQ.isFetchedAfterMount;
  useEffect(() => {
    if (!fetched || ready) return;

    const unsaved = unsavedRef.current.get(currentItemId);
    if (unsaved) {
      // Ours, and newer than what the server just said.
      setKeypoints(unsaved.kps);
      setOutOfFrame(unsaved.oof);
    } else {
      const existing = itemQ.data?.annotation?.value as
        | { keypoints?: KeypointValue[]; out_of_frame?: boolean[] }
        | undefined;
      const m = emptyKeypoints(schemaKps);
      const oof = new Set<number>();
      if (existing?.keypoints && existing.keypoints.length === N) {
        existing.keypoints.forEach((v, i) => {
          m[i] = v[2] > 0 ? v : null;
        });
      }
      if (existing?.out_of_frame && existing.out_of_frame.length === N) {
        existing.out_of_frame.forEach((flag, i) => {
          if (flag) oof.add(i);
        });
      }
      setKeypoints(m);
      setOutOfFrame(oof);
    }
    setCurrentKp(sequence[0]);
    setOpenItemId(currentItemId);

    // Undo steps, a run of nudges and a drag all belong to the frame we left.
    historyRef.current = [];
    draggingRef.current = null;
    if (nudgeTimerRef.current !== null) clearTimeout(nudgeTimerRef.current);
    nudgeTimerRef.current = null;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentItemId, fetched, ready]);

  function pushHistory() {
    historyRef.current.push({ kps: { ...keypoints }, oof: new Set(outOfFrame) });
    if (historyRef.current.length > 50) historyRef.current.shift();
  }

  function advanceAfterPlace(nextMap: KeypointsMap, nextOof: Set<number>, placed: number) {
    const placedIdx = sequence.indexOf(placed);
    // Walk the chosen sequence forward looking for the next unaddressed slot
    // — neither placed nor explicitly out-of-frame.
    for (let i = 1; i < N; i++) {
      const cand = sequence[(placedIdx + i) % N];
      if (!nextMap[cand] && !nextOof.has(cand)) {
        setCurrentKp(cand);
        return;
      }
    }
    // Everything addressed — advance to the next position in sequence (or stay).
    if (placedIdx >= 0 && placedIdx < N - 1) setCurrentKp(sequence[placedIdx + 1]);
  }

  function stepCurrent(delta: 1 | -1) {
    setCurrentKp((k) => {
      const idx = sequence.indexOf(k);
      const newIdx = ((idx === -1 ? 0 : idx) + delta + N) % N;
      return sequence[newIdx];
    });
  }

  function placeAt(xNat: number, yNat: number, visibility: 1 | 2 = 2) {
    pushHistory();
    const nextMap: KeypointsMap = {
      ...keypoints,
      [currentKp]: [Math.round(xNat), Math.round(yNat), visibility],
    };
    // Placing a point overrides any prior "out of frame" mark for that kp.
    const nextOof = outOfFrame.has(currentKp) ? new Set(outOfFrame) : outOfFrame;
    if (nextOof !== outOfFrame) {
      nextOof.delete(currentKp);
      setOutOfFrame(nextOof);
    }
    setKeypoints(nextMap);
    persist(nextMap, nextOof);
    advanceAfterPlace(nextMap, nextOof, currentKp);
  }

  function markOutOfFrame() {
    pushHistory();
    const nextMap: KeypointsMap = { ...keypoints, [currentKp]: null };
    const nextOof = new Set(outOfFrame);
    nextOof.add(currentKp);
    setKeypoints(nextMap);
    setOutOfFrame(nextOof);
    persist(nextMap, nextOof);
    advanceAfterPlace(nextMap, nextOof, currentKp);
  }

  function handleImageClick(e: React.MouseEvent<HTMLImageElement>) {
    const img = e.currentTarget;
    const rect = img.getBoundingClientRect();
    const xPct = (e.clientX - rect.left) / rect.width;
    const yPct = (e.clientY - rect.top) / rect.height;
    setCursor({ x: xPct, y: yPct });
    const visibility = e.button === 2 || e.ctrlKey ? 1 : 2;
    placeAt(xPct * img.naturalWidth, yPct * img.naturalHeight, visibility);
  }

  function handleContextMenu(e: React.MouseEvent<HTMLImageElement>) {
    e.preventDefault();
    const img = e.currentTarget;
    const rect = img.getBoundingClientRect();
    const xPct = (e.clientX - rect.left) / rect.width;
    const yPct = (e.clientY - rect.top) / rect.height;
    setCursor({ x: xPct, y: yPct });
    placeAt(xPct * img.naturalWidth, yPct * img.naturalHeight, 1);
  }

  function placeAtCursor(visibility: 1 | 2 = 2) {
    const img = imgRef.current;
    if (!img) return;
    placeAt(cursor.x * img.naturalWidth, cursor.y * img.naturalHeight, visibility);
  }

  // Keep a mouse click from leaving focus on a write button.
  //
  // Guarding Enter/Space on `keyboardMode` meant no longer calling
  // preventDefault when the guard rejects — which is what lets Space scroll
  // again. But an unprevented Space keydown on a *focused button* is how the
  // browser activates it, and the window handler exempts only INPUT/TEXTAREA.
  // So clicking "Occluded" with the mouse and then pressing Space to scroll
  // re-fired that write at an unaimed cursor: the original bug, through a door
  // the old blanket preventDefault had been masking.
  //
  // preventDefault on mousedown suppresses focus-on-click without touching the
  // click itself, so keyboard users still Tab to these and press Space
  // normally. Apply it to any button here that writes.
  const noFocusOnClick = (e: React.MouseEvent) => e.preventDefault();

  function markOccluded() {
    placeAtCursor(1);
  }

  function clearCurrent() {
    pushHistory();
    const nextMap: KeypointsMap = { ...keypoints, [currentKp]: null };
    const nextOof = outOfFrame.has(currentKp) ? new Set(outOfFrame) : outOfFrame;
    if (nextOof !== outOfFrame) {
      nextOof.delete(currentKp);
      setOutOfFrame(nextOof);
    }
    setKeypoints(nextMap);
    persist(nextMap, nextOof);
  }

  function clearAll() {
    confirm.ask({
      title: 'Clear all keypoints?',
      message: 'This removes every placed keypoint on the current frame. You can undo this with U.',
      confirmLabel: 'Clear all',
      tone: 'danger',
      onConfirm: () => {
        pushHistory();
        const m = emptyKeypoints(schemaKps);
        const o = new Set<number>();
        setKeypoints(m);
        setOutOfFrame(o);
        persist(m, o);
        setCurrentKp(0);
      },
    });
  }

  const prevPoseKps = (prevItemQ.data?.annotation?.value as
    | { keypoints?: KeypointValue[] }
    | undefined)?.keypoints;
  const hasPrevPose =
    !!prevPoseKps && prevPoseKps.length === N && prevPoseKps.some((v) => v[2] > 0);

  const prevOofFlags = (prevItemQ.data?.annotation?.value as
    | { out_of_frame?: boolean[] }
    | undefined)?.out_of_frame;

  function copyPreviousPose() {
    if (!prevPoseKps) return;
    const apply = () => {
      pushHistory();
      const m = emptyKeypoints(schemaKps);
      prevPoseKps.forEach((v, i) => {
        m[i] = v[2] > 0 ? v : null;
      });
      const o = new Set<number>();
      if (prevOofFlags && prevOofFlags.length === N) {
        prevOofFlags.forEach((flag, i) => {
          if (flag) o.add(i);
        });
      }
      setKeypoints(m);
      setOutOfFrame(o);
      persist(m, o);
      setCurrentKp(sequence[0]);
    };
    const hasPlaced = Object.values(keypoints).some((v) => v && v[2] > 0);
    if (!hasPlaced) {
      apply();
      return;
    }
    confirm.ask({
      title: 'Overwrite current keypoints?',
      message: 'The previous frame\u2019s pose will replace every point you\u2019ve placed here. Use Undo (U) if you change your mind.',
      confirmLabel: 'Copy pose',
      onConfirm: apply,
    });
  }

  function undo() {
    const prev = historyRef.current.pop();
    if (!prev) return;
    setKeypoints(prev.kps);
    setOutOfFrame(prev.oof);
    persist(prev.kps, prev.oof);
  }

  // Rapid Shift+Arrow presses coalesce into one undo step and one save:
  // history is pushed on the first nudge of a run and reset after 500ms
  // of idleness; save is debounced 400ms behind the last nudge.
  function nudgeAll(dx: number, dy: number) {
    const img = imgRef.current;
    if (!img) return;
    if (nudgeTimerRef.current === null) pushHistory();
    else clearTimeout(nudgeTimerRef.current);
    nudgeTimerRef.current = window.setTimeout(() => {
      nudgeTimerRef.current = null;
    }, 500);

    const clamped = clampGroupDelta(keypoints, dx, dy, img.naturalWidth, img.naturalHeight);
    const moved =
      clamped.dx === 0 && clamped.dy === 0
        ? keypoints
        : translateAll(keypoints, clamped.dx, clamped.dy, schemaKps);
    setKeypoints(moved);

    if (pendingNudgeRef.current) clearTimeout(pendingNudgeRef.current.timer);
    pendingNudgeRef.current = {
      timer: window.setTimeout(flushNudge, 400),
      payload: { itemId: currentItemId, kps: moved, oof: outOfFrame },
    };
  }

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const tag = (e.target as HTMLElement)?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA') return;

      // Suspend shortcuts while the confirm dialog is open (hook handles Esc).
      if (confirm.isOpen) return;

      // Navigate items
      if (e.key === ']' && next) return goTo(next.id);
      if (e.key === '[' && prev) return goTo(prev.id);

      // Everything below acts on the pose, which is still the previous
      // frame's until this one has loaded.
      if (!ready) return;

      // Switch keypoint (walks the current ordering)
      if (e.key === 'Tab') {
        e.preventDefault();
        stepCurrent(e.shiftKey ? -1 : 1);
        return;
      }
      if (e.key === 'n' || e.key === 'N') return stepCurrent(1);
      if (e.key === 'p' || e.key === 'P') return stepCurrent(-1);

      // Number keys 1-9 jump to keypoint 1..min(9, N); ignored past the schema count
      if (e.key >= '1' && e.key <= '9') {
        const target = Number(e.key) - 1;
        if (target < N) setCurrentKp(target);
        return;
      }

      // Arrow keys: Shift = nudge the whole group (2px natural), plain =
      // move the keyboard cursor overlay (for placing with Enter/Space).
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'ArrowUp' || e.key === 'ArrowDown') {
        e.preventDefault();
        if (e.shiftKey) {
          const delta = 2;
          const dx = e.key === 'ArrowLeft' ? -delta : e.key === 'ArrowRight' ? delta : 0;
          const dy = e.key === 'ArrowUp' ? -delta : e.key === 'ArrowDown' ? delta : 0;
          nudgeAll(dx, dy);
          return;
        }
        setKeyboardMode(true);
        const step = 0.01;
        if (e.key === 'ArrowLeft')  setCursor((c) => ({ ...c, x: Math.max(0, c.x - step) }));
        if (e.key === 'ArrowRight') setCursor((c) => ({ ...c, x: Math.min(1, c.x + step) }));
        if (e.key === 'ArrowUp')    setCursor((c) => ({ ...c, y: Math.max(0, c.y - step) }));
        if (e.key === 'ArrowDown')  setCursor((c) => ({ ...c, y: Math.min(1, c.y + step) }));
        return;
      }

      // Actions
      if (e.key === 'Enter' || e.key === ' ') {
        // Only place while the keyboard crosshair is actually on screen.
        // `keyboardMode` is armed by a plain arrow key and disarmed the moment
        // the mouse moves over the image, so it means exactly "the user is
        // aiming with the overlay they can see".
        //
        // Without this guard Space wrote a keypoint at the cursor's *default*
        // position — the image centre — and saved it. Space is the universal
        // page-scroll gesture, and it also re-triggers whatever button has
        // focus (e.g. "Review queue on/off"), so a curator scrolling this tall
        // page silently corrupted a keypoint. Worse, every save recomputes
        // status server-side (`_status_for` only returns done/in_progress), so
        // the stray write also demoted a `reviewed` frame back to `done` and
        // threw the approval away. Undo re-saves, so it did not restore it.
        //
        // Falling through without preventDefault lets Space scroll, which is
        // what the user wanted in the first place.
        if (!keyboardMode) return;
        e.preventDefault();
        placeAtCursor();
        return;
      }
      if (e.key === 'o' || e.key === 'O') return markOccluded();
      if (e.key === 'x' || e.key === 'X') return markOutOfFrame();
      if (e.key === 'u' || e.key === 'U') return undo();
      if (e.key === 'Backspace') return clearCurrent();
      if (e.key === 'c' || e.key === 'C') return clearAll();

      // Curation (admin/owner only, only meaningful for done/reviewed items).
      if (canReview && itemQ.data && (itemQ.data.status === 'done' || itemQ.data.status === 'reviewed')) {
        // A toggles approve/unapprove based on current status.
        if (e.key === 'a' || e.key === 'A') {
          handleApprove();
          return;
        }
        if (e.key === 'r' || e.key === 'R') {
          setShowSendBack(true);
          return;
        }
      }
    }
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready, currentItemId, currentKp, keypoints, outOfFrame, prev, next, cursor, keyboardMode, confirm.isOpen, canReview, itemQ.data?.status]);

  if (itemQ.isLoading || projectQ.isLoading) return <p className="p-6">Loading…</p>;
  if (!itemQ.data || !projectQ.data) return <p className="p-6">Not found.</p>;
  if (!ready) return <p className="p-6">Loading…</p>;

  const item = itemQ.data;
  const project = projectQ.data;
  const payload = item.payload as {
    image_url?: string;
    source_video?: string;
    frame_index?: number;
    frame_rev?: number;
  };
  const fullUrl = frameUrl(payload as { image_url?: string; frame_rev?: number });

  // A keypoint is "addressed" (counts toward completion) if it's been placed
  // OR explicitly marked out of frame.
  const placedCount = Object.values(keypoints).filter((v) => v && v[2] > 0).length;
  const oofCount = outOfFrame.size;
  const doneCount = placedCount + oofCount;
  const isComplete = doneCount === N;

  const unsavedIds = Object.keys(saveErrors).map(Number);
  const unsavedLabel =
    unsavedIds.length > 1
      ? `${unsavedIds.length} frames not saved`
      : unsavedIds[0] === currentItemId
        ? 'Not saved'
        : `Frame #${unsavedIds[0]} not saved`;

  return (
    <div className="max-w-7xl mx-auto p-4 space-y-4">
      <header className="flex items-center justify-between">
        <div>
          <Link to={`/projects/${projectId}`} className="text-sm text-blue-600 hover:underline">
            ← {project.name}
          </Link>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500">
            <span className="inline-flex items-center gap-1 font-mono bg-slate-100 text-slate-700 rounded px-1.5 py-0.5">
              #{item.id}
            </span>
            {payload.source_video && (
              <span className="truncate max-w-[260px]" title={payload.source_video}>
                {payload.source_video}
              </span>
            )}
            {typeof payload.frame_index === 'number' && (
              <span className="tabular-nums">frame {payload.frame_index}</span>
            )}
          </div>
        </div>
        <div className="flex items-center gap-3 text-sm text-slate-500">
          {isAdmin && (
            <button
              type="button"
              onClick={handleDeleteItem}
              disabled={removeItem.isPending}
              className="inline-flex items-center gap-1.5 px-2 py-1 rounded-full text-xs font-medium border border-red-200 bg-white text-red-600 hover:bg-red-50 hover:border-red-300 transition-colors disabled:opacity-50"
              title="Delete this image and its annotation"
              aria-label="Delete image"
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
                <path d="M3 6h18" />
                <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
                <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6" />
                <path d="M10 11v6" />
                <path d="M14 11v6" />
              </svg>
              Delete image
            </button>
          )}
          {canReview && (
            <button
              type="button"
              onClick={() => setReviewMode((v) => !v)}
              className={
                'inline-flex items-center gap-1.5 px-2 py-1 rounded-full text-xs font-medium border transition-colors ' +
                (reviewMode
                  ? 'bg-amber-500 text-white border-amber-600 hover:bg-amber-600'
                  : 'bg-white text-slate-600 border-slate-300 hover:bg-slate-50')
              }
              title={
                reviewMode
                  ? 'Walking only items pending approval. Click to widen back to the assignee’s full queue.'
                  : 'Walk only items pending approval (status=done). Approve/Send back auto-advances.'
              }
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round">
                {reviewMode ? <polyline points="20 6 9 17 4 12" /> : <circle cx="12" cy="12" r="9" />}
              </svg>
              Review queue {reviewMode ? 'on' : 'off'}
            </button>
          )}
          {unsavedIds.length > 0 ? (
            <span
              className="inline-flex items-center gap-1.5 px-2 py-1 rounded-full text-xs font-semibold border border-red-300 bg-red-50 text-red-700"
              role="alert"
              title={unsavedIds.map((i) => `Frame #${i}: ${saveErrors[i]}`).join('\n')}
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
                <path d="M12 9v4" />
                <path d="M12 17h.01" />
                <circle cx="12" cy="12" r="9" />
              </svg>
              {unsavedLabel}
              <button
                type="button"
                onClick={() => {
                  for (const i of unsavedIds) {
                    const payload = unsavedRef.current.get(i);
                    if (payload) send(payload);
                  }
                }}
                disabled={save.isPending}
                className="ml-1 underline underline-offset-2 hover:no-underline disabled:opacity-50"
              >
                {save.isPending ? 'Retrying…' : 'Retry'}
              </button>
            </span>
          ) : save.isPending ? (
            <span className="text-xs text-slate-400">Saving…</span>
          ) : null}
          <span className="flex items-center gap-2">
            {idx >= 0 ? `${idx + 1} / ${cohort.length}` : ''} ·
            <span
              className={
                'px-2 py-0.5 rounded-full font-semibold ' +
                (isComplete
                  ? 'bg-emerald-100 text-emerald-700'
                  : 'text-slate-500')
              }
            >
              {doneCount}/{N} keypoints {isComplete && '✓'}
            </span>
          </span>
        </div>
      </header>

      <div className="grid grid-cols-1 lg:grid-cols-[1fr_340px] gap-4">
        {/* Image */}
        <div
          className="bg-slate-900 rounded-lg overflow-hidden flex items-center justify-center min-h-[400px] relative"
          tabIndex={0}
        >
          {fullUrl ? (
            <div className="relative inline-block max-w-full max-h-[80vh]">
              <img
                ref={imgRef}
                key={item.id}
                src={fullUrl}
                onClick={handleImageClick}
                onContextMenu={handleContextMenu}
                onMouseMove={() => keyboardMode && setKeyboardMode(false)}
                onLoad={(e) => {
                  const i = e.currentTarget;
                  setImgDims({
                    naturalW: i.naturalWidth,
                    naturalH: i.naturalHeight,
                  });
                }}
                className="block max-w-full max-h-[80vh] cursor-crosshair select-none"
                draggable={false}
                alt="frame"
              />
              {/* Render skeleton + keypoints overlay */}
              {imgDims && (
                <svg
                  className="absolute inset-0 w-full h-full pointer-events-none"
                  viewBox={`0 0 ${imgDims.naturalW} ${imgDims.naturalH}`}
                  preserveAspectRatio="xMidYMid meet"
                >
                  {/* Skeleton lines (only between placed endpoints) */}
                  {bundle.skeleton.map(([a, b], i) => {
                    const va = keypoints[a];
                    const vb = keypoints[b];
                    if (!va || !vb || va[2] === 0 || vb[2] === 0) return null;
                    const dashed = va[2] === 1 || vb[2] === 1;
                    const sw = Math.max(2, imgDims.naturalW / 400);
                    return (
                      <line
                        key={i}
                        x1={va[0]} y1={va[1]} x2={vb[0]} y2={vb[1]}
                        stroke="#22d3ee"
                        strokeWidth={sw}
                        strokeOpacity={0.85}
                        strokeDasharray={dashed ? `${sw * 2} ${sw * 1.5}` : undefined}
                      />
                    );
                  })}
                  {schemaKps.map((kp) => {
                    const v = keypoints[kp.id];
                    if (!v || v[2] === 0) return null;
                    const isCurrent = kp.id === currentKp;
                    const isOccluded = v[2] === 1;
                    const r = Math.max(6, imgDims.naturalW / 120);
                    const sw = Math.max(2, imgDims.naturalW / 400);

                    function onDown(e: React.PointerEvent<SVGGElement>) {
                      if (e.button !== 0) return;
                      e.stopPropagation();
                      (e.target as Element).setPointerCapture(e.pointerId);
                      pushHistory();
                      if (e.shiftKey && imgRef.current) {
                        const img = imgRef.current;
                        const rect = img.getBoundingClientRect();
                        draggingRef.current = {
                          mode: 'group',
                          id: kp.id,
                          moved: false,
                          startClientX: e.clientX,
                          startClientY: e.clientY,
                          snapshot: keypoints,
                          imgW: img.naturalWidth,
                          imgH: img.naturalHeight,
                          rectW: rect.width,
                          rectH: rect.height,
                        };
                      } else {
                        draggingRef.current = { mode: 'single', id: kp.id, moved: false };
                        setCurrentKp(kp.id);
                      }
                    }
                    function onMove(e: React.PointerEvent<SVGGElement>) {
                      const drag = draggingRef.current;
                      const img = imgRef.current;
                      if (!drag || drag.id !== kp.id || !img) return;
                      if (drag.mode === 'group') {
                        const dx = ((e.clientX - drag.startClientX) / drag.rectW) * drag.imgW;
                        const dy = ((e.clientY - drag.startClientY) / drag.rectH) * drag.imgH;
                        const clamped = clampGroupDelta(drag.snapshot, dx, dy, drag.imgW, drag.imgH);
                        drag.moved = true;
                        setKeypoints(translateAll(drag.snapshot, clamped.dx, clamped.dy, schemaKps));
                        return;
                      }
                      if (!v) return;
                      const rect = img.getBoundingClientRect();
                      const xNat = ((e.clientX - rect.left) / rect.width) * img.naturalWidth;
                      const yNat = ((e.clientY - rect.top) / rect.height) * img.naturalHeight;
                      const clamped: KeypointValue = [
                        Math.round(Math.max(0, Math.min(img.naturalWidth, xNat))),
                        Math.round(Math.max(0, Math.min(img.naturalHeight, yNat))),
                        v[2] as 1 | 2,
                      ];
                      drag.moved = true;
                      setKeypoints((prev) => ({ ...prev, [kp.id]: clamped }));
                    }
                    function onUp(e: React.PointerEvent<SVGGElement>) {
                      const drag = draggingRef.current;
                      (e.target as Element).releasePointerCapture?.(e.pointerId);
                      draggingRef.current = null;
                      if (drag?.moved) {
                        // read latest state via functional setter, then persist
                        setKeypoints((latest) => {
                          persist(latest, outOfFrame);
                          return latest;
                        });
                      } else {
                        historyRef.current.pop(); // no move → drop the pre-push
                      }
                    }

                    return (
                      <g
                        key={kp.id}
                        style={{ pointerEvents: 'auto', cursor: 'grab' }}
                        onPointerDown={onDown}
                        onPointerMove={onMove}
                        onPointerUp={onUp}
                        onPointerCancel={onUp}
                      >
                        <circle
                          cx={v[0]} cy={v[1]}
                          r={r}
                          fill={isCurrent ? '#ef4444' : isOccluded ? '#f59e0b' : '#10b981'}
                          fillOpacity={isOccluded ? 0.55 : 1}
                          stroke="white"
                          strokeWidth={sw}
                          strokeDasharray={isOccluded ? `${sw * 2} ${sw * 1.5}` : undefined}
                        />
                        <text
                          x={v[0]} y={v[1] + Math.max(3, imgDims.naturalW / 300)}
                          textAnchor="middle"
                          fontSize={Math.max(10, imgDims.naturalW / 80)}
                          fontWeight="700"
                          fill="white"
                          style={{ pointerEvents: 'none', userSelect: 'none' }}
                        >
                          {kp.id + 1}
                        </text>
                      </g>
                    );
                  })}
                </svg>
              )}
              {/* Keyboard cursor crosshair */}
              {keyboardMode && (
                <div
                  className="absolute pointer-events-none"
                  style={{
                    left: `${cursor.x * 100}%`,
                    top: `${cursor.y * 100}%`,
                    width: 20,
                    height: 20,
                    transform: 'translate(-50%, -50%)',
                  }}
                >
                  <div className="w-full h-full border-2 border-yellow-400 rounded-full
                                  shadow-[0_0_0_1px_rgba(0,0,0,0.5)]"/>
                  <div className="absolute inset-0 flex items-center justify-center">
                    <div className="w-1 h-1 bg-yellow-400 rounded-full"/>
                  </div>
                </div>
              )}
            </div>
          ) : (
            <p className="text-slate-400">No image for this item.</p>
          )}
        </div>

        {/* Avatar + controls */}
        <aside
          className={
            'bg-white rounded-lg shadow p-4 space-y-4 transition-colors '
            + (isComplete ? 'ring-2 ring-emerald-400' : '')
          }
        >
          {/* Needs-revision banner: assignee (and admin) sees what to fix. */}
          {item.review_note && (
            <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm">
              <p className="font-semibold text-amber-900">Needs revision</p>
              <p className="text-amber-800 mt-0.5">{item.review_note}</p>
            </div>
          )}

          {/* Review panel: admin or project owner can approve / send back. */}
          {canReview && (item.status === 'done' || item.status === 'reviewed') && (
            <div
              className={
                'rounded-lg border p-3 space-y-2 ' +
                (item.status === 'reviewed'
                  ? 'border-blue-300 bg-blue-50'
                  : 'border-emerald-300 bg-emerald-50')
              }
            >
              <div className="flex items-center justify-between gap-2">
                <span
                  className={
                    'text-sm font-semibold ' +
                    (item.status === 'reviewed' ? 'text-blue-900' : 'text-emerald-900')
                  }
                >
                  {item.status === 'reviewed' ? '✓ Reviewed' : 'Ready to review'}
                </span>
                <span className="text-[10px] text-slate-500 uppercase tracking-wide">
                  <kbd className="border rounded px-1 bg-white">A</kbd> approve ·{' '}
                  <kbd className="border rounded px-1 bg-white">R</kbd> send back
                </span>
              </div>
              {!showSendBack && (
                <div className="grid grid-cols-2 gap-2">
                  <button
                    type="button"
                    onClick={handleApprove}
                    disabled={reviewMut.isPending}
                    className={
                      'px-3 py-2 rounded text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed ' +
                      (item.status === 'reviewed'
                        ? 'bg-white border border-slate-300 text-slate-700 hover:bg-slate-50'
                        : 'bg-emerald-600 text-white hover:bg-emerald-700')
                    }
                    title={
                      item.status === 'reviewed'
                        ? 'Move this item back to "awaiting review" (not a rejection — use Send back to return it to the annotator)'
                        : 'Approve this item — marks it reviewed'
                    }
                  >
                    {item.status === 'reviewed' ? 'Undo approval' : 'Approve'}
                  </button>
                  <button
                    type="button"
                    onClick={() => setShowSendBack(true)}
                    disabled={reviewMut.isPending}
                    className="px-3 py-2 rounded border border-amber-500 text-amber-700 bg-white text-sm font-medium hover:bg-amber-50 disabled:opacity-50"
                  >
                    Send back
                  </button>
                </div>
              )}
              {showSendBack && (
                <div className="space-y-2 pt-2 border-t border-slate-200">
                  <textarea
                    value={reviewNoteInput}
                    onChange={(e) => setReviewNoteInput(e.target.value)}
                    placeholder="Optional note for the annotator (what to fix)…"
                    rows={2}
                    autoFocus
                    className="w-full text-sm border rounded px-2 py-1.5 focus:outline-none focus:ring-2 focus:ring-amber-300"
                  />
                  <div className="flex gap-2 justify-end">
                    <button
                      type="button"
                      onClick={() => {
                        setShowSendBack(false);
                        setReviewNoteInput('');
                      }}
                      className="text-xs px-3 py-1.5 border rounded text-slate-600 hover:bg-slate-50"
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      onClick={() => handleSendBack(reviewNoteInput.trim() || undefined)}
                      disabled={reviewMut.isPending}
                      className="text-xs px-3 py-1.5 rounded bg-amber-600 text-white hover:bg-amber-700 disabled:opacity-50"
                    >
                      Send back
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}

          {isComplete ? (
            <div className="flex items-center gap-3 bg-emerald-50 border border-emerald-200 rounded px-3 py-2">
              <span className="flex-none w-8 h-8 rounded-full bg-emerald-500 text-white flex items-center justify-center text-lg font-bold">
                ✓
              </span>
              <div className="flex-1">
                <p className="text-sm font-semibold text-emerald-800">
                  All {N} keypoints placed
                </p>
                <p className="text-xs text-emerald-700">
                  Drag any point to adjust, or press{' '}
                  <kbd className="border border-emerald-300 rounded px-1 bg-white">
                    ]
                  </kbd>{' '}
                  for the next frame.
                </p>
              </div>
            </div>
          ) : (
            <div className="flex items-baseline justify-between">
              <div>
                <p className="text-xs text-slate-500 uppercase tracking-wide">Next keypoint</p>
                <p className="text-lg font-semibold">
                  <span className="inline-block bg-red-500 text-white rounded px-2 mr-2 text-sm">
                    {currentKp + 1}
                  </span>
                  {schemaKps[currentKp]?.label ?? ''}
                </p>
              </div>
              <span className="text-sm text-slate-400">{doneCount}/{N}</span>
            </div>
          )}

          {bundle.hasContourModes && (
            <div className="space-y-1">
              <p className="text-xs text-slate-500 uppercase tracking-wide">Traversal order</p>
              <div className="grid grid-cols-3 text-xs rounded border overflow-hidden">
                {(['left', 'top', 'right'] as OrderMode[]).map((m) => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => setOrderMode(m)}
                    className={
                      'px-2 py-1.5 font-medium transition-colors ' +
                      (orderMode === m
                        ? 'bg-red-500 text-white'
                        : 'bg-white text-slate-600 hover:bg-slate-50')
                    }
                  >
                    {ORDER_LABEL[m]}
                  </button>
                ))}
              </div>
              <p className="text-xs text-slate-500">
                Controls the "next keypoint" pointer. You can always click a
                point on the image or the avatar to override it.
              </p>
            </div>
          )}

          {schema === 'rodent' ? (
            <RodentAvatar
              currentId={currentKp}
              keypoints={keypoints}
              outOfFrame={outOfFrame}
              onSelect={setCurrentKp}
            />
          ) : (
            <BabyAvatar
              currentId={currentKp}
              keypoints={keypoints}
              outOfFrame={outOfFrame}
              onSelect={setCurrentKp}
            />
          )}

          <button
            type="button"
            onClick={copyPreviousPose}
            disabled={!hasPrevPose}
            title={
              hasPrevPose
                ? 'Copy the previous frame\u2019s keypoints into this frame'
                : 'No previous pose available'
            }
            className="w-full flex items-center justify-center gap-2 px-3 py-2 rounded-lg border border-slate-200 bg-white text-sm font-medium text-slate-700 transition hover:bg-slate-50 hover:border-slate-300 active:translate-y-px disabled:opacity-50 disabled:cursor-not-allowed disabled:hover:bg-white disabled:hover:border-slate-200"
          >
            <svg viewBox="0 0 16 16" className="w-4 h-4" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
              <path d="M10 2H4a1 1 0 0 0-1 1v8" />
              <rect x="6" y="5" width="8" height="9" rx="1" />
            </svg>
            Copy previous pose
          </button>

          <div className="grid grid-cols-2 gap-2 text-sm">
            <button
              onClick={() => prev && goTo(prev.id)}
              disabled={!prev}
              title="Previous frame ([)"
              className="inline-flex items-center justify-center gap-2 px-3 py-2.5 rounded-lg bg-slate-900 text-white font-medium shadow-sm hover:bg-slate-800 hover:shadow active:translate-y-px disabled:bg-slate-100 disabled:text-slate-400 disabled:shadow-none disabled:cursor-not-allowed transition"
            >
              <span aria-hidden className="text-base leading-none">←</span>
              Previous
            </button>
            <button
              onClick={() => next && goTo(next.id)}
              disabled={!next}
              title="Next frame (])"
              className="inline-flex items-center justify-center gap-2 px-3 py-2.5 rounded-lg bg-slate-900 text-white font-medium shadow-sm hover:bg-slate-800 hover:shadow active:translate-y-px disabled:bg-slate-100 disabled:text-slate-400 disabled:shadow-none disabled:cursor-not-allowed transition"
            >
              Next
              <span aria-hidden className="text-base leading-none">→</span>
            </button>
          </div>

          <div className="grid grid-cols-2 gap-2 text-sm">
            <button
              onClick={markOccluded}
              onMouseDown={noFocusOnClick}
              title="Mark occluded (right-click / O) — point exists, you know where"
              className="px-3 py-2 rounded-lg border border-slate-200 bg-white text-slate-700 font-medium hover:bg-slate-50 hover:border-slate-300 active:translate-y-px transition inline-flex items-center justify-center gap-1.5"
            >
              Occluded
              <kbd className="text-[10px] font-mono border border-slate-300 rounded px-1 py-px text-slate-500 bg-slate-50">O</kbd>
            </button>
            <button
              onClick={markOutOfFrame}
              onMouseDown={noFocusOnClick}
              title="Mark out of frame (X) — keypoint is not in the image (saved as v=0)"
              className="px-3 py-2 rounded-lg border border-slate-200 bg-white text-slate-700 font-medium hover:bg-slate-50 hover:border-slate-300 active:translate-y-px transition inline-flex items-center justify-center gap-1.5"
            >
              Out of frame
              <kbd className="text-[10px] font-mono border border-slate-300 rounded px-1 py-px text-slate-500 bg-slate-50">X</kbd>
            </button>
            <button
              onClick={clearCurrent}
              onMouseDown={noFocusOnClick}
              title="Clear current keypoint (Backspace)"
              className="px-3 py-2 rounded-lg border border-slate-200 bg-white text-slate-700 font-medium hover:bg-slate-50 hover:border-slate-300 active:translate-y-px transition inline-flex items-center justify-center gap-1.5"
            >
              Clear point
              <kbd className="text-[10px] font-mono border border-slate-300 rounded px-1 py-px text-slate-500 bg-slate-50">⌫</kbd>
            </button>
            <button
              onClick={undo}
              onMouseDown={noFocusOnClick}
              title="Undo (U)"
              className="px-3 py-2 rounded-lg border border-slate-200 bg-white text-slate-700 font-medium hover:bg-slate-50 hover:border-slate-300 active:translate-y-px transition inline-flex items-center justify-center gap-1.5"
            >
              Undo
              <kbd className="text-[10px] font-mono border border-slate-300 rounded px-1 py-px text-slate-500 bg-slate-50">U</kbd>
            </button>
            <button
              onClick={clearAll}
              title="Clear all keypoints (C)"
              className="col-span-2 px-3 py-2 rounded-lg border border-red-200 bg-white text-red-600 font-medium hover:bg-red-50 hover:border-red-300 active:translate-y-px transition inline-flex items-center justify-center gap-1.5"
            >
              Clear all
              <kbd className="text-[10px] font-mono border border-red-300 rounded px-1 py-px text-red-500 bg-red-50">C</kbd>
            </button>
          </div>

          <details className="text-xs text-slate-600 bg-slate-50 rounded border">
            <summary className="px-2 py-1.5 font-medium cursor-pointer hover:bg-slate-100">
              Keyboard shortcuts
            </summary>
            <div className="px-2 py-2 space-y-1">
              <p><kbd className="border rounded px-1">←↑↓→</kbd> move cursor on image</p>
              <p><kbd className="border rounded px-1">Shift</kbd> + drag a point = move all points · <kbd className="border rounded px-1">Shift+←↑↓→</kbd> nudge all by 2&nbsp;px</p>
              <p><kbd className="border rounded px-1">Enter</kbd> / <kbd className="border rounded px-1">Space</kbd> place keypoint at cursor</p>
              <p><kbd className="border rounded px-1">Tab</kbd> / <kbd className="border rounded px-1">N</kbd> next keypoint · <kbd className="border rounded px-1">Shift+Tab</kbd> / <kbd className="border rounded px-1">P</kbd> previous (walks the chosen order)</p>
              <p><kbd className="border rounded px-1">1</kbd>…<kbd className="border rounded px-1">9</kbd> jump to keypoint 1–9</p>
              <p><kbd className="border rounded px-1">[</kbd> / <kbd className="border rounded px-1">]</kbd> previous / next item</p>
              <p><b>Left click</b> / <kbd className="border rounded px-1">Enter</kbd> = visible · <b>Right click</b> / <kbd className="border rounded px-1">O</kbd> = occluded (position still required) · <kbd className="border rounded px-1">X</kbd> = out of frame</p>
              <p><kbd className="border rounded px-1">U</kbd> undo · <kbd className="border rounded px-1">⌫</kbd> clear current · <kbd className="border rounded px-1">C</kbd> clear all</p>
              <p className="text-slate-500 pt-1 border-t">
                Occluded = dashed orange circle on the image (covered, position estimated).
                Out of frame = no point on the image; the avatar shows the slot crossed-out.
                On export, out-of-frame keypoints follow COCO convention: <code>[0, 0, 0]</code> with <code>v=0</code>.
              </p>
            </div>
          </details>
        </aside>
      </div>
      {confirm.dialog}
    </div>
  );
}
