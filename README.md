<div align="center">

<img src="docs/banner.png" alt="Novel Downloader" width="100%">

### Paste a link. Get the whole novel. Read it anywhere as an EPUB.

A local web app that downloads web novels chapter by chapter and builds clean, correctly ordered EPUBs.<br>
Resumable queue, live progress, and a library of everything you've saved.

[![Tests](https://img.shields.io/github/actions/workflow/status/farhan-9820/novel-downloader/tests.yml?style=for-the-badge&label=tests&logo=githubactions&logoColor=white)](https://github.com/farhan-9820/novel-downloader/actions)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/Flask-3-000000?style=for-the-badge&logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![uv](https://img.shields.io/badge/uv-ready-DE5FE9?style=for-the-badge&logo=uv&logoColor=white)](https://docs.astral.sh/uv/)
[![EPUB](https://img.shields.io/badge/output-EPUB-E8453C?style=for-the-badge)](#-how-to-use)
[![License: MIT](https://img.shields.io/badge/License-MIT-F2B640?style=for-the-badge&labelColor=0D0F24)](LICENSE)

[**Features**](#-features) · [**Screenshots**](#-screenshots) · [**Supported sites**](#-supported-sites) · [**Setup**](#-setup) · [**How to use**](#-how-to-use) · [**Troubleshooting**](#-troubleshooting)

</div>

---

## ✨ Features

- 📚 **Whole novels, not just chapters.** Paste the novel's main page and the app reads its full chapter list, across every page of it.
- 🧩 **Pick chapters visually.** Every chapter is a tile. Click one to start a range and another to end it, or *Select missing* to grab only what you don't have. Pick nothing to get the whole novel.
- 📖 **EPUB built for you.** Each download ends with a properly ordered EPUB, with a table of contents. Rebuild it any time from the library.
- 📁 **Choose where it saves.** Set the download folder from the folder button in the top bar. It's remembered between runs.
- 🔁 **Resumes after a restart.** The queue is saved to disk. Close the app mid-download and it carries on next time. Chapters already downloaded are never fetched twice.
- ⚡ **Fast and polite.** No fixed delays between chapters. If a site says "too many requests", the app waits and tries again instead of failing.
- 🧭 **Works where chapter lists don't.** If a site hides part of its chapter list, the app starts at chapter one and follows each "next chapter" link.
- 📈 **Live progress.** Each novel is a "boss" whose HP bar is the chapters you don't have yet, with chapters per minute, time left, word counts and a log, all pushed live.
- 🗂 **Library.** Every novel you've saved, with chapter counts, EPUB status and one-click "open again" to fetch new chapters.
- 🌗 **Night and dawn themes.**
- ⌨️ **Command line too.** `novel_scraper.py` does the same job without the UI.

## 📸 Screenshots

![Home screen](docs/home.png)

| Chapter picker | Download in progress |
|---|---|
| ![Chapter grid](docs/chapters.png) | ![Download progress](docs/downloads.png) |

| Library | Download folder setting |
|---|---|
| ![Library](docs/library.png) | ![Settings](docs/settings.png) |

<p align="center"><img src="docs/light.png" alt="Light theme" width="80%"><br><sub>Dawn theme</sub></p>

## 🌐 Supported sites

| Site | How it's fetched | Status |
|---|---|---|
| [novelfull.net](https://novelfull.net) | Plain web requests (fast) | ✅ Tested |
| [chikari.moe](https://chikari.moe) | Headless browser, follows next-chapter links | ✅ Tested |
| [novelfire.net](https://novelfire.net) | Plain web requests | ⚠️ Not tested |
| Anything else | Stealth browser + automatic text extraction | 🤞 Often works |

Unknown sites fall back to a generic mode: the page is opened in a stealth browser and the chapter text is found automatically with [trafilatura](https://trafilatura.readthedocs.io/). Adding a dedicated profile for a new site is a few lines in `SITE_PROFILES` in `novel_scraper.py`.

## 🧰 Requirements

- Windows, macOS or Linux
- [uv](https://docs.astral.sh/uv/) (it installs the right Python, 3.11+, for you)
- About 1 GB of disk space for the headless browsers some sites need

## 🚀 Setup

1. **Install uv** (skip if you already have it).

   Windows (PowerShell):
   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```
   macOS / Linux:
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

2. **Get the code.**
   ```bash
   git clone https://github.com/farhan-9820/novel-downloader.git
   cd novel-downloader
   ```

3. **Install the dependencies and the browsers** (one time only).
   ```bash
   uv sync
   uv run scrapling install
   ```

4. **Start the app.**
   ```bash
   uv run app.py
   ```
   Your browser opens at <http://127.0.0.1:5050>. Keep the terminal window open while you use it; close it (or press `Ctrl+C`) to stop.

   Add `--no-browser` if you don't want a browser tab to open automatically.

## 📖 How to use

1. Click the **folder button** in the top bar and enter where novels should go, for example `D:\Novels` or `/home/you/Novels`. By default they go into a `downloads` folder next to `app.py`.
2. Copy the link to a novel's **main page** (the one with the chapter list), paste it in and press **Open novel**.
3. Pick a range of chapters on the grid, or select nothing to get them all. Green tiles are already downloaded.
4. Leave **Also make an EPUB** on, and press **Download**.
5. Watch it under *Downloads*. Paste another novel any time; two download at once.
6. Find everything later on the **Library** page, where you can open a novel again to grab new chapters or rebuild its EPUB.

Each novel gets its own folder:

```
<your download folder>/
└── novel-name/
    ├── .chapter_cache/    one JSON file per chapter (this is what makes resuming work)
    ├── novel.json         every chapter in order: title, author, text
    ├── meta.json          title, author, link
    └── novel-name.epub
```

### Command line

```bash
uv run python novel_scraper.py https://novelfull.net/kill-the-sun.html
uv run python novel_scraper.py <novel link> --start-url <chapter 1 link>   # if chapter 1 isn't found
uv run python novel_scraper.py <a chapter link> --inspect                  # see what the scraper extracts

uv run python json_to_epub.py downloads/novel-name/novel.json novel.epub --title "Title" --author "Author"
```

Run `uv run python novel_scraper.py --help` for every option.

## 🛠 Troubleshooting

| Problem | Fix |
|---|---|
| "Couldn't open that novel page" | Make sure it's the novel's main page, not a chapter, and that it opens in your own browser. |
| Error about a missing browser executable | Run `uv run scrapling install` again. |
| Some chapters show as **Failed** | Open the novel again and press **Select missing**, then Download. Only the missing chapters are fetched. |
| Only a few chapters were found | The site hides its full list. The app switches to following next-chapter links; if it can't find chapter 1, paste its link into **First chapter**. |
| The EPUB's table of contents shows links instead of titles | The site has no chapter title on the page. The text is still all there. |
| Port 5050 is already in use | Close the other program using it, or change `port=5050` at the bottom of `app.py`. |

## 🧪 Running the tests

```bash
uv run pytest
```

The tests use fake pages and sessions, so they don't need the internet.

## ⚙️ How it works

Every site gets the lightest fetcher that works: plain HTTP requests (with browser impersonation) for server-rendered sites, a headless browser for JavaScript sites, and a stealth browser with Cloudflare handling only when it's really needed. All of it runs on [Scrapling](https://github.com/D4Vinci/Scrapling). A [Flask](https://flask.palletsprojects.com/) server runs the download queue in background threads and streams progress to the single-page UI with server-sent events.

| File | What it does |
|---|---|
| `app.py` | Web server, download queue, saving and resuming jobs, library, settings |
| `novel_scraper.py` | Site profiles, chapter lists, chapter text, next-link crawling, and the CLI |
| `json_to_epub.py` | Turns `novel.json` into a correctly ordered EPUB (also usable on its own) |
| `static/index.html` | The whole UI, no build step |
| `tests/` | Tests |

Your local data stays out of git: `settings.json` (download folder), `jobs.json` (the queue) and `downloads/`.

## ⚠️ Disclaimer

This project is for personal use and learning. It is not affiliated with any of the sites above. Novels are copyrighted by their authors and publishers; only download what you have the right to, and support official translations and authors where you can. Site changes can break the scraper at any time.

## 📄 License

[MIT](LICENSE) © farhan-9820

<div align="center"><sub>Made for reading offline. 完</sub></div>
