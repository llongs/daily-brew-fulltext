"""Production Malta full-text collector for the Daily Brew project.

Runs on a GitHub-hosted runner (see .github/workflows/fulltext-fetch.yml),
triggered externally only (workflow_dispatch via token at 04:35 UTC,
before the 05:00 UTC briefing run; no GitHub schedule since
2026-12-15). The runner CAN fetch
article pages directly for most Malta outlets; the local cloud host cannot
(its egress proxy refuses the CONNECT tunnel), so do not expect a local
dry-run of the fetching to work -- this script is verified by code review
and by the v2-v6 test runs (Dec 2-3, 2026) it is based on.

Sources (proven by the test runs):
- Full text, via native RSS feeds, ALL new items each run:
  Newsbook, The Shift, Lovin Malta.
- Full text, via Google News RSS + CBMi decode (TVM): its native
  category feed froze at 2026-12-08 09:39 (same 10 seen items every
  run) and the site-wide feeds return 200 with no items (both tested
  on the runner 2026-12-11). tvmnews.mt does not block the runner, so
  decoded article URLs fetch full text like a native source.
- Full text, via sitemap index -> sitemap_latest.xml (Times of Malta):
  ALL new /article/ URLs with lastmod in the last 48 hours. The Times
  Google News RSS only returns the section/listing page now, so it cannot
  discover articles.
- MaltaToday (news + comment) and Independent, via Google News RSS +
  CBMi decode. Their whole domains have returned Cloudflare 403 from
  the runner since 2026-11-07 (before that, direct fetches worked --
  verified against the old Daily_Brew_Auto pipeline 2026-12-17), so
  in practice these are title-only: title + decoded direct URL + one
  fetch attempt with its status recorded. If a fetch ever succeeds
  with real article text, it is kept as full text (2026-12-18 fix:
  previously the text was discarded unconditionally, so a lifted
  block would have gone unnoticed). The MaltaToday /comment route
  was also restored 2026-12-18; the old pipeline had it and the
  rewrite had dropped it.

Mode (2026-12-06 user decision: fetch ALL incrementally, not just 2 per
source; 2026-12-15 user decisions: third-party trigger only, no
per-source count limit, incrementing article IDs with a consumer
watermark): each run first builds the set of article URLs already
fetched, from every previous fulltext/*.md document and every
store/*.jsonl record in the checkout. It then fetches every NEW
article the feeds expose (native feeds: all items; Times sitemap:
lastmod within 48h; Google News feeds: 2-day window). There is no
per-source count cap. Articles seen before are skipped, so a run only
adds what is new, and a missed day is caught up by the next run within
feed depth. Each run also carries forward today's earlier articles in
the Markdown document, so a rerun never drops articles (missing at
first -- on 2026-12-07 a rerun overwrote the day's 144-article
document with only its own 9 new articles, and the merged document
had to be restored by hand).

Output: (1) store/YYYY-MM-DD.jsonl -- one JSON record per newly
collected article, each with a monotonically increasing unique ID
(counter persisted in store/counter.txt, manifest in
store/manifest.json). The briefing consumer keeps a local watermark
of the largest ID it has already summarized and reads every record
with a larger ID, so nothing is summarized twice and nothing
collected is missed. (2) fulltext/YYYY-MM-DD.md plus
fulltext/latest.md, the merged human-readable Markdown document. A
source failing never fails the whole run: each source is wrapped in
try/except and the failure is recorded in the document and in the
stdout summary.
"""

import html as html_lib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import requests

UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}

FEED_TIMEOUT = 30
ARTICLE_TIMEOUT = 30
FULLTEXT_MIN_CHARS = 2000
MAX_ARTICLE_CHARS = 20000  # safety valve; real articles run ~4,000-7,500
# Incremental mode: fetch every article not seen in previous docs/store.
# Times sitemap entries older than this are skipped (the sitemap is deep;
# the seen-set is the primary filter). No per-source count cap
# (2026-12-15 user decision).
TIMES_MAX_AGE_HOURS = 48

# Native RSS feeds: direct publisher links, full text fetchable.
NATIVE_FEEDS = {
    "Newsbook": "https://newsbook.com.mt/en/category/news/feed/",
    "The Shift": "https://theshiftnews.com/feed/",
    "Lovin Malta": "https://lovinmalta.com/feed/",
}

