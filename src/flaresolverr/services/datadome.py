"""Passive DataDome response-page detection.

This module is intentionally not a ChallengeService. It only classifies HTML
already returned by the browser so opt-in requests can distinguish challenge
pages from application responses without entering the resolver loop.
"""

from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

MAX_HTML_PARSE_CHARS = 64 * 1024
_CAPTCHA_DELIVERY_HOST = "captcha-delivery.com"
_RESPONSE_PAGE_VALUES = {"captcha", "hard-block"}
_HTML_CONTENT_TYPES = {"application/xhtml+xml", "text/html"}


def _normalized_hostname(value: str | None) -> str:
    if not value:
        return ""
    candidate = value.strip()
    if not candidate:
        return ""
    if "://" not in candidate and not candidate.startswith("//"):
        candidate = f"//{candidate}"
    hostname = urlsplit(candidate).hostname or ""
    hostname = hostname.lower().rstrip(".")
    return hostname.removeprefix("www.")


def _title_hostname(value: str | None) -> str:
    title = (value or "").strip().lower().rstrip(".")
    return title.removeprefix("www.")


def _is_captcha_delivery_url(value: str | None) -> bool:
    if not value:
        return False
    candidate = value.strip()
    if not candidate:
        return False
    parsed = urlsplit(candidate)
    if parsed.scheme and parsed.scheme not in {"http", "https"}:
        return False
    if not parsed.hostname:
        return False
    hostname = parsed.hostname.lower().rstrip(".")
    return hostname == _CAPTCHA_DELIVERY_HOST or hostname.endswith(f".{_CAPTCHA_DELIVERY_HOST}")


class _DataDomePageParser(HTMLParser):
    """Inert parser for DataDome response-page and interstitial markers."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.has_html_structure = False
        self.response_page = False
        self.captcha_delivery_target = False
        self.has_cmsg = False
        self.has_animation_evidence = False
        self.title = ""
        self._in_title = False
        self._in_style = False
        self._style_text: list[str] = []

    def handle_decl(self, decl: str) -> None:
        if decl.lower().startswith("doctype html"):
            self.has_html_structure = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = {name.lower(): value for name, value in attrs}
        if tag == "html":
            self.has_html_structure = True
        if tag == "body":
            self.has_html_structure = True
        if tag == "title":
            self._in_title = True
            self.has_html_structure = True
        elif tag == "style":
            self._in_style = True

        if tag in {"html", "body"}:
            response_page = attrs_dict.get("data-dd-response-page")
            if response_page is not None and response_page.strip().lower() in _RESPONSE_PAGE_VALUES:
                self.response_page = True

        if tag == "iframe" and _is_captcha_delivery_url(attrs_dict.get("src")):
            self.captcha_delivery_target = True
        if tag == "form" and _is_captcha_delivery_url(attrs_dict.get("action")):
            self.captcha_delivery_target = True

        style = attrs_dict.get("style")
        if style and "animation" in style.lower():
            self.has_animation_evidence = True
        if attrs_dict.get("id") == "cmsg":
            self.has_cmsg = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "style":
            self._in_style = False
            style_text = "".join(self._style_text).lower()
            if "@keyframes" in style_text or "animation" in style_text:
                self.has_animation_evidence = True

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._in_style:
            self._style_text.append(data)

    def close(self) -> None:
        super().close()
        if self._in_style:
            style_text = "".join(self._style_text).lower()
            if "@keyframes" in style_text or "animation" in style_text:
                self.has_animation_evidence = True


def looks_like_datadome_response(
    body: Any,
    *,
    content_type: str | None = None,
    request_url: str | None = None,
    final_url: str | None = None,
) -> bool:
    """Return True for a bounded, explicit DataDome response-page marker."""
    if not isinstance(body, str) or not body:
        return False

    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type and media_type not in _HTML_CONTENT_TYPES:
        return False

    parser = _DataDomePageParser()
    try:
        parser.feed(body[:MAX_HTML_PARSE_CHARS])
        parser.close()
    except Exception:  # noqa: BLE001
        return False

    if not media_type and not parser.has_html_structure:
        return False
    if parser.response_page or parser.captcha_delivery_target:
        return True
    if not (parser.has_cmsg and parser.has_animation_evidence):
        return False

    title_host = _title_hostname(parser.title)
    if not title_host:
        return False
    known_hosts = {
        _normalized_hostname(request_url),
        _normalized_hostname(final_url),
    }
    known_hosts.discard("")
    return title_host in known_hosts
