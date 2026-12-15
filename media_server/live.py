"""Live TV channels from an IPTV provider, and live streams shared between viewers.

The provider is either an Xtream Codes account (server + username + password) or an extended
M3U playlist. Channel URLs carry the provider's credentials, so they stay on the server: the
browser only ever sees opaque channel ids and our own HLS playlists.

Playback: one FFmpeg per channel turns the provider's stream into a short rolling HLS window.
Everyone watching that channel shares it, because providers sell a fixed number of
simultaneous connections (often one). H.264 video is copied as it is; anything else, and
interlaced broadcasts, are converted to progressive H.264. Audio becomes AAC unless it already
is.

v2 kept the same data in a catalog.json beside its database; that file is read unchanged.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlparse

import httpx

from . import media

log = logging.getLogger("media_server.live")

# Many providers refuse anything that does not look like a set-top box or media player.
AGENT = "VLC/3.0.20 LibVLC/3.0.20"
SEGMENT_SECONDS = 4
WINDOW_SEGMENTS = 30  # two minutes kept on disk: enough to pause or rewind a little
VIEWER_SECONDS = 45  # a viewer whose player stopped pinging is gone
PROBE_SECONDS = 6 * 3600
LIVE_FILE = re.compile(r"^(index\.m3u8|seg\d{6}\.ts)$")

# ---- competitions, languages, regions ------------------------------------------------------

# id, name, short code, sport, colour, pattern matched against channel names and event titles
COMPETITIONS = [
    (
        "premier-league",
        "Premier League",
        "PL",
        "Football",
        "#7256ba",
        r"premier\s*lea(?:gue|uge)|\bEPL\b|الدوري الإنجليزي|الدوري الانجليزي",
    ),
    (
        "la-liga",
        "LaLiga",
        "LL",
        "Football",
        "#be4a3b",
        (
            r"^(?!.*(?:hypermotion|smartbank)).*(?:la\s*liga|laliga|primera divisi[oó]n"
            r"|الدوري الاسباني|الدوري الإسباني)"
        ),
    ),
    ("bundesliga", "Bundesliga", "BL", "Football", "#ab3843", r"bundesliga|الدوري الالماني"),
    (
        "champions-league",
        "Champions League",
        "UCL",
        "Football",
        "#344d9d",
        r"champions\s*league|liga\s*(?:de\s*)?campeones|دوري أبطال أوروبا|دوري ابطال اوروبا",
    ),
    ("europa-league", "Europa League", "UEL", "Football", "#b66727", r"europa\s*league"),
    ("conference-league", "Conference League", "UECL", "Football", "#397959", r"conference\s*le"),
    ("serie-a", "Serie A", "SA", "Football", "#3478a5", r"serie\s*a\b|الدوري الايطالي"),
    ("ligue-1", "Ligue 1", "L1", "Football", "#686c28", r"ligue\s*1\b|الدوري الفرنسي"),
    (
        "saudi-pro-league",
        "Saudi Pro League",
        "SPL",
        "Football",
        "#2f7a52",
        r"saudi\s*(?:pro|league)|roshn|\bssc\b(?!\s*napoli)",
    ),
    ("superliga", "Superliga", "DSL", "Football", "#a33b4a", r"superliga|superligaen"),
    ("eredivisie", "Eredivisie", "ERE", "Football", "#c0603a", r"eredivisie"),
    ("super-lig", "Süper Lig", "TSL", "Football", "#b0413e", r"s[uü]per\s*lig"),
    (
        "primeira-liga",
        "Primeira Liga",
        "POR",
        "Football",
        "#3a7f5a",
        r"primeira\s*liga|liga portugal",
    ),
    ("fa-cup", "FA Cup", "FAC", "Football", "#7a4b8f", r"\bfa\s*cup"),
    (
        "league-cup",
        "League Cup",
        "EFL",
        "Football",
        "#4b6a8f",
        r"carabao|league\s*cup|\befl\s*cup\b",
    ),
    ("nfl", "NFL", "NFL", "American football", "#31548a", r"\bNFL\b|national football league"),
    ("nhl", "NHL", "NHL", "Ice hockey", "#65778c", r"\bNHL\b|national hockey league"),
    ("nba", "NBA", "NBA", "Basketball", "#976431", r"\bNBA\b|national basketball association"),
    (
        "formula-1",
        "Formula 1",
        "F1",
        "Motorsport",
        "#b74040",
        r"formula\s*(?:1|one)|\bF1\b|فورمولا",
    ),
    ("motogp", "MotoGP", "MGP", "Motorsport", "#a8572f", r"moto\s*gp"),
    ("tennis", "Tennis", "TEN", "Tennis", "#748139", r"tennis|wimbledon|\bATP\b|\bWTA\b|تنس"),
    ("rugby", "Rugby", "RUG", "Rugby", "#35766d", r"rugby|top\s*14|six nations"),
    ("cricket", "Cricket", "CRI", "Cricket", "#5d7a35", r"cricket"),
    ("golf", "Golf", "GOL", "Golf", "#4f7d4b", r"\bgolf\b|pga|ryder"),
    (
        "combat",
        "Combat sports",
        "UFC",
        "Combat sports",
        "#98543d",
        r"\bUFC\b|\bWWE\b|boxing|\bmma\b",
    ),
]
_COMPETITION_RE = [(c[0], re.compile(c[5], re.IGNORECASE)) for c in COMPETITIONS]
SPORTS = sorted({c[3] for c in COMPETITIONS}) + ["Other"]


def competition(cid: str) -> dict | None:
    for c in COMPETITIONS:
        if c[0] == cid:
            return {"id": c[0], "name": c[1], "code": c[2], "sport": c[3], "color": c[4]}
    return None


def competition_ids(text: str) -> list[str]:
    return [cid for cid, pattern in _COMPETITION_RE if pattern.search(text or "")]


# Country codes as providers write them in front of channel and category names.
COUNTRIES = {
    "uk": "United Kingdom", "gb": "United Kingdom", "ie": "Ireland", "us": "United States",
    "usa": "United States", "ca": "Canada", "au": "Australia", "de": "Germany",
    "ger": "Germany", "at": "Austria", "ch": "Switzerland", "nl": "Netherlands",
    "be": "Belgium", "fr": "France", "es": "Spain", "it": "Italy", "pt": "Portugal",
    "br": "Brazil", "arg": "Argentina", "mx": "Mexico", "tr": "Turkey", "gr": "Greece",
    "pl": "Poland", "ro": "Romania", "bg": "Bulgaria", "dk": "Denmark", "se": "Sweden",
    "no": "Norway", "fi": "Finland", "ar": "Arabic / MENA", "mena": "Arabic / MENA",
    "ksa": "Arabic / MENA", "qa": "Arabic / MENA", "ae": "Arabic / MENA",
    "al": "Albania", "rs": "Serbia", "hr": "Croatia", "hu": "Hungary", "il": "Israel",
}  # fmt: skip
REGION_LANGUAGE = {
    "Arabic / MENA": "Arabic", "United Kingdom": "English", "Ireland": "English",
    "United States": "English", "Canada": "English", "Australia": "English",
    "Denmark": "Danish", "Spain": "Spanish", "Germany": "German", "Austria": "German",
    "Switzerland": "German", "France": "French", "Belgium": "French", "Italy": "Italian",
    "Norway": "Norwegian", "Sweden": "Swedish", "Netherlands": "Dutch",
    "Portugal": "Portuguese", "Brazil": "Portuguese", "Argentina": "Spanish",
    "Mexico": "Spanish", "Turkey": "Turkish", "Greece": "Greek", "Poland": "Polish",
    "Romania": "Romanian", "Bulgaria": "Bulgarian", "Finland": "Finnish",
    "Hungary": "Hungarian", "Albania": "Albanian", "Israel": "Hebrew", "Serbia": "Serbian",
    "Croatia": "Croatian",
}  # fmt: skip
LANG_CODES = {
    "en": "English", "eng": "English", "ar": "Arabic", "ara": "Arabic", "da": "Danish",
    "dan": "Danish", "de": "German", "deu": "German", "ger": "German", "es": "Spanish",
    "spa": "Spanish", "fr": "French", "fra": "French", "fre": "French", "pt": "Portuguese",
    "por": "Portuguese", "nl": "Dutch", "it": "Italian", "tr": "Turkish",
}  # fmt: skip
_PREFIX = re.compile(
    r"^\s*(?:\[([a-z]{2,4})\]|\|([a-z]{2,4})\||([a-z]{2,4})(?:\s*[:|]|\s+-\s+))\s*",
    re.IGNORECASE,
)
_LANG_TAGS = (
    r"(?:[\s.\-]+[\(\[]?(?:hd|fhd|uhd|4k|sd|50fps|60fps|25fps|30fps|hevc|h265|h264|raw"
    r"|1080p|1080i|720p|2160p)[\)\]]?)*\s*$"
)


def region_of(name: str, group: str) -> str:
    """The country a channel is for, from its category ("United Kingdom - Sky…", "UK| …")
    or a prefix on its name ("DE : Sky Sport 1")."""
    for region in set(COUNTRIES.values()):
        if group.lower().startswith(region.lower()):
            return region
    for text in (group, name):
        m = _PREFIX.match(text or "")
        code = m and next((g for g in m.groups() if g), None)
        if code and code.lower() in COUNTRIES:
            return COUNTRIES[code.lower()]
    if re.search(r"arab|عرب|bein|ssc|alkass|shahid", f"{name} {group}", re.IGNORECASE):
        return "Arabic / MENA"
    return "International"


def language_of(name: str, group: str, region: str, explicit: str = "") -> str:
    if explicit.strip():
        return LANG_CODES.get(explicit.strip().lower(), explicit.strip().title())
    text = f"{name} {group}"
    if re.search(rf"\b(?:french|fran[cç]ais)\b|\bFR\b{_LANG_TAGS}", name, re.IGNORECASE):
        return "French"
    if re.search(rf"\b(?:english|eng)\b|\bEN\b{_LANG_TAGS}", name, re.IGNORECASE):
        return "English"
    if re.search(r"arabi|عربي|بالعربي", text, re.IGNORECASE):
        return "Arabic"
    return REGION_LANGUAGE.get(region, "Unspecified")


def quality_of(name: str) -> str:
    if re.search(r"\b(?:[468]\s*k|uhd)\b", name, re.IGNORECASE):
        return "4K"
    if re.search(r"\b(?:fhd|1080[pi]?)\b", name, re.IGNORECASE):
        return "1080p"
    if re.search(r"\bhd\b", name, re.IGNORECASE):
        return "HD"
    if re.search(r"\bsd\b", name, re.IGNORECASE):
        return "SD"
    return "Auto"


# ---- channel names, for matching against TV guides -----------------------------------------

_NOISE = {
    "hd", "fhd", "uhd", "sd", "hevc", "h265", "h264", "4k", "6k", "8k", "vip", "raw", "fps",
    "25fps", "30fps", "50fps", "60fps", "720p", "1080p", "2160p", "backup", "digital", "mono",
    "logos", "new", "tv", "channel", "plus", "bein.com", "com", "d", "hdr", "only", "multi",
    "audio",
}  # fmt: skip
_ALIASES = [  # applied in order to the space-separated, lower-case name
    (r"\bsky sp\b", "sky sports"),
    (r"\bsky sport\b", "sky sports"),
    (r"\bmain ev\b", "main event"),
    (r"\bbox off\b", "box office"),
    (r"\bboxoffice\b", "box office"),
    (r"\bsky sports pl\b", "sky sports premier league"),
    (r"\btnt sport\b", "tnt sports"),
    (r"\bbein sport\b", "bein sports"),
    (r"\bbeinsports\b", "bein sports"),
    (r"\bbein sports ([0-9]+) en\b", r"bein sports \1 english"),
    (r"\bbein sports ([0-9]+) fr\b", r"bein sports \1 french"),
    (r"\bss\b", "supersport"),
]


def channel_key(name: str) -> str:
    """A channel name reduced to what identifies it: 'UK: SKY SPORTS MAIN EVENT UHD' and the
    guide's 'SkySpMainEvHD' both become 'sky sports main event'."""
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)
    m = _PREFIX.match(text)
    code = m and next((g for g in m.groups() if g), None)
    if code and code.lower() in COUNTRIES:
        text = text[m.end() :]
    text = re.sub(
        r"(?i)(?<![a-z])be\s*in(?=\b|[\s_.-]*(?:sport|max|xtra|extra|movies|\d))", "Bein ", text
    )
    text = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])", " ", text)
    text = re.sub(r"[_.\-+:|/]+", " ", text.lower())
    text = re.sub(r"\b([0-9]+) k\b", r"\1k", text)  # "4 K" from the digit split → "4k"
    text = re.sub(r"\b([0-9]+) fps\b", r"\1fps", text)
    text = re.sub(r"\bh (26[45])\b", r"h\1", text)
    text = re.sub(r"\b(720|1080|2160) [pi]\b", r"\1p", text)
    text = re.sub(r"\b0+([1-9][0-9]*)\b", r"\1", text)
    words = [w for w in re.sub(r"[^\w ]+", " ", text).split() if w not in _NOISE]
    text = " ".join(words)
    for pattern, replacement in _ALIASES:
        text = re.sub(pattern, replacement, text)
    return re.sub(r"\s+", " ", text).strip()


