"""Live sports: channel import, guide matching, the schedule, and shared live streams."""

import functools
import gzip
import http.server
import json
import shutil
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from media_server import live, sports
from media_server.app import create_app
from media_server.config import Config

from .conftest import needs_ffmpeg

ADMIN = {"email": "admin@example.test", "password": "correct horse battery"}
SERVER = "http://iptv.example:8080"
USER, PASSWORD = "viewer1", "s3cretpass"
NOW = time.time()
KICKOFF = int(NOW // 3600 * 3600)  # this hour, so the match is on now


def xmltv_time(t: float) -> str:
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(t))


GUIDE = f"""<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="SkySpMainEvHD.uk"><display-name>SkySpMainEvHD</display-name></channel>
  <channel id="SkySp.PL.HD.uk"><display-name>SkySp PL HD</display-name></channel>
  <channel id="beIN_SPORTS1_DIGITAL_Mono_EN.bein"><display-name>beIN_SPORTS1_DIGITAL_Mono_EN</display-name></channel>
  <channel id="Sky.Sport.1.HD.de"><display-name>Sky Sport 1 HD</display-name></channel>
  <programme start="{xmltv_time(KICKOFF - 1800)}" stop="{xmltv_time(KICKOFF + 7200)}" channel="SkySp.PL.HD.uk">
    <title>Live Premier League</title><desc>Arsenal v Chelsea. Coverage from the Emirates.</desc>
  </programme>
  <programme start="{xmltv_time(KICKOFF - 600)}" stop="{xmltv_time(KICKOFF + 6600)}" channel="beIN_SPORTS1_DIGITAL_Mono_EN.bein">
    <title>Arsenal v Chelsea</title><desc>Premier League</desc>
  </programme>
  <programme start="{xmltv_time(KICKOFF)}" stop="{xmltv_time(KICKOFF + 3600)}" channel="SkySpMainEvHD.uk">
    <title>Live MotoGP</title><desc>The Grand Prix of Malaysia. Qualifying.</desc>
  </programme>
  <programme start="{xmltv_time(KICKOFF)}" stop="{xmltv_time(KICKOFF + 3600)}" channel="Sky.Sport.1.HD.de">
    <title>Live: Bundesliga Highlights</title><desc>Alle Tore.</desc>
  </programme>
</tv>
"""

STREAMS = [
    ("1", "UK: SKY SPORTS MAIN EVENT UHD", "10"),
    ("2", "UK: SKY SPORTS PREMIER LEAGUE HD", "10"),
    ("3", "4K BEIN SPORTS 1", "20"),
    ("4", "DE : Sky Sport 1 HD", "30"),
    ("5", "US: Sky Sports Main Event", "40"),  # same name, another country: not matched
    ("6", "Cartoon Network", "50"),  # not a sports category: skipped by default
]
CATEGORIES = {
    "10": "United Kingdom - SKY SPORTS",
    "20": "Arabic / MENA - BEIN SPORTS",
    "30": "DE| SPORT",
    "40": "US| SPORTS",
    "50": "KIDS",
}


def espn(day_events):
    return {"leagues": [{"name": "English Premier League"}], "events": day_events}


ESPN_MATCH = {
    "id": "740001",
    "name": "Chelsea at Arsenal",
    "date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(KICKOFF)),
    "status": {"type": {"state": "in", "shortDetail": "23'"}},
    "competitions": [
        {
            "date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(KICKOFF)),
            "competitors": [
                {"homeAway": "home", "score": "1",
                 "team": {"displayName": "Arsenal", "shortDisplayName": "Arsenal", "name": "Arsenal",
                          "logo": "https://a.espncdn.com/ars.png"}},
                {"homeAway": "away", "score": "0",
                 "team": {"displayName": "Chelsea", "shortDisplayName": "Chelsea", "name": "Chelsea",
                          "logo": "https://a.espncdn.com/che.png"}},
            ],
        }
    ],
}  # fmt: skip


class Provider:
    """An Xtream Codes provider, an XMLTV guide host and ESPN, on one mock transport."""

    def __init__(self):
        self.requests: list[str] = []
        self.stream_base = SERVER

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.requests.append(str(url))
        if url.path == "/player_api.php":
            if url.params.get("password") != PASSWORD:
                return httpx.Response(200, json={"user_info": {"auth": 0}})
            action = url.params.get("action")
            if action == "get_live_categories":
                return httpx.Response(
                    200,
                    json=[{"category_id": k, "category_name": v} for k, v in CATEGORIES.items()],
                )
            if action == "get_live_streams":
                return httpx.Response(
                    200,
                    json=[
                        {"stream_id": sid, "name": name, "category_id": cat, "stream_icon": ""}
                        for sid, name, cat in STREAMS
                    ],
                )
            return httpx.Response(
                200,
                json={"user_info": {"auth": 1, "status": "Active", "exp_date": "1794086219",
                                    "max_connections": "1", "active_cons": "0"}},
            )  # fmt: skip
        if url.path == "/xmltv.php":
            return httpx.Response(404, text="no guide")
        if url.host == "guides.example":
            return httpx.Response(200, content=gzip.compress(GUIDE.encode()))
        if url.host == "site.api.espn.com":
            day = url.params.get("dates")
            today = time.strftime("%Y%m%d", time.gmtime(KICKOFF))
            if "eng.1" in url.path and day == today:
                return httpx.Response(200, json=espn([ESPN_MATCH]))
            return httpx.Response(200, json=espn([]))
        return httpx.Response(404)


@pytest.fixture
def provider():
    return Provider()


@pytest.fixture
def catalog(tmp_path, provider):
    c = live.Catalog(
        tmp_path / "live", client=httpx.Client(transport=httpx.MockTransport(provider))
    )
    c.import_xtream(SERVER, USER, PASSWORD)
    return c


