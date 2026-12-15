import requests
import feedparser
from bs4 import BeautifulSoup
import re
import json
import dateutil.parser
from config import Config
from datetime import datetime, timedelta, timezone
from time import mktime
from logger_config import logger
import warnings
from bs4 import XMLParsedAsHTMLWarning
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

def resolve_google_news_url(url: str) -> str:
    """
    Decodes Google News RSS article URLs (e.g. news.google.com/rss/articles/...)
    back to the original publisher URL. Returns original URL if decoding fails or not a Google News URL.
    """
    if not url or "news.google.com" not in url:
        return url
        
    try:
        from googlenewsdecoder.decoder import GoogleDecoder
        with GoogleDecoder(timeout=6.0) as dec:
            # Set consent cookie to bypass Google consent interstitial
            dec.client.cookies.set("SOCS", "CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_LyaBg", domain=".google.com")
            res = dec.decode_google_news_url(url)
            if res.get("success") and res.get("decoded_url"):
                return res["decoded_url"]
    except Exception as e:
        logger.debug(f"Failed to decode Google News URL {url}: {e}")
        
    return url

def fetch_rss_data(feeds: list[str], max_items: int = 20):
    """
    Fetches and parses RSS feeds.
    Returns a list of dictionaries containing title, summary, link, and published date
    for articles.
    """
    if not feeds:
        logger.warning("No feeds provided to fetch_rss_data.")
        return []
    
    logger.info(f"Processing {len(feeds)} feeds...")
    
    articles = []
    
    for feed_url in feeds:
        if not feed_url.strip():
            continue

        # Check if it's a website for scraping (Times of Malta / Malta Today)
        # Heuristic: if it contains these domains and doesn't explicitly look like an RSS url (though user might just paste the homepage)
        # The user's request specifically mentions these two sites don't have RSS.
        if ("timesofmalta.com" in feed_url or "maltatoday.com.mt" in feed_url or ("independent.com.mt" in feed_url and "rss" not in feed_url and "newsfeed" not in feed_url)) and "google.com" not in feed_url:
             web_articles = fetch_web_articles(feed_url, max_items=max_items)
             articles.extend(web_articles)
             continue
            
        # Determine strictness based on source.
        # Taiwan / diplomatic sources and Malta Local Opinions use a 2-day
        # window to avoid pushing the same stories repeatedly.
        if "roc-taiwan" in feed_url or "mofa.gov.tw" in feed_url:
            # 2 days for Taiwan / diplomatic sources (was 7 days)
            cutoff_time = datetime.now(timezone.utc) - timedelta(days=2)
            logger.info(f"Fetching (2-day window): {feed_url}")
        elif "opinion" in feed_url or "comment" in feed_url or "debate" in feed_url:
            # 2 days for Opinions (was 7 days / 25h)
            cutoff_time = datetime.now(timezone.utc) - timedelta(days=2)
            logger.info(f"Fetching (2-day window): {feed_url}")
        elif "when:7d" in feed_url:
            # 7 days for remaining extended sources (e.g. Malta DOI government news)
            cutoff_time = datetime.now(timezone.utc) - timedelta(days=7)
            logger.info(f"Fetching (7-day window): {feed_url}")
        else:
            # Strict 24 hours for everything else
            cutoff_time = datetime.now(timezone.utc) - timedelta(hours=24)
            logger.info(f"Fetching (24h window): {feed_url}")

        try:
            # Use requests to fetch with User-Agent to avoid 403 Forbidden on some sites
            headers = {
                'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            }
            response = requests.get(feed_url, headers=headers, timeout=20)
            response.raise_for_status()
            
            feed = feedparser.parse(response.content)
            
            if feed.bozo:
                logger.warning(f"Issue parsing feed {feed_url}: {feed.bozo_exception}")
                # Continue anyway as feedparser often parses despite errors
            
            # Use provided max_items limit per feed, or unlimited if None/High
            # 2026-01-29: Fix for Google News random ordering. 
            # We sort all entries by date (newest first) BEFORE slicing.
            all_entries = feed.entries
            
            def get_entry_date(entry):
                if 'published_parsed' in entry and entry.published_parsed:
                    return mktime(entry.published_parsed)
                elif 'updated_parsed' in entry and entry.updated_parsed:
                    return mktime(entry.updated_parsed)
                return 0
            
            # Sort in place: Newest first
            all_entries.sort(key=get_entry_date, reverse=True)
            
            entries_to_process = all_entries[:max_items] if max_items else all_entries
            
            current_count = len(entries_to_process)
            logger.info(f"Processing {current_count} entries from {feed_url} (Limit: {max_items})")

            for entry in entries_to_process:
                # Handle published time
                published_time = None
                published_date = None
                if 'published_parsed' in entry and entry.published_parsed:
                    published_time = datetime.fromtimestamp(mktime(entry.published_parsed), tz=timezone.utc)
                    published_date = published_time.strftime("%Y-%m-%d")
                elif 'updated_parsed' in entry and entry.updated_parsed:
                    published_time = datetime.fromtimestamp(mktime(entry.updated_parsed), tz=timezone.utc)
                    published_date = published_time.strftime("%Y-%m-%d")
                
                # Filter by time if available
                if published_time:
                    if published_time < cutoff_time:
                        continue
                else:
                    # If no date, skip to ensure freshness.
                    continue

                # Extract fields with safe defaults
                title = entry.get('title', 'No Title')
                link = entry.get('link', '')

                # If link is a Google News tracking redirect, resolve to real publisher URL
                if "news.google.com" in link:
                    real_link = resolve_google_news_url(link)
                    if real_link and "news.google.com" not in real_link:
                        link = real_link

                # Summary can be in 'summary', 'description', or 'content'
                summary = entry.get('summary', '')
                if not summary and 'description' in entry:
                    summary = entry.description

                # Enhance content by trying to fetch the full article
                # but only if link is valid, not a binary file, and not an unresolved Google consent redirect
                if link and not link.endswith(('.pdf', '.jpg', '.png')) and "news.google.com" not in link and "consent.google.com" not in link:
                     full_content, page_date = fetch_full_article_details(link)
                     if full_content and len(full_content) > len(summary):
                         summary = full_content
                     # If the article webpage provides a specific published date, prefer it
                     if page_date:
                         published_date = page_date

                articles.append({
                    'title': title,
                    'summary': summary,
                    'link': link,
                    'published': published_time.isoformat() if published_time else published_date,
                    'published_date': published_date,
                    'source': feed.feed.get('title', feed_url)
                })
                
        except Exception as e:
            logger.error(f"Error fetching {feed_url}: {e}")
            continue

    return articles

def find_main_content(soup):
    """
    Robust heuristic to find the main content container.
    Algorithm:
    1. Find all <p> tags with significant text.
    2. Group them by parent.
    3. Score parents based on text density of their paragraph children.
    4. Return the parent with the highest score.
    """
    # Find all paragraphs with at least some text
    all_paras = soup.find_all('p')
    if not all_paras:
        return None
        
    parent_scores = {}
    
    for p in all_paras:
        text = p.get_text(strip=True)
        text_len = len(text)
        if text_len < 20: # Ignore short snippets
            continue
            
        # Score for this paragraph
        # Base score is length
        score = text_len
        
        # Propagate to parent
        parent = p.parent
        if parent:
            if parent not in parent_scores:
                parent_scores[parent] = 0
            parent_scores[parent] += score
            
            # Propagate to grandparent (common container for wrapped paragraphs)
            grandparent = parent.parent
            if grandparent:
                if grandparent not in parent_scores:
                    parent_scores[grandparent] = 0
                # Give slightly less weight to grandparent to prefer tighter container if valid,
                # but if paragraphs are split, grandparent will accumulate mostly everything.
                parent_scores[grandparent] += score / 2.0
                
    if not parent_scores:
        return None
        
    # Find best candidate
    best_candidate = None
    best_score = 0
    
    for candidate, raw_score in parent_scores.items():
        score = raw_score
        
        # Penalize if it contains too many links (link density)
        all_text = candidate.get_text(strip=True)
        all_text_len = len(all_text)
        
        links = candidate.find_all('a')
        link_text_len = sum(len(a.get_text(strip=True)) for a in links)
        
        if all_text_len > 0:
            link_density = link_text_len / all_text_len
            if link_density > 0.5: # Mostly links
                score *= 0.1 # Heavily penalize
            elif link_density > 0.2:
                score *= 0.5
                
        # Boost based on class/id names
        # Check both class and id
        attributes = str(candidate.get('class', [])) + str(candidate.get('id', ''))
        attributes = attributes.lower()
        
        if 'comment' in attributes or 'footer' in attributes or 'header' in attributes or 'nav' in attributes or 'sidebar' in attributes:
            score *= 0.2 # Likely noise
        elif 'article' in attributes or 'content' in attributes or 'body' in attributes or 'story' in attributes or 'main' in attributes:
            score *= 1.5
            
        # Boost for semantic tag
        if candidate.name == 'article':
            score *= 2.0
        elif candidate.name == 'main':
             score *= 1.5
            
        if score > best_score:
            best_score = score
            best_candidate = candidate
            
    # If the best candidate is 'body' or 'html', it might be too generic.
    # But usually sites wrap content in a div.
    # If best candidate is found, try to climb up one level if it only contains one p tag?
    # No, we accumulated score from multiple p tags.
    
    return best_candidate

def extract_article_date(soup) -> str | None:
    """
    Extracts published date (YYYY-MM-DD) from the article webpage using meta tags, JSON-LD, or HTML5 time tags.
    """
    if not soup:
        return None

    # 1. Meta tags
    meta_names = [
        ("property", "article:published_time"),
        ("name", "article:published_time"),
        ("name", "pubdate"),
        ("name", "publishdate"),
        ("name", "publication_date"),
        ("name", "date"),
        ("property", "og:published_time"),
        ("name", "dc.date.issued"),
        ("name", "dc.date")
    ]
    for attr, val in meta_names:
        tag = soup.find("meta", {attr: re.compile(f"^{val}$", re.IGNORECASE)})
        if tag and tag.get("content"):
            try:
                dt = dateutil.parser.parse(tag["content"])
                return dt.strftime("%Y-%m-%d")
            except Exception:
                pass

    # 2. Schema.org JSON-LD (datePublished / dateCreated)
    for script in soup.find_all("script", type="application/ld+json"):
        if not script.string:
            continue
        try:
            data = json.loads(script.string)
            items = data if isinstance(data, list) else [data]
            for item in items:
                if isinstance(item, dict):
                    date_str = item.get("datePublished") or item.get("dateCreated")
                    if date_str:
                        dt = dateutil.parser.parse(date_str)
                        return dt.strftime("%Y-%m-%d")
        except Exception:
            pass

    # 3. HTML5 <time> tag with datetime attribute
    time_tag = soup.find("time", attrs={"datetime": True})
    if time_tag and time_tag.get("datetime"):
        try:
            dt = dateutil.parser.parse(time_tag["datetime"])
            return dt.strftime("%Y-%m-%d")
        except Exception:
            pass

    # 4. Class-based tags (e.g. span.date, div.date-published)
    date_elem = soup.find(class_=lambda c: c and any(k in str(c).lower() for k in ["date-published", "publish-date", "post-date", "article-date"]))
    if not date_elem:
        date_elem = soup.find("span", class_="date")
    if date_elem:
        text = date_elem.get_text(strip=True)
        try:
            dt = dateutil.parser.parse(text, fuzzy=True)
            return dt.strftime("%Y-%m-%d")
        except Exception:
            pass

    return None

def fetch_full_article_details(url):
    """
    Fetches full article content and published date for supported sites.
    Returns: (text, date_str)
    """
    try:
        headers = {
             'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
             'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
             'Accept-Language': 'en-US,en;q=0.5'
        }
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return None, None
            
        s = BeautifulSoup(resp.content, 'lxml')
        page_date = extract_article_date(s)
        container = None
        
        # --- Malta Today ---
        if "maltatoday.com.mt" in url:
             # Priority 1: Look for the main content container
            container = s.find('div', class_='content')
            
            # Priority 2: Look for full-article divs (might be multiple, e.g. cover vs body)
            if not container:
                full_articles = s.find_all('div', class_='full-article')
                for fa in full_articles:
                    if fa.find('p'):
                        container = fa
                        break
            
            # Priority 3: Fallback
            if not container:
                container = s.find('div', class_='article-body')

        # --- The Malta Independent ---
        elif "independent.com.mt" in url:
            # Inspection showed 'text-container'
            container = s.find('div', class_='text-container')
            if not container:
                container = s.find('div', class_='article-text')
            if not container:
                container = s.find('div', itemprop='articleBody')

        # --- Times of Malta ---
        elif "timesofmalta.com" in url:
            # Heuristics based on common structures
            container = s.find('section', class_='article-body')
            if not container:
                container = s.find('div', class_='article-body')
            if not container:
                container = s.find('div', itemprop='articleBody')

        if not container:
             # Look for schema.org Article Body
             container = s.find(attrs={"itemprop": "articleBody"})
        
        # Generic Fallback: Use Heuristic Scoring
        if not container:
             logger.info(f"Using heuristic content finding for {url}")
             container = find_main_content(s)
            
        text = None
        if container:
            text_blocks = []
            for p in container.find_all(['p', 'div', 'section']):
                if p.name == 'p' or (p.name in ['div', 'section'] and len(p.get_text(strip=True)) > 100):
                    t = p.get_text(strip=True)
                    if len(t) > 30:
                        text_blocks.append(t)
            
            if text_blocks:
                text = " ".join(text_blocks)
            
        return text, page_date
    except Exception as e:
        logger.debug(f"Could not fetch full content for {url}: {e}")
        return None, None

def fetch_full_article_content(url):
    content, _ = fetch_full_article_details(url)
    return content

def fetch_web_articles(url: str, max_items: int = 10) -> list[dict]:
    """
    Scrapes articles from supported websites (Times of Malta, Malta Today, Independent).
    max_items=None means no cap (2026-12-15 user decision).
    """
    if max_items is None:
        max_items = 10 ** 9
    logger.info(f"Scraping web page: {url}")
    articles = []
    
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        }
        response = requests.get(url, headers=headers, timeout=20)
        response.raise_for_status()
        
        soup = BeautifulSoup(response.content, 'lxml')
        
        # --- Times of Malta ---
        if "timesofmalta.com" in url:
            # Times of Malta often uses <a class="wi-Widget-link"> or similar structures.
            # We look for article links. This is a heuristic.
            # Updated: Times of Malta latest structure
            # Looking for main news items.
            
            # Common pattern for listings
            for article in soup.find_all('article', limit=max_items):
                 link_tag = article.find('a', href=True)
                 if not link_tag: continue
                 
                 link = link_tag['href']
                 if not link.startswith('http'):
                     link = 'https://timesofmalta.com' + link
                 
                 title = link_tag.get('title') or link_tag.get_text(strip=True)
                 if not title:
                     # Try finding h1-h6 inside
                     header = article.find(['h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
                     if header:
                         title = header.get_text(strip=True)
                 
                 summary = ""
                 summary_tag = article.find(['p', 'div'], class_=lambda x: x and 'summary' in x)
                 if summary_tag:
                     summary = summary_tag.get_text(strip=True)
                 
                 if title:
                     page_date = None
                     # Attempt to fetch full content and published date
                     if "timesofmalta" in link:
                         full_content, page_date = fetch_full_article_details(link)
                         if full_content and len(full_content) > len(summary):
                             summary = full_content
                         else:
                             # Fallback to original summary if full content fetch failed or was empty
                             logger.debug(f"Using original summary for {link} (Full content fetch failed or shorter)")

                     art_date = page_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                     articles.append({
                         'title': title,
                         'summary': summary,
                         'link': link,
                         'published': page_date or datetime.now(timezone.utc).isoformat(),
                         'published_date': art_date,
                         'source': 'Times of Malta'
                     })

        # --- Malta Today ---
        elif "maltatoday.com.mt" in url:
            # Structure matches: <div class="article list-article open_url news-article">
            items = soup.find_all('div', class_=lambda x: x and 'news-article' in x, limit=max_items)
            
            # Fallback for /comment section or other layouts if no items found
            if not items:
                # Look for all links that contain '/comment/' and have titles
                # This is more robust for different section layouts
                links = soup.find_all('a', href=True)
                seen_links = set()
                
                for link_tag in links:
                    if len(articles) >= max_items: break
                    
                    href = link_tag['href']
                    # Pattern matching for article links
                    if ('/comment/' in href or '/news/' in href) and href.count('/') >= 4: 
                         # Avoid navigation links like /comment/ or /news/
                        
                        full_link = href
                        if not full_link.startswith('http'):
                            full_link = 'https://www.maltatoday.com.mt/' + href.lstrip('/')
                        
                        if full_link in seen_links: continue
                        seen_links.add(full_link)

                        title = link_tag.get_text(strip=True)
                        if not title or len(title) < 10: # Skip short titles
                            # Try validation within child elements
                            child_heading = link_tag.find(['h1', 'h2', 'h3', 'h4'])
                            if child_heading:
                                title = child_heading.get_text(strip=True)
                            else:
                                continue

                        # Try to find summary in parent or next sibling
                        summary = ""
                        # Try finding a standfirst nearby
                        # Often wrapper > a + div.standfirst
                        wrapper = link_tag.find_parent('div')
                        if wrapper:
                            standfirst = wrapper.find('div', class_='standfirst')
                            if standfirst:
                                summary = standfirst.get_text(strip=True)

                        # Attempt to fetch full content and published date
                        full_content, page_date = fetch_full_article_details(full_link)
                        if full_content and len(full_content) > len(summary):
                            summary = full_content
                        else:
                             logger.debug(f"Using original summary for {full_link}")

                        art_date = page_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                        articles.append({
                             'title': title,
                             'summary': summary,
                             'link': full_link,
                             'published': page_date or datetime.now(timezone.utc).isoformat(),
                             'published_date': art_date,
                             'source': 'Malta Today'
                         })
            else:
                for item in items:
                    # Title uses class "homepage-trending-title" or similar
                    title_tag = item.find(['h3', 'h1', 'h2'])
                    link_tag = item.find('a', href=True)
                    
                    if not title_tag or not link_tag:
                        continue
                            
                    link = link_tag['href']
                    if not link.startswith('http'):
                        link = 'https://www.maltatoday.com.mt' + link
                        
                    title = title_tag.get_text(strip=True)
                    
                    # Summary: <div class="standfirst"> <p class="long-standfirst">
                    summary = ""
                    standfirst = item.find('div', class_='standfirst')
                    if standfirst:
                        p_tag = standfirst.find('p', class_='long-standfirst') or standfirst.find('p')
                        if p_tag:
                            summary = p_tag.get_text(strip=True)

                    if title:
                         # Attempt to fetch full content and published date
                         full_content, page_date = fetch_full_article_details(link)
                         if full_content and len(full_content) > len(summary):
                             summary = full_content
                         else:
                             logger.debug(f"Using original summary for {link}")

                         art_date = page_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                         articles.append({
                             'title': title,
                             'summary': summary,
                             'link': link,
                             'published': page_date or datetime.now(timezone.utc).isoformat(),
                             'published_date': art_date,
                             'source': 'Malta Today'
                         })

        # --- Malta Independent ---
        elif "independent.com.mt" in url:
            # Generic scraping for Independent lists
            # Looking for typical story containers
            # They often use <div class="media-body"> or just check for <a> tags with prominent titles
            
            # Find all links that look like articles
            links = soup.find_all('a', href=True)
            count = 0
            
            for link_tag in links:
                if count >= max_items: break
                
                href = link_tag['href']
                # Check if it looks like an article link
                if '/articles/' not in href and '/news/' not in href:
                    continue
                    
                full_link = href
                if not full_link.startswith('http'):
                    full_link = 'https://www.independent.com.mt/' + href.lstrip('/')
                
                title = link_tag.get_text(strip=True)
                # Skip if title is too short or generic
                if not title or len(title) < 10:
                    continue
                
                # Deduplicate based on link or title if already in list
                if any(start_article['link'] == full_link for start_article in articles):
                    continue

                # Try to find a summary nearby (very heuristic)
                summary = ""
                parent = link_tag.find_parent('div')
                if parent:
                    p = parent.find('p')
                    if p:
                        summary = p.get_text(strip=True)
                
                # Attempt to fetch full content and published date
                full_content, page_date = fetch_full_article_details(full_link)
                if full_content and len(full_content) > len(summary):
                    summary = full_content
                else:
                    logger.debug(f"Using original summary for {full_link}")

                art_date = page_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                articles.append({
                    'title': title,
                    'summary': summary,
                    'link': full_link,
                    'published': page_date or datetime.now(timezone.utc).isoformat(),
                    'published_date': art_date,
                    'source': 'The Malta Independent'
                })
                count += 1

    except Exception as e:
        logger.error(f"Error scraping {url}: {e}")
        
    logger.info(f"Found {len(articles)} articles via scraping from {url}")
    return articles

