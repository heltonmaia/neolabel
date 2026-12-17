# NeoLabel

**Video-based pose annotation, built for research.**

NeoLabel turns videos into frames, hands the frames out to annotators,
supports review of the result, and exports a dataset ready for training.
It ships two keypoint schemas: **17-point infant pose** (COCO) and
**7-point rodent pose**, for assays such as Open Field and Elevated Plus
Maze. Everything is stored as plain files on disk, with no database.

<p align="center">
  <img src="docs/screenshots/pose-annotate.png" alt="Annotation page: a frame with all 17 keypoints placed on the left, the keypoint guide and action buttons on the right" width="820">
  <br>
  <sub><em>Annotation page. The frame is AI-generated; no real subject is shown.</em></sub>
</p>

## Workflow

1. **Import.** Upload a video and choose the frame rate (FFmpeg extracts
   the frames), upload a ZIP of images, or, in infant projects, import a
   COCO keypoints dataset that is already annotated. Videos and images are
   resized to 640×640, letterboxed or stretched; COCO images keep their
   size.
2. **Assign.** Give a whole video to one annotator, or split its free
   frames among several. Annotators see only the frames assigned to them.
3. **Annotate.** Use the mouse or the keyboard. Every edit is saved
   automatically, and a failed save stays on screen until it is retried.
4. **Review.** Approve a frame, or send it back with a note. An outlier
   scan of infant projects suggests frames worth a second look, such as a
   probable left/right swap.
5. **Export.** Download YOLO-pose, COCO keypoints, JSON, CSV, or a bundle
   with the frames.

<p align="center">
  <img src="docs/screenshots/project.png" alt="Project page: panels for video upload, image ZIP upload and COCO import, above a table of videos with progress and assignee" width="820">
  <br>
  <sub><em>Project page, as an admin sees it (made-up data).</em></sub>
</p>

## Keypoint schemas

The schema is chosen when the project is created and cannot be changed
afterwards.

| Schema | Keypoints |
|---|---|
| Infant (17) | COCO order: nose, eyes, ears, shoulders, elbows, wrists, hips, knees, ankles |
| Rodent (7) | `N` nose, `LEar` / `REar` ears, `BC` body center, `TB` / `TM` / `TT` tail base, middle, tip |

<p align="center">
  <img src="docs/schemas/rodent-pose.svg" alt="Rodent pose with its 7 keypoints: N, LEar, REar, BC, TB, TM, TT" width="260">
</p>

## Annotation shortcuts

| Key | Action |
|---|---|
| Click / right-click | Place the keypoint as visible / occluded |
| Arrows, then `Enter` or `Space` | Move the cursor, then place the keypoint |
| `Tab` or `N` / `Shift+Tab` or `P` | Next / previous keypoint |
| `1`–`9` | Jump to a keypoint |
| `O` / `X` | Occluded / out of frame |
| `Shift` + drag, `Shift` + arrows | Move the whole pose |
| `U` / `Backspace` / `C` | Undo (50 steps) / clear the point / clear all |
| `[` / `]` | Previous / next frame |

A frame is done when every keypoint is either placed or marked out of
frame. *Copy previous pose* starts a frame from the one before it.

## Roles

- **admin**: imports data, assigns frames, reviews, exports, deletes.
- **annotator**: annotates the frames assigned to them.

A project's owner can also review and export it. A third role, `reviewer`,
is accepted but currently behaves like `annotator`.

## Export formats

| Format | Frames included | Use |
|---|---|---|
| YOLO-pose | Annotated | Training with Ultralytics |
| COCO keypoints (infant only) | Annotated | ViTPose, MMPose, pycocotools |
| JSON, JSONL, CSV | All; pending ones have no annotation | Scripts and inspection |
| Full bundle | All, with the image files | Archiving, moving between machines |

YOLO and COCO also come split into train/val/test. The same seed and
percentages give the same split in both formats.

## Run it

