"""Read and update keys in the .env file without disturbing the rest of it.

update() changes only the named keys: each is rewritten where it already is
(the first occurrence; later duplicates are dropped), or appended; None
removes it.  Comments, order and every other value stay as they were.  The
new file is written beside the old one and renamed over it, keeping its
permissions, so a crash can't leave half a file.
"""
from __future__ import annotations

import os
import re
import tempfile

from dotenv import dotenv_values


def read(path: str) -> dict[str, str | None]:
    return dict(dotenv_values(path)) if os.path.exists(path) else {}


def _key_of(line: str) -> str | None:
    m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
    return m.group(1) if m else None


def update(path: str, values: dict[str, str | None]) -> None:
    for key, value in values.items():
        if value is not None and (not re.fullmatch(r"[^\s#'\"\\]*", value)):
            raise ValueError(f"{key}: value must be a single word without quotes or #")
    lines = open(path, encoding="utf-8").read().splitlines(keepends=True) if os.path.exists(path) else []
    out, done = [], set()
    for line in lines:
        key = _key_of(line)
        if key in values:
            if key not in done and values[key] is not None:
                out.append(f"{key}={values[key]}\n")
            done.add(key)
            continue
        out.append(line)
    missing = [k for k, v in values.items() if k not in done and v is not None]
    if missing and out and not out[-1].endswith("\n"):
        out[-1] += "\n"
    out += [f"{k}={values[k]}\n" for k in missing]

    folder = os.path.dirname(os.path.abspath(path))
    mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o600
    fd, tmp = tempfile.mkstemp(prefix=".env.", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(out)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