# ---- names, regions, languages --------------------------------------------------------------


@pytest.mark.parametrize(
    "guide, provider_name",
    [
        ("SkySpMainEvHD", "UK: SKY SPORTS MAIN EVENT UHD"),
        ("SkySp PL HD", "UK: SKY SPORTS PREMIER LEAGUE HD"),
        ("TNT Sport BoxOffice HD", "UK: TNT SPORTS BOX OFFICE"),
        ("beIN_SPORTS1_DIGITAL_Mono", "4K BEIN SPORTS  1"),
        ("logos-_beINSPORTS8", "BEIN SPORTS 8 HD"),
        ("beIN_SPORTS1_ENGLISH_Digital_Mono", "4K BEIN SPORTS 1 EN"),
        ("Sky Sport 1 HD", "DE : Sky Sport 1 4K"),
    ],
)
def test_guide_and_provider_names_meet(guide, provider_name):
    assert live.channel_key(guide) == live.channel_key(provider_name)


def test_different_channels_stay_apart():
    assert live.channel_key("Sky Sports 1") != live.channel_key("Sky Sports 10")
    assert live.channel_key("beIN Sports 1") != live.channel_key("beIN Sports MAX 1")


def test_regions_and_languages():
    assert live.region_of("UK: SKY SPORTS", "") == "United Kingdom"
    assert live.region_of("Sky Sport 1", "Germany - SPORT 4K") == "Germany"
    assert live.region_of("4K BEIN SPORTS 1", "") == "Arabic / MENA"
    assert live.language_of("4K BEIN SPORTS 1 EN", "", "Arabic / MENA") == "English"
    assert live.language_of("4K BEIN SPORTS 1 FR", "", "Arabic / MENA") == "French"
    assert live.language_of("4K BEIN SPORTS 1", "", "Arabic / MENA") == "Arabic"
    assert live.quality_of("SKY SPORTS UHD") == "4K"
    assert live.competition_ids("SKY SPORT BUNDESLIGA 8") == ["bundesliga"]


def test_sport_words_beat_competition_names():
    assert sports.sport_of("Basketball Champions League") == "Basketball"
    assert sports.sport_of("DFB-Pokal: Konferenz") == "Football"
    assert sports.sport_of("Live MotoGP") == "Motorsport"


# ---- importing ---------------------------------------------------------------------------


def test_m3u_import(tmp_path):
    text = (
        '#EXTM3U url-tvg="https://guide.example/epg.xml.gz"\n'
        '#EXTINF:-1 tvg-id="SkySp.PL.HD.uk" tvg-logo="http://logo.example/pl.png" '
        'group-title="UK| SPORTS",UK: Sky Sports Premier League, HD\n'
        "http://iptv.example/live/u/p/2.ts\n"
        '#EXTINF:-1 group-title="UK| SPORTS",Duplicate\n'
        "http://iptv.example/live/u/p/2.ts\n"
        "#EXTINF:-1,Not http\nrtmp://iptv.example/x\n"
    )
    catalog = live.Catalog(tmp_path)
    assert catalog.import_m3u(text) == 1
    c = catalog.channels[0]
    assert c["name"] == "UK: Sky Sports Premier League, HD"  # commas after the first stay
    assert c["epgId"] == "SkySp.PL.HD.uk" and c["region"] == "United Kingdom"
    assert catalog.data["guideUrl"] == "https://guide.example/epg.xml.gz"
    with pytest.raises(ValueError):
        catalog.import_m3u("<html>not a playlist</html>")


def test_xtream_import_keeps_sports_and_the_login_on_the_server(catalog, tmp_path):
    names = [c["name"] for c in catalog.channels]
    assert "Cartoon Network" not in names and len(names) == 5
    assert catalog.max_connections == 1
    assert catalog.account() == {"server": SERVER, "username": USER, "password": PASSWORD}
    assert catalog.channels[0]["url"] == f"{SERVER}/live/{USER}/{PASSWORD}/1.ts"
    status = catalog.status()
    assert status["active"] and status["expires"] == 1794086219
    shown = json.dumps(live.public(catalog.channels[0]))
    assert PASSWORD not in shown and USER not in shown
    # Saved for the next start, and readable as before
    again = live.Catalog(tmp_path / "live")
    assert len(again.channels) == 5 and again.account()["password"] == PASSWORD


def test_xtream_wrong_password(tmp_path, provider):
    catalog = live.Catalog(tmp_path, client=httpx.Client(transport=httpx.MockTransport(provider)))
    with pytest.raises(ValueError, match="refused"):
        catalog.import_xtream(SERVER, USER, "wrong")


def test_v2_catalog_is_read_and_its_account_recovered(tmp_path):
    (tmp_path / "catalog.json").write_text(
        json.dumps(
            {
                "name": "Curated Sports",
                "maxConnections": 1,
                "channels": [
                    {"id": "abc", "name": "UK: SKY SPORTS F1 HD", "group": "United Kingdom - SKY",
                     "url": f"{SERVER}/live/{USER}/{PASSWORD}/77.ts", "language": "English",
                     "languageSource": "region"},
                ],
            }
        )
    )  # fmt: skip
    catalog = live.Catalog(tmp_path)
    c = catalog.by_id["abc"]
    assert c["competitions"] == ["formula-1"] and c["quality"] == "HD"
    assert catalog.account()["username"] == USER


def test_search(catalog):
    found = catalog.search("sky sp main")
    assert [c["name"] for c in found["channels"]] == [
        "UK: SKY SPORTS MAIN EVENT UHD",
        "US: Sky Sports Main Event",
    ]
    assert catalog.search("bein", language="Arabic")["total"] == 1
    assert "url" not in found["channels"][0]


