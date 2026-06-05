#!/usr/bin/env python3
"""Search the web with ddgs and print readable, Markdown, or JSON results."""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

try:
    from ddgs import DDGS
except ImportError as exc:
    print(f"Error: Missing required dependency: {exc}", file=sys.stderr)
    print("Install with: pip install ddgs", file=sys.stderr)
    sys.exit(1)


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


SAFESEARCH = "off"
VALID_TYPES = ("text", "news", "images", "videos", "books")
BACKENDS = {
    "text": ["duckduckgo", "bing", "brave", "yahoo", "wikipedia"],
    "news": ["duckduckgo", "bing", "yahoo"],
    "images": ["duckduckgo"],
    "videos": ["duckduckgo"],
    "books": ["annasarchive"],
}
AUTO_BACKENDS = {
    "text": ["duckduckgo", "bing", "brave", "yahoo"],
    "news": ["duckduckgo", "bing", "yahoo"],
    "images": ["duckduckgo"],
    "videos": ["duckduckgo"],
    "books": ["annasarchive"],
}


class RateLimiter:
    """Best-effort in-process rate limiter for HTTP-heavy searches."""

    def __init__(self, requests_per_minute: int = 20) -> None:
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


SEARCH_RATE_LIMITER = RateLimiter(requests_per_minute=20)


def now_label() -> str:
    value = datetime.now().astimezone().strftime("%A, %B %d, %Y %I:%M %p %Z").strip()
    return value or datetime.now().astimezone().isoformat()


def resolve_backend(search_type: str, backend_choice: str) -> str:
    stype = search_type if search_type in BACKENDS else "text"
    allowed = BACKENDS[stype]
    choice = (backend_choice or "auto").strip().lower()
    if choice == "auto":
        return ",".join(AUTO_BACKENDS[stype])
    if stype == "books":
        return "annasarchive"
    return choice if choice in allowed else allowed[0]


def backend_order(search_type: str, backend_choice: str) -> list[str]:
    stype = search_type if search_type in BACKENDS else "text"
    choice = (backend_choice or "auto").strip().lower()
    if choice == "auto":
        return AUTO_BACKENDS[stype]
    return [resolve_backend(stype, choice)]


def resolve_timelimit(value: str | None, search_type: str) -> str | None:
    normalized = (value or "any").strip().lower()
    mapping = {
        "day": "d",
        "week": "w",
        "month": "m",
        "year": "y",
        "d": "d",
        "w": "w",
        "m": "m",
        "y": "y",
    }
    code = mapping.get(normalized)
    if code == "y" and search_type in {"news", "videos"}:
        return "m"
    return code


def extract_date_from_snippet(snippet: str) -> str:
    if not snippet:
        return ""
    patterns = [
        r"\b(\d{4}[-/]\d{1,2}[-/]\d{1,2})\b",
        r"\b([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b",
        r"\b(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b",
        r"\b(\d+\s+(?:day|week|month|year)s?\s+ago)\b",
        r"(?:Published|Updated|Posted):\s*([^,\n]+?)(?:[,\n]|$)",
    ]
    for pattern in patterns:
        matches = re.findall(pattern, snippet, re.IGNORECASE)
        if matches:
            return str(matches[0]).strip()
    return ""


def unique_key(item: dict[str, Any], search_type: str) -> str:
    if search_type == "text":
        return str(item.get("href") or item.get("url") or item.get("title") or "")
    if search_type == "news":
        return str(item.get("url") or item.get("href") or item.get("title") or "")
    if search_type == "images":
        return str(item.get("image") or item.get("url") or item.get("title") or "")
    if search_type == "videos":
        return str(item.get("embed_url") or item.get("url") or item.get("content") or item.get("title") or "")
    return str(item.get("url") or item.get("href") or item.get("title") or "")


def call_ddgs(ddgs: DDGS, search_type: str, query: str, max_results: int, timelimit: str | None, backend: str) -> list[dict[str, Any]]:
    SEARCH_RATE_LIMITER.acquire()
    if search_type == "books":
        return list(ddgs.books(query, max_results=max_results, backend="annasarchive"))

    kwargs: dict[str, Any] = {
        "max_results": max_results,
        "safesearch": SAFESEARCH,
        "backend": backend,
    }
    if search_type in {"text", "news", "videos"}:
        kwargs["timelimit"] = timelimit

    if search_type == "text":
        return list(ddgs.text(query, **kwargs))
    if search_type == "news":
        return list(ddgs.news(query, **kwargs))
    if search_type == "images":
        return list(ddgs.images(query, **kwargs))
    return list(ddgs.videos(query, **kwargs))


