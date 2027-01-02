"""Card Farm's saved files (JSON in its data folder): written whole or not at all, and a damaged one
is set aside instead of keeping the app from opening."""
import json
import os
import shutil
import time


def write_json(path, data, private=False, **kw):
    """Write to a file beside it, then swap it in: a crash or a full disk mid-write leaves the old
    file. private: only this user can read it (the Steam sign-in, keys)."""
    tmp = path + ".tmp"
    mode = 0o600 if private else 0o644
    try:
        os.unlink(tmp)  # a temp file left by a crash keeps its own permissions through O_CREAT: start afresh
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, **kw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _set_aside(path, say, why):
    """Rename a damaged file to <name>.broken (or .broken-<date> when there's one already), so it's kept."""
    name = os.path.basename(path)
    dest = path + ".broken"
    if os.path.exists(dest):
        dest = path + time.strftime(".broken-%Y%m%d-%H%M%S")
    say(f"{name} couldn't be read ({why}); it's kept as {os.path.basename(dest)}")
    try:
        os.replace(path, dest)
    except OSError:
        pass


def _load(path):
    with open(path, encoding="utf-8-sig") as f:   # (a BOM from a Windows editor is fine)
        return json.load(f)


def read_json(path, default=None, backup=False, say=print, kind=None):
    """The file's contents, or `default` when it isn't there. One that's damaged - not JSON, or not
    the `kind` (dict, list) it should be - is renamed to <name>.broken (kept, so nothing is lost for
    good) and the last good copy (<name>.bak, made by backup=True on every good read) is used
    instead when there is one; so is the copy when the file itself is missing. One that only can't
    be opened right now (no permission, held by another program) is left as it is."""
    kind = kind or (type(default) if isinstance(default, (dict, list)) else None)

    def from_backup():
        if not backup or not os.path.exists(path + ".bak"):
            return default
        try:
            data = _load(path + ".bak")
        except (OSError, ValueError):
            return default
        if kind and not isinstance(data, kind):
            return default
        say(f"Went back to the last good copy of {os.path.basename(path)}")
        return data

    try:
        data = _load(path)
    except FileNotFoundError:
        return from_backup()
    except ValueError as e:                        # not JSON (UnicodeDecodeError is one too)
        _set_aside(path, say, e)
        return from_backup()
    except OSError as e:
        say(f"{os.path.basename(path)} couldn't be opened ({e.strerror or e}); it's left as it is")
        return from_backup()
    if kind and not isinstance(data, kind):
        _set_aside(path, say, f"it holds a {type(data).__name__}, not a {kind.__name__}")
        return from_backup()
    if backup:
        try:
            shutil.copyfile(path, path + ".bak")
        except OSError:
            pass
    return data


LOG_SIZE = 1_000_000  # the log starts over (keeping the one before as .1) past this many bytes


def log_line(path, text):
    """Add a line to the log file: what the Activity list shows and what went wrong behind it, for
    looking into a problem afterwards (a packaged app has no terminal to print to)."""
    try:
        if os.path.exists(path) and os.path.getsize(path) > LOG_SIZE:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text}\n")
    except OSError:
        pass
