#!/usr/bin/env python3
"""Minimal internet search for the researcher agent (stdlib only).

Usage:
    python3 tools/websearch.py "запрос" [--count 8] [--json]

Fetches the public DuckDuckGo HTML results page (no API key) and prints the
top results. The researcher then opens useful pages with the built-in
`webfetch` tool.
"""
from __future__ import annotations

import argparse
import html
import http.cookiejar
import json
import re
import sys
import time
import urllib.parse
import urllib.request

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

HEADERS = {
    "User-Agent": UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "identity",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Linux"',
    "Referer": "https://duckduckgo.com/",
}

RESULT_RE = re.compile(
    r'<div class="result results_links[^"]*web-result[^"]*">(.*?)<div class="clear">',
    re.S,
)
TITLE_RE = re.compile(
    r'(<a\b[^>]*\bclass="result__a"[^>]*>)(.*?)</a>', re.S
)
SNIPPET_RE = re.compile(
    r'<a\b[^>]*\bclass="result__snippet"[^>]*>(.*?)</a>', re.S
)
HREF_RE = re.compile(r'href="([^"]+)"')
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")


def _clean(fragment: str) -> str:
    text = html.unescape(TAG_RE.sub("", fragment))
    return SPACE_RE.sub(" ", text).strip()


def _unwrap(href: str) -> str:
    href = html.unescape(href)
    if href.startswith("//"):
        href = "https:" + href
    parsed = urllib.parse.urlparse(href)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = urllib.parse.parse_qs(parsed.query).get("uddg")
        if target:
            return target[0]
    return href


def parse_results(page: str, count: int = 8) -> list[dict]:
    results: list[dict] = []
    seen: set[str] = set()
    for block in RESULT_RE.findall(page):
        title_match = TITLE_RE.search(block)
        if not title_match:
            continue
        href_match = HREF_RE.search(title_match.group(1))
        if not href_match:
            continue
        url = _unwrap(href_match.group(1))
        if not url.startswith(("http://", "https://")):
            continue
        title = _clean(title_match.group(2))
        if not title or url in seen:
            continue
        snippet_match = SNIPPET_RE.search(block)
        snippet = _clean(snippet_match.group(1)) if snippet_match else ""
        seen.add(url)
        results.append(
            {"title": title, "url": url, "snippet": snippet[:400]}
        )
        if len(results) >= count:
            break
    return results


def _fetch(query: str, timeout: float) -> str:
    params = urllib.parse.urlencode({"q": query, "kl": "wt-wt"})
    url = "https://html.duckduckgo.com/html/?" + params
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar)
    )
    request = urllib.request.Request(url, headers=HEADERS)
    with opener.open(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def search(query: str, count: int = 8, timeout: float = 20.0) -> list[dict]:
    last_error = ""
    for attempt in range(2):
        try:
            page = _fetch(query, timeout)
        except Exception as exc:
            last_error = str(exc)
            time.sleep(1.0)
            continue
        lowered = page.lower()
        if "confirm this search" in lowered or "select all squares" in lowered:
            last_error = "поисковик запросил проверку на робота"
            time.sleep(1.5)
            continue
        results = parse_results(page, count=count)
        if results:
            return results
        last_error = "результатов не найдено"
    if last_error:
        raise RuntimeError(last_error)
    return []


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="websearch.py")
    parser.add_argument("query", nargs="+")
    parser.add_argument("--count", type=int, default=8)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    query = " ".join(args.query).strip()
    if not query:
        print("нужен поисковый запрос", file=sys.stderr)
        return 2
    try:
        results = search(query, count=max(1, min(args.count, 15)))
    except Exception as exc:
        print(f"ОШИБКА поиска: {exc}", file=sys.stderr)
        return 1
    if not results:
        print("Ничего не найдено (или поисковик вернул антибот-страницу).")
        return 0
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    for index, item in enumerate(results, 1):
        print(f"{index}. {item['title']}")
        print(f"   {item['url']}")
        if item["snippet"]:
            print(f"   {item['snippet']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
