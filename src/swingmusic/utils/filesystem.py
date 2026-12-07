import os
from pathlib import Path


FILES = ["flac", "mp3", "wav", "m4a", "ogg", "wma", "opus", "alac", "aiff"]
SUPPORTED_FILES = tuple(f".{file}" for file in FILES)

# TODO: Move this to config
# INFO: Skip these paths when scanning
IGNORE_PATH_ENDSWITH = {
    "node_modules",
    "site-packages",
    "postgres",
    "__pycache__",
    "/src",
    "/learnrs",
    "/venv",
    "/code",
    "/dist",
    "/demos",
    "/temp",
}


IGNORE_PATH_CONTAINS = {
    "Photos Library",
}


def is_hidden_file(name: str) -> bool:
    """
    True for dotfiles and AppleDouble/system sidecars.
    """
    return name.startswith(".") or name.startswith("$")


def walk_music_files(root: str) -> list[str]:
    """
    Walks ``root`` and returns every supported audio file below it.

    One pass, no recursion depth issues, symlinked directories are followed
    but every real directory is visited at most once (cycle protection).
    Raises nothing for permission errors: unreadable folders are skipped.
    """
    from swingmusic.config import UserConfig

    root_path = Path(root).resolve()
    excluded = {
        Path(p).resolve().as_posix()
        for p in (UserConfig().excludeDirs or [])
        if p
    }

    found: list[str] = []
    seen: set[str] = set()
    stack = [root_path.as_posix()]
    library_path = (Path.home() / "Library").resolve().as_posix()

    while stack:
        current = stack.pop()

        if current in seen:
            continue
        seen.add(current)

        real = os.path.realpath(current)

        if any(real == ex or real.startswith(ex + os.sep) for ex in excluded):
            continue

        if os.name == "posix" and (real == library_path or real.startswith(library_path + os.sep)):
            continue

        if any(real.endswith(ignore_path) for ignore_path in IGNORE_PATH_ENDSWITH):
            continue

        if any(ignore_path in real for ignore_path in IGNORE_PATH_CONTAINS):
            continue

        try:
            with os.scandir(current) as it:
                for entry in it:
                    if is_hidden_file(entry.name):
                        continue

                    try:
                        if entry.is_dir(follow_symlinks=True):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=True):
                            if os.path.splitext(entry.name)[1].lower() in SUPPORTED_FILES:
                                found.append(Path(entry.path).as_posix())
                    except OSError:
                        continue
        except (OSError, PermissionError, ValueError):
            continue

    return found


def run_fast_scandir(path: str, full=False) -> tuple[list[str], list[str]]:
    """
    Scans a directory for files with a specific extension.
    Returns a list of files and folders in the directory.

    TODO: possible recursion error on link inside link: ``dir/folder1/subfolder1/<link-to-folder1>/subfolder1/...``

    :param path: folder to scan
    :param full: will call recursively until end of path.
    :return: (folder:[], files:[])
    """

    # filter out unwanted known folders
    if isinstance(path, str):
        if path == "":
            return [], []

    path: Path = Path(path).expanduser().resolve()

    if any(
        path.as_posix().endswith(ignore_path) for ignore_path in IGNORE_PATH_ENDSWITH
    ):
        return [], []

    if any(ignore_path in path.as_posix() for ignore_path in IGNORE_PATH_CONTAINS):
        return [], []

    # if on mac, ignore Library folder and its children
    if os.name == "posix":
        library_path = (Path.home() / "Library").resolve()
        if path == library_path or str(path).startswith(str(library_path)):
            return [], []

    subfolders = []
    files = []

    try:
        for entry in path.iterdir():
            if is_hidden_file(entry.name):
                continue  # filter out system / hidden files

            if entry.is_dir():
                subfolders.append(entry)

            if entry.is_file():
                ext = entry.suffix.lower()
                if ext in SUPPORTED_FILES:
                    files.append(entry.as_posix())

        if full or len(files) == 0:
            for folder in subfolders:
                sub_dirs, subfiles = run_fast_scandir(folder, full=True)
                subfolders.extend(sub_dirs)
                files.extend(subfiles)

    except (OSError, PermissionError, FileNotFoundError, ValueError):
        return [], []

    return subfolders, files
