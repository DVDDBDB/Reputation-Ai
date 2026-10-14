"""Pure helpers for identifying business handles.

Everything here is deterministic and side-effect free so it can be unit
tested without network access:

* URL normalisers for Instagram / Facebook / LinkedIn / Google Business /
  websites (reject posts, share links, groups, directories, etc.)
* Phone normalisation + comparison
* Name / handle / city similarity scoring
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

# ---------------------------------------------------------------------------
# Text similarity
# ---------------------------------------------------------------------------

LEGAL_STOPWORDS = {
    "the", "and", "of", "pvt", "private", "ltd", "limited", "llp", "inc",
    "co", "company", "corp", "corporation", "india", "official", "&",
}


def tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower())]


def name_tokens(name: str) -> list[str]:
    toks = [t for t in tokens(name) if t not in LEGAL_STOPWORDS]
    return toks or tokens(name)


def compact(text: str) -> str:
    return "".join(name_tokens(text))


def name_similarity(name: str, text: str) -> float:
    """0..1 — how strongly `text` (a title, page name, handle…) refers to `name`."""
    if not name or not text:
        return 0.0
    ntoks = [t for t in name_tokens(name) if len(t) >= 2]
    if not ntoks:
        return 0.0
    text_lc = (text or "").lower()
    text_compact = "".join(tokens(text))
    hits = sum(1 for t in ntoks if t in text_lc or t in text_compact)
    coverage = hits / len(ntoks)
    cn = compact(name)
    ct = compact(text)
    ratio = SequenceMatcher(None, cn, ct).ratio() if cn and ct else 0.0
    contained = 1.0 if cn and len(cn) >= 4 and cn in text_compact else 0.0
    return round(max(coverage, ratio, contained), 3)


def handle_similarity(name: str, handle: str) -> float:
    """0..1 — similarity between a business name and a social handle/slug."""
    if not name or not handle:
        return 0.0
    h = re.sub(r"[^a-z0-9]", "", handle.lower())
    cn = compact(name)
    if not h or not cn:
        return 0.0
    if h == cn:
        return 1.0
    ratio = SequenceMatcher(None, cn, h).ratio()
    # Handle contains the full compact name (e.g. parekheyeclinicmumbai)
    if cn in h:
        ratio = max(ratio, 0.9)
    # Handle is a prefix-ish of the name (e.g. parekheye for Parekh Eye Clinic)
    elif len(h) >= 5 and h in cn:
        ratio = max(ratio, 0.75)
    # Acronym alone or acronym + separator (e.g. pec, pec_mumbai, pec.clinic)
    toks = name_tokens(name)
    if len(toks) >= 2:
        acr = "".join(t[0] for t in toks)
        if len(acr) >= 2 and re.match(rf"^{re.escape(acr)}([._\-]|$)", handle.lower()):
            ratio = max(ratio, 0.5)
    # Token coverage — every meaningful word appears in the handle
    meaningful = [t for t in toks if len(t) >= 3]
    if meaningful:
        cov = sum(1 for t in meaningful if t in h) / len(meaningful)
        ratio = max(ratio, cov * 0.95)
    return round(min(ratio, 1.0), 3)


CITY_ALIASES = [
    {"mumbai", "bombay"}, {"bengaluru", "bangalore"}, {"gurugram", "gurgaon"},
    {"kolkata", "calcutta"}, {"chennai", "madras"}, {"vadodara", "baroda"},
    {"puducherry", "pondicherry"}, {"thiruvananthapuram", "trivandrum"},
    {"prayagraj", "allahabad"}, {"kochi", "cochin"}, {"mysuru", "mysore"},
    {"new delhi", "delhi"}, {"ahmedabad", "amdavad"}, {"varanasi", "banaras"},
]


def city_mentioned(city: Optional[str], *texts: Optional[str]) -> bool:
    """Whole-word match of the city phrase (or a known alias) in any text."""
    if not city:
        return False
    main = " ".join(tokens(city.split(",")[0]))
    if len(main) < 3:
        return False
    names = {main}
    for group in CITY_ALIASES:
        if main in group:
            names |= group
    blob = " ".join(tokens(" ".join(t for t in texts if t)))
    return any(re.search(rf"(^| ){re.escape(n)}( |$)", blob) for n in names)


def keyword_overlap(description: Optional[str], *texts: Optional[str]) -> float:
    """0..1 share of distinctive description words present in the texts."""
    if not description:
        return 0.0
    stop = LEGAL_STOPWORDS | {
        "we", "are", "is", "a", "an", "in", "for", "with", "to", "our", "on",
        "at", "by", "from", "best", "top", "services", "service", "provide",
        "providing", "based", "leading", "your", "you", "it", "that", "this",
    }
    words = [t for t in tokens(description) if len(t) >= 4 and t not in stop]
    words = list(dict.fromkeys(words))[:12]
    if not words:
        return 0.0
    blob = " ".join(t for t in texts if t).lower()
    return round(sum(1 for w in words if w in blob) / len(words), 3)


# ---------------------------------------------------------------------------
# URL normalisers
# ---------------------------------------------------------------------------

def _parse(url: str):
    if not url:
        return None
    url = url.strip()
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        return urlparse(url)
    except Exception:
        return None


def _host(p) -> str:
    return (p.netloc or "").lower().split(":")[0]


def _host_is(host: str, *domains: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


IG_RESERVED = {
    "p", "reel", "reels", "tv", "explore", "stories", "accounts", "direct",
    "about", "developer", "legal", "web", "s", "ar", "challenge", "emails",
    "oauth", "privacy", "terms", "session", "login", "signup", "help",
    "press", "api", "blog", "jobs", "nametag", "graphql", "static",
    "embed.js", "embed", "rsrc.php", "share", "sharer", "intent",
    "popular", "locations", "topics", "_u", "_n", "lite", "directory",
    "sessions", "ads", "business", "creators", "download", "qr", "guide",
}


def normalize_instagram(url: str) -> Optional[dict]:
    p = _parse(url)
    if not p or _host(p) not in ("instagram.com", "www.instagram.com", "m.instagram.com",
                                 "instagr.am", "www.instagr.am"):
        return None
    segs = [s for s in p.path.split("/") if s]
    if not segs:
        return None
    handle = segs[0].lstrip("@")
    if handle.lower() in IG_RESERVED:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", handle):
        return None
    return {"url": f"https://www.instagram.com/{handle}/", "handle": handle,
            "kind": "profile"}


FB_HOSTS = ("facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com",
            "mbasic.facebook.com", "touch.facebook.com", "fb.com", "www.fb.com", "fb.me")

FB_RESERVED = {
    "sharer", "sharer.php", "share", "share.php", "dialog", "plugins",
    "groups", "events", "watch", "marketplace", "gaming", "login",
    "login.php", "help", "policies", "privacy", "hashtag", "story.php",
    "photo.php", "permalink.php", "photo", "photos", "video.php", "reel",
    "reels", "stories", "search", "home.php", "l.php", "tr", "ads",
    "business", "legal", "settings", "notes", "media", "fundraisers",
    "messages", "friends", "bookmarks", "pages_reaction_units", "public",
    "recover", "r.php", "dyi", "badges", "about", "terms", "places", "videos",
    "checkpoint", "flx", "live", "latest", "offers", "jobs", "pages_manager",
    "careers", "privacy_center", "developers", "docs", "events_manager",
    "commerce", "shops", "saved", "memories", "feeds", "notifications",
}


def normalize_facebook(url: str, _depth: int = 0) -> Optional[dict]:
    p = _parse(url)
    if not p or _host(p) not in FB_HOSTS:
        return None
    segs = [s for s in p.path.split("/") if s]
    if not segs:
        return None
    first = segs[0]
    if first.lower() == "plugins" and _depth == 0:
        # Page plugin embed: /plugins/page.php?href=https://facebook.com/<page>
        href = (parse_qs(p.query).get("href") or [""])[0]
        return normalize_facebook(unquote(href), 1) if href else None
    if first.lower() == "pg" and len(segs) >= 2:
        segs = segs[1:]
        first = segs[0]
    if first.lower() == "profile" and len(segs) >= 2 and segs[1].isdigit():
        return {"url": f"https://www.facebook.com/profile.php?id={segs[1]}",
                "handle": segs[1], "kind": "profile_id"}
    if first.lower() == "profile.php":
        pid = (parse_qs(p.query).get("id") or [""])[0]
        if pid.isdigit():
            return {"url": f"https://www.facebook.com/profile.php?id={pid}",
                    "handle": pid, "kind": "profile_id"}
        return None
    if first.lower() == "pages" and len(segs) >= 2:
        # /pages/Name/1234567890, /pages/category/Cat/Name-1234567890/
        num = next((s for s in reversed(segs) if s.isdigit()), None)
        if not num:
            m = re.search(r"-(\d{8,})$", segs[-1])
            num = m.group(1) if m else None
        if num:
            return {"url": f"https://www.facebook.com/{num}", "handle": num,
                    "kind": "page_id"}
        return None
    if first.lower() == "p" and len(segs) >= 2:
        slug = segs[1]
        return {"url": f"https://www.facebook.com/p/{slug}/", "handle": slug,
                "kind": "page"}
    if first.lower() == "people" and len(segs) >= 3 and segs[2].isdigit():
        return {"url": f"https://www.facebook.com/people/{segs[1]}/{segs[2]}/",
                "handle": segs[2], "kind": "people"}
    if first.lower() in FB_RESERVED:
        return None
    if not re.fullmatch(r"[A-Za-z0-9.\-]{2,80}", first):
        return None
    if first.isdigit() and len(first) < 8:  # e.g. xmlns "facebook.com/2008/fbml"
        return None
    if first.lower().endswith((".php", ".js", ".css")):
        return None
    return {"url": f"https://www.facebook.com/{first}", "handle": first,
            "kind": "page"}


LI_KINDS = {"company": "company", "school": "school", "showcase": "showcase",
            "in": "person"}


def normalize_linkedin(url: str) -> Optional[dict]:
    p = _parse(url)
    if not p or not _host_is(_host(p), "linkedin.com"):
        return None
    segs = [s for s in p.path.split("/") if s]
    if len(segs) < 2:
        return None
    kind = LI_KINDS.get(segs[0].lower())
    if not kind:
        return None
    slug = unquote(segs[1])
    if not re.fullmatch(r"[A-Za-z0-9\-_.%&]{2,100}", slug):
        return None
    return {"url": f"https://www.linkedin.com/{segs[0].lower()}/{slug}/",
            "handle": slug, "kind": kind}


PLACE_ID_RE = re.compile(r"(ChIJ[A-Za-z0-9_\-]{10,})")
CID_RE = re.compile(r"[?&]cid=(\d{5,})")
HEX_CID_RE = re.compile(r"0x[0-9a-f]+:0x([0-9a-f]+)", re.I)


def normalize_google_business(url: str) -> Optional[dict]:
    """Recognise any link that points at a Google Business Profile / Maps place."""
    p = _parse(url)
    if not p:
        return None
    host = _host(p)
    full = p.geturl()
    raw = unquote(full)
    is_maps = (
        (re.match(r"^(www\.|maps\.)?google\.[a-z.]+$", host)
         and ("/maps" in p.path or host.startswith("maps.") or "cid=" in p.query))
        or _host_is(host, "maps.app.goo.gl", "g.page", "share.google")
        or (_host_is(host, "goo.gl") and p.path.startswith("/maps"))
        or (_host_is(host, "g.co") and p.path.startswith("/kgs"))
        or _host_is(host, "business.google.com")
        or (_host_is(host, "search.google.com") and "/local/" in p.path)
    )
    if not is_maps:
        return None
    if "/maps/embed" in p.path and "pb=" not in p.query and "q=" not in p.query:
        return None
    place_id = None
    m = PLACE_ID_RE.search(raw)
    if m:
        place_id = m.group(1)
    q = parse_qs(p.query)
    if not place_id:
        for key in ("placeid", "place_id", "query_place_id"):
            if q.get(key):
                place_id = q[key][0]
                break
    cid = None
    m = CID_RE.search(raw)
    if m:
        cid = m.group(1)
    elif HEX_CID_RE.search(raw):
        try:
            cid = str(int(HEX_CID_RE.search(raw).group(1), 16))
        except ValueError:
            cid = None
    if place_id:
        canon = f"https://www.google.com/maps/place/?q=place_id:{place_id}"
    elif cid:
        canon = f"https://maps.google.com/?cid={cid}"
    else:
        canon = full.split("#")[0]
    return {"url": canon, "place_id": place_id, "cid": cid,
            "kind": "place" if (place_id or cid) else "maps_link",
            "original": full}


# Hosts that are never a business's own website (directories, socials,
# marketplaces, search engines).
NON_WEBSITE_HOSTS = (
    "facebook.com", "fb.com", "instagram.com", "linkedin.com", "twitter.com",
    "x.com", "youtube.com", "youtu.be", "tiktok.com", "pinterest.com",
    "threads.net", "wa.me", "whatsapp.com", "t.me",
    "google.com", "goo.gl", "g.page", "maps.app.goo.gl", "bing.com",
    "duckduckgo.com", "yahoo.com", "wikipedia.org", "wikidata.org",
    "justdial.com", "indiamart.com", "sulekha.com", "practo.com",
    "zomato.com", "swiggy.com", "magicpin.in", "tradeindia.com",
    "exportersindia.com", "yellowpages.com", "yellowpages.in", "yelp.com",
    "tripadvisor.com", "tripadvisor.in", "glassdoor.com", "glassdoor.co.in",
    "ambitionbox.com", "crunchbase.com", "zaubacorp.com", "tofler.in",
    "housing.com", "99acres.com", "magicbricks.com", "nobroker.in",
    "lybrate.com", "credihealth.com", "quora.com", "reddit.com",
    "medium.com", "naukri.com", "indeed.com", "mapquest.com", "bbb.org",
    "manta.com", "opentable.com", "dineout.co.in", "eazydiner.com",
    "booking.com", "makemytrip.com", "goibibo.com", "agoda.com",
    "urbanclap.com", "urbancompany.com", "amazon.in", "amazon.com",
    "flipkart.com", "linktr.ee", "apps.apple.com", "play.google.com",
    "asklaila.com", "grotal.com", "joonsquare.com", "nearbuy.com",
    "dial4trade.com", "getmeashop.com", "clinicspots.com", "drlogy.com",
    "hexahealth.com", "bajajfinservhealth.in", "mfine.co", "apollo247.com",
    "commonfloor.com", "squareyards.com", "proptiger.com", "makaan.com",
    "justdial.in",
)

DIRECTORY_HOSTS = (
    "justdial.com", "indiamart.com", "sulekha.com", "practo.com",
    "zomato.com", "swiggy.com", "magicpin.in", "tradeindia.com",
    "yellowpages.in", "lybrate.com", "credihealth.com", "asklaila.com",
    "clinicspots.com", "drlogy.com", "housing.com", "99acres.com",
    "magicbricks.com", "squareyards.com",
)


def is_directory_host(url: str) -> bool:
    p = _parse(url)
    return bool(p) and _host_is(_host(p), *DIRECTORY_HOSTS)


# Site builders where the business's site lives under a path, not the host.
PATH_SITE_HOSTS = {"wixsite.com": 1, "sites.google.com": 2, "github.io": 1,
                   "notion.site": 1, "canva.site": 1, "my.canva.site": 1}


def normalize_website(url: str) -> Optional[dict]:
    p = _parse(url)
    if not p:
        return None
    host = _host(p)
    if not host or "." not in host or host in ("localhost",):
        return None
    if re.fullmatch(r"[\d.]+", host) or host.startswith("[") or host.endswith((".local", ".internal")):
        return None
    root_host = host[4:] if host.startswith("www.") else host
    scheme = p.scheme if p.scheme in ("http", "https") else "https"
    depth = next((d for h, d in PATH_SITE_HOSTS.items() if _host_is(root_host, h)), 0)
    if depth:
        segs = [s for s in p.path.split("/") if s][:depth]
        if len(segs) < depth:
            return None
        path = "/" + "/".join(segs)
        return {"url": f"{scheme}://{host}{path}", "domain": root_host + path, "kind": "site"}
    if _host_is(host, *NON_WEBSITE_HOSTS):
        return None
    return {"url": f"{scheme}://{host}", "domain": root_host, "kind": "site"}


def website_key(url: Optional[str]) -> str:
    """Scheme/www-insensitive identity of a website (keeps builder paths)."""
    n = normalize_website(url or "")
    return n["domain"] if n else (url or "").rstrip("/").lower()


def domain_of(url: Optional[str]) -> str:
    p = _parse(url or "")
    if not p:
        return ""
    h = _host(p)
    return h[4:] if h.startswith("www.") else h


NORMALIZERS = {
    "instagram": normalize_instagram,
    "facebook": normalize_facebook,
    "linkedin": normalize_linkedin,
    "google_business": normalize_google_business,
    "website": normalize_website,
}


def normalize(field: str, url: str) -> Optional[dict]:
    fn = NORMALIZERS.get(field)
    return fn(url) if fn and url else None


def classify(url: str) -> Optional[str]:
    """Which handle field does this URL belong to (if any)?"""
    for f in ("instagram", "facebook", "linkedin", "google_business"):
        if NORMALIZERS[f](url):
            return f
    return None


# ---------------------------------------------------------------------------
# Phones
# ---------------------------------------------------------------------------

COUNTRY_CALLING = {"IN": "91", "US": "1", "CA": "1", "GB": "44", "AE": "971",
                   "AU": "61", "SG": "65"}


def normalize_phone(raw: Optional[str], default_country: Optional[str] = None) -> Optional[str]:
    """Best-effort E.164-ish normalisation. Returns None for junk."""
    if not raw:
        return None
    raw = str(raw).strip()
    plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("00"):
        digits = digits[2:]
        plus = True
    if len(digits) < 7 or len(digits) > 15:
        return None
    if plus:
        return "+" + digits
    cc = COUNTRY_CALLING.get((default_country or "").upper())
    if cc == "91":
        if len(digits) == 12 and digits.startswith("91"):
            return "+" + digits
        if len(digits) == 11 and digits.startswith("0"):
            return "+91" + digits[1:]
        if len(digits) == 10:
            return "+91" + digits
    elif cc and len(digits) == 10:
        return f"+{cc}{digits}"
    return digits


def phone_key(raw: Optional[str]) -> str:
    """Comparison key: last 10 digits."""
    d = re.sub(r"\D", "", raw or "")
    return d[-10:] if len(d) >= 7 else ""


def phones_match(a: Optional[str], b: Optional[str]) -> bool:
    ka, kb = phone_key(a), phone_key(b)
    return bool(ka) and ka == kb


POSTCODE_RE = re.compile(r"\b(\d{6}|\d{5})\b")


def address_key(addr: Optional[str]) -> dict:
    if not addr:
        return {}
    codes = POSTCODE_RE.findall(addr)
    six = [c for c in codes if len(c) == 6]
    code = (six or codes or [None])[-1]
    return {"postcode": code,
            "tokens": set(t for t in tokens(addr) if len(t) >= 4)}


def addresses_match(a: Optional[str], b: Optional[str]) -> Optional[bool]:
    """True/False when comparable, None when there isn't enough signal."""
    ka, kb = address_key(a), address_key(b)
    if not ka or not kb:
        return None
    if ka.get("postcode") and kb.get("postcode"):
        return ka["postcode"] == kb["postcode"]
    ta, tb = ka.get("tokens", set()), kb.get("tokens", set())
    if not ta or not tb:
        return None
    overlap = len(ta & tb) / max(1, min(len(ta), len(tb)))
    return overlap >= 0.5


