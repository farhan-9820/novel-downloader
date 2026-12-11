"""Local web UI for novel_scraper.py:  uv run app.py  ->  http://127.0.0.1:5050 (opens in your browser)

Downloads run in a queue worked by WORKERS background threads. The queue is saved
to jobs.json, so closing the app mid-download and starting it again carries on.
Chapters already in a novel's .chapter_cache are checked first and never refetched.
Each finished download writes novel.json (all cached chapters, in order) and,
if asked, an EPUB via json_to_epub.py.
"""
import json
import queue
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory

import novel_scraper as ns

HERE = Path(__file__).resolve().parent
DOWNLOADS = HERE / "downloads"  # default; the folder chosen in the UI lives in settings.json
JOBS_FILE = HERE / "jobs.json"
SETTINGS_FILE = HERE / "settings.json"
JSON_TO_EPUB = HERE / "json_to_epub.py"
WORKERS = 2  # novels downloading at once; each one runs its own session/browser

app = Flask(__name__)
INFO = {}    # novel url -> load_novel() result, so /download doesn't refetch the TOC
JOBS = {}    # job id -> job (insertion order = display order)
QUEUE = queue.Queue()
LOCK = threading.Lock()
CHANGED = threading.Condition()  # wakes /api/events the moment anything changes (no polling)
VERSION = 0


def changed():
    global VERSION
    with CHANGED:
        VERSION += 1
        CHANGED.notify_all()


def cached_numbers(novel_dir):
    cache = Path(novel_dir) / ".chapter_cache"
    return sorted(int(f.stem) for f in cache.glob("*.json") if f.stem.isdigit()) if cache.is_dir() else []


# ------------------------------------------------------------------ pages

@app.get("/")
def index():
    return send_from_directory(HERE / "static", "index.html")


@app.get("/api/settings")
def get_settings():
    return jsonify(download_dir=str(DOWNLOADS))


@app.post("/api/settings")
def set_settings():
    global DOWNLOADS
    raw = (request.json or {}).get("download_dir", "").strip().strip('"')
    path = Path(raw).expanduser()
    if not raw or not path.is_absolute():
        return jsonify(error="Enter a full folder path, like D:\\Novels"), 400
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify(error=f"Can't use that folder: {e.strerror or e}"), 400
    DOWNLOADS = path
    SETTINGS_FILE.write_text(json.dumps({"download_dir": str(path)}, indent=2), encoding="utf-8")
    return jsonify(download_dir=str(path))


def load_settings():
    global DOWNLOADS
    if SETTINGS_FILE.exists():
        DOWNLOADS = Path(json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))["download_dir"])


@app.post("/api/info")
def info():
    url = (request.json or {}).get("url", "").strip()
    if not url.startswith(("http://", "https://")):
        return jsonify(error="Paste the full link to the novel's page, starting with https://"), 400
    try:
        INFO[url] = ns.load_novel(url)
    except Exception as e:
        return jsonify(error=f"Couldn't open that novel page: {e}"), 400
    return jsonify(INFO[url] | {"saved": cached_numbers(DOWNLOADS / INFO[url]["slug"]),
                                "dir": str(DOWNLOADS / INFO[url]["slug"])})


@app.post("/api/download")
def download():
    body = request.json or {}
    url = body.get("url", "").strip()
    if url not in INFO:
        return jsonify(error="Load the novel first"), 400
    info = INFO[url]
    lo, hi = body.get("start") or 1, body.get("end") or float("inf")
    if info["mode"] == "toc":
        items = [(c["n"], c["url"]) for c in info["chapters"] if lo <= c["n"] <= hi]
    else:
        items = []  # crawl: chapters are discovered as we go
    job = {
        "id": uuid.uuid4().hex[:8], "url": url, "title": info["title"], "author": info["author"],
        "slug": info["slug"], "dir": str(DOWNLOADS / info["slug"]), "mode": info["mode"],
        "session": info["session"], "items": items,
        "start_url": body.get("start_url") or info["start_url"],
        "max_chapters": int(body.get("max_chapters") or 10000), "make_epub": bool(body.get("epub", True)),
        "states": {str(n): "queued" for n, _ in items},
        "status": "queued", "created": time.time(), "ended": None, "current": None,
        "epub": None, "log": [], **fresh_counters(),
    }
    with LOCK:
        JOBS[job["id"]] = job
    save_jobs()
    QUEUE.put(job)
    return jsonify(id=job["id"]), 202


