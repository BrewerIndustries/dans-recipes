import argparse, os, json, secrets, mimetypes
from pathlib import Path
import urllib.request, urllib.parse
from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Depends
from fastapi.responses import HTMLResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
import yaml

import db

# ── Config ────────────────────────────────────────────────────
def load_config():
    cfg = {}
    cfg_path = Path('config.yaml')
    if cfg_path.exists():
        with open(cfg_path) as f:
            cfg = yaml.safe_load(f) or {}
    return {
        'admin_password': cfg.get('admin_password') or os.environ.get('ADMIN_PASSWORD', 'changeme'),
        'api_key': cfg.get('api_key') or os.environ.get('API_KEY', ''),
        'secret_key': cfg.get('secret_key') or os.environ.get('SECRET_KEY', 'dev-secret'),
        'db_path': cfg.get('db_path') or os.environ.get('DB_PATH', 'data/dans-recipes.db'),
        'port': cfg.get('port') or int(os.environ.get('PORT', 5050)),
    }

config = load_config()
db.set_db_path(config['db_path'])
db.init_db()

app = FastAPI(title="Dan's Recipes")

app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"], allow_credentials=True)

# ── Auth ──────────────────────────────────────────────────────
_sessions: set[str] = set()

def require_auth(request: Request):
    # Programmatic clients (e.g. Jarvis staging approved recipes) authenticate
    # with an X-API-Key header; browser clients use the session cookie.
    api_key = config.get("api_key")
    if api_key and request.headers.get("X-API-Key") == api_key:
        return
    token = request.cookies.get("session")
    if not token or token not in _sessions:
        raise HTTPException(status_code=401, detail="Unauthorized")

@app.post("/api/auth/login")
async def auth_login(request: Request, response: Response):
    data = await request.json()
    if data.get("password") != config["admin_password"]:
        raise HTTPException(status_code=401, detail="Wrong password")
    token = secrets.token_hex(32)
    _sessions.add(token)
    response.set_cookie("session", token, httponly=True, samesite="lax", max_age=86400 * 30)
    return {"ok": True}

@app.post("/api/auth/logout")
async def auth_logout(request: Request, response: Response):
    token = request.cookies.get("session")
    _sessions.discard(token)
    response.delete_cookie("session")
    return {"ok": True}

@app.get("/api/auth/me")
async def auth_me(request: Request):
    token = request.cookies.get("session")
    return {"loggedIn": bool(token and token in _sessions)}

# Legacy on-disk image dirs. Nothing is written here anymore — images now live
# in the application database (see below). These paths are kept only so a
# one-time startup migration can pull any pre-existing files into the DB.
SOURCE_IMAGES_DIR = Path(config['db_path']).parent / "source-images"
RECIPE_IMAGES_DIR = Path(config['db_path']).parent / "recipe-images"


# ── Image persistence (in the application database) ────────────
# House rule: every recipe photo is stored as bytes *in the app's own database*,
# never as a loose file on disk and never as a bare external URL. So a photo
# travels with the DB, survives a redeploy or a box wipe, and keeps working even
# if the source website goes down. The original URL is kept only in `source_url`
# for attribution. Images are served back out of the DB by the routes below;
# `recipes.image` / `recipes.source_image` hold the *filename* those routes use.