You need [Docker](https://docs.docker.com/get-docker/) and at least one way
to sign in, since there are no passwords:

- **Google Sign-In**, for everyone: an OAuth 2.0 *Web application* client
  ID, with `http://localhost:5173` as an authorized JavaScript origin. No
  client secret is needed.
- **Emergency access**, for one admin: a one-time code sent by email
  through [Resend](https://resend.com), for when Google is unavailable. It
  lives at `/emergency` and is not linked from the sign-in page.

```bash
cp .env.example .env                        # fill in the sign-in settings
cp allowlist.example.json allowlist.json    # who may sign in, and their role
docker compose up --build -d
```

Open <http://localhost:5173>. The API documentation is at
<http://localhost:8000/docs>.

Only emails in `allowlist.json` can sign in with Google. An email you add
works at once; restart the backend if you want to assign frames to that
person before their first sign-in. An email you remove is refused at the
next sign-in, and a session already open ends within 60 minutes.

### Without Docker

You need Python 3.11+, Node 20+, [uv](https://docs.astral.sh/uv/) and
FFmpeg on `PATH`. Create `.env` and `allowlist.json` as above, then:

```bash
ln -s ../.env backend/.env && ln -s ../.env frontend/.env

cd backend && uv venv && uv pip install -e . --group dev
uv run --no-project uvicorn app.main:app --reload      # http://localhost:8000

cd frontend && npm ci && npm run dev                   # in another terminal
```

Run the backend tests with `uv run --no-project pytest` inside `backend/`,
and check the frontend types with `npx tsc -b --noEmit` inside `frontend/`.

## Data and privacy

- Everything lives in `data/` (`backend/data/` without Docker; set
  `DATA_DIR` to change it): one folder per project, with its settings,
  items, annotations, videos and frames. To back it up, copy that folder
  together with `.env` and `allowlist.json`.
- Frames and videos need a login, like the rest of the API. An annotator
  can open only the frames assigned to them.
- In production, serve it over HTTPS and set your own `SECRET_KEY`. Start
  from `.env.prod.example` and `docker-compose.prod.yml`.

The domain model, the API and the storage rules are in
**[SPEC.md](./SPEC.md)**.

## Cite

**The software.** If you use NeoLabel in academic work, please cite it.
GitHub's **Cite this repository** button gives the APA and BibTeX entries
from [CITATION.cff](./CITATION.cff), or copy this one:

```bibtex
@software{maia_neolabel_2026,
  author    = {Maia, Helton and {Tavares Filho}, Marcos Aur{\'e}lio},
  title     = {{NeoLabel}: Video-based pose annotation for research},
  year      = {2026},
  version   = {0.1.0},
  publisher = {Zenodo},
  doi       = {10.5281/zenodo.21881448},
  url       = {https://doi.org/10.5281/zenodo.21881448},
  license   = {Apache-2.0}
}
```

**The dataset.** NeoLabel was built to annotate our neonatal pose dataset,
published on [PhysioNet](https://doi.org/10.13026/2wx5-1557) (3,079
face-blurred frames with 17 keypoints, credentialed access). If you use the
data, cite it as well:

```bibtex
@misc{maia_neonatal_pose_2026,
  author    = {Maia, Helton and Fernandes, Aline and {Tavares Filho}, Marcos Aur{\'e}lio and Ribeiro, Simone and Rodrigues-Machado, Maria da Gl{\'o}ria and Pereira, Silvana and Leao, Richardson},
  title     = {Face-blurred neonatal image dataset with 17 keypoint annotations for pose estimation in intensive care},
  year      = {2026},
  version   = {1.0.0},
  publisher = {PhysioNet},
  doi       = {10.13026/2wx5-1557},
  url       = {https://doi.org/10.13026/2wx5-1557}
}
```

PhysioNet also asks for its own standard citation, given on the dataset
page.

## License and authors

[Apache License 2.0](./LICENSE). If you redistribute NeoLabel, keep
`LICENSE` and `NOTICE` and mark the files you changed.

- **Helton Maia** — <helton.maia@ufrn.br> —
  [heltonmaia.com](https://heltonmaia.com)
- **Marcos Aurélio Tavares Filho**