# Times of Malta: sitemap index (Google News RSS only returns the section
# page for this site now -- diagnostic v7, 2026-12-03).
TIMES_SITEMAP_INDEX = "https://timesofmalta.com/sitemap.xml"

# Google News RSS (2-day window; widened 2026-12-15 for once-daily
# collection) for sources without a usable native feed.
MALTATODAY_GNEWS = (
    "https://news.google.com/rss/search"
    "?q=site:maltatoday.com.mt/news+when:2d"
)
# MaltaToday comment/opinion route (restored 2026-12-18; the old
# Daily_Brew_Auto pipeline had it, the rewrite dropped it, so comment
# pieces never entered the full-text store).
MALTATODAY_COMMENT_GNEWS = (
    "https://news.google.com/rss/search"
    "?q=site:maltatoday.com.mt/comment+when:2d"
)
INDEPENDENT_GNEWS = (
    "https://news.google.com/rss/search"
    "?q=site:independent.com.mt+when:2d"
)
# TVM (2026-12-11): native category feed froze at 2026-12-08 09:39 and the
# site-wide feeds return 200 with no items, so TVM goes through Google
# News + decode with full-text fetch (tvmnews.mt does not block the runner).
TVM_GNEWS = (
    "https://news.google.com/rss/search"
    "?q=site:tvmnews.mt+when:2d"
)


def decode_gnews_link(link: str) -> str | None:
    """Decode a Google News CBMi link to the publisher's direct URL.

    Proven in-runner 2/2 (test v6, 2026-12-03). Falls back to a
    pip install if the library is missing (the workflow installs it
    anyway; this keeps a manual run working too).
    """
    try:
        from googlenewsdecoder import gnewsdecoder
    except ImportError:
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "-q", "googlenewsdecoder"]
        )
        from googlenewsdecoder import gnewsdecoder

    try:
        result = gnewsdecoder(link, interval=1)
        if result.get("success"):
            return result["decoded_url"]
        return None
    except Exception:  # noqa: BLE001
        return None


def is_listing_page(url: str) -> bool:
    """True for section/listing pages (e.g. Times /news/national?cursor=...),
    which Google News sometimes returns instead of an article URL."""
    path = urlparse(url).path.rstrip("/")
    return "cursor=" in url or path.endswith("/news/national")


def norm_url(url: str) -> str:
    """Normalize an article URL for seen-set matching."""
    return url.strip().rstrip("/")


