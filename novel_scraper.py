#!/usr/bin/env python3
"""
novel_scraper.py

Generic multi-site novel scraper built on Scrapling + trafilatura.

Two link-discovery strategies, used automatically:
    1. Table-of-contents scraping (fast: one or a few page fetches) --
       used when the novel page exposes a real, complete chapter list.
    2. Next-link crawling (robust: one fetch per chapter, but works almost
       anywhere) -- used automatically when the TOC looks incomplete
       (fewer than MIN_TOC_CHAPTERS links found), or forced with --force-crawl.
       Starts at chapter 1 and follows each page's "next chapter" link
       (rel="next", or an id/class/text containing "next"), falling back to
       incrementing the trailing number in the URL if no next-link is found
       (tolerating small numbering gaps and transient load failures).

Content extraction, per chapter:
    1. If the domain has a *verified* SITE_PROFILES entry, its CSS
       selectors are tried first (fast + precise once confirmed).
    2. Otherwise (or if that yields nothing), trafilatura auto-extracts the
       main article text from the rendered HTML -- no site-specific config
       needed for most reading sites.
    3. Last resort: generic CSS selector guesses.

Session type per site -- pick the lightest one that actually works:
    "http"     Plain HTTP client, no browser at all. Use for plain
               server-rendered pages with no JS rendering and no bot
               challenge. Cheapest by far.
    "dynamic"  Plain headless browser (Playwright/Chromium), no stealth
               spoofing. Use for JS-rendered pages that don't face bot
               challenges.
    "stealthy" Full anti-detection browser (Camoufox) with Cloudflare
               solving. Use only when a site actually needs it -- it's the
               most resource-heavy option.

    During long crawls, browser-based sessions ("dynamic"/"stealthy") are
    periodically closed and reopened (see --recycle-every) since browser
    automation keeps a persistent context alive across requests, which can
    accumulate memory over thousands of page loads.

Setup:
    uv add "scrapling[fetchers]" trafilatura
    uv run scrapling install

Usage:
    uv run python novel_scraper.py https://novelfull.net/kill-the-sun.html
    uv run python novel_scraper.py https://chikari.moe/novels/the-beginning-after-the-end
    uv run python novel_scraper.py https://novelfire.net/book/sword-god-in-a-world-of-magic

    # If auto-detecting chapter 1 fails, point it there yourself:
    uv run python novel_scraper.py <novel_url> --start-url <chapter-1 URL>

    # Always crawl next-links even if a TOC was found:
    uv run python novel_scraper.py <novel_url> --force-crawl

    # Never crawl, only use the scraped TOC:
    uv run python novel_scraper.py <novel_url> --toc-only

    # Long novel? Raise the safety cap (default 10000):
    uv run python novel_scraper.py <novel_url> --max-chapters 20000

Diagnose one page (CSS candidates + what trafilatura would extract):
    uv run python novel_scraper.py <a chapter URL> --inspect

Output:
    downloads/<novel-slug>/novel.json
    downloads/<novel-slug>/.chapter_cache/0001.json ...   (resume support)
"""

import argparse
import json
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs

import trafilatura
from scrapling.fetchers import StealthySession, DynamicSession, FetcherSession


MIN_TOC_CHAPTERS = 25  # below this, assume the TOC is incomplete and crawl instead

SESSION_CLASSES = {
    "stealthy": StealthySession,
    "dynamic": DynamicSession,
    "http": FetcherSession,
}

# Browser-based session types need periodic recycling on long crawls;
# the plain HTTP session has no browser process to recycle.
BROWSER_SESSION_TYPES = {"stealthy", "dynamic"}

BASE_SESSION_KWARGS = {
    "stealthy": dict(
        real_chrome=False, headless=True, solve_cloudflare=True,
        wait=0, block_ads=True, timeout=30000, disable_resources=True,
    ),
    "dynamic": dict(
        headless=True, timeout=30000,  # resources on: blocking them makes chikari render "Internal Error"
    ),
    "http": dict(
        impersonate="chrome",
    ),
}

CF_BLOCK_STATUSES = {403, 429, 503}

BASE_FETCH_KWARGS = {
    "stealthy": dict(solve_cloudflare=True, wait=0),
    "dynamic": dict(wait=0),
    "http": dict(stealthy_headers=True),
}


