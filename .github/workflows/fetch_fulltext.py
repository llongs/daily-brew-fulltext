"""Production Malta full-text collector for the Daily Brew project.

Runs on a GitHub-hosted runner (see .github/workflows/fulltext-fetch.yml)
at 04:30 UTC, before the 05:00 UTC briefing run. The runner CAN fetch
article pages directly for most Malta outlets; the local cloud host cannot
(its egress proxy refuses the CONNECT tunnel), so do not expect a local
dry-run of the fetching to work -- this script is verified by code review
and by the v2-v6 test runs (Dec 2-3, 2026) it is based on.

Sources (proven by the test runs):
- Full text, via native RSS feeds, 2 newest items each:
  Newsbook, TVM, The Shift, Lovin Malta.
- Full text, via Google News RSS + CBMi decode (googlenewsdecoder):
  Times of Malta article pages fetch fine; only URL discovery was the
  problem (the rssamp proxy feed returns 402). Decoding gives clean
  direct article URLs. -- SUPERSEDED 2026-12-03 (diagnostic v7): the
  Times Google News RSS now returns only the section/listing page
  (4/4 items, all /news/national?cursor=...), no article links at all.
  Times discovery now uses its sitemap index -> sitemap_latest.xml.
- Title-only: MaltaToday and Independent. Their whole domains return
  Cloudflare 403 from the runner (sitemap, section pages and article
  pages all 403; the Jina Reader proxy also hits the Cloudflare
  challenge page). Decoding their Google News links works and gives real
  article URLs, so the document records title + decoded direct URL and
  one fetch attempt (status recorded); full text is not expected.

Output: fulltext/YYYY-MM-DD.md (UTC date) plus fulltext/latest.md, a copy
of the same content -- one merged Markdown document for the later
summarization step. A source failing never fails the whole run: each
source is wrapped in try/except and the failure is recorded in the
document and in the stdout summary.
"""

import html as html_lib
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import requests

UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}

FEED_TIMEOUT = 30
ARTICLE_TIMEOUT = 30
ITEMS_PER_SOURCE = 2
FULLTEXT_MIN_CHARS = 2000
MAX_ARTICLE_CHARS = 20000  # safety valve; real articles run ~4,000-7,500

# Native RSS feeds: direct publisher links, full text fetchable.
NATIVE_FEEDS = {
    "Newsbook": "https://newsbook.com.mt/en/category/news/feed/",
    "TVM": "https://tvmnews.mt/en/ahbarijiet_category/local/feed/",
    "The Shift": "https://theshiftnews.com/feed/",
    "Lovin Malta": "https://lovinmalta.com/feed/",
}

# Times of Malta: sitemap index (Google News RSS only returns the section
# page for this site now -- diagnostic v7, 2026-12-03).
TIMES_SITEMAP_INDEX = "https://timesofmalta.com/sitemap.xml"

