import json

from scrapling.parser import Selector

import novel_scraper as ns

NOVEL_URL = "https://novelfull.net/kill-the-sun.html"


def page(html, status=200, url=NOVEL_URL):
    p = Selector(html, url=url)
    p.status = status
    return p


def chapter_html(n):
    body = " ".join(["word"] * 120)
    return f"<html><h1><span>Chapter {n}</span></h1><div id='chapter-content'><p>{body}</p><p>{body}</p></div></html>"


# ---------------------------------------------------------------- Cloudflare fallback

class FakeSession:
    def __init__(self, statuses):
        self.statuses, self.calls = list(statuses), []

    def fetch(self, url, **kw):
        self.calls.append(kw.get("solve_cloudflare"))
        return page("<p>x</p>", status=self.statuses.pop(0))


def test_stealthy_fetch_skips_cloudflare_check_when_not_blocked():
    s = FakeSession([200])
    ns.build_fetch_fn(s, "stealthy", {"fetch_kwargs": {}})("u")
    assert s.calls == [False]


def test_stealthy_fetch_uses_cloudflare_check_only_when_blocked():
    s = FakeSession([403, 200])
    p = ns.build_fetch_fn(s, "stealthy", {"fetch_kwargs": {}})("u")
    assert s.calls == [False, True] and p.status == 200


# ---------------------------------------------------------------- loading a novel

LATEST_BOX = """<a href="/kill-the-sun/chapter-1.html">Read first</a>
<ul><li><a href="/kill-the-sun/chapter-3.html">Chapter 3</a></li></ul>"""
TOC_HTML = f"""<html><head><meta property="og:title" content="Kill the Sun">
<meta property="og:novel:author" content="Shirtaloon"></head><body>{LATEST_BOX}
<ul id="idData"><li><a href="/kill-the-sun/chapter-1.html">Chapter 1</a></li>
<li><a href="/kill-the-sun/chapter-2.html" title="Chapter 2"><span></span></a></li></ul>
<a href="/kill-the-sun.html?page=2">2</a></body></html>"""
TOC_PAGE2 = f"""<html><body>{LATEST_BOX}
<ul id="idData"><li><a href="/kill-the-sun/chapter-3.html">Chapter 3</a></li></ul></body></html>"""


def test_load_novel_reads_metadata_and_paginated_toc(monkeypatch):
    pages = {NOVEL_URL: TOC_HTML, NOVEL_URL + "?page=2": TOC_PAGE2}

    class S:
        def get(self, url, **kw):
            return page(pages[url], url=url)
        def __enter__(self): return self
        def __exit__(self, *a): pass

    monkeypatch.setattr(ns, "open_session", lambda t: S())
    monkeypatch.setattr(ns, "close_session", lambda s: None)
    info = ns.load_novel(NOVEL_URL)
    assert info["title"] == "Kill the Sun" and info["author"] == "Shirtaloon"
    assert info["slug"] == "kill-the-sun"
    assert [c["url"] for c in info["chapters"]] == [
        f"https://novelfull.net/kill-the-sun/chapter-{n}.html" for n in (1, 2, 3)]
    assert [c["title"] for c in info["chapters"]] == ["Chapter 1", "Chapter 2", "Chapter 3"]
    assert info["mode"] == "crawl"          # fewer than MIN_TOC_CHAPTERS links
    assert info["start_url"].endswith("chapter-1.html")


# ---------------------------------------------------------------- downloading chapters

