# Dan's Recipes

Personal recipe manager — browse/search a collection, view/print recipes, and (as admin)
create/edit/delete recipes, attach photos, log bakes, and comment. FastAPI + SQLite +
vanilla-JS static frontend. See [CLAUDE.md](CLAUDE.md) for the full architecture guide.

## Run locally

```bash
pip install -r requirements.txt
cp config.example.yaml config.yaml   # then edit passwords
python app.py                        # serves on :5050 (override: --port 5051)
```

## Images live in the database

Recipe photos are the app's own responsibility, never a hot-link and never a loose file on
disk. Every photo is stored **as bytes in the application database** (the `recipe_images`
table), so it travels with the DB, survives a redeploy or a box wipe, and keeps working even
if the source website goes down. Whenever an image is **uploaded** or a **URL is entered**
(the editor's Image field, or an external URL sent via the API), the server reads/downloads
the bytes into the DB and rewrites the field to a path the app serves from the DB:

- `image` → stored under filename `{id}.{ext}`, field becomes `/recipe-images/{id}.{ext}`
- `source_image` → stored under filename `{id}-source.{ext}`, field becomes the bare filename
  (rendered via `/source-images/{filename}`)

`/recipe-images/{filename}` and `/source-images/{filename}` are served straight out of the DB
(with the stored content-type and a long cache header) — there are no image files on disk.
The original URL is kept only in `source_url` for attribution. If a download fails the
original URL is left untouched (a hot-link beats no image), and a warning is logged.

**Migration is automatic.** On startup the app idempotently imports any pre-existing on-disk
images (from the old file-based store under `data/recipe-images/` and `data/source-images/`)
into the DB, skipping ones already imported and leaving the original files untouched. No
manual step is needed on deploy.

### Backfill remote URLs

To pull copies of any images still linked to external URLs into the DB (one-off, safe to
re-run — it's idempotent):

```bash
python app.py --backfill-images
```

Run it wherever the live DB lives (i.e. on the server, in each service's dir/venv), then
restart the service if needed.

## Deployment

Runs on the Tailscale server as two systemd services (prod `:5050`, dev `:5051`) from the git
checkout. Deploy = SSH in, `git pull`, `sudo systemctl restart dans-recipes[-dev]`. Work on a
feature branch and promote to `main` only via an approved PR. Full details in
[CLAUDE.md](CLAUDE.md).