# ============================================================================
# Site profiles (optional overrides -- a site with no entry still works via
# the generic TOC scraper + next-link crawler + trafilatura).
# ============================================================================

GENERIC_CONTENT_SELECTORS = [
    "#chapter-content p",
    "div.chapter-content p",
    "article p",
    "div.prose p",
    "div.entry-content p",
]

GENERIC_CHAPTER_LINK_SELECTORS = [
    'a[href*="/{slug}/chapter"]',
    'a[href*="chapter-"]',
]

SITE_PROFILES = {

    "novelfull.net": {
        "verified": True,
        "session": "http",  # plain server-rendered HTML, no browser needed
        # only the real list: a "latest chapters" box and a "Read first" button repeat on every page
        "chapter_link_selectors": ['#idData a[href*="/{slug}/chapter"]'],
        "content_selectors": [
            "#chapter-content p",
            "div.chapter-content p",
            "div.chapter-c p",
        ],
        "pagination_param": "page",
        "fetch_kwargs": {},
    },

    "novelfire.net": {
        "verified": False,
        "session": "http",  # plain server-rendered HTML, no browser needed
        "chapter_link_selectors": [
            'a[href*="/book/{slug}/chapter-"]',
            'a[href*="/{slug}/chapter-"]',
        ],
        "content_selectors": ["#content p", "div.chapter-content p", "article p"],
        "pagination_param": None,
        "fetch_kwargs": {},
    },

    "chikari.moe": {
        "verified": True,  # confirmed via --inspect: "article p"
        "session": "dynamic",  # confirmed needed: occasional bot-challenges that
                                 # only solve_cloudflare gets past (see chapter 11 test)
        "chapter_link_selectors": ['a[href^="/novels/{slug}/"]'],
        "chapter_link_filter": r"/\d+$",
        "content_selectors": ["article p"],
        "pagination_param": None,  # TOC is intentionally partial -- crawl mode handles this
        "fetch_kwargs": {"wait_selector": "article p"},  # wait for the chapter text itself,
                                                          # not for all network activity to stop
        "toc_fetch_kwargs": {"wait_selector": "h1"},  # the novel page never goes network-idle (30 s wait)
    },
}


def get_domain(url):
    netloc = urlparse(url).netloc.lower()
    return netloc[4:] if netloc.startswith("www.") else netloc


def get_profile(url):
    domain = get_domain(url)
    profile = SITE_PROFILES.get(domain)
    if profile is None:
        profile = {
            "verified": False,
            "session": "stealthy",
            "chapter_link_selectors": GENERIC_CHAPTER_LINK_SELECTORS,
            "content_selectors": GENERIC_CONTENT_SELECTORS,
            "pagination_param": "page",
            "fetch_kwargs": {},
        }
    return domain, profile


def get_slug(url):
    path = urlparse(url).path
    if path.endswith(".html"):
        path = path[: -len(".html")]
    parts = [p for p in path.split("/") if p]
    return parts[-1] if parts else ""


def build_fetch_fn(session, session_type, profile):
    """
    Returns a fetch(url) -> page callable with this profile's session-type
    defaults and per-site overrides already merged in, so call sites don't
    need to know which session type (or which kwargs/method) are in play.
    """

    kwargs = dict(BASE_FETCH_KWARGS[session_type])
    kwargs.update(profile.get("fetch_kwargs", {}))

    # Browser sessions expose .fetch(); the plain HTTP session exposes .get()
    method = session.get if session_type == "http" else session.fetch

    if session_type != "stealthy":
        return lambda url: method(url, **kwargs)

    # Scrapling's Cloudflare solver idles on every page (up to 5 s waiting for the
    # network to go quiet) even when there's no challenge. Try without it first and
    # only pay for it when the site actually answers with a block/challenge status.
    fast = dict(kwargs, solve_cloudflare=False)

    def fetch(url):
        page = method(url, **fast)
        if page.status in CF_BLOCK_STATUSES:
            page = method(url, **kwargs)
        return page

    return fetch


def open_session(session_type):
    SessionClass = SESSION_CLASSES[session_type]
    session = SessionClass(**BASE_SESSION_KWARGS[session_type])
    return session.__enter__()  # FetcherSession hands back a separate client object


def close_session(session):
    session.__exit__(None, None, None)


# ============================================================================
# Basic parsing helpers
# ============================================================================