def test_fetch_toc_chapters_caches_reports_and_skips_cached(tmp_path):
    fetched, events = [], []

    def fetch(url):
        fetched.append(url)
        return page(chapter_html(url[-1]), url=url)

    (tmp_path / "0001.json").write_text(json.dumps({"number": 1, "title": "old", "text": "cached", "url": "c1"}))
    items = [(1, "c1"), (2, "c2"), (3, "c3")]
    out = ns.fetch_toc_chapters(fetch, {"verified": True, "content_selectors": ["#chapter-content p"]},
                                items, tmp_path, delay=0, on_chapter=lambda ch, cached: events.append((ch["number"], cached)))
    assert fetched == ["c2", "c3"]
    assert events == [(1, True), (2, False), (3, False)]
    assert [c["number"] for c in out] == [1, 2, 3]
    saved = json.loads((tmp_path / "0003.json").read_text(encoding="utf-8"))
    assert saved["title"] == "Chapter 3" and len(saved["text"]) > 200


def test_fetch_toc_chapters_stops_when_asked(tmp_path):
    fetched = []
    ns.fetch_toc_chapters(lambda u: fetched.append(u) or page(chapter_html(1)), {"verified": False},
                          [(1, "c1"), (2, "c2")], tmp_path, delay=0, should_stop=lambda: len(fetched) == 1)
    assert fetched == ["c1"]


def test_assemble_novel_orders_chapters_from_cache(tmp_path):
    cache = tmp_path / ".chapter_cache"
    cache.mkdir()
    for n in (2, 1, 10):
        (cache / f"{n:04d}.json").write_text(json.dumps({"number": n, "title": f"C{n}", "text": "t", "url": f"u{n}"}))
    out = ns.assemble_novel(tmp_path, "Title", "Author")
    data = json.loads(out.read_text(encoding="utf-8"))
    assert out.name == "novel.json"
    assert (data["title"], data["author"]) == ("Title", "Author")
    assert [c["number"] for c in data["chapters"]] == [1, 2, 10]


def test_http_session_opens_a_usable_client():
    s = ns.open_session("http")
    try:
        assert hasattr(s, "get")
    finally:
        ns.close_session(s)


def test_novel_page_skips_the_chapter_only_wait(monkeypatch):
    calls = []

    class S:
        def fetch(self, url, **kw):
            calls.append(kw)
            return page(TOC_HTML, url=url)

    profile = {"session": "dynamic", "chapter_link_selectors": ['a[href*="/{slug}/chapter"]'],
               "pagination_param": None, "fetch_kwargs": {"wait_selector": "article p"}}
    monkeypatch.setattr(ns, "get_profile", lambda url: ("x", profile))
    monkeypatch.setattr(ns, "open_session", lambda t: S())
    monkeypatch.setattr(ns, "close_session", lambda s: None)
    ns.load_novel(NOVEL_URL)
    assert "wait_selector" not in calls[0] and calls[0]["network_idle"] is True


def test_novel_page_uses_profile_toc_wait_and_retries_error_pages(monkeypatch):
    calls = []
    pages = [page("<h1>Internal Error</h1>"), page(TOC_HTML)]

    class S:
        def fetch(self, url, **kw):
            calls.append(kw)
            return pages.pop(0)

    profile = {"session": "dynamic", "chapter_link_selectors": ['a[href*="/{slug}/chapter"]'],
               "pagination_param": None, "fetch_kwargs": {"wait_selector": "article p"},
               "toc_fetch_kwargs": {"wait_selector": "h1"}}
    monkeypatch.setattr(ns, "get_profile", lambda url: ("x", profile))
    monkeypatch.setattr(ns, "open_session", lambda t: S())
    monkeypatch.setattr(ns, "close_session", lambda s: None)
    info = ns.load_novel(NOVEL_URL)
    assert [c["wait_selector"] for c in calls] == ["h1", "h1"]
    assert info["title"] == "Kill the Sun" and len(info["chapters"]) == 3


# ---------------------------------------------------------------- sleeps and cache (crawl mode)

CRAWL = "https://chikari.moe/novels/n/"


def crawl_html(n, text=True):
    body = " ".join(["word"] * 120) if text else ""
    return (f"<html><h1>Chapter {n}</h1><article><p>{body}</p></article>"
            f"<a rel='next' href='/novels/n/{n + 1}'>Next</a></html>")


