# NeoLabel — Specification

Source of truth for the product: domain model, storage, API and security
rules. When behavior has to change, change this file **before** the code.
For an overview and setup, see **[README.md](./README.md)**.

## 1. Status

| Area | State |
|---|---|
| Sign-in, users, projects, file storage | Done |
| Pose annotation: video, image ZIP and COCO import; infant and rodent schemas | Done |
| Assignment: per video, split among annotators, hand-over | Done |
| Review: approve, send back with a note, bulk approve, outlier scan | Done |
| Export: JSON, JSONL, CSV, YOLO-pose, COCO keypoints, bundle, seeded splits | Done |
| `reviewer` role, inter-annotator agreement (Cohen's kappa), progress dashboards | Planned |
| Image classification, bounding boxes | Planned |
| Named-entity recognition | Planned |
| Text labeling | Dormant: labels and the text page still exist, but no project type uses them |

## 2. Domain model

### Enums

- `UserRole`: `admin`, `annotator`, `reviewer`. Nothing checks for
  `reviewer` yet, so it behaves like `annotator`.
- `ProjectType`: `pose_detection`, plus `image_segmentation`, a legacy
  value that old files may carry and the UI does not offer.
- `KeypointSchema`: `infant`, `rodent`.
- `ItemStatus`: `pending`, `in_progress`, `done`, `reviewed`.

### Records

| Record | Essential fields |
|---|---|
| User | `id, username, email, google_sub, role, created_at` |
| Project | `id, name, description, type, keypoint_schema, owner_id, created_at, labels[]` |
| Label | `id, project_id, name, color, shortcut` |
| Item | `id, project_id, payload, status, assigned_to, review_note, created_at` |
| Annotation | `id, item_id, annotator_id, value, created_at, updated_at` |

- `User.username` is a display name, not a credential. `google_sub` is set
  at the first Google sign-in. Accounts from before Google Sign-In have no
  email: they cannot sign in, but items and annotations still refer to
  them. Some carry a `hashed_password` that nothing reads.
- `Item.payload` of a pose frame is `{source_video, frame_index,
  image_url, width?, height?, frame_rev?}`. `frame_rev` changes when the
  image file is rewritten, so browsers fetch it again.

### Keypoint schemas

`keypoint_schema` is chosen at creation and cannot be changed, since that
would invalidate every stored annotation. A `project.json` without the
field reads as `infant`.

| | `infant` | `rodent` |
|---|---|---|
| Keypoints, in storage order | COCO-17: nose, eyes, ears, shoulders, elbows, wrists, hips, knees, ankles | `N`, `LEar`, `REar`, `BC`, `TB`, `TM`, `TT` (see `docs/schemas/rodent-pose.svg`) |
| Visual guide | `BabyAvatar` | `RodentAvatar` |
| YOLO `kpt_shape`, class | `[17, 3]`, `person` | `[7, 3]`, `rodent` |
| YOLO `flip_idx` | COCO-17 pairs | `[0, 2, 1, 3, 4, 5, 6]` |

A new schema needs no data migration, only a visual guide, its shortcuts
and an export branch.

### Pose annotation

```json
{
  "keypoints": [[x, y, v], ...],
  "out_of_frame": [false, ..., true]
}
```

- `x` and `y` are pixels of the stored frame. `v` is the COCO visibility:
  `0` not labeled, `1` occluded, `2` visible.
- `out_of_frame[i] = true` records that the annotator said the point is not
  in the image. The keypoint itself stays `[0, 0, 0]`, as COCO expects. The
  field is optional, and older annotations do not have it.
- **Every save is validated.** `keypoints`, when present, must be triples
  with finite numeric `x`/`y` and `v` in {0, 1, 2}; `out_of_frame`, when
  present, must be booleans of the same length. Otherwise the answer is
  **422** and nothing changes. The number of keypoints is not enforced: a
  short list is stored and never reaches `done`. Other keys are kept.

### Status

- A save sets the status: `done` when every keypoint is labeled (`v > 0`)
  or marked out of frame, otherwise `in_progress`. This holds for a
  `reviewed` item too, so editing it undoes the approval.
- Only an admin or the project owner reviews:

| Action | Allowed from | Result |
|---|---|---|
| `approve` | `done`, `reviewed` | `reviewed` |
| `unapprove` | `reviewed` | `done` |
| `send_back` | any | `in_progress`; keeps the keypoints and stores the optional note |

- The note stays until the item is `done` again or is approved.

### What autosave guarantees

The annotation page saves the whole pose on every edit, so a pose paired
with the wrong frame would overwrite real work. Therefore:

- **A pose is saved only to the frame it was drawn on**, even when the save
  is still waiting as the annotator moves on or leaves the page.
- **A frame opens on the server's current copy**, read after it was opened.
  Nothing can be edited before that. If the read fails, the last known copy
  is shown; offline, the frame waits for the connection.
- **An unconfirmed edit is kept per frame** while the page is open. The
  "not saved" notice counts those frames, and Retry sends each one's newest
  pose to its own frame.
- **The newest pose wins.** Each frame has at most one save on its way;
  later edits wait, and only the newest is sent. A save unanswered for 20 s
  counts as failed.
- **A review applies to the pose on screen.** It waits for the frame's
  saves, and is not sent if the last one failed.

Two people editing the same frame at once are not covered: the last save
wins.

## 3. Storage

Plain files under `DATA_DIR` (default `./data`), with no database.

```
data/
  users.json
  _counters.json                      # next id of each kind
  emergency_code.json                 # at most one emergency code (§4)
  projects/<pid>/
    project.json                      # settings and labels
    items/<iid>.json
    annotations/<iid>__<uid>.json     # one file per item and author
    _videos/<name>.<ext>              # original uploads
    frames/<source>/f_<NNNNNN>.jpg
```

- **Writes are atomic** (`os.replace` from a temporary file), and all JSON
  goes through `app/core/storage.py`.
- **One process only.** Several workers would need file locks or a
  database.
- **Reads are cached, and the files stay the source of truth.** A file's
  text is reused only while its inode, size, mtime and ctime are unchanged,
  and only once it has been left alone for two seconds. A script, a restore
  or a manual edit is picked up at the next read, with no restart.
- **Frames are always JPEG.** The exporters skip an image they cannot
  measure, so every importer converts what it receives.
- **An item may have several annotation files.** A save is filed under the
  assignee, or under the caller when the item is unassigned, so assigning
  an item later can start a second file. The one with the latest
  `updated_at` counts, on screen and in every export. Reassigning never
  moves or rewrites annotations: `annotator_id` records who did the work.
- **`allowlist.json`** is a list of `{email, role, name}` kept outside
  `DATA_DIR`, at `ACCESS_ALLOWLIST_FILE` (default `../allowlist.json`,
  relative to the backend's working directory).

### Changing a record

There are no migrations. Prefer tolerant reads (`dict.get(key, default)`).
For an incompatible change, add a one-off script to `backend/scripts/` that
rewrites the files, and describe the new shape here first.

## 4. API

Base URL `/api/v1`; the interactive reference is at `/docs`. Every route
needs `Authorization: Bearer <jwt>`, except the sign-in routes and
`POST /auth/logout`.

**Who may call what.** The tables use these names:

- **admin**: the `admin` role. Others get **403**.
- **owner**: an admin, or the user who created the project.
- **member**: an owner, or an annotator with at least one item in the
  project.
- **holder**: an owner, or the annotator the item is assigned to.

Anyone outside owner, member or holder gets **404**, which hides that the
resource exists. One known exception: `DELETE /labels/{id}` answers 403.

### Sign-in

| Route | Purpose |
|---|---|
| `POST /auth/google` | `{credential}` (Google ID token) → `{access_token, token_type}` |
| `GET /auth/me` | The current user |
| `POST /auth/logout` | Clears the media cookie → 204 |
| `POST /auth/emergency/request` | `{email}` → always the same 200 |
| `POST /auth/emergency/verify` | `{email, code}` → a token, or a generic 400 |

**Sessions.** Every sign-in yields the same JWT (HS256,
`ACCESS_TOKEN_EXPIRE_MINUTES`, default 60). It cannot be revoked before it
expires, and no password is accepted anywhere.

**Google.** The backend verifies the token, requires a verified email, and
looks the email up in the allowlist. It then creates or updates the user,
taking the role from the allowlist.

- Errors: **401** for an invalid token, **403** for an email that is
  unverified or not listed, **503** when Google cannot be reached.
- The allowlist is read at every sign-in, so a change applies at once. A
  missing or malformed file refuses everyone.
- At startup the backend creates a user for each listed email, so work can
  be assigned before the first sign-in. It never deletes users; use
  `backend/scripts/reconcile_users.py` for that.

**Media cookie.** An `<img>` cannot send a Bearer token, so any
authenticated API call also sets `neolabel_session`, holding the same JWT,
when the request did not already carry it. Only `GET /files/...` (§5)
accepts it; the API never does, so another site cannot act for the user.
The cookie is `HttpOnly`, `SameSite=Strict`, and `Secure` when
`FRONTEND_URL` is https.

**Emergency code.** A way in for one admin, `EMERGENCY_ADMIN_EMAIL`, that
depends on neither Google nor the allowlist. The code is emailed through
Resend.

- Six digits, single use, valid for 10 minutes
  (`EMERGENCY_CODE_TTL_MINUTES`). Only its HMAC-SHA256, keyed by
  `SECRET_KEY`, is stored.
- The answers never reveal whether the email is the right one, whether a
  code was sent, or why a code was refused. A failed delivery appears only
  in the server log.
- After 5 wrong guesses (`EMERGENCY_CODE_MAX_ATTEMPTS`) the code is blocked
  but kept, so that using it up does not allow a new one at once.
- A new code waits for a cooldown: 60 s (`EMERGENCY_CODE_COOLDOWN_SECONDS`),
  doubling for every 5 wrong guesses since the last successful sign-in, up
  to one day (`EMERGENCY_CODE_MAX_COOLDOWN_SECONDS`). Guessing at that pace
  succeeds about 0.02% of the time over a month.
- The cost: someone who knows the admin's email can force a long cooldown.
  Deleting `DATA_DIR/emergency_code.json` resets it.

`emergency_code.json` holds `{email, code_hash, expires_at, attempts,
failures, created_at}`. `attempts` counts wrong guesses for this code;
`failures` carries over from code to code until a successful sign-in.

### Users, projects and labels

| Route | Who | Notes |
|---|---|---|
| `GET /users` | admin | Everyone, for assignment |
| `GET /projects` | any | Own projects and those with items assigned to you; an admin sees all, or one owner's with `?owner_id=` |
| `POST /projects` | any | `{name, description?, type, keypoint_schema}` |
| `GET /projects/{id}` | member | Includes the labels |
| `PATCH /projects/{id}` | owner | `name`, `description` |
| `DELETE /projects/{id}` | admin | Deletes everything in it |
| `POST /projects/{id}/labels` | owner | `{name, color?, shortcut?}` |
| `DELETE /labels/{id}` | owner | |

### Items, annotations and review

| Route | Who | Notes |
|---|---|---|
| `POST /projects/{id}/items/bulk` | owner | `{items: [{payload}]}` |
| `GET /projects/{id}/items` | member | `?limit=` (max 500) `&offset=&assigned_to=`; an annotator always gets only their own |
| `GET /items/{id}` | holder | The item with its annotation and `review_note` |
| `PUT /items/{id}/annotation` | holder | `{value}`; 422 when malformed (§2) |
| `DELETE /items/{id}/annotation` | holder | The item goes back to `pending` |
| `DELETE /items/{id}` | owner | |
| `POST /projects/{id}/items/delete-annotated` | admin | Deletes every `done` and `reviewed` item |
| `POST /items/{id}/review` | owner | `{action, note?}` (§2); 409 when the status does not allow it |
| `POST /projects/{id}/items/approve-all-done` | owner | `?source_video=`; every `done` item becomes `reviewed` |
| `GET /projects/{id}/items/outliers` | owner | `?source_video=&assigned_to=&unassigned=` |

**The outlier scan never changes anything.** It reads `done` and `reviewed`
infant annotations and reports a probable left/right swap, a visible
keypoint outside the image, or an impossible joint order. False positives
are expected when the subject is prone or on their side.

### Importing frames

All three are **admin** routes that take a multipart `file` (up to
**500 MiB**, otherwise 413) and an optional `assignee_id`.

| Route | Other fields | Result |
|---|---|---|
| `POST /projects/{id}/videos` | `fps` (up to 60), `rotation` (0, 90, 180, 270), `resize_mode` | One pending item per extracted frame, 640×640 |
| `POST /projects/{id}/import-images` | `resize_mode` | One pending item per JPG or PNG in the ZIP, 640×640, in one group named after the ZIP |
| `POST /projects/{id}/import-coco` | | One item per image, at its original size, already annotated when the ZIP says so |

- `resize_mode` is `pad` (letterbox, the default) or `stretch`.
- The COCO ZIP holds images and a JSON with `images` and `annotations` in
  the same folder, as Roboflow exports it. Each `train`, `valid` or `test`
  folder becomes its own group. Only the first annotation of an image is
  used. Keypoints are read as 17 points, so a `rodent` project answers 400
  and the UI does not offer this import there.
- **Imports and rotations run one at a time**; a second one waits. Other
  requests are served meanwhile.

### Managing videos

All are **admin** routes. `{source}` is the item's `source_video`. Each
answers 404 when no frame has that source.

| Route | Purpose |
|---|---|
| `GET /projects/{id}/videos` | Per video: `frames`, `done` (includes reviewed), `reviewed`, `unassigned`, and `assigned_to` (`null` when unassigned or mixed) |
| `PATCH /projects/{id}/videos/{source}/assign` | Moves frames to one user, or back to the pool |
| `POST /projects/{id}/videos/{source}/split` | Shares the free frames among annotators |
| `POST /projects/{id}/videos/{source}/rotate` | `{degrees: 90, 180 or 270}`, clockwise; rotates the frames and their keypoints |
| `DELETE /projects/{id}/videos/{source}` | Deletes its items, annotations, frames and original |

**Assign** takes `{assignee_id, from_assignee_id?, only_unfinished?}` and
moves every frame unless a filter is set. `assignee_id: null` returns them
to the pool.

- `from_assignee_id` moves only that user's frames. `null` means no filter,
  not "unassigned".
- `only_unfinished` leaves `done` and `reviewed` frames where they are.
  Frames sent back by a reviewer count as unfinished.
- 400 for an unknown user, 409 when no frame matches the filters.

**Split** takes `{assignee_ids: [...]}` and cuts the unassigned frames, in
`frame_index` order, into one contiguous block per annotator. The first
blocks take the remainder: 100 frames among 3 people gives 34, 33 and 33.
Frames that already have an annotator never move. 400 for an unknown user,
409 when no frame is free, 422 for an empty or repeated list.

### Export

`GET /projects/{id}/export?format=` — **owner**.

| `format` | Content | Items |
|---|---|---|
| `json`, `jsonl`, `csv` | One row per item: `id`, `payload`, `status`, `annotation` | All; `annotation` is null when pending |
| `bundle` | ZIP: `annotations.json` and `images/`, with paths relative to the archive | All |
| `yolo` | Ultralytics YOLO-pose ZIP, box padded by 10% | Annotated |
| `yolo_split` | The same, in `train`, `val` and `test` folders | Annotated |
| `coco` | COCO keypoints JSON, absolute pixels, box padded by 12% | Annotated |
| `coco_split` | ZIP with `train.json`, `val.json` and `test.json` | Annotated |

- **Annotated** means a well-formed annotation with the number of keypoints
  of the schema, at least one of them labeled, on a frame that exists in
  the project. Anything else is left out, so one bad record cannot break an
  export.
- **COCO is for infant projects only**; others get 422.
- **Splits** take `train`, `val`, `test` (percentages that must add up to
  100, otherwise 422; default 70/20/10) and `seed` (default 42). The same
  seed over the same frames gives the same split, frame for frame, in YOLO
  and in COCO. With `test=0` there is no test set.
- **`exclude_occluded=true`** (YOLO only) writes occluded keypoints as
  `0 0 0`. They still count toward the box.
- **`video_index=true`** (every format except the splits) adds
  `video_index.csv`, with the first frame, last frame and frame count of
  each video. JSON, JSONL, CSV and COCO then come as a ZIP.

## 5. Security and operation

### Media

`GET /files/projects/{pid}/{subdir}/{path}` serves frames and original
videos. It takes the media cookie (§4) or a Bearer token, and answers
**401** without either.

- `frames/`: an owner, or an annotator with an item **of that project**
  whose `image_url` is this file. `_videos/`: owners only. Anyone else gets
  **404**, and so does any other `subdir`: the JSON files are never served.
- An annotator's list of frames is remembered for up to 30 s, so a frame
  taken away may stay readable that long. A frame just assigned opens at
  once.
- Responses carry `Cache-Control: private` and `Vary: Cookie`, so the
  browser does not reuse a cached frame after sign-out.
- Only known image and video types are shown in the browser. Any other file
  is sent as a download, and every response carries `nosniff`, because the
  route shares the app's origin and an upload keeps the suffix it came with.

### Untrusted paths

- `payload.image_url` comes from users. Only `storage.frame_path()` may
  turn it into a file path, and only for a file inside **that project's
  own** `frames/`. Anything else is treated as an external address: exports
  skip the file, and deleting the item deletes no file.
- A `source_video` reaches the disk only when it is a single plain folder
  name. With any other value, `DELETE .../videos/{source}` deletes nothing.

### Limits and settings

- Rate limits per client IP, taken from `X-Forwarded-For`:
  `/auth/google` and `/auth/emergency/request`, 5 per minute;
  `/auth/emergency/verify`, 10 per minute.
- CORS accepts only `FRONTEND_URL`.
- Settings come from environment variables or `.env`
  (`app/core/config.py`). Video upload, image import and rotation need
  FFmpeg on `PATH`; the Docker images include it.
- `GET /health` answers `{"status": "ok"}`, with no login.