def first_meta(page, prop):
    for attr in ("property", "name"):
        results = page.css(f'meta[{attr}="{prop}"]')
        if results:
            value = results[0].attrib.get("content")
            if value:
                return value.strip()
    return None


def first_text(page, selectors):
    for selector in selectors:
        results = page.css(selector)
        if results:
            text = results[0].get_all_text(strip=True)  # title text often sits in a child tag
            if text and text.strip():
                return text.strip()
    return None


def extract_paragraphs(page, selectors):
    for selector in selectors:
        results = page.css(selector)
        if not results:
            continue
        paragraphs = [r.text.strip() for r in results if r.text and r.text.strip()]
        if paragraphs:
            return paragraphs
    return []


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def get_page_html(page):
    body = page.body
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="ignore")
    return body


# ============================================================================
# Content extraction (site-agnostic by default)
# ============================================================================

def extract_chapter_text(page, profile):
    if profile.get("verified"):
        paragraphs = extract_paragraphs(page, profile.get("content_selectors", []))
        if paragraphs:
            return "\n\n".join(paragraphs)

    html = get_page_html(page)
    if html:
        try:
            extracted = trafilatura.extract(
                html, include_comments=False, include_tables=False, favor_recall=True
            )
        except Exception:
            extracted = None
        if extracted and len(extracted) > 200:
            return extracted.strip()

    paragraphs = extract_paragraphs(
        page, profile.get("content_selectors", []) + GENERIC_CONTENT_SELECTORS
    )
    return "\n\n".join(paragraphs)


# ============================================================================
# TOC-based chapter discovery (fast path, used when it works)
# ============================================================================

def collect_chapter_urls(page, profile, slug, base_url):
    return [url for url, _ in collect_chapter_links(page, profile, slug, base_url)]


def collect_chapter_links(page, profile, slug, base_url):
    """[(url, link text)] in page order, de-duplicated."""
    ordered, seen = [], set()
    link_filter = profile.get("chapter_link_filter")

    for template in profile["chapter_link_selectors"]:
        selector = template.format(slug=slug)
        for link in page.css(selector):
            href = link.attrib.get("href")
            if not href:
                continue
            if link_filter and not re.search(link_filter, href):
                continue
            full_url = urljoin(base_url, href)
            if full_url not in seen:
                seen.add(full_url)
                text = link.attrib.get("title") or link.get_all_text(strip=True)
                ordered.append((full_url, (text or "").strip()))

    return ordered


def get_max_page(page, pagination_param):
    if not pagination_param:
        return 1
    max_page = 1
    for link in page.css(f'a[href*="?{pagination_param}="]'):
        href = link.attrib.get("href")
        if not href:
            continue
        try:
            query = parse_qs(urlparse(href).query)
            if pagination_param in query:
                max_page = max(max_page, int(query[pagination_param][0]))
        except (ValueError, TypeError):
            continue
    return max_page


# ============================================================================
# Next-link crawling (robust fallback path, works on most reading sites)
# ============================================================================

START_TEXT_RE = re.compile(
    r"(start reading|read now|read first|first chapter|chapter\s*1\b|prologue|^c\.?\s*1\b)",
    re.I,
)

NEXT_TEXT_RE = re.compile(r"^\s*(next( chapter)?|»|>>|›)\s*$", re.I)

TRAILING_NUM_RE = re.compile(r"(\d+)(?=(?:\.\w+)?/?$)")


def find_start_url(page, novel_url, discovered_urls):
    for el in page.css("a"):
        text = (el.text or "").strip()
        href = el.attrib.get("href")
        if href and text and START_TEXT_RE.search(text):
            return urljoin(novel_url, href)

    if discovered_urls:
        def trailing_num(u):
            m = TRAILING_NUM_RE.search(u)
            return int(m.group(1)) if m else float("inf")
        return sorted(discovered_urls, key=trailing_num)[0]

    return None


def find_next_link(page, current_url):
    rel_next = page.css('link[rel="next"]') or page.css('a[rel="next"]')
    if rel_next:
        href = rel_next[0].attrib.get("href")
        if href:
            return urljoin(current_url, href)

    for el in page.css("a"):
        href = el.attrib.get("href")
        if not href:
            continue
        id_class = f"{el.attrib.get('id', '')} {el.attrib.get('class', '')}".lower()
        text = (el.text or "").strip()
        if "next" in id_class or NEXT_TEXT_RE.match(text):
            return urljoin(current_url, href)

    return None