def _ext_from_content_type(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "png" in ct: return ".png"
    if "webp" in ct: return ".webp"
    if "gif" in ct: return ".gif"
    if "svg" in ct: return ".svg"
    if "pdf" in ct: return ".pdf"
    return ".jpg"

def _content_type_from_ext(ext: str) -> str:
    return mimetypes.guess_type(f"x{ext}")[0] or "application/octet-stream"

def _is_remote_url(value) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(("http://", "https://"))

def _download_image(img_url: str) -> tuple[str, bytes]:
    """Fetch an external image; return (content_type, bytes).
    Raises on network/IO failure so callers can decide whether to keep the URL."""
    req = urllib.request.Request(img_url.strip(), headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        content_type = r.headers.get("content-type", "image/jpeg").split(";")[0].strip()
        return content_type, r.read()

def _store_image(recipe_id: str, kind: str, content_type: str, data: bytes) -> str:
    """Persist image bytes in the DB under `{stem}{ext}` and return that filename.
    Clears any prior image of the same kind so a changed extension can't orphan a
    blob. `kind` is 'recipe' or 'source'; source filenames get a `-source` stem."""
    stem = recipe_id if kind == "recipe" else f"{recipe_id}-source"
    filename = f"{stem}{_ext_from_content_type(content_type)}"
    db.delete_recipe_images(recipe_id, kind)
    db.put_image(filename, recipe_id, kind, content_type, data)
    return filename

def localize_recipe_images(id: str, data: dict) -> dict:
    """If `image`/`source_image` point at external URLs, download the bytes into
    the DB and rewrite the fields to our own filenames. Mutates and returns
    `data`. On download failure the original URL is left untouched (better a
    hot-link than no image)."""
    if _is_remote_url(data.get("image")):
        try:
            ct, blob = _download_image(data["image"])
            fname = _store_image(id, "recipe", ct, blob)
            data["image"] = f"/recipe-images/{fname}"
        except Exception as e:
            print(f"[localize] recipe {id}: failed to fetch image {data['image']!r}: {e}")
    if _is_remote_url(data.get("source_image")):
        try:
            ct, blob = _download_image(data["source_image"])
            fname = _store_image(id, "source", ct, blob)
            data["source_image"] = fname
        except Exception as e:
            print(f"[localize] recipe {id}: failed to fetch source_image {data['source_image']!r}: {e}")
    return data

def backfill_remote_images() -> int:
    """One-off: walk every recipe and pull any image still linked to an external
    URL into the DB. Returns the number of recipes updated."""
    changed = 0
    for row in db.get_all_recipes():
        rid = row["id"]
        recipe = db.get_recipe(rid)
        if not recipe:
            continue
        before = (recipe.get("image"), recipe.get("source_image"))
        localize_recipe_images(rid, recipe)
        if (recipe.get("image"), recipe.get("source_image")) != before:
            db.update_recipe(rid, recipe)
            changed += 1
            print(f"[backfill] {rid}: image={recipe.get('image')!r} source_image={recipe.get('source_image')!r}")
    print(f"[backfill] done — {changed} recipe(s) updated.")
    return changed

def migrate_disk_images_to_db() -> int:
    """Idempotent: import any pre-existing on-disk images (from the old file-based
    store) into the DB. Safe to run on every startup — files already imported are
    skipped, and the originals are left in place. Returns the count imported."""
    imported = 0
    for d, kind in ((RECIPE_IMAGES_DIR, "recipe"), (SOURCE_IMAGES_DIR, "source")):
        if not d.exists():
            continue
        for f in sorted(d.iterdir()):
            if not f.is_file() or f.name.startswith("."):
                continue
            if db.image_exists(f.name):
                continue
            stem = f.stem
            if kind == "source" and stem.endswith("-source"):
                recipe_id = stem[: -len("-source")]
            else:
                recipe_id = stem
            content_type = _content_type_from_ext(f.suffix)
            try:
                db.put_image(f.name, recipe_id, kind, content_type, f.read_bytes())
                imported += 1
                print(f"[img-migrate] imported {f.name} ({kind}) for recipe {recipe_id}")
            except Exception as e:
                print(f"[img-migrate] failed on {f.name}: {e}")
    if imported:
        print(f"[img-migrate] done — {imported} image(s) imported into the DB.")
    return imported

# Pull any legacy on-disk images into the DB on startup (idempotent).
migrate_disk_images_to_db()

# Mount static directories
app.mount("/css", StaticFiles(directory="css"), name="css")
app.mount("/js", StaticFiles(directory="js"), name="js")
app.mount("/data", StaticFiles(directory="data"), name="data")


# ── Image serving (out of the DB) ──────────────────────────────
@app.get("/recipe-images/{filename}")
async def serve_recipe_image(filename: str):
    img = db.get_image(filename)
    if not img:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=img["data"], media_type=img["content_type"],
                    headers={"Cache-Control": "public, max-age=31536000"})

@app.get("/source-images/{filename}")
async def serve_source_image(filename: str):
    img = db.get_image(filename)
    if not img:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=img["data"], media_type=img["content_type"],
                    headers={"Cache-Control": "public, max-age=31536000"})