# ---------------------------------------------------------------------------
# Public profile metadata parsing (og:description etc.)
# ---------------------------------------------------------------------------

def parse_count(text: str) -> Optional[int]:
    """'1,234' / '12.5K' / '3M' / '1.2 lakh' → int."""
    if text is None:
        return None
    t = str(text).strip().lower().replace(",", "")
    m = re.match(r"^([\d.]+)\s*(k|m|b|lakh|lac|cr|crore)?$", t)
    if not m:
        return None
    try:
        n = float(m.group(1))
    except ValueError:
        return None
    mult = {"k": 1e3, "m": 1e6, "b": 1e9, "lakh": 1e5, "lac": 1e5,
            "cr": 1e7, "crore": 1e7}.get(m.group(2) or "", 1)
    return int(round(n * mult))


def parse_instagram_meta(og_description: str) -> dict:
    """'1,234 Followers, 56 Following, 78 Posts - See Instagram photos…'"""
    out: dict = {}
    if not og_description:
        return out
    for key, label in (("followers", "followers"), ("following", "following"),
                       ("posts", "posts")):
        m = re.search(r"([\d.,]+\s*[KkMm]?)\s+" + label, og_description, re.I)
        if m:
            out[key] = parse_count(m.group(1).replace(" ", ""))
    m = re.search(r"from\s+(.+?)\s+\(@([A-Za-z0-9._]+)\)", og_description)
    if m:
        out["display_name"] = m.group(1).strip()
        out["username"] = m.group(2)
    return out