def normalize_search_error(exc: Exception) -> str:
    msg = str(exc)
    lowered = msg.lower()
    if "blocked" in lowered or "rate" in lowered:
        return "Search temporarily blocked due to rate limiting. Please try again in a few minutes."
    if "timeout" in lowered:
        return "Search timed out. Please try again with a simpler query."
    if "network" in lowered or "connection" in lowered:
        return "Network connection error. Please check your internet connection and try again."
    return f"Search failed: {msg[:200]}"


def collect_results(query: str, search_type: str, total_needed: int, timelimit: str | None, backend_choice: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    explicit_backend = (backend_choice or "auto").strip().lower() != "auto"

    with DDGS() as ddgs:
        for backend in backend_order(search_type, backend_choice):
            if backend not in BACKENDS[search_type]:
                continue
            try:
                items = call_ddgs(ddgs, search_type, query, total_needed + 10, timelimit, backend)
            except Exception as exc:
                lowered = str(exc).lower()
                if "no results" in lowered or "not found" in lowered:
                    items = []
                elif explicit_backend:
                    raise RuntimeError(f"{search_type} search failed with backend {backend}: {normalize_search_error(exc)}") from exc
                else:
                    continue
            for item in items:
                marker = unique_key(item, search_type)
                if marker and marker not in seen:
                    seen.add(marker)
                    results.append(item)
            if len(results) >= total_needed:
                break
    return results


def search(query: str, search_type: str, max_results: int, page: int, offset: int, timelimit: str | None, backend_choice: str) -> dict[str, Any]:
    original_type = search_type if search_type in VALID_TYPES else "text"
    search_type = original_type
    calculated_page = (offset // max_results) + 1 if offset > 0 else page
    actual_offset = offset if offset > 0 else (page - 1) * max_results
    total_needed = actual_offset + max_results
    used_fallback = False

    raw = collect_results(query, search_type, total_needed, timelimit, backend_choice)
    if not raw and search_type == "news":
        try:
            raw = collect_results(query, "text", total_needed, timelimit, backend_choice)
            if raw:
                used_fallback = True
                search_type = "text"
        except Exception:
            pass

    paginated = raw[actual_offset : actual_offset + max_results]
    return {
        "query": query,
        "original_type": original_type,
        "type": search_type,
        "used_fallback": used_fallback,
        "page": calculated_page,
        "offset": actual_offset,
        "max_results": max_results,
        "start_num": actual_offset + 1,
        "end_num": actual_offset + len(paginated),
        "next_offset": actual_offset + len(paginated),
        "total_available": len(raw),
        "results": paginated,
    }


def result_url(item: dict[str, Any]) -> str:
    return str(item.get("href") or item.get("url") or item.get("image") or item.get("embed_url") or item.get("content") or "")


def format_item_text(item: dict[str, Any], search_type: str, index: int) -> list[str]:
    lines: list[str] = []
    if search_type == "text":
        title = str(item.get("title", "")).strip()
        url = str(item.get("href", "")).strip()
        body = str(item.get("body", "")).strip()
        date = extract_date_from_snippet(body)
        lines.append(f"{index}. {title}")
        if url:
            lines.append(f"   URL: {url}")
        if body:
            lines.append(f"   Summary: {body}")
        if date:
            lines.append(f"   Date: {date}")
    elif search_type == "news":
        title = str(item.get("title", "")).strip()
        url = str(item.get("url", "")).strip()
        body = str(item.get("body", "")).strip()
        date = str(item.get("date", "")).strip()
        source = str(item.get("source", "")).strip()
        lines.append(f"{index}. {title}")
        if url:
            lines.append(f"   URL: {url}")
        if source:
            lines.append(f"   Source: {source}")
        if date:
            lines.append(f"   Date: {date}")
        if body:
            lines.append(f"   Summary: {body}")
    elif search_type == "images":
        title = str(item.get("title", "")).strip()
        image = str(item.get("image", "")).strip()
        source_url = str(item.get("url", "")).strip()
        source = str(item.get("source", "")).strip()
        width = item.get("width", "")
        height = item.get("height", "")
        lines.append(f"{index}. {title}")
        if image:
            lines.append(f"   Image: {image}")
        if source_url:
            lines.append(f"   Source: {source_url}")
        if source:
            lines.append(f"   Publisher: {source}")
        if width and height:
            lines.append(f"   Dimensions: {width}x{height}")
    elif search_type == "videos":
        title = str(item.get("title", "")).strip()
        description = str(item.get("description", "")).strip()
        duration = str(item.get("duration", "")).strip()
        published = str(item.get("published", "")).strip()
        uploader = str(item.get("uploader", "")).strip()
        embed_url = str(item.get("embed_url", "")).strip()
        lines.append(f"{index}. {title}")
        if embed_url:
            lines.append(f"   Video: {embed_url}")
        if uploader:
            lines.append(f"   Uploader: {uploader}")
        if duration:
            lines.append(f"   Duration: {duration}")
        if published:
            lines.append(f"   Published: {published}")
        if description:
            lines.append(f"   Description: {description}")
    else:
        title = str(item.get("title", "")).strip()
        url = str(item.get("url", "")).strip()
        body = str(item.get("body", "")).strip()
        lines.append(f"{index}. {title}")
        if url:
            lines.append(f"   URL: {url}")
        if body:
            lines.append(f"   Description: {body}")
    return lines


def format_item_markdown(item: dict[str, Any], search_type: str, index: int) -> list[str]:
    text_lines = format_item_text(item, search_type, index)
    if not text_lines:
        return []
    lines = [f"## {text_lines[0]}"]
    for line in text_lines[1:]:
        stripped = line.strip()
        if ": " in stripped:
            key, value = stripped.split(": ", 1)
            lines.append(f"**{key}:** {value}")
        else:
            lines.append(stripped)
    return lines


def format_results(payload: dict[str, Any], output_format: str) -> str:
    if output_format == "json":
        return json.dumps({"current_date": datetime.now().astimezone().isoformat(), **payload}, indent=2, ensure_ascii=False)

    results = payload["results"]
    query = payload["query"]
    original_type = payload["original_type"]
    search_type = payload["type"]
    used_fallback = payload["used_fallback"]
    page = payload["page"]
    offset = payload["offset"]
    start_num = payload["start_num"]
    end_num = payload["end_num"]
    total_available = payload["total_available"]
    next_offset = payload["next_offset"]

    if not results:
        if total_available and offset >= total_available:
            return f"Offset {offset} exceeds available results ({total_available} total). Try offset=0 to start from beginning."
        fallback_note = " (also tried 'text' search as fallback)" if original_type == "news" and used_fallback else ""
        return f"No {original_type} results found for query: {query}{fallback_note}"

    label = original_type.title()
    if used_fallback:
        label += " -> Text (Smart Fallback)"
    pagination_info = f"Page {page}"
    if offset > 0:
        pagination_info = f"Offset {offset} (approx {pagination_info})"

    lines = [f"Current Date: {now_label()}", f"{label} search results for: {query}"]
    if used_fallback:
        lines.append("Note: News search returned no results, automatically searched general web content instead.")
    lines.append(f"{pagination_info} (results {start_num}-{end_num} of ~{total_available}+ available)")
    lines.append("")

    for index, item in enumerate(results, start_num):
        lines.extend(format_item_markdown(item, search_type, index) if output_format == "markdown" else format_item_text(item, search_type, index))
        lines.append("")

    if total_available > end_num:
        lines.append("More results available:")
        lines.append(f"   Next page: page={page + 1}")
        lines.append(f"   Next offset: offset={next_offset}")
        lines.append(f"   Use offset={next_offset} to continue exactly from result {next_offset + 1}")
    return "\n".join(lines).rstrip()


def main() -> None:
    parser = argparse.ArgumentParser(description="Search the web using ddgs.")
    parser.add_argument("query")
    parser.add_argument("-t", "--type", choices=VALID_TYPES, default="text")
    parser.add_argument("-n", "--max-results", type=int, default=5)
    parser.add_argument("--page", type=int, default=1, help="1-based result page. Ignored when --offset is greater than 0.")
    parser.add_argument("--offset", type=int, default=0, help="Precise result offset for continuation.")
    parser.add_argument("--date-filter", "--time-range", dest="date_filter", default="any", choices=["any", "day", "week", "month", "year", "d", "w", "m", "y"])
    parser.add_argument("--backend", default="auto", help="Backend name or auto. Invalid explicit backends fall back to the first valid backend for the search type.")
    parser.add_argument("-f", "--format", choices=["text", "markdown", "json"], default="text")
    parser.add_argument("-o", "--output")
    args = parser.parse_args()

    if not args.query.strip():
        print("No search query provided. Please enter a search term.", file=sys.stderr)
        sys.exit(1)

    max_results = max(1, min(20, args.max_results))
    page = max(1, args.page)
    offset = max(0, args.offset)
    timelimit = resolve_timelimit(args.date_filter, args.type)
    try:
        payload = search(args.query, args.type, max_results, page, offset, timelimit, args.backend)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    output = format_results(payload, args.format)
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(output, encoding="utf-8")
        print(f"Results saved to {path}", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()