def channel_id(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:24]


def describe(name: str, group: str, url: str, **extra) -> dict:
    region = region_of(name, group)
    explicit_lang = (extra.get("language") or "").strip()
    channel = {
        "id": channel_id(url),
        "name": name.strip(),
        "group": group.strip() or "Other channels",
        "url": url,
        "logo": extra.get("logo") or None,
        "epgId": extra.get("epg_id") or None,
        "streamId": extra.get("stream_id"),
        "quality": quality_of(name),
        "region": region,
        "language": language_of(name, group, region, explicit_lang),
        "competitions": competition_ids(f"{name} {group}"),
    }
    if explicit_lang:
        channel["languageSource"] = "playlist"
    return channel


# ---- playlists ---------------------------------------------------------------------------

_ATTR = re.compile(r"([\w-]+)\s*=\s*\"([^\"]*)\"")


def parse_m3u(text: str) -> tuple[list[dict], dict]:
    """Channels from an extended M3U playlist, plus its header attributes (url-tvg…)."""
    text = text.lstrip("﻿")
    if not text.lstrip().startswith("#EXTM3U"):
        raise ValueError("That is not an extended M3U playlist (it must start with #EXTM3U)")
    channels, header, pending, seen = [], {}, None, set()
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTM3U"):
            header = {k.lower(): v for k, v in _ATTR.findall(line)}
        elif line.startswith("#EXTINF:"):
            attrs = {k.lower(): v for k, v in _ATTR.findall(line)}
            # The name follows the first comma that is not inside a quoted attribute.
            name = re.sub(r"\"[^\"]*\"", "", line).split(",", 1)
            pending = (attrs, (name[1] if len(name) > 1 else attrs.get("tvg-name", "")).strip())
        elif line and not line.startswith("#") and pending:
            attrs, name = pending
            pending = None
            if not re.match(r"^https?://", line, re.IGNORECASE) or not name or line in seen:
                continue
            seen.add(line)
            channels.append(
                describe(
                    name,
                    attrs.get("group-title", ""),
                    line,
                    logo=attrs.get("tvg-logo"),
                    epg_id=attrs.get("tvg-id"),
                    language=attrs.get("tvg-language", ""),
                )
            )
    if not channels:
        raise ValueError("The playlist has no http(s) channels")
    return channels, header


