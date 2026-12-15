"""Settings come from environment variables so Docker and local runs share one path."""

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DATABASE = "data/media.sqlite"
# The database's name before the app was renamed from Mediawan to Media.
LEGACY_DATABASE = "mediawan.sqlite"


def _database(env) -> Path:
    """MEDIA_DB, else the older MEDIAWAN_DB, else data/media.sqlite.

    An install from before the rename keeps its database where it is: when the chosen file is
    named media.sqlite, does not exist yet, and a mediawan.sqlite sits beside it, that old file
    is used in place. Nothing is moved, so an older image still finds it after a rollback.
    """
    path = Path(env.get("MEDIA_DB") or env.get("MEDIAWAN_DB") or DEFAULT_DATABASE).resolve()
    legacy = path.with_name(LEGACY_DATABASE)
    if path.name == Path(DEFAULT_DATABASE).name and not path.exists() and legacy.exists():
        return legacy
    return path


def _paths(value: str) -> list[Path]:
    return [Path(p).resolve() for p in value.split(os.pathsep) if p.strip()]


def _guides(value: str | None) -> list[str] | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.lower() in ("none", "false", "off"):
        return []
    return [u.strip() for u in raw.split(",") if u.strip()]


@dataclass
class Config:
    database: Path = Path(DEFAULT_DATABASE)
    runtime: Path = Path(".runtime")
    library_roots: list[Path] = field(default_factory=list)
    admin_email: str = ""
    admin_password: str = ""
    secure_cookie: bool = False
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    # "none" = software x264, "qsv" = Intel QuickSync (the NAS's N100), "vaapi" = generic VA-API
    hwaccel: str = "none"
    max_transcodes: int = 2
    scan_interval: int = 6 * 3600
    catalog_url: str = "https://v3-cinemeta.strem.io"
    metadata_online: bool = True
    # Search and stream anime from AniList + MegaPlay (see online.py)
    online_anime: bool = True
    # Online movies and TV over BitTorrent (see torrent.py): the torrent sidecar's address
    # (torrentd.py, inside the VPN container's network; empty = off) and the key both share,
    # and where releases are listed.
    torrent_url: str = ""
    torrent_key: str = ""
    torrentio_url: str = "https://torrentio.strem.fun"
    torrent_fallback_seconds: float = 6
    # DEVELOPMENT ONLY: an IMDb id whose releases are replaced by the free film Sintel.
    torrent_dev_sintel: str = ""
    # Release groups the streaming filter trusts; empty = release_rules.TRUSTED_GROUPS.
    torrent_trusted_groups: list[str] = field(default_factory=list)
    # Where downloads are saved (downloads.py): the library's TV and Movies folders,
    # mounted writable at these paths only. None = that kind of download is off.
    download_dir: Path | None = None
    movie_download_dir: Path | None = None
    # Subtitle languages offered on every title; missing ones are machine-translated by the
    # LibreTranslate server at translate_url (see translate.py). Empty url = no translation.
    subtitle_languages: list[str] = field(default_factory=lambda: ["ar", "da", "pt"])
    # Look up text subtitles online for releases that lack them (see subsource.py).
    subtitles_online: bool = True
    translate_url: str = ""
    translate_api_key: str = ""
    # Live sports from an IPTV provider (see live.py, sports.py). The folder holds the channel
    # list with the provider's login; empty = "live-tv" beside the database, as in v2.
    live_tv: bool = True
    live_dir: Path | None = None
    live_guides: list[str] | None = None  # None = the default epgshare01 guides
    live_fixtures: bool = True

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Config":
        env = os.environ if env is None else env
        return cls(
            database=_database(env),
            runtime=Path(env.get("TRANSCODE_DIR", ".runtime")).resolve(),
            library_roots=_paths(env.get("LIBRARY_ROOTS", "")),
            admin_email=env.get("ADMIN_EMAIL", ""),
            admin_password=env.get("ADMIN_PASSWORD", ""),
            secure_cookie=env.get("COOKIE_SECURE") == "true",
            ffmpeg=env.get("FFMPEG_PATH", "ffmpeg"),
            ffprobe=env.get("FFPROBE_PATH", "ffprobe"),
            hwaccel=env.get("HWACCEL", "none"),
            max_transcodes=max(1, int(env.get("MAX_TRANSCODES", "2"))),
            scan_interval=int(env.get("SCAN_INTERVAL_SECONDS", str(6 * 3600))),
            catalog_url=env.get("CINEMETA_BASE", "https://v3-cinemeta.strem.io"),
            metadata_online=env.get("METADATA_ONLINE", "true") != "false",
            online_anime=env.get("ONLINE_ANIME", "true") != "false",
            torrent_url=env.get("TORRENT_URL", "").strip(),
            torrent_key=env.get("TORRENT_KEY", ""),
            torrentio_url=env.get("TORRENTIO_URL", "https://torrentio.strem.fun"),
            torrent_fallback_seconds=min(60.0, max(2.0, float(env.get("TORRENT_FALLBACK_SECONDS", "6")))),
            torrent_dev_sintel=env.get("TORRENT_DEV_SINTEL", "").strip(),
            torrent_trusted_groups=[
                g.strip() for g in env.get("TORRENT_TRUSTED_GROUPS", "").split(",") if g.strip()
            ],
            download_dir=Path(env["DOWNLOAD_DIR"]).resolve() if env.get("DOWNLOAD_DIR", "").strip() else None,
            movie_download_dir=(
                Path(env["MOVIE_DOWNLOAD_DIR"]).resolve()
                if env.get("MOVIE_DOWNLOAD_DIR", "").strip()
                else None
            ),
            subtitle_languages=[
                code.strip().lower()
                for code in env.get("SUBTITLE_LANGUAGES", "ar,da,pt").split(",")
                if code.strip()
            ],
            subtitles_online=env.get("SUBTITLES_ONLINE", "true") != "false",
            translate_url=env.get("TRANSLATE_URL", ""),
            translate_api_key=env.get("TRANSLATE_API_KEY", ""),
            live_tv=env.get("LIVE_TV", "true") != "false",
            live_dir=(
                Path(env["LIVE_TV_DIR"].strip()).resolve()
                if (env.get("LIVE_TV_DIR") or "").strip()
                else None
            ),
            live_guides=_guides(env.get("LIVE_GUIDES")),
            live_fixtures=env.get("LIVE_FIXTURES", "true") != "false",
        )