def guess_next_url_by_number(url, offset=1):
    matches = list(TRAILING_NUM_RE.finditer(url))
    if not matches:
        return None
    m = matches[-1]
    num = int(m.group(1))
    return url[: m.start(1)] + str(num + offset) + url[m.end(1):]


def same_url_family(url_a, url_b):
    """
    True if two URLs have the same structure aside from the trailing chapter
    number (guards against a 'next' link that jumps to an unrelated path,
    e.g. /book/slug/chapter-4 -> /novel/slug/chapter-5).
    """
    return TRAILING_NUM_RE.sub("#", url_a) == TRAILING_NUM_RE.sub("#", url_b)


GONE_STATUSES = {404, 410}  # the page doesn't exist; asking again won't change that
# Waits before each retry. The first refetch is immediate (chikari's occasional error
# page clears on a plain reload); the short wait only happens if that fails too, for
# soft rate limits.
RETRY_WAITS = (0, 3)
# "Too many requests": the site wants us to slow down. Chapters are fetched with no
# delay, so these waits are the only pauses, and only happen once the site says so.
RATE_LIMIT_STATUSES = {429}
RATE_LIMIT_WAITS = (2, 5, 10, 20, 30)


def fetch_politely(fetch, url, waits=RATE_LIMIT_WAITS):
    """fetch(url), waiting and trying again while the site answers 429."""
    page = fetch(url)
    for wait in waits:
        if page.status not in RATE_LIMIT_STATUSES:
            break
        print(f"    (rate limited, retrying {url} in {wait}s)")
        time.sleep(wait)
        page = fetch(url)
    return page


def fetch_chapter_with_retry(fetch, url, profile, waits=RETRY_WAITS):
    """
    Fetch a chapter, retrying if the page loads but the content isn't
    actually there yet (e.g. a wait_selector timeout that still returns
    HTTP 200, or a transient soft rate-limit). Returns (page, text); text
    is empty/short if every attempt failed.
    """
    page = None
    text = ""
    for attempt, wait in enumerate((0, *waits), 1):
        if wait:
            print(f"    (retrying {url} in {wait}s)")
            time.sleep(wait)
        page = fetch(url)
        if page.status in GONE_STATUSES:
            break
        if page.status == 200:
            text = extract_chapter_text(page, profile) or ""
            if len(text) > 200:
                return page, text
    return page, text


def resolve_next_url(fetch, page, current_url, profile, seen):
    candidate = find_next_link(page, current_url)

    if candidate and candidate not in seen:
        if same_url_family(current_url, candidate):
            return candidate, None
        print(f"    (found a 'next' link with a different URL structure, skipping for now: {candidate})")

    for offset in range(1, 6):  # tolerate small gaps (deleted/merged chapters)
        guess = guess_next_url_by_number(current_url, offset=offset)
        if not guess or guess in seen:
            continue
        guess_page, guess_text = fetch_chapter_with_retry(fetch, guess, profile)
        if guess_page is not None and guess_page.status == 200 and len(guess_text) > 200:
            if offset > 1:
                print(f"    (chapter numbering had a gap -- found the next real chapter {offset} ahead: {guess})")
            return guess, guess_page
        if offset == 1:
            print(f"    (numeric-guess URL didn't pan out even after retries: {guess})")

    if candidate and candidate not in seen:
        print(f"    (falling back to the structurally-different link anyway: {candidate})")
        return candidate, None

    return None, None


