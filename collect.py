#!/usr/bin/env python3
"""
Daily Brew RSS collection (single-function repo: daily-brew-collect).

Fetches and cleans RSS articles per feeds.json and writes structured
JSON to data/YYYY-MM-DD.json (Europe/Malta date). The briefing consumer
reads that JSON from this repo and does the Chinese summarization;
no external LLM API is called here.

Trigger: third-party only (workflow_dispatch via token, 2026-12-15
user decision). No GitHub schedule.

Usage: python collect.py   (cwd must be the repo root; config.py reads
feeds.json by relative path)
Output: data/YYYY-MM-DD.json
"""
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import Config
from scraper import fetch_rss_data
from logger_config import logger

MALTA_TZ = ZoneInfo("Europe/Malta")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")


def main() -> str:
    os.makedirs(DATA_DIR, exist_ok=True)
    today = datetime.now(MALTA_TZ).strftime("%Y-%m-%d")

    categories = list(Config.FEEDS.items())
    all_articles: dict[str, list[dict]] = {}
    total = 0

    for category_name, feeds in categories:
        logger.info(f"--- Fetching Category: {category_name} ---")
        if not feeds or feeds == [""]:
            logger.warning(f"No feeds configured for {category_name}")
            all_articles[category_name] = []
            continue
        if "International" in category_name:
            max_items = 50
        elif "Opinions" in category_name:
            max_items = 10
        else:
            max_items = 20
        articles = fetch_rss_data(feeds, max_items=max_items)
        logger.info(f"Found {len(articles)} articles for {category_name}.")
        # 只保留总结需要的字段
        cleaned = [
            {
                "title": a.get("title", ""),
                "source": a.get("source", ""),
                "summary": a.get("summary", ""),
                "link": a.get("link", ""),
                "published_date": a.get("published_date", ""),
            }
            for a in articles
        ]
        all_articles[category_name] = cleaned
        total += len(cleaned)

    payload = {
        "date": today,
        "generated_at": datetime.now(MALTA_TZ).isoformat(),
        "source_repo": "llongs/daily-brew-collect@main",
        "categories": all_articles,
    }
    out_path = os.path.join(DATA_DIR, f"{today}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    logger.info(f"Saved {total} articles to {out_path}")
    print(out_path)
    return out_path


if __name__ == "__main__":
    main()
