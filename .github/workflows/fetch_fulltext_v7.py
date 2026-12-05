"""v7 DIAGNOSTIC (not production): can a GitHub-hosted runner fetch
MaltaToday / Independent article pages if the client stops looking like
a Python script?

Background (verified from repo/daily_brew.log and ~/memory/2026-12-0*.md):
- 2026-11-03..06 the LOCAL scraper fetched MaltaToday (20 news + 10
  comment articles/day) and Independent (20 newsfeed entries/day) with the
  SAME client profile production uses now: Python `requests`, one Chrome
  User-Agent header, HTTP/1.1, no cookies, no pacing.
- 2026-11-07, same day for both sites, first failures: MaltaToday
  /comment -> genuine site-side HTTP 403 (the request REACHED Cloudflare),
  /news/national -> "Response ended prematurely"; Independent newsfeed ->
  HTTP 403. First egress-proxy error only on 11-08. So the block switched
  on server-side (Cloudflare) on 11-07 with zero client-side change.
- Runner test runs v1-v6 (2026-12-02..03) never once got MaltaToday or
  Independent full text: sitemap, section pages and decoded article pages
  all HTTP 403 (~6 KB body, ~58 visible chars = Cloudflare hard block
  page, NOT a JS challenge). Jina Reader instead gets the
  "Just a moment..." challenge page. The daily_brew_auto GitHub Action
  still "gets MaltaToday" every day -- but only TITLES via Google News
  RSS (verified 2026-12-03: MaltaToday-only items carry ~66-89 word
  summaries = title + Google News blurb, vs ~109-170 for full-text
  items). No record exists of the runner EVER fetching MaltaToday /
  Independent full text -- the "it worked from GitHub before" memory is
  the Nov 3-6 LOCAL success plus the daily titles.
- What Cloudflare most likely scores (evidence in the report that
  accompanies this file): TLS/JA3 fingerprint + HTTP version (our
  "Chrome 126" speaks HTTP/1.1 and sends no sec-ch-ua -- a real Chrome
  would negotiate HTTP/2), and datacenter IP / ASN reputation (GitHub
  Azure runners). Headers alone are almost certainly NOT the fix:
  UA-only headers worked Nov 3-6 and fail now with nothing changed.

This script separates those hypotheses. For each of 2 articles per
blocked source it tries, in order, and stops at the first success:
  Tier 0 "headers"  -- plain requests + full Chrome header set + cookie
                        warm-up (homepage first) + jittered pacing.
                        If this passes, headers/behaviour were the issue.
  Tier A "tls"       -- curl_cffi impersonating Chrome (real Chrome TLS
                        JA3/JA4 + HTTP/2) with the same headers/cookies.
                        Ladder: chrome131 -> chrome126 -> safari180.
                        If this passes and Tier 0 failed, TLS was the
                        discriminator.
  Tier B "browser"   -- headless Chromium via Playwright (real browser:
                        real TLS, HTTP/2, JS, cookies, behaviour).
                        If only this passes, a real browser is required.
                        If ALL tiers fail, the block is most likely
                        IP/ASN-based and no client-side fix from the
                        runner will work -- the next test is fetching the
                        same URLs from a non-datacenter network (e.g. the
                        user's home broadband).

Success = HTTP 200 AND >2000 chars of visible text AND no Cloudflare
block markers (a ~58-char block page does NOT count).

Writes v7-test-report.md in the current directory and prints a verdict
block to stdout. It does NOT touch fulltext/*.md or any production file.
"""

import argparse
import html as html_lib
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

# --------------------------------------------------------------------------
# Targets and known-good fallback URLs (used only if Google News decode fails)
# --------------------------------------------------------------------------
MALTATODAY_GNEWS = (
    "https://news.google.com/rss/search"
    "?q=site:maltatoday.com.mt/news+when:24h"
)
INDEPENDENT_GNEWS = (
    "https://news.google.com/rss/search"
    "?q=site:independent.com.mt+when:24h"
)
SOURCES = [
    ("MaltaToday", "https://www.maltatoday.com.mt/", MALTATODAY_GNEWS, [
        "https://www.maltatoday.com.mt/news/national/146122/massive_explosion_rattles_the_west_of_malta",
        "https://www.maltatoday.com.mt/news/national/146118/health_minister_reviewing_private_hospital_agreements_following_nao_report",
    ]),
    ("Independent", "https://www.independent.com.mt/", INDEPENDENT_GNEWS, []),
]