def crawl_site(monkeypatch, pages):
    """Fake http session for crawl_chapters; pages: {n: html}, anything else is a 404."""
    fetched = []

    class S:
        def get(self, url, **kw):
            fetched.append(url)
            n = int(url.rsplit("/", 1)[1])
            return page(pages[n], url=url) if n in pages else page("<html></html>", status=404, url=url)

    monkeypatch.setattr(ns, "open_session", lambda t: S())
    monkeypatch.setattr(ns, "close_session", lambda s: None)
    monkeypatch.setattr(ns.time, "sleep", lambda s: None)
    return fetched


CRAWL_PROFILE = {"verified": True, "content_selectors": ["article p"]}


def test_crawl_resume_does_not_refetch_cached_chapters(monkeypatch, tmp_path):
    fetched = crawl_site(monkeypatch, {n: crawl_html(n) for n in (1, 2, 3)})
    for n in (1, 2):
        (tmp_path / f"{n:04d}.json").write_text(json.dumps({"number": n, "title": "t", "text": "x" * 300, "url": CRAWL + str(n)}))
    ns.crawl_chapters("http", CRAWL_PROFILE, CRAWL + "1", tmp_path, 10, 0, cooldown_every=0)
    assert CRAWL + "1" not in fetched          # its successor is cached too, so no need to load it
    assert fetched[:2] == [CRAWL + "2", CRAWL + "3"]  # last cached page is loaded once, for its next link
    assert (tmp_path / "0003.json").exists()


def test_crawl_end_of_novel_does_not_retry_missing_pages(monkeypatch, tmp_path):
    fetched = crawl_site(monkeypatch, {1: crawl_html(1)})
    ns.crawl_chapters("http", CRAWL_PROFILE, CRAWL + "1", tmp_path, 10, 0, cooldown_every=0)
    assert len(fetched) == len(set(fetched))   # a 404 is final: each missing page is asked for once


def test_retry_refetches_at_once_and_sleeps_only_as_a_last_resort(monkeypatch):
    sleeps, pages = [], [page(crawl_html(1, text=False)), page(crawl_html(1))]
    monkeypatch.setattr(ns.time, "sleep", sleeps.append)
    _, text = ns.fetch_chapter_with_retry(lambda u: pages.pop(0), CRAWL + "1", CRAWL_PROFILE)
    assert len(text) > 200 and sleeps == []


def test_empty_chapters_are_not_cached(monkeypatch, tmp_path):
    events = []
    ns.fetch_toc_chapters(lambda u: page("<html><h1>Chapter 1</h1></html>"), CRAWL_PROFILE, [(1, "c1")], tmp_path,
                          on_chapter=lambda ch, cached: events.append(ch))
    assert not (tmp_path / "0001.json").exists()  # a blank page would otherwise be "downloaded" forever
    assert "error" in events[0]

    crawl_site(monkeypatch, {1: crawl_html(1, text=False), 2: crawl_html(2)})
    ns.crawl_chapters("http", CRAWL_PROFILE, CRAWL + "1", tmp_path, 10, 0, cooldown_every=0)
    assert not (tmp_path / "0001.json").exists() and (tmp_path / "0002.json").exists()


def test_rate_limited_chapter_is_retried_after_a_wait(monkeypatch):
    class P:
        def __init__(self, status): self.status = status
    pages, slept = [P(429), P(429), P(200)], []
    monkeypatch.setattr(ns.time, "sleep", slept.append)
    assert ns.fetch_politely(lambda u: pages.pop(0), "u").status == 200
    assert slept == list(ns.RATE_LIMIT_WAITS[:2])


def test_no_wait_when_not_rate_limited(monkeypatch):
    class P:
        status = 200
    slept = []
    monkeypatch.setattr(ns.time, "sleep", slept.append)
    ns.fetch_politely(lambda u: P(), "u")
    assert slept == []
