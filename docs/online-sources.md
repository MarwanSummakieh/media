# Online sources

Media is a server for your own files. It can also search and play from the online sources
below. Some of them (torrents, third-party anime streams) may not be legal to use where you
live; you are responsible for how you use them. Each can be turned off in the settings.

- **Online anime.** Search also asks AniList, and anime it finds plays from MegaPlay (the old
  HiAnime library), subtitled or dubbed, with Skip Intro and resume. MegaPlay's servers only
  answer requests carrying their own Referer, which browsers cannot send, so the server fetches
  the playlists, segments and subtitles and passes them through unchanged (never re-encoded).
  Proxied links are signed, so the server cannot be used to fetch anything else.
- **Online films and series over BitTorrent**, through the VPN. Title pages from search offer
  one Play with the quality beside it (1080p and 4K; 720p or SD instead of 1080p for older
  series that have nothing sound at 1080p).
  Releases come from Torrentio by IMDb id and are checked and ranked (`release_rules.py`):
  untouched service WEB-DLs first, a season kept on one group or pack, re-encodes, dubs,
  other-language releases, upscales, Dolby-Vision-only and sign-language versions last; films
  may also come from Blu-ray, series only when no WEB-DL of that episode exists. A release
  labelled with a year outside the title's own is never offered, and a film file whose real
  length is far from the catalog runtime is rejected for good and the next release played.
  A streaming filter (Settings > Streaming, on by default) tries releases from trusted groups
  first (`TORRENT_TRUSTED_GROUPS`, or the list in `release_rules.py`) and reads each file's
  subtitle tracks before playing, moving on when the viewer's subtitle language is missing;
  when nothing passes, the best release still plays with a warning.
- **Library downloads of movies and TV seasons** (administrators): Download on a movie page saves
  the film into the library's Movies folder (`MOVIE_DOWNLOAD_DIR`) as
  `Movie (Year)/Movie (Year).mkv`, and Download season on a show page saves every aired episode
  into the library's TV folder (`DOWNLOAD_DIR`) as `Show (Year)/Season NN/Show - SxxEyy.mkv`, one
  file at a time, through the torrent engine inside the VPN. Those folders are the only places
  the app writes to your media. Releases are chosen exactly as for streaming, including the
  older-series rules (720p or SD when nothing sound exists at 1080p), wrong-film checks, and the
  streaming filter. Progress, cancel and retry are under Admin > Downloads.
- **A film you stream is kept**: once a film has been streaming for three minutes it is saved
  into the Movies folder from the release being watched, without downloading anything twice
  and without interrupting the stream (it shows under Admin > Downloads, where it can be
  cancelled). From then on its page plays the library's copy, at the place you left the stream,
  and it continues in the library's Continue Watching rail. Trying a film out for less than that
  keeps nothing, and episodes are not kept: seasons are downloaded by the season.
- **Anime** found through Cinemeta plays through the anime pages (AniList + MegaPlay), not
  torrents: search lists it under Anime, and its film/TV page sends you there.
  Opening a title page prepares the stream, so play usually starts at once; while it connects
  the player says what is happening (finding sources, connecting to N peers, buffering N%),
  a slow release is raced against the next one, and every failure is a screen with a next
  step. The engine (`torrentd.py`) is a separate service inside the vpn container's network,
  so torrent traffic has no route but the tunnel; it refuses to start torrents when no tunnel
  is up, fetches the pieces the player needs first (a seek moves the window at once), and
  keeps its data in a capped cache that is deleted when a stream stops or idles.
- **Subtitles.** For releases that only carry picture subtitles, or lack a wanted language, text
  subtitles are looked up by IMDb id in the public OpenSubtitles catalogue Stremio uses, and at
  YIFY Subtitles for films (`subsource.py`; `SUBTITLES_ONLINE=false` turns this off).

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `ONLINE_ANIME` | `true` | Anime search and streaming from AniList + MegaPlay; `false` turns it off |
| `TORRENT_URL` | *(none)* | The torrent service (`http://vpn:8792` in the compose file); empty turns torrent streaming off |
| `TORRENT_KEY` | *(none)* | Shared by the web app and the torrent service; required by the service |
| `TORRENTIO_URL` | `https://torrentio.strem.fun` | Where releases are listed |
| `TORRENT_TRUSTED_GROUPS` | *(built-in list)* | Release groups the streaming filter tries first, comma-separated |
| `DOWNLOAD_DIR`, `MOVIE_DOWNLOAD_DIR` | *(none; compose: `/downloads`, `/downloads-movies`)* | Where TV season and movie downloads are saved; empty turns that kind of download off |
| `TORRENT_FALLBACK_SECONDS` | `6` | Wait for a release's file list before racing the next one (2–60) |
| `TORRENT_CACHE_GB`, `TORRENT_MIN_FREE_GB` | `60`, `10` | Torrent service: cache cap, and free space it always leaves |
| `TORRENT_UPLOAD_KBPS` | `1024` | Torrent service: upload limit (0 = none) |
| `TORRENT_REQUIRE_VPN` | `true` | Torrent service: refuse to start torrents unless a tunnel interface (`tun*`, `wg*`…) is up. `false` only for development |
| `TORRENT_INTERFACE`, `TORRENT_BIND_TUNNEL` | *(any tunnel)*, `true` | Torrent service: which tunnel to require, and whether libtorrent binds its sockets to it |

## Files

| File | Role |
| --- | --- |
| `media_server/torrent.py` | Torrent releases (Torrentio), streams with fallback, wrong-film rejection, season locks |
| `media_server/release_rules.py` | Which release to stream: the hard rules and the ranking (pure functions) |
| `media_server/catalog.py` | Online films and TV: Cinemeta search and details, per-viewer progress |
| `media_server/downloads.py` | Library downloads of TV seasons and movies, one job at a time |
| `media_server/online.py` | Online anime: AniList search, MegaPlay streams, signed pass-through proxy |
| `media_server/subsource.py` | Text subtitles from OpenSubtitles (Stremio's catalogue) and YIFY Subtitles |
| `media_server/torrentd.py` | The torrent engine service: libtorrent, piece priorities, HTTP with ranges, tunnel check |
