from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

TITLE_FINGERPRINT_HEX_LENGTH = 16
_WHITESPACE_RE = re.compile(r"\s+")

TRACKING_QUERY_PREFIXES = ("utm_",)
TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
    "spm",
    "from",
    "source",
}

PLACEHOLDER_HOSTS = {
    "example.com",
    "example.org",
    "example.net",
    "localhost",
    "127.0.0.1",
}


def normalize_url(url: str, *, allow_localhost: bool = False) -> str | None:
    """Normalize a URL to canonical form or return None if invalid/non-reachable."""
    if not url or not url.strip():
        return None
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None

    host = (parsed.hostname or "").lower()
    if not host:
        return None
    if not allow_localhost and host in PLACEHOLDER_HOSTS:
        return None

    port = parsed.port
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if (port is None or default_port) else f"{host}:{port}"

    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_KEYS
        and not any(k.lower().startswith(prefix) for prefix in TRACKING_QUERY_PREFIXES)
    ]
    filtered_params.sort()
    query = urlencode(filtered_params, doseq=True)

    return urlunparse((scheme, netloc, path, "", query, ""))


def normalize_title(title: str) -> str:
    """Normalize a title via NFKC, case-folding, and punctuation/whitespace collapsing."""
    if not title:
        return ""
    folded = unicodedata.normalize("NFKC", title).casefold()
    cleaned_chars = [ch if ch.isalnum() else " " for ch in folded]
    return _WHITESPACE_RE.sub(" ", "".join(cleaned_chars)).strip()


def title_fingerprint(title: str) -> str:
    """Compute a deterministic hash prefix for exact normalized title identity matching."""
    normalized = normalize_title(title)
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:TITLE_FINGERPRINT_HEX_LENGTH]
