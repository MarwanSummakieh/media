"""HTTP routes for live sports (channels, schedule, live streams) and their admin page."""

import hashlib
import logging
import math
import secrets
import threading
import time

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from . import live, sports
from .auth import admin_user, current_user
from .config import Config

log = logging.getLogger("media_server.live")


def _scrub(text: str) -> str:
    return live._scrub_text(str(text))


def image_mime(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    trimmed = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if trimmed.startswith(b"<svg") or (trimmed.startswith(b"<?xml") and b"<svg" in trimmed):
        return "image/svg+xml"
    return None


def start(state, config: Config, background: bool, client=None, fixtures_client=None):
    """Create the live TV services on app start-up."""
    # httpx logs every request URL at INFO, and an Xtream provider's URLs carry its password.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    state.guide_stop = threading.Event()
    state._live_owned_clients = []
    if not config.live_tv:
        state.live = state.guide = state.fixtures = state.streams = None
        return
    folder = config.live_dir or config.database.parent / "live-tv"
    state.live = live.Catalog(folder, client=client)
    state.guide = sports.Guide(
        folder,
        state.live,
        sports.DEFAULT_GUIDES if config.live_guides is None else config.live_guides,
        client=client,
    )
    state.fixtures = sports.Fixtures(client=fixtures_client) if config.live_fixtures else None
    if client is None:
        state._live_owned_clients.extend([state.live.client, state.guide.client])
    if fixtures_client is None and state.fixtures:
        state._live_owned_clients.append(state.fixtures.client)
    state.streams = live.Streams(
        state.live,
        config.ffmpeg,
        config.ffprobe,
        config.runtime,
        config.hwaccel,
        transcodes=lambda: sum(
            1 for s in list(state.sessions.items.values()) if s.plan.mode == "transcode"
        ),
        max_transcodes=config.max_transcodes,
    )
    if background and config.live_tv:

        def loop():
            while not state.guide_stop.is_set():
                if state.live.channels and state.guide.stale():
                    try:
                        state.guide.refresh()
                    except Exception as error:  # noqa: BLE001 - keep the loop alive
                        log.error("Guide refresh failed: %s", _scrub(error))  # no URLs in logs
                state.guide_stop.wait(900)

        threading.Thread(target=loop, name="media-guide", daemon=True).start()


def stop(state):
    state.guide_stop.set()
    if state.streams:
        state.streams.stop_all()
    for c in getattr(state, "_live_owned_clients", []):
        try:
            c.close()
        except (httpx.HTTPError, OSError) as error:
            log.debug("Closing live HTTP client failed: %s", error)


def routes(app: FastAPI, config: Config, art):
    """art(state, url) -> FileResponse for a cached remote image."""

    def st(request: Request):
        state = request.app.state
        if not config.live_tv:
            raise HTTPException(404, "Live TV is turned off (LIVE_TV=false)")
        return state

    def viewer(user: dict, client) -> str:
        return f"{user['id']}:{str(client or 'web')[:40]}"

    @app.get("/api/live")
    def live_status(request: Request, user=Depends(current_user)):
        if not config.live_tv:
            return {"enabled": False}
        s = request.app.state
        with s.streams.lock:
            active = [x for x in s.streams.items.values() if not x.error and not x.stopped]
            watching = [
                {"channel": live.public(x.channel), "viewers": len(x.viewers)} for x in active
            ]
        return {
            "enabled": True,
            "channels": len(s.live.channels),
            "languages": s.live.languages(),
            "sports": live.SPORTS,
            "max_connections": s.live.max_connections,
            "guide": {
                "updated": s.guide.data.get("updated") or None,
                "channels": len(s.guide.data["programmes"]),
            },
            "watching": watching,
        }

    @app.get("/api/live/channels")
    def live_channels(
        request: Request, q: str = "", language: str = "", offset: int = 0, limit: int = 60,
        user=Depends(current_user),
    ):  # fmt: skip
        s = st(request)
        found = s.live.search(q, language, max(1, min(limit, 200)), max(offset, 0))
        for c in found["channels"]:
            c["now"] = s.guide.now(c["id"])
        return found

    @app.get("/api/live/schedule")
    async def live_schedule(
        request: Request, start: float, end: float, language: str = "", user=Depends(current_user)
    ):
        s = st(request)
        if (
            not (math.isfinite(start) and math.isfinite(end))
            or not (0 <= start < 4102444800)
            or not (0 < end - start <= 3 * 86400)
        ):
            raise HTTPException(400, "Ask for at most three days at a time")
        try:
            events = await run_in_threadpool(
                sports.schedule, s.guide, s.fixtures, s.live, start, end, language
            )
        except (OSError, OverflowError, ValueError) as error:
            raise HTTPException(400, str(error)) from error
        return {"events": events, "guide_updated": s.guide.data.get("updated") or None}

    @app.get("/api/live/channels/{channel_id}/guide")
    def channel_guide(channel_id: str, request: Request, user=Depends(current_user)):
        s = st(request)
        channel = s.live.by_id.get(channel_id)
        if not channel:
            raise KeyError(channel_id)
        now = time.time()
        upcoming = [p for p in s.guide.programmes(channel_id) if p[1] > now][:12]
        return {
            "channel": live.public(channel),
            "programmes": [
                {"start": p[0], "stop": p[1], "title": p[2], "desc": p[3]} for p in upcoming
            ],
        }

    @app.post("/api/live/watch")
    async def watch(request: Request, body: dict = Body(...), user=Depends(current_user)):
        s = st(request)
        key = viewer(user, body.get("client"))
        stream = await run_in_threadpool(
            s.streams.watch, str(body.get("channel_id")), key, bool(body.get("tv"))
        )
        ready = await run_in_threadpool(s.streams.wait_ready, stream, 30)
        if not ready:
            error = stream.error
            s.streams.leave(stream.id, key)
            raise HTTPException(
                502,
                "The channel stopped before it started playing" + (f": {error}" if error else ""),
            )
        channel = stream.channel
        programme = s.guide.now(channel["id"])
        return {
            "mode": "live",
            "live": {
                "stream": stream.id,
                "channel": live.public(channel),
                "programme": programme,
                "viewers": len(stream.viewers),
            },
            "item": {
                "id": None,
                "title_name": channel["name"],
                "label": "Live",
                "name": programme["title"] if programme else channel.get("group") or "",
            },
            "url": f"/api/live/stream/{stream.id}/index.m3u8",
            "session": None,
            "hwaccel": stream.hwaccel if stream.video == "encode" else "none",
            "start": 0.0,
            "position": 0.0,
            "duration": 0,
            "reasons": stream.reasons
            + [
                "Shared with everyone watching this channel"
                if len(stream.viewers) > 1
                else "One provider connection, shared if others join this channel"
            ],
            "audio_index": None,
            "audio": [],
            "subtitles": [],
            "preferences": s.library.preferences(user["id"]),
            "next": None,
        }

    @app.get("/api/live/stream/{sid}/{name}")
    def live_file(sid: str, name: str, request: Request, user=Depends(current_user)):
        if not live.LIVE_FILE.match(name):
            raise HTTPException(404)
        s = st(request)
        stream = s.streams.get(sid)
        if not stream:
            raise HTTPException(404, "This live stream has ended")
        path = stream.dir / name
        if name == "index.m3u8":
            text = None
            for attempt in range(3):
                try:
                    text = path.read_text(errors="ignore")
                    break
                except OSError as error:
                    if attempt == 2:
                        raise HTTPException(404, "Not ready") from error
                    time.sleep(0.03)
            return Response(
                text,
                media_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store"},
            )
        try:
            if not path.is_file():
                raise HTTPException(404, "Segment gone")
        except OSError as error:
            raise HTTPException(404, "Segment gone") from error
        return FileResponse(path, media_type="video/mp2t")

    @app.post("/api/live/streams/{sid}/ping")
    def live_ping(
        sid: str, request: Request, body: dict = Body(default={}), user=Depends(current_user)
    ):
        s = st(request)
        stream = s.streams.get(sid, viewer(user, body.get("client")))
        if not stream:
            raise HTTPException(404, "This live stream has ended")
        return {
            "error": stream.error,
            "viewers": len(stream.viewers),
            "programme": s.guide.now(stream.channel["id"]),
        }

    @app.delete("/api/live/streams/{sid}")
    def live_leave(sid: str, request: Request, client: str = "", user=Depends(current_user)):
        st(request).streams.leave(sid, viewer(user, client))
        return {"ok": True}

    def _logo(s, url: str | None):
        if not url or not url.startswith(("http://", "https://")):
            raise HTTPException(404, "No logo")
        target = s.metadata.art_dir / (hashlib.sha1(url.encode()).hexdigest() + ".img")
        if not target.exists():
            try:
                response = s.live.client.get(url)
                response.raise_for_status()
            except httpx.HTTPError as error:
                raise HTTPException(404, "No logo") from error
            content = response.content
            ctype = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if not content or not (
                ctype.startswith("image/") or image_mime(content[:512]) is not None
            ):
                raise HTTPException(404, "No logo")
            s.metadata.art_dir.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(f"{target.stem}.{secrets.token_hex(4)}.part")
            partial.write_bytes(content)
            partial.replace(target)
        try:
            with open(target, "rb") as f:
                head = f.read(512)
        except OSError as error:
            raise HTTPException(404, "No logo") from error
        kind = image_mime(head) or "image/jpeg"
        return FileResponse(
            target, media_type=kind, headers={"Cache-Control": "private, max-age=604800"}
        )

    @app.get("/api/live/logo/{channel_id}")
    def logo(channel_id: str, request: Request, user=Depends(current_user)):
        s = st(request)
        channel = s.live.by_id.get(channel_id)
        if not channel or not channel.get("logo"):
            raise HTTPException(404, "No logo")
        return _logo(s, channel["logo"])

    # ---- admin --------------------------------------------------------------------------

    def overview(s) -> dict:
        data = s.live.data
        account = s.live.status() if s.live.channels else None
        if account and account.get("error"):
            account = {
                **account,
                "error": live._scrub_text(_scrub(account["error"]), s.live.account()),
            }
        with s.streams.lock:
            streams = [x.public() for x in s.streams.items.values()]
        return {
            "name": data.get("name"),
            "imported": data.get("importedAt"),
            "channels": len(s.live.channels),
            "max_connections": s.live.max_connections,
            "account": account,
            "guide": {
                "updated": s.guide.data.get("updated") or None,
                "running": s.guide.running,
                "sources": [
                    # Scrubbed again on the way out: a guide.json saved by an older version
                    # may hold a provider URL with its password in an error message.
                    {**src, "error": _scrub(src["error"])} if src.get("error") else src
                    for src in s.guide.data.get("sources") or []
                ],
                "channels": len(s.guide.data["programmes"]),
            },
            "fixtures": bool(s.fixtures),
            "streams": streams,
            "folder": str(s.live.folder),
        }

    @app.get("/api/admin/live")
    async def admin_live(request: Request, _=Depends(admin_user)):
        s = st(request)
        return await run_in_threadpool(overview, s)

    def _refresh_guide(s):
        try:
            s.guide.refresh()
        except Exception as error:  # noqa: BLE001 - background thread
            log.error("Guide refresh failed: %s", _scrub(error))

    def _after_import(s):
        with s.streams.lock:
            stale = [
                sid
                for sid, stream in s.streams.items.items()
                if stream.channel["id"] not in s.live.by_id
            ]
        for sid in stale:
            s.streams.stop(sid)
        threading.Thread(target=_refresh_guide, args=(s,), daemon=True).start()

    @app.post("/api/admin/live/xtream")
    async def import_xtream(request: Request, body: dict = Body(...), _=Depends(admin_user)):
        s = st(request)
        account = s.live.account() or {}
        server = str(body.get("server") or "").strip().rstrip("/")
        password = body.get("password") or (
            account.get("password") if server == account.get("server") else ""
        )
        if not (server and body.get("username") and password):
            raise HTTPException(400, "Enter the server, username and password")
        try:
            count = await run_in_threadpool(
                s.live.import_xtream,
                server,
                str(body["username"]),
                str(password),
                bool(body.get("everything")),
            )
        except Exception as error:  # network trouble reads better than a 500
            if isinstance(error, ValueError):
                raise
            raise HTTPException(502, "Could not reach the provider") from error
        _after_import(s)
        return {"channels": count}

    @app.post("/api/admin/live/m3u")
    async def import_m3u(request: Request, body: dict = Body(...), _=Depends(admin_user)):
        s = st(request)
        text = str(body.get("text") or "")
        if len(text) > 30 * 1024 * 1024:
            raise HTTPException(413, "That playlist is larger than 30 MB")
        count = await run_in_threadpool(s.live.import_m3u, text, body.get("name") or "Playlist")
        _after_import(s)
        return {"channels": count}

    @app.post("/api/admin/live/settings")
    def live_settings(request: Request, body: dict = Body(...), _=Depends(admin_user)):
        s = st(request)
        if "max_connections" in body:
            try:
                value = int(body["max_connections"])
            except (TypeError, ValueError) as error:
                raise HTTPException(400, "Enter a whole number for max connections") from error
            s.live.set_max_connections(value)
        return {"max_connections": s.live.max_connections}

    @app.post("/api/admin/live/guide")
    def refresh_guide(request: Request, _=Depends(admin_user)):
        s = st(request)
        if not s.live.channels:
            raise HTTPException(409, "Import channels first")
        if not s.guide.running:
            threading.Thread(target=_refresh_guide, args=(s,), daemon=True).start()
        return {"started": True}

    @app.delete("/api/admin/live/streams/{sid}")
    def end_stream(sid: str, request: Request, _=Depends(admin_user)):
        st(request).streams.stop(sid)
        return {"ok": True}
