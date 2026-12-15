"""Feed configuration for daily-brew-collect.

Single-function repo: RSS collection only. No API keys, no SMTP --
summarization and email live with the briefing consumer.
"""
import json
import os


class Config:
    # Load feeds from feeds.json (repo root; cwd must be the repo root,
    # with a fallback to this file's directory).
    FEEDS = {}
    _candidates = [
        "feeds.json",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "feeds.json"),
    ]
    for _path in _candidates:
        try:
            with open(_path, "r", encoding="utf-8") as f:
                FEEDS = json.load(f)
            break
        except FileNotFoundError:
            continue
        except Exception as e:
            print(f"Error loading feeds.json: {e}")
            FEEDS = {}
            break
    if not FEEDS:
        print("Warning: feeds.json not found or empty.")
