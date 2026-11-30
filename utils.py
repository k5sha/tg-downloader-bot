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

# instagram.com/reel/<code>, /p/<code>, /tv/<code>, optionally prefixed
# with the author username (instagram.com/<user>/reel/<code>).
_INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
_IG_POST_PATH_RE = re.compile(
    r"^/(?:[^/]+/)?(?P<kind>reel|reels|p|tv)/(?P<code>[A-Za-z0-9_-]+)/?$"
)


def _clean_url(raw: str) -> tuple[str, str] | None:
    """Validate a single URL and return (platform, normalized_url), or None."""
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

    # Query/fragment is always dropped (tracking params, share ids), so the
    # same post is not downloaded twice.
    if host in _TIKTOK_SHORT_HOSTS:
        if not _SHORT_PATH_RE.match(path):
            return None
        return "tiktok", f"https://{host}{path}"

    if host in _TIKTOK_HOSTS:
        if not (_POST_PATH_RE.match(path) or _T_PATH_RE.match(path)):
            return None
        return "tiktok", f"https://{host}{path}"

    if host in _INSTAGRAM_HOSTS:
        match = _IG_POST_PATH_RE.match(path)
        if not match:
            return None
        kind = match.group("kind")
        if kind == "reels":
            kind = "reel"
        return "instagram", f"https://www.instagram.com/{kind}/{match.group('code')}/"

    return None


def extract_media_url(text: str) -> tuple[str, str] | None:
    """Return (platform, url) for the first supported post found in the text."""
    if not text:
        return None
    for match in _URL_RE.finditer(text):
        parsed = _clean_url(match.group(0))
        if parsed:
            return parsed
    return None
