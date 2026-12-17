"""Drafts this server created.

The tools that change or remove a draft work only on drafts listed here, so a
model cannot touch work the user started by hand in the Zenodo web page. The
list lives in a file so that it survives a restart of the server.
"""

import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Set


def _read(path: Path) -> Set[str]:
    """The listed IDs. A missing file is an empty list; a damaged one is an error,
    so that one bad write cannot make the server forget every earlier draft."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return set()
    except OSError as error:
        raise ValueError(f"Cannot read the draft list {path}: {error.strerror}") from error
    try:
        data = json.loads(text)
        if not isinstance(data, list):
            raise TypeError
        return {str(item) for item in data}
    except (ValueError, TypeError):
        raise ValueError(f"The draft list {path} is damaged; fix or remove it") from None


def add(path: Path, deposition_id: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.parent / (path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # the stdio server and the HTTP service may share the file
        ids = _read(path) | {str(deposition_id)}
        handle, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(handle, "w") as stream:
            json.dump(sorted(ids), stream)
        os.replace(temp, path)


def require(path: Path, deposition_id: str) -> None:
    if str(deposition_id) not in _read(path):
        raise ValueError(
            f"Draft {deposition_id} was not created by this server; "
            "change it in the Zenodo web page, or create a new draft with create_deposition"
        )
