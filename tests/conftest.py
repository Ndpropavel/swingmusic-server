"""
Shared fixtures.

Every test that needs the server gets an isolated configuration directory and
(optionally) an isolated music directory: the ``Paths`` singleton is reset, the
SQLAlchemy engine is rebuilt on a throw-away sqlite file and the in-memory
stores are cleared. No test touches the network.
"""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src"
for path in (str(SRC), str(REPO_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)


def _import_models():
    """
    Import every model module so the tables register on ``Base.metadata``
    (the application only imports them through its API blueprints).
    """
    import importlib

    from swingmusic import app_builder  # noqa: F401  (registers the API, which
    # imports every table module -- run before the metadata snapshot below)

    for module in ("libdata", "userdata", "metadata", "lyricscache", "moderation"):
        importlib.import_module(f"swingmusic.db.{module}")

    for module in METADATA_MODULES:
        importlib.import_module(f"swingmusic.models.{module}")

    # A previous test may have cleared ``Base.metadata`` (drop of ``track``
    # cascades through foreign keys); restore the full registry once.
    from swingmusic.db import Base

    for table in getattr(_import_models, "_tables", []):
        if table.name not in Base.metadata.tables:
            Base.metadata._add_table(table.name, table.schema, table)
    _import_models._tables = list(Base.metadata.tables.values())


METADATA_MODULES = (
    "album",
    "artist",
    "favorite",
    "lastfm",
    "logger",
    "mix",
    "playlist",
    "plugins",
    "stats",
    "user",
)


def _setup_database(config_parent: Path | None = None):
    """
    Builds a fresh engine/schema. ``db/engine.py`` is a SECOND ``DbEngine``
    class (re-exported by ``db.libdata``), so both singletons must be reset.
    """
    from swingmusic.db.engine import DbEngine as EngineA
    from swingmusic.db import DbEngine as EngineB
    from swingmusic.db import create_all_tables
    from swingmusic.library.scanner import ensure_filepath_unique_index

    for table in ("swingmusic.db.engine", "swingmusic.db", "swingmusic.db.libdata"):
        module = __import__(table, fromlist=["DbEngine"])
        module.DbEngine._engine = None
    EngineA._engine = None
    EngineB._engine = None

    if config_parent is not None:
        from swingmusic.config import UserConfig

        UserConfig().rootDirs = [str(music_dir_of(config_parent))]

    _import_models()
    create_all_tables()
    ensure_filepath_unique_index()


def music_dir_of(config_parent: Path) -> Path:
    return config_parent.parent / "music"


def _reset_singletons():
    from swingmusic.settings import Singleton

    Singleton._instances.clear()

    # module level caches that hold paths of a previous test
    from swingmusic.library import covers, lyrics as lyrics_service, scanner

    covers.reset_online_provider()
    covers._default_cache = None
    covers.clear_locks()
    lyrics_service.set_cache(None)
    lyrics_service.set_provider_factory(None)
    scanner.set_scanner_service(None)

    from swingmusic.library.drop import queue as drop_queue

    drop_queue.set_drop_queue(None)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """
    Returns a namespace with the created config/music dirs and a helper to
    (re)initialise the app state against them.
    """
    config_parent = tmp_path / "config"
    music = tmp_path / "music"
    client = tmp_path / "client"
    for folder in (config_parent, music, client):
        folder.mkdir(parents=True, exist_ok=True)
    (client / "index.html").write_text("<html></html>")

    monkeypatch.setenv("SWINGMUSIC_CONFIG_DIR", str(config_parent))
    monkeypatch.setenv("MUSIC_DIR", str(music))
    monkeypatch.delenv("YM_TOKEN", raising=False)
    monkeypatch.delenv("SWINGMUSIC_PERIODIC_SCAN", raising=False)
    monkeypatch.delenv("SWINGMUSIC_SCAN_INTERVAL", raising=False)
    monkeypatch.delenv("SWINGMUSIC_DROP_DIR", raising=False)

    _reset_singletons()

    from swingmusic.settings import Paths

    paths = Paths(config_parent=config_parent, client_dir=client)

    settings_file = paths.config_file_path
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(json.dumps({"rootDirs": [str(music)], "enablePeriodicScans": False}))

    from swingmusic.config import UserConfig

    config = UserConfig()
    config.rootDirs = [str(music)]
    config.enablePeriodicScans = False
    config.scanInterval = 10
    config.excludeDirs = []

    _setup_database()

    from swingmusic.store.albums import AlbumStore
    from swingmusic.store.artists import ArtistStore
    from swingmusic.store.tracks import TrackStore

    TrackStore.trackhashmap = {}
    AlbumStore.albummap = {}
    ArtistStore.artistmap = {}

    yield SimpleNamespace(
        config_parent=config_parent,
        music=music,
        client=client,
        paths=paths,
        config=config,
    )

    # a scan thread of this test may still be finishing; it follows the same
    # engine object, so waiting for it prevents writes into the next test's db
    from swingmusic.library.scanner import get_scanner_service

    get_scanner_service().wait(timeout=30)

    # close the engines so sqlite files can be removed
    import swingmusic.db as db_pkg
    import swingmusic.db.engine as engine_mod

    for mod in (db_pkg, engine_mod):
        if mod.DbEngine._engine is not None:
            mod.DbEngine._engine.dispose()
            mod.DbEngine._engine = None

    from swingmusic.store.albums import AlbumStore
    from swingmusic.store.artists import ArtistStore
    from swingmusic.store.tracks import TrackStore

    TrackStore.trackhashmap = {}
    AlbumStore.albummap = {}
    ArtistStore.artistmap = {}

    _reset_singletons()


@pytest.fixture()
def app(env):
    """
    Flask app with all blueprints. ``app_builder.app`` is a module-level object
    and Flask lets a blueprint be registered only once, so the app is built on
    the first test and shared afterwards; every test still gets its own
    config dir / database through ``env``.
    """
    import swingmusic.app_builder as builder

    if not getattr(builder, "_test_built", False):
        app = builder.build()
        app.config["TESTING"] = True
        builder._test_built = True
        return app

    return builder.app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def db(env):
    from swingmusic.db.libdata import TrackTable

    return TrackTable


def touch(path: Path, offset: float = 0):
    import time

    mtime = time.time() + offset
    os.utime(path, (mtime, mtime))
