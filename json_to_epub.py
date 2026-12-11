#!/usr/bin/env python3
"""
json_to_epub.py
================
Convert a JSON file of scraped chapters into a properly ordered, properly
labeled EPUB.

Expected input shape
---------------------
Flexible on purpose, since every scraper names its fields differently.
All of the following are accepted:

  1. A bare JSON array of chapter objects:

        [
            {"novel-text": "...", "relative href": "https://.../1"},
            {"novel-text": "...", "relative href": "https://.../2"}
        ]

  2. A wrapper object with the chapters under a "chapters" key, optionally
     carrying book-level metadata alongside them:

        {
            "title": "My Novel",
            "author": "Some Author",
            "chapters": [
                {"number": 1, "text": "...", "url": "https://.../1"},
                {"number": 2, "text": "...", "url": "https://.../2"}
            ]
        }

     When present, that top-level "title"/"author" is used automatically
     (a "--title"/"--author" flag still overrides it).

  3. A single chapter object on its own (not wrapped in a list).

Within each chapter object, field names are matched case-insensitively and
tolerate lots of variation: "relative href" / "relative_href" / "href" /
"url" / "con href" for the link, and "novel-text" / "novel_text" / "text" /
"content" / "body" / "txt" / "chapter-c" for the body. If a field name is
too unusual to recognize by name at all, the script falls back to sniffing
by *shape*: whichever string value looks like a URL is the link, and the
longest remaining string value is the chapter body.

Ordering
--------
Chapters are numbered from a "chapter number" extracted, in order of
preference:
  1. an explicit, purpose-named field such as "number" / "chapter_number"
     -- the most reliable source when a scraper provides one, since a URL
     slug like ".../chapter-1-1-nick.html" is ambiguous on its own.
  2. a "chapter-N" segment in the href/url (e.g. .../chapter-442, or
     .../chapter-5-some-title.html -- picked over other numbers in the
     slug), falling back to a trailing integer if there's no such segment.
  3. an "Episode N" / "Chapter N" pattern in the first line of the text.
  4. the item's position in the input array.

The script SORTS ASCENDING by that number regardless of what order they
appear in the input file -- so you can feed it chapters newest-first,
oldest-first, or shuffled, and the EPUB spine/TOC will always come out in
correct reading order (chapter 1, 2, 3, ...).

Labeling
--------
Each chapter gets a clean heading such as "Chapter 442" and, if the source
text has a short second line like "Prologue" / "Epilogue" / a chapter
title, that is appended: "Chapter 442 -- Epilogue". This heading is used
both for the in-book <h1> and for the Table of Contents entry, and that
first line/subtitle is stripped out of the body so it isn't duplicated.

Usage
-----
    python3 json_to_epub.py input.json output.epub \
        --title "My Novel" --author "Unknown" [--lang en] [--start N] [--end N]

If --title is omitted, it is guessed from the href's URL slug (or from the
recurring title text at the start of each chapter). --author defaults to
"Unknown".  --start/--end let you export only a sub-range of chapter
numbers (useful for testing or splitting a long novel into volumes).

Requires: pip install ebooklib
"""

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

try:
    from ebooklib import epub
except ImportError:
    sys.exit(
        "Missing dependency 'ebooklib'.\n"
        "Install it first with:\n\n    pip install ebooklib\n"
    )


# --------------------------------------------------------------------------
# Loading & normalizing input
# --------------------------------------------------------------------------