def crawl_chapters(session_type, profile, start_url, cache_dir, max_chapters, delay,
                    cooldown_every=100, cooldown_seconds=20.0, recycle_every=200,
                    on_chapter=None, should_stop=None):
    """
    Owns its own session lifecycle (rather than reusing an externally-passed
    one) so it can periodically close and reopen the browser to keep memory
    from accumulating across very long crawls.
    """
    chapters_data = []
    seen = set()
    current_url = start_url
    prefetched_page = None
    i = 0

    session = open_session(session_type)
    fetch = build_fetch_fn(session, session_type, profile)
    can_recycle = session_type in BROWSER_SESSION_TYPES

    try:
        while current_url and current_url not in seen and i < max_chapters:
            if should_stop and should_stop():
                break
            i += 1
            seen.add(current_url)
            cache_file = cache_dir / f"{i:04d}.json"

            if cache_file.exists():
                with open(cache_file, encoding="utf-8") as f:
                    chapter = json.load(f)
                chapters_data.append(chapter)
                print(f"[{i}] Cached: {chapter.get('title', current_url)}")
                if on_chapter:
                    on_chapter(chapter, True)
                next_cache = cache_dir / f"{i + 1:04d}.json"
                if next_cache.exists():  # the next chapter is cached too: no need to load this page
                    with open(next_cache, encoding="utf-8") as f:
                        current_url = json.load(f).get("url")
                    continue
                page = fetch(current_url)
                if page.status == 200:
                    next_url, prefetched_page = resolve_next_url(fetch, page, current_url, profile, seen)
                else:
                    next_url, prefetched_page = None, None
                current_url = next_url
                continue

            if prefetched_page is not None:
                page, text = prefetched_page, extract_chapter_text(prefetched_page, profile) or ""
            else:
                page, text = fetch_chapter_with_retry(fetch, current_url, profile)
            prefetched_page = None

            if page is None or page.status != 200:
                print(f"[{i}] FAILED: HTTP {getattr(page, 'status', 'ERR')} at {current_url}")
                if on_chapter:
                    on_chapter({"number": i, "url": current_url,
                                "error": f"HTTP {getattr(page, 'status', 'ERR')}"}, False)
                break

            if not text:  # not cached, so the next run tries it again
                print(f"[{i}] FAILED: no chapter text at {current_url} (even after retries)")
                if on_chapter:
                    on_chapter({"number": i, "url": current_url, "error": "no chapter text on the page"}, False)
                current_url, prefetched_page = resolve_next_url(fetch, page, current_url, profile, seen)
                continue

            title = first_text(page, ["h1", ".chapter-title"]) or current_url
            chapter_obj = {"number": i, "title": title.strip() if isinstance(title, str) else title,
                            "text": text, "url": current_url}
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(chapter_obj, f, ensure_ascii=False, indent=2)
            chapters_data.append(chapter_obj)
            print(f"[{i}] Saved: {chapter_obj['title']}")
            if on_chapter:
                on_chapter(chapter_obj, False)

            next_url, prefetched_page = resolve_next_url(fetch, page, current_url, profile, seen)
            current_url = next_url

            if can_recycle and recycle_every and i % recycle_every == 0 and current_url:
                print(f"    (recycling browser session after {i} chapters to keep memory in check)")
                prefetched_page = None  # belongs to the old session, about to close
                close_session(session)
                session = open_session(session_type)
                fetch = build_fetch_fn(session, session_type, profile)

            if cooldown_every and i % cooldown_every == 0 and current_url:
                print(f"    (cooldown pause: {cooldown_seconds}s after {i} chapters)")
                time.sleep(cooldown_seconds)
            elif delay > 0:
                time.sleep(delay)
    finally:
        close_session(session)

    if i >= max_chapters:
        print(f"\nStopped at the --max-chapters safety cap ({max_chapters}).")
        print("If the novel has more chapters, re-run with a higher --max-chapters --")
        print("cached chapters won't be re-downloaded.")

    return chapters_data


# ============================================================================
# Reusable steps (used by main() below and by the web app in app.py)
# ============================================================================

