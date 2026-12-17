"""Drafts this server created.

The tools that change or remove a draft work only on drafts listed here, so a
model cannot touch work the user started by hand in the Zenodo web page. The
list lives in a file so that it survives a restart of the server.
"""

import json
import os
import tempfile
from pathlib import Path
from typing import Set


def _read(path: Path) -> Set[str]:
    try:
        return set(json.loads(path.read_text()))
    except (OSError, ValueError):
        return set()


def add(path: Path, deposition_id: str) -> None:
    ids = _read(path) | {str(deposition_id)}
    path.parent.mkdir(parents=True, exist_ok=True)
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