def load_input(json_path: Path):
    """Load the JSON file.

    Returns (entries, meta) where `entries` is a flat list of chapter-like
    dicts and `meta` is a dict that may contain "title"/"author" harvested
    from a wrapper object's own top-level fields, e.g.:

        {"title": "My Novel", "author": "Some Author", "chapters": [...]}

    `meta` is empty ({}) when the input is a bare list or a single chapter
    object with no such wrapper metadata.
    """
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, dict):
        keys_lower = {k.lower(): k for k in data.keys()}

        # A wrapper dict with the chapter list under a known key, optionally
        # alongside book-level metadata like "title" / "author".
        for key in ("chapters", "data", "items", "results", "novels"):
            if key in data and isinstance(data[key], list):
                meta = {}
                for meta_key in ("title", "name", "novel_title", "novel-title", "series_title"):
                    if meta_key in keys_lower and isinstance(data[keys_lower[meta_key]], str):
                        meta["title"] = data[keys_lower[meta_key]]
                        break
                for meta_key in ("author", "author_name", "writer", "authors"):
                    if meta_key in keys_lower and isinstance(data[keys_lower[meta_key]], str):
                        meta["author"] = data[keys_lower[meta_key]]
                        break
                return data[key], meta

        # Maybe it's a single chapter object.
        if {"novel-text", "novel_text", "text", "content", "body", "txt"} & keys_lower or any(
            "text" in k or "txt" in k or "content" in k for k in keys_lower
        ):
            return [data], {}
        # Or a dict keyed by chapter id/number -> chapter object.
        if all(isinstance(v, dict) for v in data.values()):
            return list(data.values()), {}
        # Last resort: a flat dict of scalar/string fields with no
        # recognizable key names (e.g. {"chapter-c": "...", "con href":
        # "..."}) -- if it has a long string value, treat the whole thing
        # as a single chapter object and let content-shape sniffing in
        # parse_chapter() sort out which field is which.
        if any(isinstance(v, str) and len(v) > 100 for v in data.values()):
            return [data], {}
        raise ValueError(
            "Could not find a list of chapters inside the JSON object. "
            "Expected a top-level list, or a dict with a 'chapters' key."
        )
    elif isinstance(data, list):
        return data, {}
    else:
        raise ValueError("Unsupported JSON top-level type: expected a list or object.")


def get_field(entry: dict, *candidates, contains=None):
    """Case-insensitive, alias-tolerant field lookup.

    First tries exact (case-insensitive) matches against `candidates`.
    If none match and `contains` is given (a list of substrings), falls
    back to the first key that contains any of those substrings -- this
    catches unexpected-but-reasonable field names like "txt" or
    "con href" without the caller having to enumerate every variant.
    """
    lower_map = {k.lower(): k for k in entry.keys()}
    for cand in candidates:
        if cand.lower() in lower_map:
            return entry[lower_map[cand.lower()]]
    if contains:
        for lower_key, orig_key in lower_map.items():
            if any(sub in lower_key for sub in contains):
                return entry[orig_key]
    return None


URL_RE = re.compile(r"^https?://", re.IGNORECASE)


def sniff_href_and_text(entry: dict):
    """Content-shape fallback for arbitrary/unpredictable field names
    (e.g. "chapter-c", "body1", "story") that name-matching can't guess.

    The href is whichever string value looks like a URL. The chapter text
    is the longest remaining string value in the object -- in every one of
    these scrapes, the chapter body dwarfs every other field, so "longest
    string that isn't the URL" is a reliable signal regardless of what the
    key is called.
    """
    href_val, href_key = None, None
    for k, v in entry.items():
        if isinstance(v, str) and URL_RE.match(v.strip()):
            href_val, href_key = v, k
            break

    text_val, best_len = None, -1
    for k, v in entry.items():
        if k == href_key or not isinstance(v, str):
            continue
        if len(v) > best_len:
            text_val, best_len = v, len(v)

    return href_val, text_val


# --------------------------------------------------------------------------
# Chapter parsing
# --------------------------------------------------------------------------

CHAPTER_NUM_IN_TEXT_RE = re.compile(
    r"(?:episode|chapter|ep\.?|ch\.?)\s*#?\s*(\d+)", re.IGNORECASE
)
CHAPTER_NUM_IN_HREF_RE = re.compile(r"chapter[-_ ]?#?\s*(\d+)", re.IGNORECASE)
TRAILING_INT_RE = re.compile(r"(\d+)(?:\.\w+)?\s*/?\s*$")


def extract_chapter_number_from_href(href: str):
    if not href:
        return None
    href = href.strip()
    # Prefer an explicit "chapter-N" segment -- URLs like
    # ".../chapter-5-some-title-3.html" have OTHER numbers in the slug
    # (here a trailing "-3"), so a plain trailing-digit match would grab
    # the wrong one. Only fall back to trailing/any digits if there's no
    # explicit "chapter" marker.
    m = CHAPTER_NUM_IN_HREF_RE.search(href)
    if m:
        return int(m.group(1))
    m = TRAILING_INT_RE.search(href)
    if m:
        return int(m.group(1))
    last_segment = href.rstrip("/").split("/")[-1]
    m = re.search(r"(\d+)", last_segment)
    return int(m.group(1)) if m else None


def extract_chapter_number_from_text(first_line: str):
    m = CHAPTER_NUM_IN_TEXT_RE.search(first_line or "")
    return int(m.group(1)) if m else None


NUMBER_FIELD_NAMES = (
    "number", "chapter_number", "chapter-number", "chapternumber",
    "chapter no", "chapter_no", "chapno", "chap_num", "chapnum", "ch_num",
)


