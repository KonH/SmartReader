"""Summarize a single http(s) page on demand.

The model is `[link_summary] model` in config, independent of pipeline stage models.
"""
from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from ._types import ContentCallback
from .config import Config
from .secrets import Secrets
from .summarize.openai import OpenAISummarize
from .types.content import Content

DEFAULT_MODEL = "gpt-6-luna"

_PROMPT = """\
Summarize the following web page using only its most important information.
Use 1-3 short bullets, one sentence each, at most 60 words total.
Start every bullet with "- ". Omit titles, headings, introductions, and minor details.
Reply with ONLY the Markdown bullet list, without code fences."""

_BARE_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)
_MAX_BYTES = 1_000_000
_MAX_TEXT_CHARS = 12_000
_FETCH_TIMEOUT = 20
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "form"}
_BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"}
_HTML_TYPES = {"text/html", "application/xhtml+xml"}


class LinkFetchError(Exception):
    pass


def bare_http_url(text: str) -> str | None:
    """Return the text when it is a single http(s) URL, otherwise None."""
    candidate = text.strip()
    if not _BARE_URL.fullmatch(candidate):
        return None
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return candidate


def configured_model(config: Config) -> str:
    found: list[str] = []

    def on_val(ok: bool, err: str, val: object) -> None:
        if ok and isinstance(val, dict):
            raw = val.get("model")
            if isinstance(raw, str) and raw.strip():
                found.append(raw.strip())

    config.read_value("link_summary", on_val)
    return found[0] if found else DEFAULT_MODEL


def summarize_url(url: str, secrets: Secrets, model: str, callback: ContentCallback) -> None:
    try:
        content = fetch_page(url)
    except LinkFetchError as exc:
        callback(False, str(exc), _empty_content(url))
        return

    impl = OpenAISummarize(secrets, prompt=_PROMPT, model=model or DEFAULT_MODEL)
    init: list[tuple[bool, str]] = []
    impl.initialize(lambda ok, err: init.append((ok, err)))
    if not init or not init[0][0]:
        err = init[0][1] if init else "summarizer failed to start"
        callback(False, err, content)
        return

    def on_done(ok: bool, err: str, updated: Content) -> None:
        if not ok:
            callback(False, err, content)
            return
        if not (updated.summary or "").strip():
            callback(False, "model returned an empty summary", updated)
            return
        callback(True, "", updated)

    impl.summarize(content, on_done)


def fetch_page(url: str) -> Content:
    if bare_http_url(url) is None:
        raise LinkFetchError(f"refusing non-http URL: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    try:
        with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT) as resp:
            final = resp.geturl()
            parsed = urllib.parse.urlparse(final)
            if parsed.scheme not in ("http", "https"):
                raise LinkFetchError(f"refusing non-http URL: {final}")
            raw = resp.read(_MAX_BYTES + 1)
            headers = resp.headers
    except LinkFetchError:
        raise
    except urllib.error.HTTPError as exc:
        raise LinkFetchError(f"HTTP {exc.code} for {url}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LinkFetchError(f"failed to fetch {url}: {exc}") from exc

    if len(raw) > _MAX_BYTES:
        raw = raw[:_MAX_BYTES]
    content_type = headers.get_content_type() if headers is not None else ""
    charset = (headers.get_content_charset() if headers is not None else None) or "utf-8"
    title, text = page_text(raw, content_type, charset)
    if not text:
        raise LinkFetchError("page has no text")
    return Content(
        id=url,
        title=title or url,
        body=text,
        source_id="link",
        source_type="link",
        published_ts=0.0,
        url=url,
    )


def page_text(raw: bytes, content_type: str, charset: str) -> tuple[str, str]:
    if b"\x00" in raw[:1024]:
        raise LinkFetchError(f"unsupported content type: {content_type or 'binary'}")
    if content_type and content_type not in _HTML_TYPES and content_type != "text/plain" and not content_type.startswith("text/"):
        raise LinkFetchError(f"unsupported content type: {content_type}")
    text = raw.decode(charset or "utf-8", errors="replace")
    if content_type == "text/plain":
        collapsed = _collapse(text)
        return "", collapsed[:_MAX_TEXT_CHARS]
    title, body = _extract_html(text)
    return title, body[:_MAX_TEXT_CHARS]


def _extract_html(html: str) -> tuple[str, str]:
    parser = _PageText()
    parser.feed(html)
    parser.close()
    title = _collapse(" ".join(parser.title_parts))
    body = _collapse("".join(parser.parts))
    return title, body


def _collapse(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _empty_content(url: str) -> Content:
    return Content(
        id=url,
        title=url,
        body="",
        source_id="link",
        source_type="link",
        published_ts=0.0,
        url=url,
    )


class _PageText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._in_head = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag == "head":
            self._in_head += 1
        elif tag == "title":
            self._in_title = True
        elif tag in _BLOCK_TAGS and self._visible():
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag == "head" and self._in_head:
            self._in_head -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in _BLOCK_TAGS and self._visible():
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._visible():
            self.parts.append(data)

    def _visible(self) -> bool:
        return self._skip == 0 and self._in_head == 0