def parse_facebook_meta(og_description: str) -> dict:
    out: dict = {}
    if not og_description:
        return out
    for key, pat in (("likes", r"([\d.,]+\s*[KkMm]?)\s+likes?"),
                     ("followers", r"([\d.,]+\s*[KkMm]?)\s+followers?"),
                     ("talking_about", r"([\d.,]+\s*[KkMm]?)\s+talking about this"),
                     ("were_here", r"([\d.,]+\s*[KkMm]?)\s+were here")):
        m = re.search(pat, og_description, re.I)
        if m:
            out[key] = parse_count(m.group(1).replace(" ", ""))
    return out


def parse_linkedin_meta(og_description: str) -> dict:
    out: dict = {}
    if not og_description:
        return out
    m = re.search(r"([\d.,]+\s*[KkMm]?)\s+followers", og_description, re.I)
    if m:
        out["followers"] = parse_count(m.group(1).replace(" ", ""))
    m = re.search(r"([\d.,]+\s*[KkMm]?)\s+employees", og_description, re.I)
    if m:
        out["employees_on_linkedin"] = parse_count(m.group(1).replace(" ", ""))
    return out


def looks_like_login_wall(title: Optional[str], og_title: Optional[str],
                          platform: str) -> bool:
    t = f"{title or ''} {og_title or ''}".strip().lower()
    if not t:
        return True
    walls = {
        "instagram": ("login • instagram", "instagram", "page not found"),
        "facebook": ("log in or sign up", "facebook", "log into facebook",
                     "content not found", "page not found"),
        "linkedin": ("sign up | linkedin", "linkedin login", "linkedin",
                     "sign in | linkedin", "authwall"),
    }
    return t in walls.get(platform, ()) or any(
        w == t for w in walls.get(platform, ()))