def get_explicit_chapter_number(entry: dict):
    """Look for an explicit, purpose-named chapter-number field (e.g.
    {"number": 1}). When present this beats any number guessed from the
    href or the text, since scrapers that bother to include a dedicated
    number field are the most reliable source of truth -- unlike a URL
    slug such as ".../chapter-1-1-nick.html", which is ambiguous (is that
    chapter "1-1", or chapter 1 part 1, or chapter 11?).
    """
    lower_map = {k.lower(): k for k in entry.keys()}
    for name in NUMBER_FIELD_NAMES:
        if name in lower_map:
            v = entry[lower_map[name]]
            if isinstance(v, bool):
                continue
            if isinstance(v, int):
                return v
            if isinstance(v, float) and v.is_integer():
                return int(v)
            if isinstance(v, str) and re.fullmatch(r"\d+", v.strip()):
                return int(v.strip())
    return None


def guess_series_title_from_href(href: str):
    if not href:
        return None
    # e.g. https://site.tld/novels/im-not-a-regressor/442 -> "im-not-a-regressor"
    parts = [p for p in re.split(r"/+", href.strip()) if p and not p.startswith("http")]
    parts = [p for p in parts if not p.isdigit() and "." not in p]
    if not parts:
        return None
    slug = parts[-1]
    words = re.split(r"[-_]+", slug)
    return " ".join(w.capitalize() for w in words if w)


def parse_chapter(entry: dict, fallback_index: int):
    href = get_field(
        entry, "relative href", "relative_href", "href", "url",
        contains=["href", "url", "link"],
    )
    text = get_field(
        entry, "novel-text", "novel_text", "text", "content", "body", "txt",
        contains=["text", "txt", "content", "body"],
    )

    # If either field wasn't found by name (arbitrary key names like
    # "chapter-c" won't match anything above), fall back to sniffing by
    # content shape: the URL-looking value is the href, and the longest
    # remaining string value is the chapter text.
    if not href or not text:
        sniff_href, sniff_text = sniff_href_and_text(entry)
        href = href or sniff_href
        text = text or sniff_text

    href = href or ""
    text = text or ""
    text = text.replace("\r\n", "\n").strip("\n")

    lines = [ln for ln in text.split("\n") if ln.strip() != ""]
    first_line = lines[0].strip() if lines else ""

    explicit_num = get_explicit_chapter_number(entry)
    num_from_href = extract_chapter_number_from_href(href)
    num_from_text = extract_chapter_number_from_text(first_line)

    if explicit_num is not None:
        chapter_num = explicit_num
    elif num_from_href is not None:
        chapter_num = num_from_href
    elif num_from_text is not None:
        chapter_num = num_from_text
    else:
        chapter_num = fallback_index

    # Strip the "<Series Title> Episode N" heading line from the body if we
    # matched a chapter number there, so it isn't duplicated under our <h1>.
    body_lines = list(lines)
    subtitle = None
    if num_from_text is not None and body_lines:
        body_lines = body_lines[1:]
        if body_lines:
            candidate = body_lines[0].strip()
            looks_like_subtitle = (
                len(candidate) <= 40
                and not candidate.endswith((".", "!", "?", '"', "”"))
            )
            if looks_like_subtitle:
                subtitle = candidate
                body_lines = body_lines[1:]

    body_text = "\n\n".join(body_lines) if body_lines else text

    label = f"Chapter {chapter_num}"
    if subtitle:
        label = f"{label} – {subtitle}"

    series_title = guess_series_title_from_href(href)

    return {
        "chapter_num": chapter_num,
        "label": label,
        "subtitle": subtitle,
        "body_text": body_text,
        "href": href,
        "series_title": series_title,
    }


# --------------------------------------------------------------------------
# HTML / EPUB building
# --------------------------------------------------------------------------

def escape_html(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def paragraphs_to_html(body_text: str) -> str:
    # Split on blank lines (the scraped text uses \n\n between paragraphs).
    raw_paragraphs = re.split(r"\n\s*\n", body_text.strip())
    html_parts = []
    for para in raw_paragraphs:
        para = para.strip()
        if not para:
            continue
        # Preserve single newlines within a paragraph as <br/>.
        safe = escape_html(para).replace("\n", "<br/>")
        html_parts.append(f"<p>{safe}</p>")
    return "\n".join(html_parts)


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^\w\s-]", "", text).strip().lower()
    return re.sub(r"[-\s]+", "-", text) or "novel"