def fresh_counters():
    return {"fetched": 0, "words": 0, "chars": 0, "started": None}


@app.post("/api/jobs/<job_id>/cancel")
def cancel(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(error="No such download"), 404
    job["cancel"] = True
    if job["status"] == "queued":
        job["status"] = "cancelled"
    save_jobs()
    return jsonify(ok=True)


@app.post("/api/jobs/clear")
def clear_finished():
    with LOCK:
        for job_id in [i for i, j in JOBS.items() if j["status"] not in ("queued", "running")]:
            del JOBS[job_id]
    save_jobs()
    return jsonify(ok=True)


@app.get("/api/status")
def status():
    return jsonify(snapshot())


@app.get("/api/events")
def events():
    """Server-sent events: one message per change, pushed as it happens."""
    def stream():
        seen = -1
        while True:
            with CHANGED:  # blocks until something changes; 15 s is only a keep-alive
                CHANGED.wait_for(lambda: VERSION != seen, timeout=15)
                seen = VERSION
            yield f"data: {json.dumps(snapshot())}\n\n"
    return Response(stream(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})


def snapshot():
    with LOCK:
        jobs = [public(j) for j in JOBS.values()]
    return {"jobs": jobs, "now": time.time()}


def public(job):
    states = list(job["states"].values())
    return {k: v for k, v in job.items() if k not in ("items", "log", "cancel")} | {
        "total": len(job["items"]) if job["mode"] == "toc" else None,
        "done": states.count("saved"), "failed": states.count("failed"), "log": job["log"][-200:],
    }


# ------------------------------------------------------------------ library

@app.get("/api/library")
def library():
    novels = []
    if DOWNLOADS.is_dir():
        for d in sorted(DOWNLOADS.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not d.is_dir():
                continue
            meta = read_meta(d)
            novels.append({
                "slug": d.name, "title": meta.get("title") or d.name.replace("-", " ").title(),
                "author": meta.get("author"), "url": meta.get("url"), "dir": str(d),
                "chapters": len(cached_numbers(d)),
                "epubs": sorted(f.name for f in d.glob("*.epub")),
                "updated": d.stat().st_mtime,
            })
    return jsonify(novels=novels)


@app.post("/api/library/<slug>/epub")
def library_epub(slug):
    d = DOWNLOADS / slug
    if not DOWNLOADS.is_dir() or slug not in {p.name for p in DOWNLOADS.iterdir() if p.is_dir()}:
        return jsonify(error="No such novel"), 404
    meta = read_meta(d)
    try:
        json_path = ns.assemble_novel(d, meta.get("title") or slug.replace("-", " ").title(),
                                      meta.get("author") or "Unknown")
        return jsonify(epub=str(make_epub(json_path)))
    except Exception as e:
        return jsonify(error=f"Couldn't build the EPUB: {e}"), 500


def read_meta(d):
    try:
        return json.loads((d / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def make_epub(json_path):
    out = json_path.with_name(f"{json_path.parent.name}.epub")
    done = subprocess.run([sys.executable, str(JSON_TO_EPUB), str(json_path), str(out)],
                          capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "json_to_epub failed")
    return out


# ------------------------------------------------------------------ worker

def run_job(job):
    if job["status"] == "cancelled":
        return
    def log(line):  # keep the last 500 lines; jobs.json is rewritten after every chapter
        job["log"].append(line)
        del job["log"][:-500]

    job.update(status="running", started=job["started"] or time.time(), ended=None)
    out_dir = Path(job["dir"])
    cache_dir = out_dir / ".chapter_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "meta.json").write_text(json.dumps(
        {k: job[k] for k in ("title", "author", "url")}, ensure_ascii=False), encoding="utf-8")
    domain, profile = ns.get_profile(job["url"])

    # resume: check the cache first, then fetch only what's missing
    cached = set(cached_numbers(out_dir))
    for n, _ in job["items"]:
        job["states"][str(n)] = "saved" if n in cached else "queued"
    todo = [(n, u) for n, u in job["items"] if n not in cached]
    if job["mode"] == "toc":
        log(f"{len(job['items']) - len(todo)} of {len(job['items'])} chapters already downloaded")
        job["current"] = todo[0][0] if todo else None
    save_jobs()

    def on_chapter(ch, was_cached):
        key, text = str(ch["number"]), ch.get("text") or ""
        with LOCK:
            job["states"][key] = "failed" if "error" in ch else "saved"
        if "error" in ch:
            log(f"failed chapter {key}: {ch['error']}")
        elif not was_cached:
            job["fetched"] += 1
            job["words"] += len(text.split())
            job["chars"] += len(text)
            job["last_title"] = ch.get("title")
            log(f"saved chapter {key}: {ch.get('title', '')}")
        nxt = next((n for n, _ in todo if job["states"][str(n)] == "queued"), None)
        job["current"] = nxt if job["mode"] == "toc" else ch["number"] + 1
        save_jobs()

    stop = lambda: bool(job.get("cancel"))
    try:
        if job["mode"] == "toc":
            session = ns.open_session(job["session"])
            try:
                fetch = ns.build_fetch_fn(session, job["session"], profile)
                ns.fetch_toc_chapters(fetch, profile, todo, cache_dir, delay=0,
                                      on_chapter=on_chapter, should_stop=stop)
            finally:
                ns.close_session(session)
        else:
            if not job["start_url"]:
                raise RuntimeError("couldn't find the first chapter on the novel page. "
                                   "Open the novel again and paste chapter 1's link into the first chapter box")
            log(f"this site's chapter list is incomplete, following next-chapter links from {job['start_url']}")
            ns.crawl_chapters(job["session"], profile, job["start_url"], cache_dir, job["max_chapters"],
                              0, cooldown_every=0, on_chapter=on_chapter, should_stop=stop)
        json_path = ns.assemble_novel(out_dir, job["title"], job["author"])
        log(f"wrote {json_path}")
        if job["make_epub"] and not job.get("cancel"):
            log("building the EPUB")
            save_jobs()
            job["epub"] = str(make_epub(json_path))
            log(f"wrote {job['epub']}")
        job["status"] = "cancelled" if job.get("cancel") else "finished"
    except Exception as e:
        job["status"] = "error"
        log(f"error: {e}")
    finally:
        job.update(current=None, ended=time.time())
        save_jobs()


def worker():
    while True:
        run_job(QUEUE.get())


# ------------------------------------------------------------------ persistence

def save_jobs():
    with LOCK:
        data = json.dumps(list(JOBS.values()), default=str)
    tmp = JOBS_FILE.with_suffix(".tmp")
    tmp.write_text(data, encoding="utf-8")
    tmp.replace(JOBS_FILE)
    changed()


def load_jobs():
    """Bring back the download list; anything unfinished goes back in the queue."""
    if not JOBS_FILE.exists():
        return
    for job in json.loads(JOBS_FILE.read_text(encoding="utf-8")):
        job["items"] = [tuple(i) for i in job["items"]]
        if job["status"] in ("queued", "running"):
            job.update(status="queued", current=None, **fresh_counters())
            QUEUE.put(job)
        JOBS[job["id"]] = job


if __name__ == "__main__":
    load_settings()
    load_jobs()
    for _ in range(WORKERS):
        threading.Thread(target=worker, daemon=True).start()
    print(f"Novel Downloader: http://127.0.0.1:5050  (saving to {DOWNLOADS})")
    if "--no-browser" not in sys.argv:
        threading.Timer(1, webbrowser.open, ["http://127.0.0.1:5050"]).start()
    app.run(host="127.0.0.1", port=5050, threaded=True)  # localhost only; 5050 so it can run beside the manga app