# ── HTML routes ────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def index():
    return FileResponse("index.html")

@app.get("/recipe/{id}", response_class=HTMLResponse)
async def recipe_page(id: str):
    return FileResponse("recipe.html")

@app.get("/sourdough", response_class=HTMLResponse)
async def sourdough_page():
    return FileResponse("index.html")

# ── Recipe endpoints ───────────────────────────────────────────
@app.get("/api/recipes")
async def list_recipes(category: str = None, tag: str = None, q: str = None):
    return db.get_all_recipes(category=category, tag=tag, search=q)

@app.get("/api/recipes/{id}")
async def get_recipe(id: str):
    r = db.get_recipe(id)
    if not r:
        raise HTTPException(status_code=404, detail="Not found")
    return r

@app.post("/api/recipes", dependencies=[Depends(require_auth)])
async def create_recipe(request: Request):
    data = await request.json()
    localize_recipe_images(data["id"], data)
    id = db.create_recipe(data)
    return {"id": id}

@app.put("/api/recipes/{id}", dependencies=[Depends(require_auth)])
async def update_recipe(id: str, request: Request):
    data = await request.json()
    if not db.get_recipe(id):
        raise HTTPException(status_code=404, detail="Not found")
    localize_recipe_images(id, data)
    db.update_recipe(id, data)
    return {"ok": True}

@app.delete("/api/recipes/{id}", dependencies=[Depends(require_auth)])
async def delete_recipe(id: str, request: Request):
    if not db.get_recipe(id):
        raise HTTPException(status_code=404, detail="Not found")
    db.delete_recipe(id)
    return {"ok": True}

# ── Sourdough log endpoints ────────────────────────────────────
@app.get("/api/sourdough/log")
async def get_log():
    entries = db.get_log_entries()
    for e in entries:
        if e.get('flour_used') and e.get('water_used') and e['flour_used'] > 0:
            e['hydration'] = round(e['water_used'] / e['flour_used'] * 100, 1)
        else:
            e['hydration'] = None
    return entries

@app.post("/api/sourdough/log", dependencies=[Depends(require_auth)])
async def create_log(request: Request):
    data = await request.json()
    id = db.create_log_entry(data)
    return {"id": id}

@app.put("/api/sourdough/log/{id}", dependencies=[Depends(require_auth)])
async def update_log(id: int, request: Request):
    data = await request.json()
    db.update_log_entry(id, data)
    return {"ok": True}

@app.delete("/api/sourdough/log/{id}", dependencies=[Depends(require_auth)])
async def delete_log(id: int, request: Request):
    db.delete_log_entry(id)
    return {"ok": True}

# ── Image uploads ─────────────────────────────────────────────
@app.post("/api/recipes/{id}/source-image", dependencies=[Depends(require_auth)])
async def upload_source_image(id: str, file: UploadFile = File(...)):
    if not db.get_recipe(id):
        raise HTTPException(status_code=404, detail="Not found")
    suffix = Path(file.filename).suffix.lower() or ".jpg"
    content_type = file.content_type or _content_type_from_ext(suffix)
    filename = _store_image(id, "source", content_type, await file.read())
    db.set_source_image(id, filename)
    return {"filename": filename}

@app.post("/api/recipes/{id}/image", dependencies=[Depends(require_auth)])
async def upload_recipe_image(id: str, file: UploadFile = File(...)):
    if not db.get_recipe(id):
        raise HTTPException(status_code=404, detail="Not found")
    suffix = Path(file.filename).suffix.lower() or ".jpg"
    content_type = file.content_type or _content_type_from_ext(suffix)
    filename = _store_image(id, "recipe", content_type, await file.read())
    url = f"/recipe-images/{filename}"
    db.update_recipe(id, {**db.get_recipe(id), 'image': url})
    return {"url": url}