ITEMS_PER_SOURCE = 2
FULLTEXT_MIN_CHARS = 2000
MAX_ARTICLE_CHARS = 20000
TIMEOUT = 30

# --------------------------------------------------------------------------
# Browser header sets (Chrome 131 / Chrome 126 on Linux, Safari 18 on macOS)
# --------------------------------------------------------------------------
CHROME_UA_131 = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CHROME_UA_126 = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
SAFARI_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)


def chrome_headers(version: str, ua: str, fetch_site: str = "none") -> dict:
    return {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                  "image/avif,image/webp,image/apng,*/*;q=0.8,"
                  "application/signed-exchange;v=b3;q=0.7",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br, zstd",
        "Sec-CH-UA": f'"Google Chrome";v="{version}", "Chromium";v="{version}", '
                      '"Not-A.Brand";v="24"',
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": '"Linux"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": fetch_site,
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }


SAFARI_HEADERS = {
    "User-Agent": SAFARI_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}

# (curl_cffi impersonation target, UA, headers) -- tried in order.
TLS_LADDER = [
    ("chrome131", CHROME_UA_131, chrome_headers("131", CHROME_UA_131)),
    ("chrome126", CHROME_UA_126, chrome_headers("126", CHROME_UA_126)),
    ("safari180", SAFARI_UA, SAFARI_HEADERS),
]

BLOCK_MARKERS = [
    "just a moment",
    "attention required",
    "you have been blocked",
    "error code: 1020",
    "error code: 1010",
    "verify you are human",
    "please verify you are a human",
    "ddos protection by cloudflare",
    "one more step to access",
]


# --------------------------------------------------------------------------
# Small helpers (copied from production fetch_fulltext.py where noted)
# --------------------------------------------------------------------------
def jitter(fast: bool = False) -> None:
    time.sleep(random.uniform(0.3, 1.0) if fast else random.uniform(2.0, 6.0))


def decode_gnews_link(link: str) -> str | None:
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


def parse_feed_items(xml: str, n: int = 5) -> list[dict]:
    items = []
    for block in re.findall(r"<item>(.*?)</item>", xml, flags=re.S | re.I):
        title_m = re.search(r"<title>(.*?)</title>", block, flags=re.S | re.I)
        link_m = re.search(r"<link>(.*?)</link>", block, flags=re.S | re.I)
        if not link_m or not link_m.group(1).strip():
            continue
        title = title_m.group(1).strip() if title_m else "Untitled"
        title = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", title, flags=re.S)
        items.append({"title": html_lib.unescape(title).strip(),
                      "link": link_m.group(1).strip()})
        if len(items) >= n:
            break
    return items