def load_seen_urls(out_dir: str, store_dir: str) -> set:
    """URLs already fetched, from previous documents and store records.

    Markdown documents record one `- Link: <url>` line per article;
    store JSONL records carry a "link" field. Includes latest.md,
    which duplicates the most recent dated document.
    """
    seen: set = set()
    if os.path.isdir(out_dir):
        for name in sorted(os.listdir(out_dir)):
            if not name.endswith(".md"):
                continue
            try:
                with open(os.path.join(out_dir, name), encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("- Link: "):
                            seen.add(norm_url(line[len("- Link: "):]))
            except OSError:
                continue
    if os.path.isdir(store_dir):
        for name in sorted(os.listdir(store_dir)):
            if not name.endswith(".jsonl"):
                continue
            try:
                with open(os.path.join(store_dir, name), encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        if rec.get("link"):
                            seen.add(norm_url(rec["link"]))
            except OSError:
                continue
    return seen


def load_counter(store_dir: str) -> int:
    """Largest article ID issued so far (0 if none).

    store/counter.txt is authoritative; if it is missing or unreadable,
    fall back to scanning the store JSONL files for the max ID.
    """
    counter_path = os.path.join(store_dir, "counter.txt")
    try:
        with open(counter_path, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        pass
    max_id = 0
    if os.path.isdir(store_dir):
        for name in sorted(os.listdir(store_dir)):
            if not name.endswith(".jsonl"):
                continue
            try:
                with open(os.path.join(store_dir, name), encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(rec.get("id"), int):
                            max_id = max(max_id, rec["id"])
            except OSError:
                continue
    return max_id


def parse_existing_doc(path: str) -> dict:
    """Articles already in today's dated document, by source name.

    Lets a rerun (or a late scheduled run) carry forward what an earlier
    run today already fetched, so the day's document always holds
    everything fetched that day instead of only the latest run's delta.
    Parses the same block format render_document writes; a chunk that
    lacks a `- Link:` line is a continuation of the previous article's
    text, not a new article.
    """
    carried: dict = {}
    if not os.path.isfile(path):
        return carried
    with open(path, encoding="utf-8") as f:
        text = f.read()
    sections = re.split(r'(?m)^## ', text)
    for section in sections[1:]:
        lines = section.split('\n')
        name = lines[0].strip()
        body = '\n'.join(lines[1:])
        chunks = re.split(r'(?m)^### ', body)
        articles: list[dict] = []
        current = None
        for chunk in chunks[1:]:
            if re.search(r'(?m)^- Link: ', chunk):
                if current is not None:
                    articles.append(current)
                current = chunk
            elif current is not None:
                current += '### ' + chunk
        if current is not None:
            articles.append(current)
        parsed = []
        for block in articles:
            title = block.split('\n', 1)[0].strip()
            link_m = re.search(r'(?m)^- Link: (.+)$', block)
            if not link_m:
                continue
            date_m = re.search(r'(?m)^- Published: (.+)$', block)
            status_m = re.search(r'(?m)^- Status: (.+)$', block)
            id_m = re.search(r'(?m)^- ID: (\d+)$', block)
            art = {
                "title": title,
                "link": link_m.group(1).strip(),
                "pubDate": date_m.group(1).strip() if date_m else "",
                "id": int(id_m.group(1)) if id_m else None,
                "status": None,
                "text": "",
                "ok": False,
                "error": None,
            }
            if status_m:
                status = status_m.group(1)
                http_m = re.search(r'HTTP (\d+)', status)
                if status.startswith("full text"):
                    art["ok"] = True
                    art["status"] = int(http_m.group(1)) if http_m else None
                    # Text is everything after the Status line.
                    after = block[status_m.end():].strip('\n')
                    art["text"] = after.strip('\n')
                elif status.startswith("title-only"):
                    art["title_only"] = True
                    if http_m:
                        art["status"] = int(http_m.group(1))
                    else:
                        art["error"] = re.sub(
                            r'^article fetch ', '',
                            status[status.find('(') + 1:status.rfind(')')],
                        )
                else:  # fetch failed
                    if http_m:
                        art["status"] = int(http_m.group(1))
                    else:
                        art["error"] = status[status.find('(') + 1:status.rfind(')')]
            parsed.append(art)
        if parsed:
            carried[name] = parsed
    return carried


def parse_feed_items(xml: str) -> list[dict]:
    """Parse <item> blocks of an RSS 2.0 feed; return all title/link/pubDate."""
    items: list[dict] = []
    for block in re.findall(r"<item>(.*?)</item>", xml, flags=re.S | re.I):
        title_m = re.search(r"<title>(.*?)</title>", block, flags=re.S | re.I)
        link_m = re.search(r"<link>(.*?)</link>", block, flags=re.S | re.I)
        date_m = re.search(r"<pubDate>(.*?)</pubDate>", block, flags=re.S | re.I)
        if not link_m or not link_m.group(1).strip():
            continue
        title = title_m.group(1).strip() if title_m else "Untitled"
        # Titles may be wrapped in CDATA or carry XML entities.
        title = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", title, flags=re.S)
        title = html_lib.unescape(title).strip()
        items.append(
            {
                "title": title,
                "link": link_m.group(1).strip(),
                "pubDate": date_m.group(1).strip() if date_m else "",
            }
        )
    return items


def extract_visible_text(html_text: str) -> str:
    """Visible article text: drop head/script/style, keep paragraph breaks."""
    text = re.sub(r"<head[^>]*>.*?</head>", " ", html_text, flags=re.S | re.I)
    text = re.sub(
        r"<(script|style|noscript)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I
    )
    # Block-level closers become line breaks so paragraphs survive.
    text = re.sub(
        r"</(p|div|section|article|h[1-6]|li|tr|blockquote|figcaption)>",
        "\n",
        text,
        flags=re.I,
    )
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.split("\n")]
    lines = [line for line in lines if line]
    return "\n\n".join(lines)


def fetch_article(session: requests.Session, link: str) -> dict:
    """Fetch one article page; return status, final URL, text, full-text flag."""
    try:
        resp = session.get(link, headers=UA, timeout=ARTICLE_TIMEOUT,
                           allow_redirects=True)
        host = urlparse(resp.url).netloc
        on_publisher = "google.com" not in host
        text = extract_visible_text(resp.text) if resp.status_code == 200 else ""
        if len(text) > MAX_ARTICLE_CHARS:
            text = text[:MAX_ARTICLE_CHARS] + "\n\n[…truncated…]"
        ok = resp.status_code == 200 and len(text) > FULLTEXT_MIN_CHARS and on_publisher
        return {
            "status": resp.status_code,
            "final_url": resp.url,
            "text": text,
            "ok": ok,
            "error": None,
        }
    except Exception as e:  # noqa: BLE001
        return {
            "status": None,
            "final_url": link,
            "text": "",
            "ok": False,
            "error": str(e),
        }


def get_with_429_retry(session: requests.Session, url: str):
    """GET a feed, backing off on HTTP 429 (Google News rate-limits the
    runner's shared egress IP; a transient 429 must not zero a source)."""
    resp = session.get(url, headers=UA, timeout=FEED_TIMEOUT)
    for wait in (30, 60):
        if resp.status_code != 429:
            break
        time.sleep(wait)
        resp = session.get(url, headers=UA, timeout=FEED_TIMEOUT)
    return resp


def collect_native_feed(session: requests.Session, name: str, feed_url: str,
                        seen: set) -> dict:
    """One native-feed source: feed -> every item not seen before -> fetch."""
    result = {"name": name, "articles": [], "error": None, "skipped_seen": 0}
    try:
        resp = get_with_429_retry(session, feed_url)
        resp.raise_for_status()
        items = parse_feed_items(resp.text)
        if not items:
            result["error"] = f"feed returned HTTP {resp.status_code} but no items"
            return result
        added: set = set()
        for item in items:
            key = norm_url(item["link"])
            if key in seen or key in added:
                result["skipped_seen"] += 1
                continue
            added.add(key)
            art = fetch_article(session, item["link"])
            result["articles"].append({**item, **art})
    except Exception as e:  # noqa: BLE001
        result["error"] = str(e)
    return result


def collect_times_sitemap(session: requests.Session, seen: set,
                          now: datetime) -> dict:
    """Times of Malta via its sitemap index -> sitemap_latest.xml.

    The Times Google News RSS only returns the section/listing page now
    (diagnostic v7, 2026-12-03: 4/4 items decoded to
    /news/national?cursor=...), so it cannot discover articles. The
    sitemap index (HTTP 200) lists sitemap_latest.xml; its <loc> entries
    are direct /article/ URLs, newest first by <lastmod>.

    Incremental: fetch every /article/ URL with lastmod in the last
    TIMES_MAX_AGE_HOURS hours that is not already seen.
    """
    result = {"name": "Times of Malta", "articles": [], "error": None,
              "skipped_seen": 0, "skipped_old": 0}
    try:
        idx = session.get(TIMES_SITEMAP_INDEX, headers=UA, timeout=FEED_TIMEOUT)
        idx.raise_for_status()
        subs = re.findall(r"<loc>(.*?)</loc>", idx.text, flags=re.I)
        latest = [u for u in subs if "latest" in u.lower()]
        if not latest:
            result["error"] = "no latest sub-sitemap in index"
            return result
        target = urljoin(TIMES_SITEMAP_INDEX, latest[0].strip())
        r = session.get(target, headers=UA, timeout=FEED_TIMEOUT)
        r.raise_for_status()
        arts: list[dict] = []
        for entry in re.findall(r"<url>(.*?)</url>", r.text, flags=re.S | re.I):
            loc_m = re.search(r"<loc>(.*?)</loc>", entry, flags=re.I)
            if not loc_m:
                continue
            url = urljoin(TIMES_SITEMAP_INDEX, loc_m.group(1).strip())
            if "/article/" not in url:
                continue
            date_m = re.search(r"<lastmod>(.*?)</lastmod>", entry, flags=re.I)
            title_m = re.search(
                r"<news:title>(.*?)</news:title>", entry, flags=re.S | re.I
            )
            if title_m:
                title = re.sub(
                    r"<!\[CDATA\[(.*?)\]\]>", r"\1", title_m.group(1), flags=re.S
                )
                title = html_lib.unescape(title).strip()
            else:
                title = url.rsplit("/", 1)[-1].replace("-", " ")
            arts.append(
                {
                    "title": title or "Untitled",
                    "link": url,
                    "pubDate": date_m.group(1).strip() if date_m else "",
                }
            )
        # Newest first by lastmod when present.
        arts.sort(key=lambda a: a.get("pubDate", ""), reverse=True)
        added: set = set()
        for item in arts:
            key = norm_url(item["link"])
            if key in seen or key in added:
                result["skipped_seen"] += 1
                continue
            # Sitemap is deep; only recent entries can be new. Missing or
            # unparseable lastmod is treated as new, never skipped on age.
            pub = item.get("pubDate", "")
            if pub:
                try:
                    lastmod = datetime.fromisoformat(pub.replace("Z", "+00:00"))
                    if lastmod.tzinfo is None:
                        lastmod = lastmod.replace(tzinfo=timezone.utc)
                    age_h = (now - lastmod).total_seconds() / 3600
                    if age_h > TIMES_MAX_AGE_HOURS:
                        result["skipped_old"] += 1
                        continue
                except ValueError:
                    pass
            added.add(key)
            art = fetch_article(session, item["link"])
            result["articles"].append({**item, **art})
        if not result["articles"] and not result["skipped_seen"] \
                and not result["skipped_old"]:
            result["error"] = "no /article/ URLs in latest sitemap"
    except Exception as e:  # noqa: BLE001
        result["error"] = str(e)
    return result


def collect_gnews_source(session: requests.Session, name: str, feed_url: str,
                         expect_fulltext: bool, seen: set) -> dict:
    """One Google News source: feed -> decode CBMi -> fetch decoded URL.

    expect_fulltext=False (MaltaToday, Independent): those domains 403
    the runner, so the article is normally kept title-only with the
    fetch status recorded. But if the fetch succeeds with real article
    text, the full text is kept -- the block lifting must not go
    unnoticed (2026-12-18 fix; previously ok was forced False and the
    text discarded even on success).

    Incremental: every usable item in the feed not already seen.
    """
    result = {"name": name, "articles": [], "error": None, "skipped_seen": 0}
    try:
        resp = get_with_429_retry(session, feed_url)
        resp.raise_for_status()
        items = parse_feed_items(resp.text)
        if not items:
            result["error"] = f"feed returned HTTP {resp.status_code} but no items"
            return result
        added: set = set()
        for item in items:
            decoded = decode_gnews_link(item["link"])
            if decoded and is_listing_page(decoded):
                continue  # section/listing page, not an article; try next
            article = {"title": item["title"], "pubDate": item["pubDate"]}
            if decoded:
                article["link"] = decoded
                article["decoded_from"] = item["link"]
            else:
                if expect_fulltext:
                    continue  # decode failed: no article to fetch; try next
                article["link"] = item["link"]
            key = norm_url(article["link"])
            if key in seen or key in added:
                result["skipped_seen"] += 1
                continue
            added.add(key)
            if decoded:
                fetched = fetch_article(session, decoded)
                article.update(fetched)
                if not expect_fulltext and not article["ok"]:
                    # Blocked as expected; keep the fetch status for the
                    # record. A successful fetch (ok=True) stays full
                    # text even for these sources.
                    article["title_only"] = True
                    article["text"] = ""
            else:
                article["status"] = None
                article["final_url"] = item["link"]
                article["text"] = ""
                article["ok"] = False
                article["title_only"] = True
                article["error"] = "CBMi decode failed"
            result["articles"].append(article)
        if not result["articles"] and not result["error"]:
            result["error"] = "no usable articles in feed"
    except Exception as e:  # noqa: BLE001
        result["error"] = str(e)
    return result


def render_document(now: datetime, results: list[dict]) -> str:
    """Render the merged Markdown digest."""
    date_str = now.strftime("%Y-%m-%d")
    lines = [
        f"# Malta full-text digest — {date_str}",
        "",
        f"Run: {now.strftime('%Y-%m-%d %H:%M UTC')} "
        "(GitHub-hosted ubuntu-latest runner)",
        "",
    ]
    fulltext_sources = [
        r["name"] for r in results
        if r["articles"] and any(a.get("ok") for a in r["articles"])
    ]
    title_only_sources = [
        r["name"] for r in results
        if r["articles"] and any(a.get("title_only") for a in r["articles"])
    ]
    failed_sources = [r["name"] for r in results if r["error"] and not r["articles"]]
    lines.append(
        "Full text: "
        + (", ".join(fulltext_sources) if fulltext_sources else "none")
    )
    lines.append(
        "Title-only: "
        + (", ".join(title_only_sources) if title_only_sources else "none")
    )
    if failed_sources:
        lines.append("Failed this run: " + ", ".join(failed_sources))
    lines.append("")
    lines.append(
        "Title-only means the article page could not be fetched from the "
        "runner (MaltaToday and Independent have returned Cloudflare 403 "
        "since 2026-11-07); the title and direct link are recorded "
        "instead. A successful fetch is kept as full text."
    )
    lines.append(
        "Mode: incremental -- this run fetched every article not seen in "
        "previous fulltext/*.md documents or store/*.jsonl records "
        "(Times: lastmod within 48h; Google News: 2-day window; no "
        "per-source count cap). New articles carry incrementing IDs; "
        "see store/manifest.json."
    )
    counts = []
    carried_total = 0
    new_total = 0
    for r in results:
        total = len(r["articles"])
        new = r.get("new_count", total)
        carried_total += total - new
        new_total += new
        part = f"{r['name']}: {total} total ({new} new this run)"
        if r.get("skipped_seen"):
            part += f", {r['skipped_seen']} already seen"
        if r.get("skipped_old"):
            part += f", {r['skipped_old']} older than 48h"
        counts.append(part)
    lines.append("Counts: " + "; ".join(counts) + ".")
    if carried_total:
        lines.append(
            f"Carried forward: {carried_total} articles from the earlier "
            f"run today; {new_total} new this run."
        )
    lines.append("")

    for result in results:
        lines.append(f"## {result['name']}")
        lines.append("")
        if result["error"] and not result["articles"]:
            lines.append(f"_Source failed: {result['error']}_")
            lines.append("")
            continue
        if result["error"]:
            lines.append(f"_Note: {result['error']}_")
            lines.append("")
        for art in result["articles"]:
            lines.append(f"### {art['title']}")
            lines.append("")
            if art.get("id") is not None:
                lines.append(f"- ID: {art['id']}")
            lines.append(f"- Link: {art['link']}")
            if art.get("pubDate"):
                lines.append(f"- Published: {art['pubDate']}")
            if art.get("ok"):
                lines.append(
                    f"- Status: full text "
                    f"(HTTP {art['status']}, ~{len(art['text'])} chars)"
                )
                lines.append("")
                lines.append(art["text"])
            elif art.get("title_only"):
                status = (
                    f"HTTP {art['status']}" if art.get("status") is not None
                    else (art.get("error") or "fetch failed")
                )
                lines.append(f"- Status: title-only (article fetch {status})")
            else:
                status = (
                    f"HTTP {art['status']}" if art.get("status") is not None
                    else (art.get("error") or "fetch failed")
                )
                lines.append(f"- Status: fetch failed ({status})")
            lines.append("")

    return "\n".join(lines)


def main() -> None:
    now = datetime.now(timezone.utc)
    session = requests.Session()

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    out_dir = os.path.join(repo_root, "fulltext")
    store_dir = os.path.join(repo_root, "store")
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(store_dir, exist_ok=True)
    seen = load_seen_urls(out_dir, store_dir)
    print(f"Seen URLs from previous documents/store: {len(seen)}")
    counter = load_counter(store_dir)
    print(f"Largest article ID issued so far: {counter}")

    # Carry forward what an earlier run today already fetched, so the
    # day's document keeps growing instead of being replaced by a delta.
    dated_path = os.path.join(out_dir, now.strftime("%Y-%m-%d") + ".md")
    carried = parse_existing_doc(dated_path)
    if carried:
        print(f"Carried forward from earlier run today: "
              f"{sum(len(v) for v in carried.values())} articles")

    results: list[dict] = []

    for name, feed_url in NATIVE_FEEDS.items():
        results.append(collect_native_feed(session, name, feed_url, seen))

    results.append(collect_times_sitemap(session, seen, now))
    results.append(collect_gnews_source(session, "TVM",
                                        TVM_GNEWS, expect_fulltext=True,
                                        seen=seen))
    results.append(collect_gnews_source(session, "MaltaToday",
                                        MALTATODAY_GNEWS, expect_fulltext=False,
                                        seen=seen))
    # Comment pieces can occasionally surface in the news query too;
    # mark this run's MaltaToday links seen before the comment route.
    seen.update(norm_url(a["link"]) for a in results[-1]["articles"])
    results.append(collect_gnews_source(session, "MaltaToday Comment",
                                        MALTATODAY_COMMENT_GNEWS,
                                        expect_fulltext=False,
                                        seen=seen))
    results.append(collect_gnews_source(session, "Independent",
                                        INDEPENDENT_GNEWS, expect_fulltext=False,
                                        seen=seen))

    # Prepend carried articles (older) to each source's new articles.
    # Fresh articles get the next incrementing IDs and are appended to
    # today's store file; carried articles keep the IDs they were
    # issued when first collected and are not re-recorded.
    store_records: list[dict] = []
    for result in results:
        new_articles = result["articles"]
        old_articles = carried.get(result["name"], [])
        old_links = {norm_url(a["link"]) for a in old_articles}
        fresh = [a for a in new_articles
                 if norm_url(a["link"]) not in old_links]
        for art in fresh:
            counter += 1
            art["id"] = counter
            if art.get("ok"):
                status = "fulltext"
            elif art.get("title_only"):
                status = "title-only"
            else:
                status = "failed"
            store_records.append({
                "id": counter,
                "source": result["name"],
                "title": art["title"],
                "link": art["link"],
                "published": art.get("pubDate", ""),
                "status": status,
                "text": art.get("text", "") if status == "fulltext" else "",
            })
        result["articles"] = old_articles + fresh
        result["new_count"] = len(fresh)

    # Append new records to today's store file; persist counter and
    # manifest so the briefing consumer can find records past its
    # watermark without scanning every file.
    store_path = os.path.join(store_dir, now.strftime("%Y-%m-%d") + ".jsonl")
    if store_records:
        with open(store_path, "a", encoding="utf-8") as f:
            for rec in store_records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with open(os.path.join(store_dir, "counter.txt"), "w",
              encoding="utf-8") as f:
        f.write(f"{counter}\n")
    manifest = {
        "max_id": counter,
        "updated_utc": now.strftime("%Y-%m-%d %H:%M UTC"),
        "last_run_new": len(store_records),
        "files": sorted(
            name for name in os.listdir(store_dir)
            if name.endswith(".jsonl")
        ),
    }
    with open(os.path.join(store_dir, "manifest.json"), "w",
              encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"Store: {len(store_records)} new records appended to "
          f"{store_path}; max ID now {counter}")

    doc = render_document(now, results)

    latest_path = os.path.join(out_dir, "latest.md")
    with open(dated_path, "w", encoding="utf-8") as f:
        f.write(doc)
    with open(latest_path, "w", encoding="utf-8") as f:
        f.write(doc)

    # Short per-source summary to stdout.
    for result in results:
        total = len(result["articles"])
        ok = sum(1 for a in result["articles"] if a.get("ok"))
        detail = f"{result['name']}: {ok}/{total} full-text"
        if result.get("skipped_seen"):
            detail += f", {result['skipped_seen']} seen"
        if result.get("skipped_old"):
            detail += f", {result['skipped_old']} old"
        if result["error"] and not total:
            print(f"{result['name']}: FAILED ({result['error']})")
        elif total:
            print(detail
                  + (f" (note: {result['error']})" if result["error"] else ""))
        else:
            print(f"{result['name']}: no articles"
                  + (f" (note: {result['error']})" if result["error"] else ""))
    print(f"Wrote {dated_path} and {latest_path} ({len(doc)} chars)")


if __name__ == "__main__":
    main()
