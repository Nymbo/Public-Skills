#!/usr/bin/env python3
"""Fetch a web page as clean Markdown, raw HTML, or extracted links."""

from __future__ import annotations

import argparse
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from markdownify import markdownify as md


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

Mode = Literal["markdown", "html", "url_scraper"]


class RateLimiter:
    """Best-effort in-process rate limiter for HTTP fetches."""

    def __init__(self, requests_per_minute: int = 25) -> None:
        self.requests_per_minute = requests_per_minute
        self._requests: list[datetime] = []
        self._lock = threading.Lock()

    def acquire(self) -> None:
        now = datetime.now()
        with self._lock:
            self._requests = [req for req in self._requests if now - req < timedelta(minutes=1)]
            if len(self._requests) >= self.requests_per_minute:
                wait_time = 60 - (now - self._requests[0]).total_seconds()
                if wait_time > 0:
                    time.sleep(max(1, wait_time))
            self._requests.append(now)


FETCH_RATE_LIMITER = RateLimiter(requests_per_minute=25)


def http_get(url: str, timeout: int | float = 30) -> requests.Response:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    }
    try:
        FETCH_RATE_LIMITER.acquire()
        response = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True, stream=False)
        response.raise_for_status()
        return response
    except requests.exceptions.Timeout as exc:
        raise requests.exceptions.RequestException("Request timed out. The webpage took too long to respond.") from exc
    except requests.exceptions.ConnectionError as exc:
        raise requests.exceptions.RequestException("Connection error. Please check the URL and your internet connection.") from exc
    except requests.exceptions.HTTPError as exc:
        status = getattr(exc.response, "status_code", None) or getattr(locals().get("response", None), "status_code", None)
        if status == 403:
            raise requests.exceptions.RequestException("Access forbidden. The website may be blocking automated requests.") from exc
        if status == 404:
            raise requests.exceptions.RequestException("Page not found. Please check the URL.") from exc
        if status == 429:
            raise requests.exceptions.RequestException("Rate limited. Please try again in a few minutes.") from exc
        raise requests.exceptions.RequestException(f"HTTP error {status}: {exc}") from exc


def normalize_mode(value: str | None) -> Mode:
    normalized = (value or "markdown").strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in {"html", "html_mode", "raw"}:
        return "html"
    if normalized in {"url_scraper", "urlscraper", "url_mode", "scraper", "links", "link_mode", "urls", "link"}:
        return "url_scraper"
    return "markdown"


def extract_links(soup: BeautifulSoup, base_url: str) -> str:
    links: list[str] = []
    for link in soup.find_all("a", href=True):
        href = str(link.get("href") or "").strip()
        text = link.get_text(strip=True)
        if not href or href in {"#", "javascript:void(0)"} or href.startswith("javascript:"):
            continue
        if href.startswith("http"):
            full_url = href
        elif href.startswith("//"):
            full_url = "https:" + href
        else:
            full_url = urljoin(base_url, href)
        if text:
            links.append(f"- [{text}]({full_url})")
    if not links:
        return "No links found on this page."
    title = soup.find("title")
    title_text = title.get_text(strip=True) if title else "Links from webpage"
    return f"# {title_text}\n\n" + "\n".join(links)


def extract_markdown(soup: BeautifulSoup, strip_selectors: str) -> str:
    for selector in [item.strip() for item in strip_selectors.split(",") if item.strip()]:
        try:
            for element in soup.select(selector):
                element.decompose()
        except Exception:
            continue
    for element in soup.select("script, style, nav, footer, header, aside"):
        element.decompose()
    main = (
        soup.find("main")
        or soup.find("article")
        or soup.find("div", class_=re.compile(r"content|main|post|article", re.I))
        or soup.find("body")
    )
    if not main:
        return "No main content found on the webpage."
    markdown = md(str(main), heading_style="ATX")
    markdown = re.sub(r"\n{3,}", "\n\n", markdown)
    markdown = re.sub(r"\[\s*\]\([^)]*\)", "", markdown)
    markdown = re.sub(r"[ \t]+", " ", markdown).strip()
    title = soup.find("title")
    if title and title.get_text(strip=True):
        markdown = f"# {title.get_text(strip=True)}\n\n{markdown}"
    return markdown or "No content could be extracted."


def truncate_with_notice(text: str, max_chars: int, offset: int, total_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    truncated = text[:max_chars]
    last_paragraph = truncated.rfind("\n\n")
    if last_paragraph > max_chars * 0.7:
        truncated = truncated[:last_paragraph]
        cursor = last_paragraph
    elif "." in truncated[-100:]:
        last_period = truncated.rfind(".")
        if last_period > max_chars * 0.8:
            truncated = truncated[: last_period + 1]
            cursor = last_period + 1
        else:
            cursor = len(truncated)
    else:
        cursor = len(truncated)
    truncated = truncated.rstrip()
    returned = len(truncated)
    next_cursor = offset + cursor
    percent = returned / total_chars * 100 if total_chars else 0
    return (
        f"{truncated}\n\n---\n"
        f"**Content Truncated:** Showing {returned:,} of {total_chars:,} characters ({percent:.1f}%)\n"
        f"**Next cursor:** {next_cursor} (use this value with --offset for continuation)\n"
        "---"
    )


def fetch(url: str, mode: Mode, max_chars: int, offset: int, strip_selectors: str, timeout: int) -> str:
    response = http_get(url, timeout=timeout)
    final_url = str(response.url)
    content_type = response.headers.get("Content-Type", "")
    if "html" not in content_type.lower():
        return f"Unsupported content type for extraction: {content_type or 'unknown'}"
    response.encoding = response.encoding or response.apparent_encoding
    html = response.text
    if mode == "html":
        full = html
    else:
        soup = BeautifulSoup(html, "lxml")
        full = extract_links(soup, final_url) if mode == "url_scraper" else extract_markdown(soup, strip_selectors)
    if offset > 0:
        if offset >= len(full):
            return f"Offset {offset} exceeds content length ({len(full)} characters). Content ends at position {len(full)}."
        result = full[offset:]
    else:
        result = full
    return truncate_with_notice(result, max_chars, offset, len(full))


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch a web page as Markdown, HTML, or links.")
    parser.add_argument("url")
    parser.add_argument("--mode", default="markdown", help="markdown, html, url_scraper, links, raw, or UI-style labels such as 'Markdown Mode'.")
    parser.add_argument("--max-chars", type=int, default=3000)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--strip-selectors", default="")
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("-o", "--output")
    args = parser.parse_args()

    if not args.url.strip():
        print("Please enter a valid URL.", file=sys.stderr)
        sys.exit(1)
    try:
        output = fetch(args.url, normalize_mode(args.mode), args.max_chars, max(0, args.offset), args.strip_selectors, args.timeout)
    except requests.RequestException as exc:
        print(f"An error occurred: {exc}", file=sys.stderr)
        sys.exit(1)
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(output, encoding="utf-8")
        print(f"Results saved to {path}", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()
