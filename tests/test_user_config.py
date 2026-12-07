"""
UserConfig: the settings file is reloaded when it changes on disk, while the
internal attributes (config path, singleton state) stay intact.
"""

import json
import os
import time


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_reload_keeps_config_path_and_applies_root_dirs(env):
    from swingmusic.config import UserConfig

    config = UserConfig()
    path = env.paths.config_file_path
    assert config.rootDirs == [str(env.music)]

    # an external edit (mount changed, another process, the UI)
    _write(path, {**json.loads(path.read_text()), "rootDirs": [str(env.music), "/srv/other"]})
    future = time.time() + 5
    os.utime(path, (future, future))

    reloaded = UserConfig()
    assert reloaded.rootDirs == [str(env.music), "/srv/other"]

    # internal attributes are not taken from the file: save() still works
    reloaded.scanInterval = 7
    assert json.loads(path.read_text())["scanInterval"] == 7
    assert json.loads(path.read_text())["rootDirs"] == [str(env.music), "/srv/other"]


def test_internal_keys_in_the_file_are_ignored(env):
    from swingmusic.config import UserConfig

    path = env.paths.config_file_path
    data = json.loads(path.read_text())
    data["_config_path"] = "/nonexistent/settings.json"
    data["_finished"] = False
    _write(path, data)

    config = UserConfig()
    future = time.time() + 5
    os.utime(path, (future, future))
    config.scanInterval = 12
    assert json.loads(path.read_text())["scanInterval"] == 12