# ---- guide and schedule -------------------------------------------------------------------


@pytest.fixture
def guide(tmp_path, catalog, provider):
    g = sports.Guide(
        tmp_path / "live",
        catalog,
        ["https://guides.example/uk.xml.gz"],
        client=httpx.Client(transport=httpx.MockTransport(provider)),
    )
    g.refresh()
    return g


def test_guide_matches_channels_by_name_and_country(guide, catalog):
    by_name = {c["name"]: c["id"] for c in catalog.channels}
    programmes = guide.data["programmes"]
    assert by_name["UK: SKY SPORTS PREMIER LEAGUE HD"] in programmes
    assert by_name["4K BEIN SPORTS 1"] in programmes
    assert by_name["DE : Sky Sport 1 HD"] in programmes
    assert by_name["US: Sky Sports Main Event"] not in programmes  # a UK guide, a US channel
    now = guide.now(by_name["UK: SKY SPORTS PREMIER LEAGUE HD"], KICKOFF)
    assert now["title"] == "Live Premier League"


def test_failed_guides_never_reveal_the_provider_password(guide):
    failed = [s for s in guide.data["sources"] if not s["ok"]]
    assert failed and "xmltv.php" in failed[0]["url"]
    assert PASSWORD not in json.dumps(guide.data["sources"])


def test_schedule_puts_matches_on_the_channels_that_show_them(guide, catalog, provider):
    fixtures = sports.Fixtures(
        client=httpx.Client(transport=httpx.MockTransport(provider)),
        leagues=[("soccer/eng.1", "premier-league", 2)],
    )
    day = KICKOFF - KICKOFF % 86400
    events = sports.schedule(guide, fixtures, catalog, day, day + 86400, "English", now=NOW)
    match = next(e for e in events if e["source"] == "fixtures")
    assert match["title"] == "Arsenal v Chelsea" and match["state"] == "live"
    assert [t["score"] for t in match["teams"]] == ["1", "0"]
    confirmed = [c["name"] for c in match["channels"] if c["source"] == "guide"]
    assert set(confirmed) == {"UK: SKY SPORTS PREMIER LEAGUE HD", "4K BEIN SPORTS 1"}
    assert confirmed[0] == "UK: SKY SPORTS PREMIER LEAGUE HD"  # English first, as asked
    maybe = [c["name"] for c in match["channels"] if c["source"] == "competition"]
    assert "UK: SKY SPORTS PREMIER LEAGUE HD" not in maybe  # never listed twice
    # The guide's other live programme becomes an event of its own; highlights do not.
    motogp = next(e for e in events if e["source"] == "guide")
    assert motogp["title"] == "MotoGP" and motogp["sport"] == "Motorsport"
    assert [c["name"] for c in motogp["channels"]] == ["UK: SKY SPORTS MAIN EVENT UHD"]
    assert not any("Highlights" in e["title"] for e in events)
    # Cached fixtures survive the request (it used to edit them in place)
    again = sports.schedule(guide, fixtures, catalog, day, day + 86400, "", now=NOW)
    assert len(again) == len(events)


# ---- live streams -----------------------------------------------------------------------


@pytest.fixture(scope="module")
def broadcast(tmp_path_factory):
    """Two channels served over HTTP: progressive H.264 + MP2 (like most IPTV), and an
    interlaced one."""
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is not installed")
    folder = tmp_path_factory.mktemp("broadcast")
    common = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
              "testsrc2=size=640x360:rate=25:duration=40", "-f", "lavfi", "-i",
              "sine=frequency=500:duration=40"]  # fmt: skip
    subprocess.run(
        [*common, "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-c:a", "mp2",
         "-f", "mpegts", str(folder / "1.ts")],
        check=True, timeout=120,
    )  # fmt: skip
    subprocess.run(
        [*common, "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-flags",
         "+ilme+ildct", "-top", "1", "-c:a", "aac", "-f", "mpegts", str(folder / "2.ts")],
        check=True, timeout=120,
    )  # fmt: skip
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(folder))
    handler.log_message = lambda *a: None
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@pytest.fixture
def streams(tmp_path, broadcast):
    (tmp_path / "live").mkdir()
    channels = [
        live.describe("Plain Sports", "UK| SPORTS", f"{broadcast}/1.ts"),
        live.describe("Interlaced Sports", "UK| SPORTS", f"{broadcast}/2.ts"),
    ]
    catalog = live.Catalog(tmp_path / "live")
    catalog.replace(channels, "test")
    s = live.Streams(catalog, "ffmpeg", "ffprobe", tmp_path / "rt")
    yield s, channels
    s.stop_all()


@needs_ffmpeg
def test_one_stream_per_channel_shared_and_limited(streams):
    s, (plain, interlaced) = streams
    a = s.watch(plain["id"], "1:tv")
    assert a.video == "copy" and s.wait_ready(a, 30)
    assert "#EXTINF" in (a.dir / "index.m3u8").read_text()
    b = s.watch(plain["id"], "2:phone")  # someone else joins: same FFmpeg
    assert b is a and len(a.viewers) == 2
    with pytest.raises(live.Busy, match="1 channel at a time"):
        s.watch(interlaced["id"], "2:phone")  # the one provider connection is taken
    s.leave(a.id, "2:phone")
    s.leave(a.id, "1:tv")
    assert not s.items  # nobody left: stopped, connection freed
    assert not a.dir.exists()


@needs_ffmpeg
def test_switching_channel_frees_your_old_one(streams):
    s, (plain, interlaced) = streams
    s.catalog.set_max_connections(1)
    first = s.watch(plain["id"], "1:tv")
    second = s.watch(interlaced["id"], "1:tv")
    assert first.id not in s.items and second.id in s.items