def load_novel(novel_url, delay=0):
    """Fetch the novel page: metadata, the full (paginated) table of contents, and
    whether the TOC looks complete ("toc") or chapters must be crawled ("crawl")."""
    domain, profile = get_profile(novel_url)
    session_type = profile.get("session", "stealthy")
    session = open_session(session_type)
    try:
        # A profile's wait_selector is for chapter pages; on the novel page it never
        # appears, so the wait times out and returns a half-rendered page. Wait for the
        # page to settle instead.
        toc_kwargs = profile.get("toc_fetch_kwargs")
        if toc_kwargs is None:
            toc_kwargs = {k: v for k, v in profile.get("fetch_kwargs", {}).items() if k != "wait_selector"}
            if session_type != "http":
                toc_kwargs["network_idle"] = True
        fetch = build_fetch_fn(session, session_type, dict(profile, fetch_kwargs=toc_kwargs))
        slug = get_slug(novel_url)
        for _ in range(3):  # some sites (chikari) now and then render an error page; a refetch fixes it
            page = fetch(novel_url)
            links = collect_chapter_links(page, profile, slug, novel_url) if page.status == 200 else []
            if links:
                break
        if page.status != 200:
            raise RuntimeError(f"Novel page returned HTTP {page.status}")

        title = (first_meta(page, "og:novel:novel_name") or first_meta(page, "og:title")
                 or first_text(page, ["h1"]) or "Unknown Novel")
        author = first_meta(page, "og:novel:author") or first_meta(page, "author") or "Unknown Author"

        param = profile.get("pagination_param")
        for page_number in range(2, get_max_page(page, param) + 1):
            sub_page = fetch(f"{novel_url}?{param}={page_number}")
            if sub_page.status == 200:
                links.extend(collect_chapter_links(sub_page, profile, slug, novel_url))
            if delay > 0:
                time.sleep(delay)
        first = {}
        for url, text in links:
            first.setdefault(url, text)
        links = list(first.items())
        start_url = find_start_url(page, novel_url, [url for url, _ in links])
    finally:
        close_session(session)

    return {
        "url": novel_url, "domain": domain, "session": session_type,
        "verified": bool(profile.get("verified")), "title": title, "author": author,
        "slug": slugify(title or "novel"),
        "chapters": [{"n": i, "url": url, "title": text} for i, (url, text) in enumerate(links, 1)],
        "mode": "crawl" if len(links) < MIN_TOC_CHAPTERS else "toc",
        "start_url": start_url,
    }


def fetch_toc_chapters(fetch, profile, items, cache_dir, delay=0, on_chapter=None, should_stop=None):
    """Download [(number, url)] chapters into cache_dir; cached ones are reused, not refetched.
    on_chapter(chapter, cached) is called for each; a failed one carries an "error" key."""
    chapters_data = []
    total = len(items)
    for i, url in items:
        if should_stop and should_stop():
            break
        cache_file = Path(cache_dir) / f"{i:04d}.json"
        if cache_file.exists():
            with open(cache_file, encoding="utf-8") as f:
                chapter = json.load(f)
            chapters_data.append(chapter)
            print(f"[{i}/{total}] Cached")
            if on_chapter:
                on_chapter(chapter, True)
            continue
        ch_page = fetch_politely(fetch, url)
        if ch_page.status != 200:
            print(f"[{i}/{total}] FAILED: HTTP {ch_page.status}")
            if on_chapter:
                on_chapter({"number": i, "url": url, "error": f"HTTP {ch_page.status}"}, False)
            continue
        ch_title = first_text(ch_page, ["h1", ".chapter-title"]) or url
        ch_text = extract_chapter_text(ch_page, profile)
        if not ch_text:  # not cached, so the next run tries it again
            print(f"[{i}/{total}] FAILED: no chapter text")
            if on_chapter:
                on_chapter({"number": i, "url": url, "error": "no chapter text on the page"}, False)
            continue
        chapter_obj = {"number": i, "title": ch_title.strip(), "text": ch_text, "url": url}
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(chapter_obj, f, ensure_ascii=False, indent=2)
        chapters_data.append(chapter_obj)
        print(f"[{i}/{total}] Saved: {chapter_obj['title']}")
        if on_chapter:
            on_chapter(chapter_obj, False)
        if delay > 0:
            time.sleep(delay)
    return chapters_data


def assemble_novel(out_dir, title, author):
    """Write out_dir/novel.json from every cached chapter, in chapter order."""
    out_dir = Path(out_dir)
    chapters = []
    for f in (out_dir / ".chapter_cache").glob("*.json"):
        with open(f, encoding="utf-8") as fh:
            chapters.append(json.load(fh))
    chapters.sort(key=lambda c: c.get("number", 0))
    output_file = out_dir / "novel.json"
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump({"title": title, "author": author, "chapters": chapters}, f, ensure_ascii=False, indent=2)
    return output_file


# ============================================================================
# Inspect mode
# ============================================================================