# ── Fetch photo from source URL via Microlink ─────────────────
@app.post("/api/recipes/{id}/fetch-photo", dependencies=[Depends(require_auth)])
async def fetch_photo(id: str):
    recipe = db.get_recipe(id)
    if not recipe:
        raise HTTPException(status_code=404, detail="Not found")
    source_url = recipe.get("source_url")
    if not source_url:
        raise HTTPException(status_code=400, detail="Recipe has no source URL — add one first")
    # Ask Microlink for the og:image
    try:
        ml_url = f"https://api.microlink.io?url={urllib.parse.quote(source_url, safe='')}"
        req = urllib.request.Request(ml_url, headers={"User-Agent": "dans-recipes/1.0"})
        with urllib.request.urlopen(req, timeout=12) as r:
            payload = json.loads(r.read())
        img_url = (payload.get("data") or {}).get("image", {})
        if isinstance(img_url, dict):
            img_url = img_url.get("url")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Microlink error: {e}")
    if not img_url:
        raise HTTPException(status_code=404, detail="No image found at that URL")
    # Download our own copy of the image into the DB
    try:
        ct, blob = _download_image(img_url)
        fname = _store_image(id, "recipe", ct, blob)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Image download failed: {e}")
    url = f"/recipe-images/{fname}"
    db.update_recipe(id, {**recipe, "image": url})
    return {"url": url}

# ── Made log endpoints ────────────────────────────────────────
@app.get("/api/recipes/{id}/made")
async def get_made(id: str):
    return db.get_made_log(id)

@app.post("/api/recipes/{id}/made", dependencies=[Depends(require_auth)])
async def add_made(id: str, request: Request):
    if not db.get_recipe(id):
        raise HTTPException(status_code=404, detail="Not found")
    data = await request.json()
    entry_id = db.add_made_entry(id, data.get("made_on") or None, data.get("notes"))
    return {"id": entry_id}

@app.delete("/api/recipes/{id}/made/{entry_id}", dependencies=[Depends(require_auth)])
async def delete_made(id: str, entry_id: int):
    db.delete_made_entry(entry_id)
    return {"ok": True}

# ── Comment endpoints ─────────────────────────────────────────
@app.get("/api/recipes/{id}/comments")
async def get_comments(id: str):
    return db.get_comments(id)

@app.post("/api/recipes/{id}/comments", dependencies=[Depends(require_auth)])
async def add_comment(id: str, request: Request):
    if not db.get_recipe(id):
        raise HTTPException(status_code=404, detail="Not found")
    data = await request.json()
    comment = (data.get("comment") or "").strip()
    if not comment:
        raise HTTPException(status_code=400, detail="comment required")
    comment_id = db.add_comment(id, comment)
    return {"id": comment_id}

@app.delete("/api/recipes/{id}/comments/{comment_id}", dependencies=[Depends(require_auth)])
async def delete_comment(id: str, comment_id: int):
    db.delete_comment(comment_id)
    return {"ok": True}

# ── Category/tag endpoints ─────────────────────────────────────
@app.get("/api/categories")
async def categories():
    return db.get_categories()

@app.get("/api/tags")
async def tags():
    return db.get_tags()

@app.post("/api/tags/rename", dependencies=[Depends(require_auth)])
async def rename_tag(request: Request):
    data = await request.json()
    old, new = data.get("old", "").strip(), data.get("new", "").strip().lower()
    if not old or not new:
        raise HTTPException(status_code=400, detail="old and new required")
    count = db.rename_tag(old, new)
    return {"updated": count}

@app.delete("/api/tags/{tag:path}", dependencies=[Depends(require_auth)])
async def delete_tag(tag: str):
    count = db.delete_tag(tag)
    return {"updated": count}

# ── Entry point ────────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--backfill-images", action="store_true",
                        help="Download local copies of any recipe images still linked to external URLs, then exit.")
    args = parser.parse_args()
    if args.backfill_images:
        backfill_remote_images()
        raise SystemExit(0)
    port = args.port or config['port']
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