@needs_ffmpeg
def test_interlaced_broadcasts_become_smooth_progressive_video(streams):
    s, (_, interlaced) = streams
    stream = s.watch(interlaced["id"], "1:web")
    assert stream.interlaced and stream.video == "encode"
    assert s.wait_ready(stream, 40)
    segment = min(stream.dir.glob("seg*.ts"))
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=field_order,avg_frame_rate", "-of", "csv=p=0", str(segment)],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert "progressive" in out and "50/1" in out  # one picture per field
    s.leave(stream.id, "1:web")
    tv = s.watch(interlaced["id"], "1:tv", deinterlaces=True)  # TVs do it themselves
    assert tv.video == "copy"


@needs_ffmpeg
def test_idle_viewers_are_dropped(streams):
    s, (plain, _) = streams
    stream = s.watch(plain["id"], "1:web")
    stream.viewers["1:web"] = time.time() - 120
    assert s.cleanup() == 1 and not s.items


# ---- the HTTP API -------------------------------------------------------------------------


@pytest.fixture
def server(tmp_path, provider):
    transport = httpx.MockTransport(provider)
    config = Config(
        database=tmp_path / "data" / "db.sqlite",
        runtime=tmp_path / "runtime",
        admin_email=ADMIN["email"],
        admin_password=ADMIN["password"],
        metadata_online=False,
        online_anime=False,
        scan_interval=0,
        live_guides=["https://guides.example/uk.xml.gz"],
    )
    app = create_app(
        config,
        background=False,
        live_clients=(httpx.Client(transport=transport), httpx.Client(transport=transport)),
    )
    with TestClient(app) as client:
        assert client.post("/api/login", json=ADMIN).status_code == 200
        yield client, app


def test_api_import_browse_and_schedule(server):
    client, app = server
    assert client.get("/api/live").json()["channels"] == 0
    r = client.post(
        "/api/admin/live/xtream", json={"server": SERVER, "username": USER, "password": PASSWORD}
    )
    assert r.json() == {"channels": 5}
    deadline = time.time() + 10  # importing refreshes the guides in the background
    while not app.state.guide.data["programmes"] and time.time() < deadline:
        time.sleep(0.05)
    status = client.get("/api/live").json()
    assert status["channels"] == 5 and status["max_connections"] == 1
    channels = client.get("/api/live/channels?q=premier").json()["channels"]
    assert channels[0]["now"]["title"] == "Live Premier League"
    day = KICKOFF - KICKOFF % 86400
    events = client.get(f"/api/live/schedule?start={day}&end={day + 86400}").json()["events"]
    assert any(e["title"] == "MotoGP" for e in events)
    admin = client.get("/api/admin/live").json()
    assert admin["account"]["active"] and admin["channels"] == 5
    # Nothing a browser receives carries the provider's login
    for body in (status, channels, events, admin):
        assert PASSWORD not in json.dumps(body)
    assert client.get(f"/api/live/schedule?start={day}&end={day + 10 * 86400}").status_code == 400


def test_api_members_cannot_import(server):
    client, _ = server
    client.post(
        "/api/admin/users",
        json={"email": "kid@example.test", "name": "Kid", "password": "another long pw"},
    )
    client.post("/api/logout")
    client.post("/api/login", json={"email": "kid@example.test", "password": "another long pw"})
    r = client.post(
        "/api/admin/live/xtream", json={"server": SERVER, "username": "x", "password": "y"}
    )
    assert r.status_code == 403


@needs_ffmpeg
def test_api_watch_plays_and_leaves(server, broadcast):
    client, app = server
    channels = [live.describe("Plain Sports", "UK| SPORTS", f"{broadcast}/1.ts")]
    app.state.live.replace(channels, "test")
    r = client.post("/api/live/watch", json={"channel_id": channels[0]["id"], "client": "t"})
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["mode"] == "live" and info["live"]["channel"]["name"] == "Plain Sports"
    assert broadcast not in json.dumps(info)  # the channel's address stays on the server
    playlist = client.get(info["url"]).text
    segment = next(line for line in playlist.splitlines() if line.startswith("seg"))
    stream_id = info["live"]["stream"]
    assert client.get(f"/api/live/stream/{stream_id}/{segment}").status_code == 200
    assert client.get(f"/api/live/stream/{stream_id}/../catalog.json").status_code == 404
    assert (
        client.post(f"/api/live/streams/{stream_id}/ping", json={"client": "t"}).status_code == 200
    )
    client.delete(f"/api/live/streams/{stream_id}?client=t")
    assert not app.state.streams.items


def test_live_tv_can_be_turned_off(tmp_path):
    config = Config(
        database=tmp_path / "db.sqlite", runtime=tmp_path / "rt", metadata_online=False,
        admin_email=ADMIN["email"], admin_password=ADMIN["password"], live_tv=False,
    )  # fmt: skip
    with TestClient(create_app(config, background=False)) as client:
        client.post("/api/login", json=ADMIN)
        assert client.get("/api/live").json() == {"enabled": False}
        assert client.get("/api/live/channels").status_code == 404


def test_config_from_env(tmp_path):
    config = Config.from_env(
        {"LIVE_TV": "false", "LIVE_TV_DIR": str(tmp_path), "LIVE_GUIDES": "https://a, https://b"}
    )
    assert config.live_tv is False and config.live_dir == Path(tmp_path).resolve()
    assert config.live_guides == ["https://a", "https://b"]
    assert Config.from_env({}).live_guides is None
    assert Config.from_env({"LIVE_GUIDES": ""}).live_guides is None
    assert Config.from_env({"LIVE_GUIDES": "  "}).live_guides is None
    assert Config.from_env({"LIVE_GUIDES": "none"}).live_guides == []
    assert Config.from_env({"LIVE_GUIDES": "FALSE"}).live_guides == []