# Google News RSS (24h window) for sources without a usable native feed.
MALTATODAY_GNEWS = (
    "https://news.google.com/rss/search"
    "?q=site:maltatoday.com.mt/news+when:24h"
)
INDEPENDENT_GNEWS = (
    "https://news.google.com/rss/search"
    "?q=site:independent.com.mt+when:24h"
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


def parse_feed_items(xml: str, n: int = ITEMS_PER_SOURCE) -> list[dict]:
    """Parse <item> blocks of an RSS 2.0 feed; return title/link/pubDate."""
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
        if len(items) >= n:
            break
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


def collect_native_feed(session: requests.Session, name: str, feed_url: str) -> dict:
    """One native-feed source: feed -> 2 items -> direct article fetch."""
    result = {"name": name, "articles": [], "error": None}
    try:
        resp = session.get(feed_url, headers=UA, timeout=FEED_TIMEOUT)
        resp.raise_for_status()
        items = parse_feed_items(resp.text)
        if not items:
            result["error"] = f"feed returned HTTP {resp.status_code} but no items"
            return result
        for item in items:
            art = fetch_article(session, item["link"])
            result["articles"].append({**item, **art})
    except Exception as e:  # noqa: BLE001
        result["error"] = str(e)
    return result


def collect_times_sitemap(session: requests.Session) -> dict:
    """Times of Malta via its sitemap index -> sitemap_latest.xml.

    The Times Google News RSS only returns the section/listing page now
    (diagnostic v7, 2026-12-03: 4/4 items decoded to
    /news/national?cursor=...), so it cannot discover articles. The
    sitemap index (HTTP 200) lists sitemap_latest.xml; its <loc> entries
    are direct /article/ URLs, newest first by <lastmod>.
    """
    result = {"name": "Times of Malta", "articles": [], "error": None}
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
        for item in arts[:ITEMS_PER_SOURCE]:
            art = fetch_article(session, item["link"])
            result["articles"].append({**item, **art})
        if not result["articles"]:
            result["error"] = "no /article/ URLs in latest sitemap"
    except Exception as e:  # noqa: BLE001
        result["error"] = str(e)
    return result


def collect_gnews_source(session: requests.Session, name: str, feed_url: str,
                         expect_fulltext: bool) -> dict:
    """One Google News source: feed -> decode CBMi -> fetch decoded URL.

    expect_fulltext=False (MaltaToday, Independent): the fetch is
    attempted once and its status recorded, but the article is kept as
    title-only regardless -- those domains 403 the runner.
    """
    result = {"name": name, "articles": [], "error": None}
    try:
        resp = session.get(feed_url, headers=UA, timeout=FEED_TIMEOUT)
        resp.raise_for_status()
        items = parse_feed_items(resp.text, n=5)
        if not items:
            result["error"] = f"feed returned HTTP {resp.status_code} but no items"
            return result
        for item in items:
            decoded = decode_gnews_link(item["link"])
            if decoded and is_listing_page(decoded):
                continue  # section/listing page, not an article; try next
            article = {"title": item["title"], "pubDate": item["pubDate"]}
            if decoded:
                article["link"] = decoded
                article["decoded_from"] = item["link"]
                fetched = fetch_article(session, decoded)
                article.update(fetched)
                if not expect_fulltext:
                    # Title-only by design; keep the fetch status for the record.
                    article["ok"] = False
                    article["title_only"] = True
                    article["text"] = ""
            else:
                if expect_fulltext:
                    continue  # decode failed: no article to fetch; try next
                article["link"] = item["link"]
                article["status"] = None
                article["final_url"] = item["link"]
                article["text"] = ""
                article["ok"] = False
                article["title_only"] = True
                article["error"] = "CBMi decode failed"
            result["articles"].append(article)
            if len(result["articles"]) >= ITEMS_PER_SOURCE:
                break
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
        "runner (MaltaToday and Independent return Cloudflare 403); the "
        "title and direct link are recorded instead."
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
    results: list[dict] = []

    for name, feed_url in NATIVE_FEEDS.items():
        results.append(collect_native_feed(session, name, feed_url))

    results.append(collect_times_sitemap(session))
    results.append(collect_gnews_source(session, "MaltaToday",
                                        MALTATODAY_GNEWS, expect_fulltext=False))
    results.append(collect_gnews_source(session, "Independent",
                                        INDEPENDENT_GNEWS, expect_fulltext=False))

    doc = render_document(now, results)

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    out_dir = os.path.join(repo_root, "fulltext")
    os.makedirs(out_dir, exist_ok=True)
    dated_path = os.path.join(out_dir, now.strftime("%Y-%m-%d") + ".md")
    latest_path = os.path.join(out_dir, "latest.md")
    with open(dated_path, "w", encoding="utf-8") as f:
        f.write(doc)
    with open(latest_path, "w", encoding="utf-8") as f:
        f.write(doc)

    # Short per-source summary to stdout.
    for result in results:
        total = len(result["articles"])
        ok = sum(1 for a in result["articles"] if a.get("ok"))
        if result["error"] and not total:
            print(f"{result['name']}: FAILED ({result['error']})")
        elif total:
            print(f"{result['name']}: {ok}/{total} full-text"
                  + (f" (note: {result['error']})" if result["error"] else ""))
        else:
            print(f"{result['name']}: no articles")
    print(f"Wrote {dated_path} and {latest_path} ({len(doc)} chars)")


if __name__ == "__main__":
    main()