SPORT_GROUPS = re.compile(
    r"sport|bein|dazn|espn|eurosport|sky\s*sp|tnt|arena|ssc|alkass|ppv|events?\b|\bf1\b|nba|nfl"
    r"|nhl|ufc|wwe|racing|golf|tennis|cricket|football|soccer|liga|premier|rugby|boxing"
    r"|رياض",
    re.IGNORECASE,
)
ADULT = re.compile(r"adult|xxx|18\+|porn", re.IGNORECASE)


def _xtream_list(value: object) -> list:
    if not isinstance(value, list):
        raise ValueError("The server did not answer like an Xtream Codes provider")  # noqa: TRY004
    return value


def _safe_int(value, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _scrub_text(text: str, account: dict | None = None, url: str = "") -> str:
    text = str(text)
    if url:
        text = text.replace(url, "<channel>")
    text = re.sub(r"(username|password)=[^&'\s\"]+", r"\1=…", text, flags=re.IGNORECASE)
    text = re.sub(r"://[^/@\s'\"]+:[^/@\s'\"]+@", "://…:…@", text)
    if account:
        user, pw = account.get("username") or "", account.get("password") or ""
        if user and pw:
            text = text.replace(f"/{user}/{pw}", "/…/…")
            q_user, q_pw = quote(user, safe=""), quote(pw, safe="")
            if q_user and q_pw:
                text = text.replace(f"/{q_user}/{q_pw}", "/…/…")
        for secret in sorted({s for s in (pw, user) if s and len(s) >= 4}, key=len, reverse=True):
            text = text.replace(secret, "…")
            encoded = quote(secret, safe="")
            if encoded and len(encoded) >= 4:
                text = text.replace(encoded, "…")
    return text


def xtream_account(url: str) -> dict | None:
    """The account an Xtream stream URL (/live/user/pass/id.ts) belongs to."""
    p = urlparse(url)
    parts = p.path.strip("/").split("/")
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    if len(parts) == 4 and parts[0] == "live":
        user, pw, sid = parts[1], parts[2], parts[3]
    elif len(parts) == 3:
        user, pw, sid = parts
    else:
        return None
    if not (user and pw and re.fullmatch(r"\d+(?:\.(?:ts|m3u8))?", sid, re.IGNORECASE)):
        return None
    port = f":{p.port}" if p.port else ""
    return {
        "server": f"{p.scheme}://{p.hostname}{port}",
        "username": unquote(user),
        "password": unquote(pw),
    }


# ---- the channel list ----------------------------------------------------------------------


class Catalog:
    """The imported channels, saved as catalog.json in the live TV folder."""

    def __init__(self, folder: Path, client: httpx.Client | None = None):
        self.folder = Path(folder)
        self.path = self.folder / "catalog.json"
        self.client = client or httpx.Client(
            timeout=30, follow_redirects=True, headers={"User-Agent": AGENT}
        )
        self.lock = threading.Lock()
        self.data: dict = {}
        self.by_id: dict[str, dict] = {}
        self._account: tuple[float, dict] | None = None
        self.load()

    def load(self):
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        if not isinstance(self.data, dict):
            self.data = {}
        if not isinstance(self.data.get("channels"), list):
            self.data["channels"] = []
        for c in self.data["channels"]:  # v2 files predate some fields
            c.setdefault("region", region_of(c["name"], c.get("group", "")))
            c.setdefault("quality", quality_of(c["name"]))
            # Always re-derived, so improvements apply to channels imported earlier; only a
            # language the playlist itself stated is kept.
            c["competitions"] = competition_ids(f"{c['name']} {c.get('group', '')}")
            if c.get("languageSource") != "playlist":
                c["language"] = language_of(c["name"], c.get("group", ""), c["region"])
        self.by_id = {c["id"]: c for c in self.data["channels"]}

    def _save(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_suffix(".part")
        partial.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        os.replace(partial, self.path)
        try:
            os.chmod(self.path, 0o600)  # it holds the provider's password
        except OSError:
            pass

    @property
    def channels(self) -> list[dict]:
        return self.data["channels"]

    @property
    def max_connections(self) -> int:
        return max(1, _safe_int(self.data.get("maxConnections"), 1))

    def set_max_connections(self, value: int):
        with self.lock:
            self.data["maxConnections"] = max(1, min(20, int(value)))
            self._save()

    def account(self) -> dict | None:
        """The Xtream login, saved at import or recovered from the channel URLs (v2)."""
        if self.data.get("xtream"):
            return self.data["xtream"]
        return next(
            (a for a in (xtream_account(c["url"]) for c in self.channels if c.get("url")) if a),
            None,
        )

    def replace(self, channels: list[dict], name: str, **extra):
        with self.lock:
            keep = {k: self.data[k] for k in ("maxConnections",) if k in self.data}
            self.data = {
                "channels": channels,
                "name": name,
                "importedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                **keep,
                **extra,
            }
            self.by_id = {c["id"]: c for c in channels}
            self._account = None
            self._save()

    def import_m3u(self, text: str, name: str = "Playlist") -> int:
        channels, header = parse_m3u(text)
        guide = header.get("url-tvg") or header.get("x-tvg-url") or ""
        self.replace(channels, name, guideUrl=guide.split(",")[0].strip() or None)
        return len(channels)

    def _player_api(self, account: dict, **params) -> object:
        query = urlencode(
            {"username": account["username"], "password": account["password"], **params}
        )
        response = self.client.get(f"{account['server']}/player_api.php?{query}")
        if response.status_code in (401, 403):
            raise ValueError("The provider refused that username and password")
        response.raise_for_status()
        try:
            return response.json()
        except ValueError as error:
            raise ValueError("The server did not answer like an Xtream Codes provider") from error

    def import_xtream(
        self, server: str, username: str, password: str, everything: bool = False
    ) -> int:
        server = server.strip().rstrip("/")
        if not re.match(r"^https?://[^/\s]+$", server):
            raise ValueError("Enter the server as http(s)://host:port, without a path")
        account = {"server": server, "username": username.strip(), "password": password.strip()}
        info = self._player_api(account)
        user = info.get("user_info") if isinstance(info, dict) else None
        if not user or str(user.get("auth")) != "1":
            raise ValueError("The provider refused that username and password")
        categories = {
            str(c.get("category_id")): c.get("category_name") or ""
            for c in _xtream_list(self._player_api(account, action="get_live_categories"))
            if isinstance(c, dict)
        }
        raw_streams = _xtream_list(self._player_api(account, action="get_live_streams"))
        encoded_user = quote(account["username"], safe="")
        encoded_pass = quote(account["password"], safe="")
        channels, seen = [], set()
        for s in raw_streams:
            if not isinstance(s, dict) or s.get("stream_id") in (None, ""):
                continue
            group = categories.get(str(s.get("category_id")), "")
            name = (s.get("name") or "").strip()
            if not name or ADULT.search(f"{name} {group}"):
                continue
            if not everything and not SPORT_GROUPS.search(f"{group} {name}"):
                continue
            url = f"{server}/live/{encoded_user}/{encoded_pass}/{s['stream_id']}.ts"
            if url in seen:
                continue
            seen.add(url)
            channels.append(
                describe(
                    name,
                    group,
                    url,
                    logo=s.get("stream_icon"),
                    epg_id=s.get("epg_channel_id"),
                    stream_id=str(s["stream_id"]),
                )
            )
        if not channels:
            raise ValueError("The provider returned no matching channels")
        allowed = _safe_int(user.get("max_connections"), 1)
        self.replace(
            channels,
            f"{urlparse(server).hostname} ({'all' if everything else 'sports'} channels)",
            xtream=account,
            guideUrl=f"{server}/xmltv.php?"
            + urlencode({"username": account["username"], "password": account["password"]}),
        )
        self.set_max_connections(allowed)
        return len(channels)

    def status(self) -> dict:
        """The provider account as the provider reports it (cached for ten minutes)."""
        account = self.account()
        if not account:
            return {"kind": "m3u" if self.channels else None}
        if self._account and time.time() - self._account[0] < 600:
            return self._account[1]
        try:
            info = self._player_api(account)
            user = info.get("user_info") if isinstance(info, dict) else None
            if not isinstance(user, dict):
                user = {}
            expires = user.get("exp_date")
            result = {
                "kind": "xtream",
                "server": urlparse(account["server"]).hostname,
                "active": (
                    str(user.get("auth")) == "1"
                    and str(user.get("status") or "").lower() == "active"
                ),
                "status": user.get("status") or "Unknown",
                "expires": int(expires) if str(expires or "").isdigit() else None,
                "max_connections": _safe_int(user.get("max_connections"), 1),
                "active_connections": _safe_int(user.get("active_cons"), 0),
            }
        except (httpx.HTTPError, ValueError, AttributeError) as error:
            result = {
                "kind": "xtream",
                "server": urlparse(account["server"]).hostname,
                "active": False,
                "status": "Unreachable",
                "error": _scrub_text(str(error), account)[:200],
            }
        self._account = (time.time(), result)
        return result

    def search(self, q: str = "", language: str = "", limit: int = 60, offset: int = 0) -> dict:
        # Every word must appear in the name as written, its matching form ("sky sp" → "sky
        # sports"), the category or the language.
        def fold(t: str) -> str:
            return " ".join(re.sub(r"[^\w]+", " ", t.lower()).split())

        raw_words = set(fold(q).split()) if q.strip() else set()
        key_words = set(channel_key(q).split()) if q.strip() else set()
        hits = []
        for c in self.channels:
            if language and c.get("language") != language:
                continue
            hay = " ".join(
                (fold(c["name"]), channel_key(c["name"]), fold(c.get("group", "")),
                 (c.get("language") or "").lower())
            )  # fmt: skip
            if (
                not raw_words
                or all(w in hay for w in raw_words)
                or (key_words and all(w in hay for w in key_words))
            ):
                hits.append(c)
        order = {"4K": 0, "1080p": 1, "HD": 2, "Auto": 3, "SD": 4}
        hits.sort(
            key=lambda c: (
                (order.get(c.get("quality"), 3), c["name"].lower())
                if (raw_words or key_words)
                else 0
            )
        )
        return {"total": len(hits), "channels": [public(c) for c in hits[offset : offset + limit]]}

    def languages(self) -> list[dict]:
        counts: dict[str, int] = {}
        for c in self.channels:
            counts[c.get("language") or "Unspecified"] = (
                counts.get(c.get("language") or "Unspecified", 0) + 1
            )
        return [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]


def public(c: dict) -> dict:
    """What a browser may see of a channel: never its URL."""
    return {
        "id": c["id"],
        "name": c["name"],
        "group": c.get("group"),
        "logo": f"/api/live/logo/{c['id']}" if c.get("logo") else None,
        "quality": c.get("quality"),
        "language": c.get("language"),
        "region": c.get("region"),
        "competitions": c.get("competitions") or [],
    }


# ---- live streams ---------------------------------------------------------------------------


@dataclass
class Stream:
    id: str
    channel: dict
    dir: Path
    video: str  # "copy" or "encode"
    reasons: list[str]
    info: dict
    viewers: dict = field(default_factory=dict)  # viewer key -> last ping
    interlaced: bool = False
    process: subprocess.Popen | None = None
    started: float = field(default_factory=time.time)
    restarts: int = 0
    error: str | None = None
    stopped: bool = False
    hwaccel: str = "none"
    last_spawn: float = field(default_factory=time.time)
    fast_restarts: int = 0
    failed_at: float | None = None

    def public(self) -> dict:
        return {
            "id": self.id,
            "channel": public(self.channel),
            "video": self.video,
            "hwaccel": self.hwaccel,
            "viewers": len(self.viewers),
            "age": int(time.time() - self.started),
            "restarts": self.restarts,
            "error": self.error,
        }


def live_command(
    ffmpeg: str, url: str, info: dict, video: str, hwaccel: str, device: str, interlaced: bool,
    resume: bool = False,
) -> list:  # fmt: skip
    v = info["video"][0] if info.get("video") else None
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning", "-y"]
    pre, out = [], ["-c:v", "copy"]
    if video == "encode" and v:
        pre, out = media.video_encode_args(v, min(v["height"] or 1080, 1080), hwaccel, device)
        if interlaced:  # one picture per field: 1080i50 becomes smooth 50 fps, as sport needs
            vf = out.index("-vf") + 1
            if hwaccel == "qsv":
                out[vf] = out[vf].replace("vpp_qsv=", "vpp_qsv=deinterlace=2:")
            elif hwaccel == "vaapi":
                out[vf] = out[vf].replace(
                    "scale_vaapi=", "deinterlace_vaapi=rate=field,scale_vaapi="
                )
            else:
                out[vf] = "yadif=1:-1:0," + out[vf]
        if "libx264" in out:  # live has to keep up: veryfast at 50 fps barely does on 8 cores
            out[out.index("-preset") + 1] = "superfast"
        out = [x for x in out if not x.startswith("expr:gte(t")]  # keyframes follow -g live
        if "-force_key_frames" in out:
            out.remove("-force_key_frames")
    cmd += [
        *pre,
        "-user_agent",
        AGENT,
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_on_network_error",
        "1",
        "-reconnect_delay_max",
        "5",
        "-rw_timeout",
        "15000000",
        "-fflags",
        "+genpts+discardcorrupt",
        "-i",
        url,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        *out,
    ]
    audio = info["audio"][0] if info.get("audio") else None
    if audio and audio["codec"] == "aac" and (audio.get("channels") or 2) <= 2:
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "192k"]
    cmd += [
        "-sn",
        "-dn",
        "-max_muxing_queue_size",
        "4096",
        "-f",
        "hls",
        "-hls_time",
        str(SEGMENT_SECONDS),
        "-hls_list_size",
        str(WINDOW_SEGMENTS),
        "-hls_segment_type",
        "mpegts",
        "-hls_flags",
        # After a provider hiccup FFmpeg restarts and carries on in the same playlist, marking
        # the join so players reset their clocks.
        "delete_segments+omit_endlist+temp_file" + ("+append_list+discont_start" if resume else ""),
        "-hls_delete_threshold",
        "3",
        "-hls_segment_filename",
        "seg%06d.ts",
        "index.m3u8",
    ]
    return cmd


class Busy(media.Busy):
    pass


class Streams:
    """One FFmpeg per channel being watched, shared by everyone watching it."""

    def __init__(
        self,
        catalog: Catalog,
        ffmpeg: str,
        ffprobe: str,
        runtime: Path,
        hwaccel: str = "none",
        transcodes=None,
        max_transcodes: int = 2,
        device: str = "/dev/dri/renderD128",
    ):
        self.catalog, self.ffmpeg, self.ffprobe = catalog, ffmpeg, ffprobe
        self.root = Path(runtime) / "live"
        self.hwaccel, self.device = hwaccel, device
        self.transcodes = transcodes or (lambda: 0)  # encodes running for library playback
        self.max_transcodes = max_transcodes
        self.items: dict[str, Stream] = {}
        self.probes: dict[str, tuple[float, dict, bool]] = {}
        self.lock = threading.RLock()
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(parents=True, exist_ok=True)
        self.stopping = threading.Event()
        threading.Thread(target=self._reaper, name="media-live", daemon=True).start()

    # -- probing --

    def probe(self, channel: dict) -> tuple[dict, bool]:
        """What the channel sends, and whether it is interlaced. Remembered for six hours,
        so switching back to a channel starts faster."""
        cached = self.probes.get(channel["id"])
        if cached and time.time() - cached[0] < PROBE_SECONDS:
            return cached[1], cached[2]
        try:
            result = subprocess.run(
                [self.ffprobe, "-v", "error", "-user_agent", AGENT, "-rw_timeout", "10000000",
                 "-analyzeduration", "3000000", "-probesize", "3000000",
                 # A few decoded frames: broadcasts only reveal interlacing frame by frame.
                 "-read_intervals", "%+#30",
                 "-show_entries", "stream:format:frame=media_type,interlaced_frame",
                 "-of", "json", channel["url"]],
                capture_output=True,
                timeout=25,
            )  # fmt: skip
        except subprocess.TimeoutExpired as error:
            raise media.Busy("The channel did not answer in time. Try another one.") from error
        except OSError as error:
            raise media.Busy("FFprobe is not available on the server") from error
        if result.returncode != 0:
            tail = self.scrub(result.stderr.decode(errors="replace"), channel["url"])
            if "403" in tail or "Forbidden" in tail:
                raise media.Busy(
                    "The provider refused this channel. Its connection may be in use elsewhere, "
                    "or the channel is off the air."
                )
            raise media.Busy("This channel is not broadcasting right now")
        try:
            raw = json.loads(result.stdout or b"{}")
        except (ValueError, json.JSONDecodeError) as error:
            raise media.Busy("This channel sent an unreadable stream") from error
        if not isinstance(raw, dict):
            raise media.Busy("This channel sent an unreadable stream")
        info = media.summarise(raw)
        if not info["video"]:
            raise media.Busy("This channel is not sending any video")
        stream = next((s for s in raw.get("streams", []) if s.get("codec_type") == "video"), {})
        frames = [f for f in raw.get("frames", []) if f.get("media_type") == "video"]
        interlaced = stream.get("field_order") in ("tt", "bb", "tb", "bt") or (
            bool(frames)
            and sum(int(f.get("interlaced_frame") or 0) for f in frames) * 2 > len(frames)
        )
        self.probes[channel["id"]] = (time.time(), info, interlaced)
        return info, interlaced

    # -- watching --

    def watch(self, channel_id: str, viewer: str, deinterlaces: bool = False) -> Stream:
        """Join the channel's stream, starting it if nobody is watching. deinterlaces: the
        screen does it in hardware (TVs), so interlaced broadcasts can be copied."""
        channel = self.catalog.by_id.get(channel_id)
        if not channel:
            raise KeyError(channel_id)
        with self.lock:
            stream = self._for_channel(channel_id)
            if stream:
                stream.viewers[viewer] = time.time()
                self._leave_others(viewer, keep=stream.id)
                return stream
            # Switching channel frees this viewer's old one first.
            freed = self._leave_others(viewer)
            self._check_limit()
        try:
            if freed:
                time.sleep(1)  # providers take a moment to notice a dropped connection
            info, interlaced = self.probe(channel)
        except media.Busy as err:
            if not (freed or "refused" in str(err).lower()):
                raise
            time.sleep(2)  # one more try: the provider may still count the old connection
            info, interlaced = self.probe(channel)
        v = info["video"][0]
        pix = v.get("pix_fmt") or ""
        reasons = []
        video = "copy"
        if v["codec"] != "h264" or v.get("bit_depth", 8) > 8 or "422" in pix or "444" in pix:
            video = "encode"
            reasons.append(f"{v['codec'].upper()} video is converted to H.264 for every screen")
        elif interlaced and deinterlaces:
            reasons.append("Interlaced H.264 is copied unchanged; the TV smooths it itself")
        elif interlaced:
            video = "encode"
            reasons.append(
                "The broadcast is interlaced, so it is converted to smooth 50 fps progressive video"
            )
        else:
            reasons.append("H.264 video is copied from the provider unchanged")
        with self.lock:
            existing = self._for_channel(channel_id)  # someone else started it while we probed
            if existing:
                existing.viewers[viewer] = time.time()
                return existing
            self._check_limit()
            if video == "encode":
                live_encodes = sum(
                    1
                    for x in self.items.values()
                    if x.video == "encode" and not x.error and not x.stopped
                )
                if self.transcodes() + live_encodes >= self.max_transcodes:
                    raise Busy(
                        "All conversion slots are in use by other playback. Try again shortly."
                    )
            sid = secrets.token_hex(8)
            folder = self.root / sid
            folder.mkdir(parents=True)
            stream = Stream(
                sid,
                channel,
                folder,
                video,
                reasons,
                info,
                {viewer: time.time()},
                interlaced,
                hwaccel=self.hwaccel if video == "encode" else "none",
            )
            self.items[sid] = stream
            try:
                self._spawn(stream)
            except OSError as error:
                self.items.pop(sid, None)
                shutil.rmtree(folder, ignore_errors=True)
                raise Busy("FFmpeg could not be started") from error
        return stream

    def _check_limit(self):
        n = self.catalog.max_connections
        active = [s for s in self.items.values() if not s.error and not s.stopped]
        if len(active) >= n:
            busy = ", ".join(s.channel["name"] for s in active)
            raise Busy(
                f"Your provider allows {n} channel{'s' if n != 1 else ''} at a time and "
                f"{busy} is being watched. Join that channel, or wait until it ends."
            )

    def _for_channel(self, channel_id: str) -> Stream | None:
        return next(
            (
                s
                for s in self.items.values()
                if s.channel["id"] == channel_id and not s.error and not s.stopped
            ),
            None,
        )

    def _leave_others(self, viewer: str, keep: str | None = None) -> bool:
        freed = False
        for s in list(self.items.values()):
            if s.id != keep and viewer in s.viewers:
                del s.viewers[viewer]
                if not s.viewers:
                    self.stop(s.id)
                    freed = True
        return freed

    def _spawn(self, s: Stream):
        cmd = live_command(
            self.ffmpeg, s.channel["url"], s.info, s.video, s.hwaccel, self.device,
            s.interlaced, resume=s.restarts > 0,
        )  # fmt: skip
        shown = " ".join(cmd).replace(s.channel["url"], "<channel url>")
        log.info("Live %s (%s, %s, hw=%s): %s", s.id, s.channel["name"], s.video, s.hwaccel, shown)
        s.last_spawn = time.time()
        with open(s.dir / "ffmpeg.log", "ab") as logfile:
            s.process = subprocess.Popen(
                cmd, cwd=s.dir, stdin=subprocess.DEVNULL, stdout=logfile, stderr=logfile
            )
        threading.Thread(target=self._watch_process, args=(s, s.process), daemon=True).start()

    def _watch_process(self, s: Stream, process: subprocess.Popen):
        code = process.wait()
        with self.lock:
            if s.stopped or process is not s.process:
                return
            if s.video == "encode" and s.hwaccel != "none" and not list(s.dir.glob("seg*.ts")):
                log.warning(
                    "Live %s hardware encode (%s) failed before first segment; falling back to software",
                    s.id,
                    s.hwaccel,
                )
                s.hwaccel = "none"
                for p in list(s.dir.iterdir()):
                    if p.name != "ffmpeg.log":
                        try:
                            if p.is_dir():
                                shutil.rmtree(p, ignore_errors=True)
                            else:
                                p.unlink(missing_ok=True)
                        except OSError:
                            pass
                try:
                    self._spawn(s)
                except OSError as error:
                    s.error = str(error)
                    s.failed_at = time.time()
                    log.error("Live %s failed: %s", s.id, s.error)
                return
            # Providers drop connections all the time. Carry on in the same playlist, unless
            # the channel keeps failing straight away.
            fast = time.time() - s.last_spawn < 20
            s.fast_restarts = (s.fast_restarts + 1) if fast else 0
            if s.restarts < 50 and s.fast_restarts < 3 and s.viewers:
                s.restarts += 1
            else:
                s.error = self._tail(s) or f"FFmpeg exited with code {code}"
                s.failed_at = time.time()
                log.error("Live %s failed: %s", s.id, s.error)
                return
        log.warning("Live %s ended (code %s); reconnecting", s.id, code)
        time.sleep(2)
        with self.lock:
            if not s.stopped and s.viewers:
                try:
                    self._spawn(s)
                except OSError as error:
                    s.error = str(error)
                    s.failed_at = time.time()
                    log.error("Live %s failed: %s", s.id, s.error)

    def _tail(self, s: Stream) -> str:
        try:
            text = (s.dir / "ffmpeg.log").read_text(errors="replace").strip()
        except OSError:
            return ""
        return self.scrub("\n".join(text.splitlines()[-4:]), s.channel["url"])

    def scrub(self, text: str, url: str = "") -> str:
        """FFmpeg's messages without the provider's login (it can print redirected URLs)."""
        return _scrub_text(text, self.catalog.account(), url)

    def get(self, sid: str, viewer: str | None = None) -> Stream | None:
        with self.lock:
            s = self.items.get(sid)
            if s and viewer and not s.error and not s.stopped:
                s.viewers[viewer] = time.time()
            return s

    def leave(self, sid: str, viewer: str):
        with self.lock:
            s = self.items.get(sid)
            if s and s.viewers.pop(viewer, None) is not None and not s.viewers:
                self.stop(sid)

    def stop(self, sid: str):
        with self.lock:
            s = self.items.pop(sid, None)
            if not s:
                return
            s.stopped = True
        if s.process and s.process.poll() is None:
            s.process.kill()
            try:
                s.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        shutil.rmtree(s.dir, ignore_errors=True)

    def stop_all(self):
        self.stopping.set()
        for sid in list(self.items):
            self.stop(sid)

    def cleanup(self, idle: float = VIEWER_SECONDS) -> int:
        now = time.time()
        cutoff, stopped = now - idle, 0
        with self.lock:
            for s in list(self.items.values()):
                for viewer, seen in list(s.viewers.items()):
                    if seen < cutoff:
                        del s.viewers[viewer]
                if not s.viewers or (s.error and s.failed_at and now - s.failed_at > 30):
                    log.info("Nobody is watching %s any more", s.channel["name"])
                    self.stop(s.id)
                    stopped += 1
        return stopped

    def _reaper(self):
        while not self.stopping.wait(10):
            try:
                self.cleanup()
            except Exception:  # keep the thread alive
                log.exception("Live cleanup failed")

    def wait_ready(self, s: Stream, timeout: float = 30) -> bool:
        """True once the playlist holds two segments: enough for a player to start smoothly."""
        deadline = time.time() + timeout
        playlist = s.dir / "index.m3u8"
        while time.time() < deadline:
            if s.error or s.stopped:
                return False
            try:
                if playlist.read_text(errors="ignore").count("#EXTINF") >= 2:
                    return True
            except OSError:
                pass
            time.sleep(0.25)
        return False
