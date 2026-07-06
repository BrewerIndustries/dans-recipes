# Dan's Recipes — CLAUDE.md

Personal recipe manager. Browse/search a recipe collection (Fuse.js fuzzy search, category
tabs, tag filters), view/print individual recipes, and — when logged in as admin — create,
edit, and delete recipes inline, upload or auto-fetch a photo per recipe, log when a recipe
was "made", and leave comments. Has a dedicated **Sourdough** section with a bake log that
tracks flour/water/starter and computes hydration. Single-user: one shared admin password
gates all writes; reads are public.

## Stack

| Layer     | Choice                                                                 |
|-----------|------------------------------------------------------------------------|
| Backend   | **FastAPI** + Uvicorn (ASGI). Note: NOT Flask.                          |
| DB        | **SQLite** (`data/dans-recipes.db`, WAL mode) via stdlib `sqlite3`.    |
| Frontend  | Static HTML + **vanilla JS** + CSS. No build step, no framework.       |
| Search    | `js/fuse.min.js` (Fuse.js), client-side.                               |
| Config    | `config.yaml` (YAML) with env-var fallbacks.                           |

## Run locally

```bash
pip install -r requirements.txt
cp config.example.yaml config.yaml   # then edit passwords
python app.py                        # serves on :5050 (override: --port 5051)
```

Config resolution (`load_config` in `app.py`): `config.yaml` key → env var → default.
Keys: `admin_password` (default `changeme`), `api_key`, `secret_key`, `db_path`
(default `data/dans-recipes.db`), `port` (default `5050`). `config.yaml` is gitignored.

- App serves `index.html` at `/`, `recipe.html` at `/recipe/{id}`, and also `/sourdough`.
- Static mounts: `/css`, `/js`, `/data`, `/source-images`, `/recipe-images`.
- Auth: `POST /api/auth/login` sets an in-memory session cookie (30d). Sessions live in a
  process-local `set` — **all logins drop on restart**. Writes require the `session` cookie
  (`require_auth` dependency); GET endpoints are public.

## Data model (`db.py`, tables auto-created on startup by `init_db()`)

| Table               | Purpose                                                                   |
|---------------------|---------------------------------------------------------------------------|
| `recipes`           | id (TEXT PK, slug), title, category, tags/sections/variations (JSON text), yield, image, instructions, notes, source_url, source_image, timestamps. |
| `sourdough_log`     | bake log: name, dates, flour/water/starter_used (REAL), ranking, notes, recipe_id. |
| `recipe_made_log`   | "made on" entries per recipe (FK, cascade delete).                        |
| `recipe_comments`   | free-text comments per recipe (FK, cascade delete).                       |

- `tags`, `sections`, `variations` are stored as **JSON strings**; `_deserialize()` parses
  them on read. `create_recipe`/`update_recipe` re-serialize with `json.dumps`.
- Hydration is computed at request time in `app.py` (`water_used/flour_used*100`), not stored.
- **Migrations run inline in `init_db()`** (idempotent ALTER-in-try/except, plus a table-rebuild
  to make `made_on` nullable). Adding a column? Follow that pattern. `migrate.py` is a separate
  one-time importer that seeds the DB from `data/index.json` + `data/recipes/*.json`.

## Notable endpoints

- Recipes CRUD: `/api/recipes` (GET list w/ `?category=&tag=&q=`, POST), `/api/recipes/{id}` (GET/PUT/DELETE).
- Images: `POST /api/recipes/{id}/image` (upload), `/source-image`, and `/fetch-photo`
  (grabs og:image via the **Microlink** API `api.microlink.io` — needs outbound internet).
- Sourdough log, made log, comments, categories, tags (incl. rename/delete tag) — see `app.py`.

## Directory map

| Path              | What                                                              |
|-------------------|------------------------------------------------------------------|
| `app.py`          | FastAPI app, routes, auth, config, entry point.                  |
| `db.py`           | SQLite access + schema + inline migrations.                      |
| `migrate.py`      | One-off JSON→SQLite seed importer.                               |
| `index.html`, `recipe.html` | Two static pages.                                      |
| `js/main.js`      | Browse/search/grid + category/tag UI.                            |
| `js/recipe.js`    | Single-recipe view + inline editor.                             |
| `js/auth.js`      | Login modal, session state, `authFetch` 401 retry.              |
| `js/fuse.min.js`  | Vendored Fuse.js.                                                |
| `css/style.css`   | All styling.                                                     |
| `data/`           | `index.json` + `recipes/*.json` (seed data); DB + images live here at runtime (gitignored). |
| `deploy/`         | systemd unit files (see below).                                 |

## Deployment

Runs on the Tailscale server **dan@100.102.159.57** as two systemd services (prod + dev),
both from the git repo checked out under `/home/dan/`:

| Env  | Unit file                        | Dir                        | Port | URL                                      |
|------|----------------------------------|----------------------------|------|------------------------------------------|
| prod | `deploy/dans-recipes.service`    | `/home/dan/dans-recipes`   | 5050 | https://dans-recipes.dabrewer.dev/       |
| dev  | `deploy/dans-recipes-dev.service`| `/home/dan/dans-recipes-dev` | 5051 | https://dans-recipes.dev.dabrewer.dev/ |

Each uses its own `.venv` and logs to `data/app.log`. Deploy = SSH in, `git pull`, restart
the service (`sudo systemctl restart dans-recipes[-dev]`). HTTPS/domain via nginx reverse
proxy (external to this repo).

## Workflow ⚠️

- **Work on `dev`. Promote to `main` ONLY via a PR the user approves.** Never fast-forward,
  reset-push, or push straight to `main`.
- **Update `README.md`** (currently empty) after any meaningful change — house rule.
- It's **FastAPI, not Flask** — don't reach for `flask` idioms.
- Sessions are in-memory: expect to re-login after any restart/redeploy.
- Schema changes go in `init_db()` as idempotent migrations; don't hand-edit the prod DB.
- `data/*.db`, `data/app.log`, and `config.yaml` are gitignored — never commit them.