def extract_visible_text(html_text: str) -> str:
    text = re.sub(r"<head[^>]*>.*?</head>", " ", html_text, flags=re.S | re.I)
    text = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ",
                  text, flags=re.S | re.I)
    text = re.sub(
        r"</(p|div|section|article|h[1-6]|li|tr|blockquote|figcaption)>",
        "\n", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n")]
    return "\n\n".join(ln for ln in lines if ln)


def detect_block(html_text: str, headers) -> list[str]:
    """Cloudflare block/challenge markers present in body or headers."""
    hay = html_text.lower()
    found = [m for m in BLOCK_MARKERS if m in hay]
    try:
        hdrs = {k.lower(): v for k, v in dict(headers or {}).items()}
    except Exception:  # noqa: BLE001
        hdrs = {}
    if hdrs.get("cf-mitigated"):
        found.append(f"cf-mitigated: {hdrs['cf-mitigated']}")
    if "cf-ray" in hdrs:
        found.append("cf-ray present")
    return found


def assess(status, html_text: str, headers, final_url: str) -> dict:
    text = extract_visible_text(html_text) if status == 200 else ""
    if len(text) > MAX_ARTICLE_CHARS:
        text = text[:MAX_ARTICLE_CHARS]
    markers = detect_block(html_text, headers) if html_text else []
    host = urlparse(final_url).netloc
    on_publisher = "google.com" not in host
    ok = (status == 200 and len(text) > FULLTEXT_MIN_CHARS
          and not markers and on_publisher)
    return {"status": status, "final_url": final_url, "visible_chars": len(text),
            "markers": markers, "ok": ok,
            "sample": text[:300].replace("\n", " ") if text else ""}


# --------------------------------------------------------------------------
# Tier 0: plain requests + full browser headers + cookie warm-up + jitter
# --------------------------------------------------------------------------
def tier0_fetch(homepage: str, url: str, fast: bool) -> dict:
    session = requests.Session()
    home_status, home_markers, home_error = None, [], None
    try:
        home = session.get(homepage, headers=chrome_headers("131", CHROME_UA_131),
                           timeout=TIMEOUT)
        home_status = home.status_code
        home_markers = detect_block(home.text, home.headers)
    except Exception as e:  # noqa: BLE001
        # Warm-up failure is data, not a reason to skip the article attempt.
        home_error = f"homepage warm-up failed: {e}"
    jitter(fast)
    headers = chrome_headers("131", CHROME_UA_131, fetch_site="same-origin")
    try:
        resp = session.get(url, headers=headers, timeout=TIMEOUT,
                           allow_redirects=True)
        out = assess(resp.status_code, resp.text, resp.headers, resp.url)
    except Exception as e:  # noqa: BLE001
        return {"tier": "0-headers", "status": None, "visible_chars": 0,
                "markers": [], "ok": False, "error": str(e),
                "home_status": home_status, "home_markers": home_markers,
                "home_error": home_error}
    out.update({"tier": "0-headers", "home_status": home_status,
                "home_markers": home_markers, "home_error": home_error})
    return out


# --------------------------------------------------------------------------
# Tier A: curl_cffi Chrome/Safari TLS impersonation (JA3/JA4 + HTTP/2)
# --------------------------------------------------------------------------
def tierA_fetch(homepage: str, url: str, fast: bool) -> dict:
    try:
        from curl_cffi import requests as crequests
    except ImportError as e:
        return {"tier": "A-tls", "status": None, "visible_chars": 0,
                "markers": [], "ok": False,
                "error": f"curl_cffi not installed: {e}",
                "home_status": None, "home_markers": []}
    last_error = None
    for target, ua, headers in TLS_LADDER:
        try:
            session = crequests.Session(impersonate=target)
            home_status, home_markers, home_error = None, [], None
            try:
                home = session.get(homepage, headers=headers, timeout=TIMEOUT)
                home_status = home.status_code
                home_markers = detect_block(home.text, home.headers)
            except Exception as e:  # noqa: BLE001
                if "impersonat" in type(e).__name__.lower() or \
                        "impersonat" in str(e).lower():
                    last_error = f"impersonate target {target!r} rejected: {e}"
                    continue
                # Warm-up failure is data; still try the article.
                home_error = f"homepage warm-up failed ({target}): {e}"
            jitter(fast)
            h2 = dict(headers)
            h2["Sec-Fetch-Site"] = "same-origin"
            resp = session.get(url, headers=h2, timeout=TIMEOUT)
            out = assess(resp.status_code, resp.text, resp.headers, resp.url)
            out.update({"tier": f"A-tls ({target})",
                        "home_status": home_status,
                        "home_markers": home_markers,
                        "home_error": home_error})
            return out
        except Exception as e:  # noqa: BLE001
            # Unknown impersonation target (curl_cffi version drift) -> next.
            msg = str(e)
            if "impersonat" in type(e).__name__.lower() or \
                    "impersonat" in msg.lower():
                last_error = f"impersonate target {target!r} rejected: {e}"
                continue
            return {"tier": f"A-tls ({target})", "status": None,
                    "visible_chars": 0, "markers": [], "ok": False,
                    "error": str(e), "home_status": None, "home_markers": []}
    return {"tier": "A-tls", "status": None, "visible_chars": 0,
            "markers": [], "ok": False,
            "error": last_error or "all impersonation targets rejected",
            "home_status": None, "home_markers": []}


# --------------------------------------------------------------------------
# Tier B: headless Chromium via Playwright (real browser)
# --------------------------------------------------------------------------
def tierB_fetch(homepage: str, url: str, fast: bool) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        return {"tier": "B-browser", "status": None, "visible_chars": 0,
                "markers": [], "ok": False,
                "error": f"playwright not installed: {e}",
                "home_status": None, "home_markers": []}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox",
                      "--disable-blink-features=AutomationControlled",
                      "--disable-dev-shm-usage"])
            context = browser.new_context(
                user_agent=CHROME_UA_131, locale="en-US",
                viewport={"width": 1366, "height": 768})
            page = context.new_page()
            try:
                from playwright_stealth import stealth_sync  # noqa
                stealth_sync(page)
            except Exception:  # noqa: BLE001
                pass  # stealth is optional; plain headless still tests the point
            try:
                home_resp = page.goto(homepage, wait_until="domcontentloaded",
                                      timeout=TIMEOUT * 1000)
                home_status = home_resp.status if home_resp else None
                page.wait_for_timeout(1500 if fast else 2500)
                home_markers = detect_block(page.content(), {})
            except Exception as e:  # noqa: BLE001
                browser.close()
                return {"tier": "B-browser", "status": None, "visible_chars": 0,
                        "markers": [], "ok": False,
                        "error": f"homepage warm-up failed: {e}",
                        "home_status": None, "home_markers": []}
            try:
                resp = page.goto(url, wait_until="domcontentloaded",
                                 timeout=45_000)
                page.wait_for_timeout(2000 if fast else 3000)
                html_text = page.content()
                status = resp.status if resp else None
                headers = dict(resp.headers) if resp else {}
                out = assess(status, html_text, headers, page.url)
            except Exception as e:  # noqa: BLE001
                browser.close()
                return {"tier": "B-browser", "status": None, "visible_chars": 0,
                        "markers": [], "ok": False, "error": str(e),
                        "home_status": home_status,
                        "home_markers": home_markers}
            browser.close()
            out.update({"tier": "B-browser", "home_status": home_status,
                        "home_markers": home_markers})
            return out
    except Exception as e:  # noqa: BLE001
        return {"tier": "B-browser", "status": None, "visible_chars": 0,
                "markers": [], "ok": False,
                "error": f"browser launch failed: {e}",
                "home_status": None, "home_markers": []}