def build_epub(chapters, title, author, language, out_path):
    book = epub.EpubBook()
    book.set_identifier(f"urn:uuid:{slugify(title)}-epub")
    book.set_title(title)
    book.set_language(language)
    book.add_author(author)

    epub_chapters = []
    for ch in chapters:
        file_name = f"chap_{ch['chapter_num']:05d}.xhtml"
        html_body = paragraphs_to_html(ch["body_text"])
        content = (
            "<html xmlns=\"http://www.w3.org/1999/xhtml\">\n<head>\n"
            f"<title>{escape_html(ch['label'])}</title>\n"
            "<link rel=\"stylesheet\" href=\"style/main.css\" type=\"text/css\"/>\n"
            "</head>\n<body>\n"
            f"<h1>{escape_html(ch['label'])}</h1>\n"
            f"{html_body}\n"
            "</body>\n</html>"
        )
        c = epub.EpubHtml(
            title=ch["label"],
            file_name=file_name,
            lang=language,
        )
        c.content = content
        book.add_item(c)
        epub_chapters.append(c)

    # Simple stylesheet.
    style = """
    body { font-family: serif; line-height: 1.5; margin: 1em; }
    h1 { text-align: center; font-size: 1.4em; margin-bottom: 1.2em; }
    p { margin: 0 0 1em 0; text-indent: 1.2em; }
    """
    css = epub.EpubItem(
        uid="style_main",
        file_name="style/main.css",
        media_type="text/css",
        content=style,
    )
    book.add_item(css)
    for c in epub_chapters:
        c.add_item(css)

    # Table of contents (nav + ncx) mirrors the sorted chapter order.
    book.toc = tuple(epub_chapters)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())

    # Spine: cover-less, nav first, then chapters in order.
    book.spine = ["nav"] + epub_chapters

    epub.write_epub(str(out_path), book, {})


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Convert scraped-chapter JSON into a correctly ordered EPUB.")
    parser.add_argument("input_json", type=Path, help="Path to the input JSON file.")
    parser.add_argument("output_epub", type=Path, help="Path to write the output .epub file.")
    parser.add_argument("--title", help="Book title (taken from the JSON's own title field, "
                                         "or guessed from the URL slug, if omitted).")
    parser.add_argument("--author", help="Book author (taken from the JSON's own author field, "
                                          "or 'Unknown', if omitted).")
    parser.add_argument("--lang", default="en", help="Language code (default: en).")
    parser.add_argument("--start", type=int, default=None, help="Only include chapters with number >= START.")
    parser.add_argument("--end", type=int, default=None, help="Only include chapters with number <= END.")
    args = parser.parse_args()

    raw_entries, meta = load_input(args.input_json)
    if not raw_entries:
        sys.exit("No chapters found in the input JSON.")

    parsed = [parse_chapter(e, idx) for idx, e in enumerate(raw_entries, start=1)]

    # De-duplicate by chapter number, keeping the first occurrence, and warn.
    seen = {}
    deduped = []
    for ch in parsed:
        n = ch["chapter_num"]
        if n in seen:
            print(f"[warn] duplicate chapter number {n} found -- keeping the first one, "
                  f"skipping the one from {ch['href'] or 'unknown source'}", file=sys.stderr)
            continue
        seen[n] = True
        deduped.append(ch)

    # Ascending order regardless of input order.
    deduped.sort(key=lambda c: c["chapter_num"])

    if args.start is not None:
        deduped = [c for c in deduped if c["chapter_num"] >= args.start]
    if args.end is not None:
        deduped = [c for c in deduped if c["chapter_num"] <= args.end]

    if not deduped:
        sys.exit("No chapters left after filtering -- check --start/--end.")

    # Precedence for title/author: explicit CLI flag > metadata found inside
    # the JSON itself (e.g. a top-level {"title": ..., "author": ...}) >
    # a guess from the URL slug (title only) > a hardcoded fallback.
    title = args.title or meta.get("title")
    if not title:
        for c in deduped:
            if c["series_title"]:
                title = c["series_title"]
                break
        title = title or args.input_json.stem

    author = args.author or meta.get("author") or "Unknown"

    numbers = [c["chapter_num"] for c in deduped]
    print(f"Found {len(deduped)} chapter(s), numbered {numbers[0]}..{numbers[-1]}.")
    print(f"Title: {title!r}  Author: {author!r}  Lang: {args.lang!r}")

    args.output_epub.parent.mkdir(parents=True, exist_ok=True)
    build_epub(deduped, title, author, args.lang, args.output_epub)
    print(f"Wrote EPUB: {args.output_epub}")


if __name__ == "__main__":
    main()