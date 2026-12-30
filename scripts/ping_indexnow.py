"""Submit all canonical public Mostachar URLs to Bing / IndexNow for instant crawl signaling.

Usage:
    python scripts/ping_indexnow.py
    python scripts/ping_indexnow.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.api.routes.seo_pages import CANONICAL_BASE, INDEXNOW_KEY, get_sitemap_entries  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Ping IndexNow (Bing/Yandex/Seznam) with canonical sitemap URLs.")
    parser.add_argument("--dry-run", action="store_true", help="Print payload without sending HTTP request.")
    args = parser.parse_args()

    urls = [e["loc"] for e in get_sitemap_entries()]
    payload = {
        "host": "mostachar.ma",
        "key": INDEXNOW_KEY,
        "keyLocation": f"{CANONICAL_BASE}/{INDEXNOW_KEY}.txt",
        "urlList": urls,
    }
    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    req = urllib.request.Request(
        "https://api.indexnow.org/indexnow",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "Mostachar-IndexNow/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"IndexNow HTTP {resp.status} — submitted {len(urls)} URLs")
            return 0 if resp.status in (200, 202) else 1
    except urllib.error.HTTPError as exc:
        print(f"IndexNow HTTP ERROR {exc.code}: {exc.read().decode('utf-8', 'replace')}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