# ---- regressions: channel matching, catalog, guide, fixtures, streams & API ----------------


@pytest.mark.parametrize(
    "guide, provider_name",
    [
        ("SkySp PL HD", "UK: SKY SPORTS PREMIER LEAGUE 50FPS"),
        ("SkySpMainEvHD", "UK: SKY SPORTS MAIN EVENT 60FPS H265"),
        ("TNT Sport 1 HD", "UK - TNT SPORTS 1 H264 1080P"),
        ("beIN MAX 1", "4K BEIN MAX 1"),
        ("Sky Sports+", "SkySp+HD"),
    ],
)
def test_channel_key_normalizes_formats_and_prefixes(guide, provider_name):
    assert live.channel_key(guide) == live.channel_key(provider_name)


def test_guide_keys_normalizes_leading_zeros_and_bein_ar():
    assert live.channel_key("beIN SPORTS MAX 5") in sports.guide_keys(
        "NEW_beIN-SPORTS-MAX-05_AR.bein", ["NEW_beIN-SPORTS-MAX-05_AR"]
    )


def test_channel_key_and_regions_keep_non_country_prefixes_and_tags():
    assert live.channel_key("TNT - Sports 1") == "tnt sports 1"
    assert live.region_of("UK - Sky Sports 1", "") == "United Kingdom"
    assert live.region_of("FR - beIN Sports 1", "") == "France"
    assert live.language_of("beIN SPORTS 1 EN HD", "", "Arabic / MENA") == "English"
    assert live.language_of("beIN SPORTS 1 FR 1080p", "", "Arabic / MENA") == "French"
    assert live.REGION_LANGUAGE["Serbia"] == "Serbian"
    assert live.REGION_LANGUAGE["Croatia"] == "Croatian"
    assert "saudi-pro-league" not in live.competition_ids("SSC Napoli v Milan")
    assert "saudi-pro-league" not in live.competition_ids("Saudi Arabian Grand Prix")
    assert "league-cup" not in live.competition_ids("EFL Championship")
    assert "league-cup" in live.competition_ids("EFL Cup Final")


def test_catalog_playlist_language_search_status_scrubbing_and_xtream(tmp_path):
    text = (
        "#EXTM3U\n"
        '#EXTINF:-1 tvg-language="da" group-title="Sports",Super Channel\n'
        "http://iptv.example/user%401/p%2Fss/99.ts\n"
    )
    cat = live.Catalog(tmp_path / "m3u")
    assert cat.import_m3u(text) == 1
    assert cat.channels[0]["languageSource"] == "playlist"
    assert cat.channels[0]["language"] == "Danish"
    reloaded = live.Catalog(tmp_path / "m3u")
    assert reloaded.channels[0]["language"] == "Danish"
    assert reloaded.account() == {
        "server": "http://iptv.example",
        "username": "user@1",
        "password": "p/ss",
    }

    # Search handles abbreviated query tokens ("sky sp pl")
    cat.replace(
        [
            live.describe("UK: SKY SPORTS PREMIER LEAGUE HD", "UK| SPORTS", "http://ex/1.ts"),
            live.describe("UK: SKY SPORTS F1 4K", "UK| SPORTS", "http://ex/2.ts"),
        ],
        "test",
    )
    assert [c["name"] for c in cat.search("sky sp pl")["channels"]] == [
        "UK: SKY SPORTS PREMIER LEAGUE HD"
    ]
    assert [c["name"] for c in cat.search("4k")["channels"]] == ["UK: SKY SPORTS F1 4K"]

    # Xtream: non-numeric max_connections, special chars in credentials, HTTP error scrubbing
    special_user, special_pw = "u@name/1", "sec/ret&pw=9"

    def xtream_handler(request: httpx.Request) -> httpx.Response:
        action = request.url.params.get("action")
        if action == "get_live_categories":
            return httpx.Response(200, json=[{"category_id": "1", "category_name": "UK| SPORTS"}])
        if action == "get_live_streams":
            return httpx.Response(
                200, json=[{"stream_id": 42, "name": "Sky Sports 1", "category_id": "1"}]
            )
        if request.url.params.get("fail") == "1":
            return httpx.Response(503, text="down")
        return httpx.Response(
            200,
            json={
                "user_info": {
                    "auth": 1,
                    "status": "active",
                    "max_connections": "unlimited",
                    "active_cons": "unknown",
                }
            },
        )

    xc = live.Catalog(tmp_path / "xt", client=httpx.Client(transport=httpx.MockTransport(xtream_handler)))
    assert xc.import_xtream(SERVER, special_user, special_pw) == 1
    assert "/u%40name%2F1/sec%2Fret%26pw%3D9/42.ts" in xc.channels[0]["url"]
    assert xc.max_connections == 1
    assert xc.status()["active"] is True

    # Force HTTPStatusError during status() and verify credentials are never exposed
    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=request)

    xc._account = None
    xc.client = httpx.Client(transport=httpx.MockTransport(err_handler))
    st = xc.status()
    assert st["status"] == "Unreachable"
    assert special_pw not in st["error"] and special_user not in st["error"]
    assert "sec%2Fret" not in st["error"]