# ---------------------------------------------------------------------------
# Outbound fetch guard — never fetch private / loopback / link-local hosts
# ---------------------------------------------------------------------------

def _ip_is_public(ip: str) -> bool:
    import ipaddress
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    return not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved
                or addr.is_multicast or addr.is_unspecified)


async def is_public_url(url: str) -> bool:
    """False for URLs pointing at internal addresses. DNS failures count as public
    (the fetch itself will fail), so only provably-internal targets are refused."""
    import asyncio
    import socket
    p = _parse(url)
    if not p or p.scheme not in ("http", "https"):
        return False
    host = _host(p).strip("[]")
    if not host or host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        return False
    if re.fullmatch(r"[\d.]+", host) or ":" in host:
        return _ip_is_public(host)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except Exception:
        return True
    return all(_ip_is_public(info[4][0]) for info in infos)


class PublicOnlyTransport:
    """httpx transport that re-checks every request — including each redirect
    hop — so a public URL can't bounce the server onto an internal address."""

    def __init__(self, inner=None, **kw):
        import httpx
        self._inner = inner or httpx.AsyncHTTPTransport(**kw)

    async def handle_async_request(self, request):
        import httpx
        if not await is_public_url(str(request.url)):
            raise httpx.ConnectError("blocked_internal_address", request=request)
        return await self._inner.handle_async_request(request)

    async def aclose(self):
        await self._inner.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()


def guarded_client(**kwargs):
    """AsyncClient for fetching user-supplied URLs (websites, profiles).
    Proxies from the environment still apply, behind the same guard."""
    import urllib.request

    import httpx
    proxies = urllib.request.getproxies()
    mounts = {f"{scheme}://": PublicOnlyTransport(proxy=proxies.get(scheme))
              for scheme in ("http", "https")}
    return httpx.AsyncClient(transport=PublicOnlyTransport(), mounts=mounts, **kwargs)
