import json
import queue

import pytest
from scrapling.parser import Selector

import app as app_module
import novel_scraper as ns

URL = "https://novelfull.net/kill-the-sun.html"
URL2 = "https://example.org/novel/other"


def chapter_page(url, status=200):
    words = " ".join(["word"] * 60)
    p = Selector(f"<h1>Title of {url}</h1><div id='chapter-content'><p>{words}</p><p>{words}</p></div>", url="https://x.y/")
    p.status = status
    return p


def info_for(url, n=3, mode="toc"):
    return {"url": url, "domain": "x", "session": "http", "verified": True,
            "title": "Kill the Sun" if url == URL else "Other Novel", "author": "A",
            "slug": "kill-the-sun" if url == URL else "other-novel",
            "chapters": [{"n": i, "url": f"{url}#c{i}", "title": f"Chapter {i}"} for i in range(1, n + 1)],
            "mode": mode, "start_url": f"{url}#c1"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    fetched = []

    def fake_fetch(url):
        fetched.append(url)
        return chapter_page(url, status=404 if url.endswith("#c-bad") else 200)

    monkeypatch.setattr(app_module, "DOWNLOADS", tmp_path / "downloads")
    monkeypatch.setattr(app_module, "JOBS_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(app_module, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(app_module, "JOBS", {})
    monkeypatch.setattr(app_module, "QUEUE", queue.Queue())
    monkeypatch.setattr(app_module, "INFO", {})
    monkeypatch.setattr(app_module, "make_epub", lambda json_path: json_path.with_name("book.epub"))
    monkeypatch.setattr(ns, "load_novel", lambda url, delay=0: info_for(url))
    monkeypatch.setattr(ns, "open_session", lambda t: object())
    monkeypatch.setattr(ns, "close_session", lambda s: None)
    monkeypatch.setattr(ns, "build_fetch_fn", lambda s, t, p: fake_fetch)
    c = app_module.app.test_client()
    c.fetched = fetched
    c.downloads = tmp_path / "downloads"
    return c


def drain():
    while not app_module.QUEUE.empty():
        app_module.run_job(app_module.QUEUE.get())


def start(client, url=URL, **kw):
    client.post("/api/info", json={"url": url})
    return client.post("/api/download", json={"url": url} | kw)


def jobs(client):
    return client.get("/api/status").get_json()["jobs"]


def cache(client, slug="kill-the-sun"):
    return client.downloads / slug / ".chapter_cache"


def test_index_serves_page(client):
    assert b"<html" in client.get("/").data


def test_info_returns_novel_and_cached_chapters(client):
    cache(client).mkdir(parents=True)
    (cache(client) / "0002.json").write_text("{}")
    data = client.post("/api/info", json={"url": URL}).get_json()
    assert data["title"] == "Kill the Sun" and len(data["chapters"]) == 3
    assert data["saved"] == [2]


def test_info_reports_load_errors(client, monkeypatch):
    def boom(url, delay=0):
        raise RuntimeError("Novel page returned HTTP 404")
    monkeypatch.setattr(ns, "load_novel", boom)
    r = client.post("/api/info", json={"url": URL})
    assert r.status_code == 400 and "404" in r.get_json()["error"]


def test_download_requires_info_first(client):
    assert client.post("/api/download", json={"url": URL}).status_code == 400


def test_download_saves_range_counts_words_and_builds_outputs(client):
    assert start(client, start=2, end=3, epub=True).status_code == 202
    assert jobs(client)[0]["status"] == "queued"
    drain()
    job = jobs(client)[0]
    assert job["status"] == "finished"
    assert (job["done"], job["failed"], job["total"]) == (2, 0, 2)
    assert job["states"] == {"2": "saved", "3": "saved"}
    assert job["words"] > 0 and job["chars"] > 0 and job["fetched"] == 2
    assert client.fetched == [f"{URL}#c2", f"{URL}#c3"]
    novel = json.loads((client.downloads / "kill-the-sun" / "novel.json").read_text(encoding="utf-8"))
    assert [c["number"] for c in novel["chapters"]] == [2, 3]
    assert job["epub"].endswith("book.epub")


def test_job_is_finished_only_after_the_epub_is_built(client, monkeypatch):
    seen = []
    monkeypatch.setattr(app_module, "make_epub", lambda p: seen.append(jobs(client)[0]["status"]) or p)
    start(client, epub=True)
    drain()
    assert seen == ["running"]


def test_resume_checks_cache_first(client):
    cache(client).mkdir(parents=True)
    (cache(client) / "0001.json").write_text(json.dumps({"number": 1, "title": "t", "text": "cached words", "url": "u"}))
    start(client)
    drain()
    assert client.fetched == [f"{URL}#c2", f"{URL}#c3"]
    job = jobs(client)[0]
    assert job["done"] == 3 and job["fetched"] == 2


def test_failed_chapter_is_reported(client, monkeypatch):
    info = info_for(URL)
    info["chapters"][1]["url"] = f"{URL}#c-bad"
    monkeypatch.setattr(ns, "load_novel", lambda url, delay=0: info)
    start(client)
    drain()
    job = jobs(client)[0]
    assert job["states"]["2"] == "failed" and (job["done"], job["failed"]) == (2, 1)


def test_crawl_mode_reports_chapters_as_they_arrive(client, monkeypatch):
    monkeypatch.setattr(ns, "load_novel", lambda url, delay=0: info_for(url, n=2, mode="crawl"))

    def fake_crawl(session_type, profile, start_url, cache_dir, max_chapters, delay, **kw):
        assert delay == 0 and kw["cooldown_every"] == 0        # no fixed pauses
        for n in range(1, 4):
            kw["on_chapter"]({"number": n, "title": f"C{n}", "text": "a b c", "url": f"u{n}"}, False)
        return []

    monkeypatch.setattr(ns, "crawl_chapters", fake_crawl)
    start(client, max_chapters=50)
    drain()
    job = jobs(client)[0]
    assert job["mode"] == "crawl" and job["done"] == 3 and job["words"] == 9


def test_several_novels_queue_and_cancel(client):
    start(client)
    start(client, URL2)
    second = jobs(client)[1]["id"]
    client.post(f"/api/jobs/{second}/cancel")
    drain()
    assert [j["status"] for j in jobs(client)] == ["finished", "cancelled"]


def test_unfinished_jobs_resume_after_restart(client, monkeypatch):
    start(client)
    monkeypatch.setattr(app_module, "JOBS", {})
    monkeypatch.setattr(app_module, "QUEUE", queue.Queue())
    app_module.load_jobs()
    assert jobs(client)[0]["status"] == "queued"
    drain()
    assert jobs(client)[0]["status"] == "finished"


def test_events_stream_pushes_job_list(client):
    start(client)
    r = client.get("/api/events", buffered=False)
    first = next(iter(r.response)).decode()
    assert json.loads(first.removeprefix("data: "))["jobs"][0]["title"] == "Kill the Sun"
    r.close()


def test_library_lists_downloaded_novels_and_builds_epub(client):
    start(client)
    drain()
    lib = client.get("/api/library").get_json()["novels"]
    assert lib[0]["slug"] == "kill-the-sun" and lib[0]["title"] == "Kill the Sun" and lib[0]["chapters"] == 3
    r = client.post("/api/library/kill-the-sun/epub")
    assert r.status_code == 200 and r.get_json()["epub"].endswith("book.epub")
    assert client.post("/api/library/..%2F..%2Fetc/epub").status_code == 404


def test_crawl_without_a_first_chapter_stops_with_a_clear_error(client, monkeypatch):
    info = info_for(URL, mode="crawl")
    info["start_url"] = None
    monkeypatch.setattr(ns, "load_novel", lambda url, delay=0: info)
    built = []
    monkeypatch.setattr(app_module, "make_epub", lambda p: built.append(p) or p)
    start(client)
    drain()
    job = jobs(client)[0]
    assert job["status"] == "error" and "first chapter" in job["log"][-1] and not built


def test_crawl_can_start_from_a_pasted_first_chapter(client, monkeypatch):
    info = info_for(URL, mode="crawl")
    info["start_url"] = None
    monkeypatch.setattr(ns, "load_novel", lambda url, delay=0: info)
    seen = []
    monkeypatch.setattr(ns, "crawl_chapters", lambda t, p, start_url, *a, **kw: seen.append(start_url) or [])
    start(client, start_url="https://x.y/ch1")
    drain()
    assert seen == ["https://x.y/ch1"]


def test_download_folder_setting_is_saved_and_used(client, tmp_path, monkeypatch):
    new = tmp_path / "Elsewhere" / "Novels"
    assert client.post("/api/settings", json={"download_dir": str(new)}).status_code == 200
    assert client.get("/api/settings").get_json()["download_dir"] == str(new)
    start(client)
    drain()
    assert (new / "kill-the-sun" / ".chapter_cache" / "0001.json").exists()
    assert [n["slug"] for n in client.get("/api/library").get_json()["novels"]] == ["kill-the-sun"]
    monkeypatch.setattr(app_module, "DOWNLOADS", tmp_path / "x")
    app_module.load_settings()          # survives a restart
    assert app_module.DOWNLOADS == new


def test_download_folder_must_be_a_full_path(client):
    for bad in ["", "relative/dir"]:
        assert client.post("/api/settings", json={"download_dir": bad}).status_code == 400


def test_queued_job_keeps_its_folder_when_setting_changes(client, tmp_path):
    start(client)                       # queued for the old folder
    client.post("/api/settings", json={"download_dir": str(tmp_path / "new")})
    drain()
    assert (client.downloads / "kill-the-sun" / ".chapter_cache" / "0001.json").exists()
    assert not (tmp_path / "new" / "kill-the-sun").exists()


def test_bundled_epub_converter_builds_a_book(tmp_path):
    import subprocess, sys
    src = tmp_path / "novel.json"
    src.write_text(json.dumps({"title": "T", "author": "A", "chapters": [
        {"number": 1, "title": "One", "text": "Hello there.", "url": "https://x.y/1"}]}), encoding="utf-8")
    out = tmp_path / "t.epub"
    subprocess.run([sys.executable, str(app_module.JSON_TO_EPUB), str(src), str(out)], check=True, capture_output=True)
    assert out.stat().st_size > 0