def test_guide_resilience_merge_concurrency_and_12digit_time(tmp_path):
    assert sports._xmltv_time("202612111530 +0100") is not None
    assert sports._xmltv_time("20261211153000 +0000") is not None

    cat = live.Catalog(tmp_path / "live")
    ch = live.describe("UK: SKY SPORTS PREMIER LEAGUE HD", "UK| SPORTS", "http://ex/1.ts")
    cat.replace([ch], "test", guideUrl="https://provider.example/xmltv.php?username=u&password=p")

    rich_xml = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="SkySp.PL.HD.uk"><display-name>SkySp PL HD</display-name></channel>'
        f'<programme start="{time.strftime("%Y%m%d%H%M +0000", time.gmtime(KICKOFF))}" '
        f'stop="{time.strftime("%Y%m%d%H%M +0000", time.gmtime(KICKOFF + 7200))}" channel="SkySp.PL.HD.uk">'
        "<title>Live Premier League</title><desc>Full commentary of Arsenal v Chelsea from Emirates.</desc>"
        "</programme></tv>"
    )
    sparse_xml = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="SkySp.PL.HD.uk"><display-name>SkySp PL HD</display-name></channel>'
        f'<programme start="{time.strftime("%Y%m%d%H%M +0000", time.gmtime(KICKOFF))}" '
        f'stop="{time.strftime("%Y%m%d%H%M +0000", time.gmtime(KICKOFF + 7200))}" channel="SkySp.PL.HD.uk">'
        "<title>Premier League</title><desc></desc>"
        "</programme></tv>"
    )

    fail_all = False
    provider_ua = []

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_all:
            return httpx.Response(503)
        if request.url.path == "/bad.xml.gz":
            return httpx.Response(200, content=b"\x1f\x8bcorrupt-gzip-payload")
        if request.url.path == "/rich.xml.gz":
            return httpx.Response(200, content=gzip.compress(rich_xml.encode()))
        if request.url.host == "provider.example":
            provider_ua.append(request.headers.get("user-agent"))
            return httpx.Response(200, content=sparse_xml.encode())
        return httpx.Response(404)

    g = sports.Guide(
        tmp_path / "live",
        cat,
        ["https://guides.example/bad.xml.gz", "https://guides.example/rich.xml.gz"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    g.refresh()
    # corrupt gzip didn't abort rich guide, sparse provider didn't clobber rich desc, UA sent
    assert len(g.data["sources"]) == 3 and not g.data["sources"][0]["ok"]
    assert provider_ua == [live.AGENT]
    prog = g.programmes(ch["id"])[0]
    assert "Arsenal v Chelsea" in prog[3]
    saved_updated = g.data["updated"]

    # All-failed refresh preserves previous cached programmes and updated timestamp
    fail_all = True
    g.refresh()
    assert g.programmes(ch["id"]) and g.data["updated"] == saved_updated
    assert all(not s["ok"] for s in g.data["sources"])

    # Pending refresh triggered while running executes a follow-up pass
    fail_all = False
    calls = 0
    started = threading.Event()
    release = threading.Event()
    orig = g._refresh

    def slow_refresh():
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            release.wait(timeout=2)
        return orig()

    g._refresh = slow_refresh
    t = threading.Thread(target=g.refresh)
    t.start()
    assert started.wait(timeout=2)
    g.refresh()  # queued as pending while first pass is running
    release.set()
    t.join(timeout=5)
    assert calls == 2


def test_fixtures_rollover_ufc_f1_sport_words_and_teams(tmp_path):
    # Month/year rollover TTL uses calendar date difference, not integer YYYYMMDD subtraction
    now_date = datetime.now(UTC).date()
    yesterday_str = (now_date - timedelta(days=1)).strftime("%Y%m%d")
    old_day_str = (now_date - timedelta(days=5)).strftime("%Y%m%d")
    # Inject a pre-cached entry aged 400s: yesterday (delta=1 -> TTL 300s) must miss, old_day (TTL 3h) hits
    calls: list[str] = []

    def fx_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        day = request.url.params.get("dates")
        if "mma/ufc" in path and day == datetime.fromtimestamp(KICKOFF, UTC).strftime("%Y%m%d"):
            return httpx.Response(
                200,
                json={
                    "leagues": [{"name": "UFC"}],
                    "events": [
                        {
                            "id": "ufc900",
                            "name": "UFC 325: Big Card",
                            "date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(KICKOFF)),
                            "status": {"type": {"state": "in", "shortDetail": "Live"}},
                            "competitions": [
                                {
                                    "id": "bout1",
                                    "status": {"type": {"state": "post", "shortDetail": "Final"}},
                                    "competitors": [{"athlete": {"displayName": "Fighter A"}}],
                                }
                            ],
                        }
                    ],
                },
            )
        if "racing/f1" in path and day == datetime.fromtimestamp(KICKOFF, UTC).strftime("%Y%m%d"):
            return httpx.Response(
                200,
                json={
                    "leagues": [{"name": "Formula 1"}],
                    "events": [
                        {
                            "id": "f1gp",
                            "name": "Monaco Grand Prix",
                            "date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(KICKOFF)),
                            "competitions": [
                                {"id": "c1", "date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(KICKOFF))},
                                {"id": "c2", "date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(KICKOFF + 3600))},
                            ],
                        },
                        {
                            "id": "f1bad",
                            "name": "Missing Date GP",
                            "date": None,
                            "competitions": [{"id": "bad", "date": None}],  # None date must not raise TypeError
                        },
                    ],
                },
            )
        if "soccer/ger.1" in path and day == datetime.fromtimestamp(KICKOFF, UTC).strftime("%Y%m%d"):
            return httpx.Response(
                200,
                json={
                    "leagues": [{"name": "German Bundesliga"}],
                    "events": [
                        {
                            "id": "ger1",
                            "name": "1. FC Köln vs PSG",
                            # Started 30m before day boundary to test midnight rollover inclusion
                            "date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(KICKOFF - KICKOFF % 86400 - 1800)),
                            "status": {"type": {"state": "in", "shortDetail": "35'"}},
                            "competitions": [
                                {
                                    "competitors": [
                                        {
                                            "homeAway": "home",
                                            "score": "1",
                                            "team": {"displayName": "1. FC Köln", "shortDisplayName": "Köln", "name": "Köln"},
                                        },
                                        {
                                            "homeAway": "away",
                                            "score": "0",
                                            "team": {"displayName": "PSG", "shortDisplayName": "PSG", "name": "PSG"},
                                        },
                                    ]
                                }
                            ],
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"leagues": [], "events": []})

    fx = sports.Fixtures(
        client=httpx.Client(transport=httpx.MockTransport(fx_handler)),
        leagues=[
            ("mma/ufc", "combat", 5),
            ("racing/f1", "formula-1", 2),
            ("soccer/ger.1", "bundesliga", 2),
        ],
    )
    fx.cache[yesterday_str] = (time.time() - 400, [])
    fx.cache[old_day_str] = (time.time() - 400, [{"id": "cached-old"}])
    assert fx.day(old_day_str) == [{"id": "cached-old"}]
    calls.clear()
    fx.day(yesterday_str)
    assert len(calls) == 3  # yesterday expired after 300s

    # Test sport_of fixes
    assert sports.sport_of("Copa del Rey: Barcelona v Real") == "Football"
    assert sports.sport_of("Boxing Day Football: Arsenal v West Ham") == "Football"
    assert sports.sport_of("Swiss Super League Football") == "Football"
    assert sports.sport_of("Bundesliga Wiederholung") is not None
    assert sports.NOT_LIVE_RE.search("Bundesliga Wiederholung")
    assert sports.NOT_LIVE_RE.search("Eredivisie Samenvatting")

    # Schedule matching: UFC card stays live, F1 sessions don't collide, F1/UFC match guide & don't duplicate,
    # 1. FC Koln + PSG match, midnight-rollover live fixture appears, guide IDs are deterministic.
    cat = live.Catalog(tmp_path / "live")
    ch_f1 = live.describe("UK: SKY SPORTS F1 HD", "UK| SPORTS", "http://ex/f1.ts")
    ch_ufc = live.describe("UK: TNT SPORTS UFC HD", "UK| SPORTS", "http://ex/ufc.ts")
    ch_de = live.describe("DE: SKY SPORT BUNDESLIGA 1 HD", "DE| SPORT", "http://ex/bl.ts")
    cat.replace([ch_f1, ch_ufc, ch_de], "test")

    day = KICKOFF - KICKOFF % 86400
    g = sports.Guide(tmp_path / "live", cat, [])
    g.data["programmes"] = {
        ch_f1["id"]: [[KICKOFF, KICKOFF + 3600, "Live Formula 1 Monaco Grand Prix", "Practice session"]],
        ch_ufc["id"]: [[KICKOFF, KICKOFF + 7200, "Live UFC 325", "Main card"]],
        ch_de["id"]: [[day - 1800, day + 5400, "Live: Koln v PSG", "Bundesliga"]],
    }

    events = sports.schedule(g, fx, cat, day, day + 86400, now=day + 600)
    ufc_ev = next(e for e in events if e["id"] == "espn:ufc900")
    assert ufc_ev["state"] == "live"  # NOT finished from bout 1
    assert [c["id"] for c in ufc_ev["channels"] if c["source"] == "guide"] == [ch_ufc["id"]]

    f1_evs = [e for e in events if e["id"].startswith("espn:f1gp:")]
    assert {e["id"] for e in f1_evs} == {"espn:f1gp:c1", "espn:f1gp:c2"}
    assert [c["id"] for c in f1_evs[0]["channels"] if c["source"] == "guide"] == [ch_f1["id"]]

    koln_ev = next(e for e in events if e["id"] == "espn:ger1")
    assert [c["id"] for c in koln_ev["channels"] if c["source"] == "guide"] == [ch_de["id"]]

    # No duplicate guide-only events for F1 or UFC since they matched fixtures
    assert not any(e["source"] == "guide" for e in events)

    # Standalone guide-only live events get deterministic IDs across runs
    ch_other = live.describe("UK: SKY SPORTS MAIN EVENT HD", "UK| SPORTS", "http://ex/main.ts")
    cat.replace([ch_other], "test")
    g.data["programmes"] = {ch_other["id"]: [[day + 3600, day + 7200, "Live Darts", "Premier League Darts"]]}
    ev1 = sports.schedule(g, None, cat, day, day + 86400, now=day + 600)
    ev2 = sports.schedule(g, None, cat, day, day + 86400, now=day + 600)
    assert len(ev1) == 1 and ev1[0]["id"].startswith("guide:") and ev1[0]["id"] == ev2[0]["id"]


def test_streams_dead_cleanup_and_hw_to_sw_fallback(tmp_path, monkeypatch):
    cat = live.Catalog(tmp_path / "live")
    ch1 = live.describe("Channel One", "UK| SPORTS", "http://ex/1.ts")
    ch2 = live.describe("Channel Two", "UK| SPORTS", "http://ex/2.ts")
    cat.replace([ch1, ch2], "test")
    streams = live.Streams(cat, "ffmpeg", "ffprobe", tmp_path / "rt", hwaccel="qsv", max_transcodes=1)
    try:
        hevc_info = {
            "video": [{"codec": "hevc", "height": 1080, "bit_depth": 8, "pix_fmt": "yuv420p"}],
            "audio": [{"codec": "aac", "channels": 2}],
        }
        monkeypatch.setattr(streams, "probe", lambda c: (hevc_info, False))

        spawned: list[tuple[str, str]] = []
        created_procs: list = []

        class FakeProc:
            def __init__(self, code_on_wait):
                self._code = code_on_wait
                self._done = threading.Event()

            def wait(self, timeout=None):
                self._done.wait(timeout=timeout)
                return self._code

            def poll(self):
                return self._code if self._done.is_set() else None

            def kill(self):
                self._done.set()

        def fake_spawn(s):
            spawned.append((s.channel["id"], s.hwaccel))
            # First spawn with qsv fails immediately (no segments written); software retry stays alive
            proc = FakeProc(1 if s.hwaccel == "qsv" else 0)
            created_procs.append(proc)
            s.process = proc
            s.last_spawn = time.time()
            if s.hwaccel == "qsv":
                proc._done.set()
            threading.Thread(target=streams._watch_process, args=(s, proc), daemon=True).start()

        monkeypatch.setattr(streams, "_spawn", fake_spawn)
        s1 = streams.watch(ch1["id"], "1:web")
        deadline = time.time() + 3
        while s1.hwaccel != "none" and time.time() < deadline:
            time.sleep(0.02)
        assert spawned == [(ch1["id"], "qsv"), (ch1["id"], "none")]
        assert s1.hwaccel == "none" and s1.error is None

        # Mark s1 dead/errored: get() must not refresh viewers, _check_limit & _for_channel ignore it
        s1.error = "encoder died"
        s1.failed_at = time.time() - 40
        old_seen = s1.viewers["1:web"]
        assert streams.get(s1.id, "1:web") is s1 and s1.viewers["1:web"] == old_seen
        s2 = streams.watch(ch2["id"], "2:web")
        assert s2.id != s1.id
        # Cleanup drops the failed stream
        streams.cleanup()
        assert s1.id not in streams.items

        # Live encodes count toward max_transcodes (s2 uses the 1 conversion slot)
        ch3 = live.describe("Channel 422", "UK| SPORTS", "http://ex/3.ts")
        cat.replace([ch1, ch2, ch3], "test")
        streams.catalog.set_max_connections(3)
        with pytest.raises(live.Busy, match="conversion slots"):
            streams.watch(ch3["id"], "3:web")

        # 4:2:2 H.264 broadcast must encode (not stream-copy)
        streams.max_transcodes = 2
        h264_422 = {
            "video": [{"codec": "h264", "height": 1080, "bit_depth": 8, "pix_fmt": "yuv422p"}],
            "audio": [{"codec": "aac", "channels": 2}],
        }
        monkeypatch.setattr(streams, "probe", lambda c: (h264_422, False))
        s3 = streams.watch(ch3["id"], "3:web")
        assert s3.video == "encode"

        for p in created_procs:
            p.kill()
    finally:
        streams.stop_all()


def test_api_logos_validation_and_live_tv_flag(tmp_path):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"></svg>'
    gif = b"GIF89a\x01\x00\x01\x00"

    def logo_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/logo.svg":
            return httpx.Response(200, content=svg, headers={"content-type": "application/octet-stream"})
        if request.url.path == "/logo.gif":
            return httpx.Response(200, content=gif, headers={"content-type": "image/gif"})
        return httpx.Response(404)

    config = Config(
        database=tmp_path / "data" / "db.sqlite",
        runtime=tmp_path / "runtime",
        admin_email=ADMIN["email"],
        admin_password=ADMIN["password"],
        metadata_online=False,
        online_anime=False,
        scan_interval=0,
        live_guides=[],
    )
    client_http = httpx.Client(transport=httpx.MockTransport(logo_handler))
    app = create_app(config, background=False, live_clients=(client_http, client_http))
    with TestClient(app) as client:
        assert client.post("/api/login", json=ADMIN).status_code == 200
        assert client.get("/api/me").json()["live_tv"] is True
        ch_svg = live.describe("SVG Sport", "UK| SPORTS", "http://ex/svg.ts", logo="http://logos.example/logo.svg")
        ch_gif = live.describe("GIF Sport", "UK| SPORTS", "http://ex/gif.ts", logo="http://logos.example/logo.gif")
        ch_extra = live.describe("Extra Sport", "UK| SPORTS", "http://ex/extra.ts")
        app.state.live.replace([ch_svg, ch_gif, ch_extra], "test")

        # Logos work even with METADATA_ONLINE=false and return detected MIME types
        r_svg = client.get(f"/api/live/logo/{ch_svg['id']}")
        assert r_svg.status_code == 200 and r_svg.headers["content-type"].startswith("image/svg+xml")
        r_gif = client.get(f"/api/live/logo/{ch_gif['id']}")
        assert r_gif.status_code == 200 and r_gif.headers["content-type"].startswith("image/gif")

        # Negative limit clamped to 1 (not negative slice), invalid max_connections & schedule rejected
        res_neg = client.get("/api/live/channels?limit=-1").json()
        assert res_neg["total"] == 3 and len(res_neg["channels"]) == 1
        assert client.post("/api/admin/live/settings", json={"max_connections": None}).status_code == 400
        assert client.get("/api/live/schedule?start=1e12&end=1e12").status_code == 400

    # LIVE_TV=false exposes live_tv=False in /api/me and skips starting live services
    off_cfg = Config(
        database=tmp_path / "off" / "db.sqlite",
        runtime=tmp_path / "off_rt",
        metadata_online=False,
        admin_email=ADMIN["email"],
        admin_password=ADMIN["password"],
        live_tv=False,
    )
    with TestClient(create_app(off_cfg, background=False)) as client:
        client.post("/api/login", json=ADMIN)
        assert client.get("/api/me").json()["live_tv"] is False
        assert client.app.state.streams is None

