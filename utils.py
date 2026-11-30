import re
from urllib.parse import urlsplit

# Telegram text may contain multiple URLs. We find candidates first,
# then strictly validate each one (host + path) instead of trusting a regex.
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

# Punctuation that is usually glued to a URL by chat clients.
_TRAILING_CHARS = ".,!?;:'\"»…)]}"

# Hosts that serve regular TikTok pages (video / photo posts).
_TIKTOK_HOSTS = {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}
# Hosts that serve share/short links.
_TIKTOK_SHORT_HOSTS = {"vm.tiktok.com", "vt.tiktok.com"}

# /@username/video/1234567890 or /@username/photo/1234567890
_POST_PATH_RE = re.compile(r"^/@[^/]+/(?:video|photo)/\d+/?$")
# /t/ZTxxxxxxxx (tiktok.com/t/... redirect)
_T_PATH_RE = re.compile(r"^/t/[A-Za-z0-9_-]+/?$")
# /ZSxxxxxxxx (vm/vt.tiktok.com short code)
_SHORT_PATH_RE = re.compile(r"^/[A-Za-z0-9_-]+/?$")


def _clean_url(raw: str) -> str | None:
    """Validate a single URL and return its normalized form, or None."""
    candidate = raw.rstrip(_TRAILING_CHARS)
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None

    if parts.scheme.lower() not in ("http", "https"):
        return None
    # Reject explicit non-standard ports (https://tiktok.com:8080/...).
    try:
        if parts.port not in (None, 80, 443):
            return None
    except ValueError:
        return None

    host = (parts.hostname or "").lower()
    path = parts.path or "/"

    if host in _TIKTOK_SHORT_HOSTS:
        if not _SHORT_PATH_RE.match(path):
            return None
    elif host in _TIKTOK_HOSTS:
        if not (_POST_PATH_RE.match(path) or _T_PATH_RE.match(path)):
            return None
    else:
        return None

    # Always use https and drop query/fragment (tracking params, share ids),
    # so the same video is not downloaded twice.
    return f"https://{host}{path}"


def extract_tiktok_url(text: str) -> str | None:
    """Return the first valid TikTok video/post URL found in the text."""
    if not text:
        return None
    for match in _URL_RE.finditer(text):
        url = _clean_url(match.group(0))
        if url:
            return url
    return None
