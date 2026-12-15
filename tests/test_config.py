"""Where the database lives, before and after the rename from Mediawan to Media."""

from media_server.config import Config


def database(env):
    return Config.from_env(env).database


def test_new_install_uses_media_sqlite(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert database({}) == (tmp_path / "data" / "media.sqlite").resolve()
    assert database({"MEDIA_DB": str(tmp_path / "x" / "media.sqlite")}) == (
        tmp_path / "x" / "media.sqlite"
    ).resolve()


def test_old_database_is_used_in_place(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    old = tmp_path / "data" / "mediawan.sqlite"
    old.write_bytes(b"old")
    # The built-in default, and MEDIA_DB pointing at the new default name (as the image does).
    assert database({}) == old.resolve()
    assert database({"MEDIA_DB": str(tmp_path / "data" / "media.sqlite")}) == old.resolve()
    # Nothing is moved or created, so an older image still finds its file after a rollback.
    assert old.read_bytes() == b"old"
    assert sorted(p.name for p in (tmp_path / "data").iterdir()) == ["mediawan.sqlite"]


def test_new_database_wins_once_it_exists(tmp_path):
    (tmp_path / "mediawan.sqlite").write_bytes(b"old")
    new = tmp_path / "media.sqlite"
    new.write_bytes(b"new")
    assert database({"MEDIA_DB": str(new)}) == new.resolve()


def test_explicit_paths_are_kept(tmp_path):
    (tmp_path / "mediawan.sqlite").write_bytes(b"old")
    other = tmp_path / "library.sqlite"
    assert database({"MEDIA_DB": str(other)}) == other.resolve()
    # The old variable still works, and MEDIA_DB takes precedence over it.
    legacy = tmp_path / "custom.sqlite"
    assert database({"MEDIAWAN_DB": str(legacy)}) == legacy.resolve()
    assert database({"MEDIA_DB": str(other), "MEDIAWAN_DB": str(legacy)}) == other.resolve()


def test_session_cookie_keeps_its_name():
    # Renaming it would sign everyone out, and the MarwanOS console client sends it by name.
    from media_server.auth import COOKIE

    assert COOKIE == "mediawan"