# --------------------------------------------------------------------------
# Per-article driver
# --------------------------------------------------------------------------
def test_article(source: str, homepage: str, url: str, fast: bool,
                 skip_browser: bool, all_tiers: bool) -> dict:
    attempts = []
    winner = None
    for fetch in (tier0_fetch, tierA_fetch,
                  None if skip_browser else tierB_fetch):
        if fetch is None:
            continue
        att = fetch(homepage, url, fast)
        attempts.append(att)
        if att.get("ok"):
            winner = att["tier"]
            if not all_tiers:
                break
        jitter(fast)
    return {"source": source, "url": url, "attempts": attempts,
            "winner": winner}


def get_article_urls(source: str, feed_url: str, fallback: list[str],
                     fast: bool) -> list[str]:
    urls: list[str] = []
    try:
        resp = requests.get(feed_url, headers={"User-Agent": CHROME_UA_131},
                            timeout=TIMEOUT)
        resp.raise_for_status()
        for item in parse_feed_items(resp.text, n=5):
            decoded = decode_gnews_link(item["link"])
            if decoded and "/news/" in decoded or \
                    (decoded and "independent.com.mt" in decoded):
                urls.append(decoded)
            if len(urls) >= ITEMS_PER_SOURCE:
                break
    except Exception as e:  # noqa: BLE001
        print(f"[{source}] Google News feed failed: {e}")
    if len(urls) < ITEMS_PER_SOURCE:
        for fb in fallback:
            if fb not in urls:
                urls.append(fb)
            if len(urls) >= ITEMS_PER_SOURCE:
                break
    return urls[:ITEMS_PER_SOURCE]


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------
def render_report(now: datetime, results: list[dict]) -> str:
    lines = ["# MaltaToday / Independent fetch test — v7 diagnostic", "",
             f"Run: {now.strftime('%Y-%m-%d %H:%M UTC')} "
             "(GitHub-hosted ubuntu-latest runner)", "",
             "Success = HTTP 200 AND >2000 chars visible text AND no "
             "Cloudflare block markers.", ""]
    for res in results:
        lines.append(f"## {res['source']}")
        lines.append("")
        lines.append(f"- Article: {res['url']}")
        for att in res["attempts"]:
            status = att.get("status")
            lines.append(
                f"- {att['tier']}: HTTP {status}, "
                f"{att.get('visible_chars', 0)} visible chars, "
                f"homepage HTTP {att.get('home_status')}"
                + (f", markers: {', '.join(att['markers'])}"
                   if att.get("markers") else "")
                + (f", error: {att['error']}" if att.get("error") else "")
                + (f", warm-up: {att['home_error']}" if att.get("home_error") else "")
                + (f", sample: \"{att['sample'][:120]}...\""
                   if att.get("sample") else "")
                + f" -> {'SUCCESS' if att.get('ok') else 'no'}")
        lines.append(f"- Verdict: "
                     f"{'WORKS via ' + res['winner'] if res['winner'] else 'ALL TIERS FAILED'}")
        lines.append("")
    winners = [r["winner"] for r in results if r["winner"]]
    lines.append("## Overall verdict")
    lines.append("")
    if winners:
        lines.append(f"At least one tier works: {', '.join(sorted(set(winners)))}.")
        lines.append("That tier is the fix to port into fetch_fulltext.py.")
    else:
        lines.append("ALL TIERS FAILED on every article. The block is most "
                     "likely IP/ASN-based (GitHub Azure runner range) -- no "
                     "client-side change from the runner will fix it. Next "
                     "test: fetch the same URLs from a non-datacenter "
                     "network (e.g. home broadband).")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="v7 diagnostic")
    parser.add_argument("--urls", nargs="*", default=None,
                        help="override article URLs (smoke test)")
    parser.add_argument("--skip-browser", action="store_true",
                        help="skip Tier B (Playwright)")
    parser.add_argument("--all-tiers", action="store_true",
                        help="run every tier even after a success")
    parser.add_argument("--fast", action="store_true",
                        help="shorter jitter (local smoke tests)")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    results: list[dict] = []

    if args.urls:
        for url in args.urls:
            host = urlparse(url).netloc
            home = f"https://{host}/"
            src = "smoke-test"
            results.append(test_article(src, home, url, args.fast,
                                        args.skip_browser, args.all_tiers))
    else:
        for name, homepage, feed_url, fallback in SOURCES:
            urls = get_article_urls(name, feed_url, fallback, args.fast)
            print(f"[{name}] testing {len(urls)} article URL(s)")
            for url in urls:
                results.append(test_article(name, homepage, url, args.fast,
                                            args.skip_browser, args.all_tiers))

    report = render_report(now, results)
    out_path = os.path.join(os.getcwd(), "v7-test-report.md")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(report)

    print("")
    print("=" * 60)
    for res in results:
        print(f"{res['source']}: {res['url'][:80]}")
        for att in res["attempts"]:
            print(f"  {att['tier']}: HTTP {att.get('status')}, "
                  f"{att.get('visible_chars', 0)} chars, "
                  f"markers={att.get('markers') or '-'}, "
                  f"{'SUCCESS' if att.get('ok') else 'no'}")
        print(f"  => {'WORKS via ' + res['winner'] if res['winner'] else 'ALL TIERS FAILED'}")
    print("=" * 60)
    print(f"Wrote {out_path} ({len(report)} chars)")


if __name__ == "__main__":
    main()