def inspect_url(url, profile):
    session_type = profile.get("session", "stealthy")
    print(f"Fetching {url} for inspection (session: {session_type})...\n")

    session = open_session(session_type)
    try:
        fetch = build_fetch_fn(session, session_type, profile)
        page = fetch(url)
    finally:
        close_session(session)

    print(f"HTTP status: {page.status}\n")
    print("--- CSS selector candidates ---")
    candidates = list(dict.fromkeys(profile.get("content_selectors", []) + GENERIC_CONTENT_SELECTORS))
    for sel in candidates:
        results = page.css(sel)
        count = len(results)
        preview = ""
        if results:
            text = (results[0].text or "").strip().replace("\n", " ")
            preview = text[:60]
        print(f"{sel!r:38s} -> {count:4d} matches   e.g. {preview!r}")

    print("\n--- Generic auto-extraction (trafilatura) ---")
    text = extract_chapter_text(page, {"verified": False, "content_selectors": []})
    if text:
        preview = text[:200].replace("\n", " ")
        print(f"{len(text)} characters extracted. Preview: {preview!r}")
    else:
        print("Nothing extracted generically -- this page likely needs a manual selector.")

    print("\n--- Next-link detection ---")
    next_url = find_next_link(page, url)
    print(f"Found: {next_url}" if next_url else "No next-link found (numeric URL guessing will be used as fallback).")


# ============================================================================
# Main
# ============================================================================

def main():
    parser = argparse.ArgumentParser(description="Scrape a novel's raw chapter text into JSON.")
    parser.add_argument("novel_url", help="Novel URL (or a chapter URL, with --inspect)")
    parser.add_argument("--out", default="downloads", help="Output folder. Default: downloads")
    parser.add_argument("--delay", type=float, default=0, help="Seconds between chapter requests (default 0: no pause)")
    parser.add_argument("--inspect", action="store_true", help="Diagnose one page and exit")
    parser.add_argument("--start-url", default=None, help="Manually specify chapter 1's URL")
    parser.add_argument("--max-chapters", type=int, default=10000, help="Safety cap for next-link crawling")
    parser.add_argument("--force-crawl", action="store_true", help="Always crawl next-links")
    parser.add_argument("--toc-only", action="store_true", help="Never fall back to crawling")
    parser.add_argument("--cooldown-every", type=int, default=0,
                         help="Pause for a longer break every N chapters during crawling (default 0: never)")
    parser.add_argument("--cooldown-seconds", type=float, default=20.0,
                         help="Length of the periodic cooldown pause, in seconds")
    parser.add_argument("--recycle-every", type=int, default=200,
                         help="Close and reopen the browser every N chapters during crawling, "
                              "to cap memory growth (0 to disable, browser sessions only)")
    args = parser.parse_args()

    domain, profile = get_profile(args.novel_url)
    session_type = profile.get("session", "stealthy")

    if not profile.get("verified", True):
        print(f"Note: '{domain}' has no confirmed selectors -- generic auto-extraction will be used.\n")

    if args.inspect:
        inspect_url(args.novel_url, profile)
        return

    print(f"Starting session ({session_type})...\n")
    print("Fetching novel page...")
    try:
        info = load_novel(args.novel_url, delay=args.delay)
    except RuntimeError as e:
        print(e)
        return
    title, author = info["title"], info["author"]
    toc_urls = [c["url"] for c in info["chapters"]]

    print(f"\nTitle: {title}")
    print(f"Author: {author}")
    print(f"Table-of-contents links found: {len(toc_urls)}")

    out_dir = Path(args.out) / info["slug"]
    cache_dir = out_dir / ".chapter_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    use_crawl = (not args.toc_only) and (args.force_crawl or info["mode"] == "crawl")

    if use_crawl:
        start_url = args.start_url or info["start_url"]
        if not start_url:
            print("\nCouldn't find a starting chapter automatically.")
            print("Re-run with --start-url <first chapter URL>.")
            return
        print(f"\nTOC looked incomplete -- crawling forward from:\n  {start_url}\n")
        chapters_data = crawl_chapters(
            session_type, profile, start_url, cache_dir, args.max_chapters, args.delay,
            cooldown_every=args.cooldown_every, cooldown_seconds=args.cooldown_seconds,
            recycle_every=args.recycle_every,
        )
    else:
        print("\nUsing table-of-contents list directly.\n")
        session = open_session(session_type)
        try:
            fetch = build_fetch_fn(session, session_type, profile)
            chapters_data = fetch_toc_chapters(fetch, profile, list(enumerate(toc_urls, 1)),
                                               cache_dir, args.delay)
        finally:
            close_session(session)

    result = {"title": title, "author": author, "chapters": chapters_data}
    output_file = out_dir / "novel.json"
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("\n" + "=" * 60)
    print("DONE")
    print("=" * 60)
    print(f"Chapters saved: {len(chapters_data)}")
    print(f"Output: {output_file.resolve()}")


if __name__ == "__main__":
    main()