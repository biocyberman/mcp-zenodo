"""Which local files the upload tool may send to Zenodo.

A draft can be published, and anything published stays public. The tools are
called by a language model, so a prompt hidden in a record or a web page could
ask for ``~/.ssh/id_ed25519``. The rule is therefore narrow: files come from
one folder the operator names in ``ZENODO_UPLOAD_DIR``, nothing hidden, no
symbolic links, regular files of a bounded size.
"""

import hashlib
import os
from pathlib import Path
from typing import Optional

_CHUNK = 1024 * 1024


def resolve_upload_path(file_path: str, upload_dir: Optional[str], max_bytes: int) -> Path:
    """Return the file to upload, or raise ``ValueError`` saying why not."""
    if not upload_dir:
        raise ValueError(
            "Uploading is off: set ZENODO_UPLOAD_DIR to the one folder files may be uploaded from"
        )
    try:
        root = Path(upload_dir).expanduser().resolve(strict=True)
    except OSError as error:
        raise ValueError(f"ZENODO_UPLOAD_DIR is not a usable folder: {error}") from error
    if not root.is_dir():
        raise ValueError("ZENODO_UPLOAD_DIR is not a folder")
    if not file_path or "\0" in file_path:
        raise ValueError("Invalid file path")

    candidate = Path(os.path.abspath(root / Path(file_path).expanduser()))
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        raise ValueError("The file is outside the upload folder") from None
    if not relative.parts:
        raise ValueError("Give a file, not the upload folder itself")

    current = root
    for part in relative.parts:
        if part.startswith("."):
            raise ValueError(f"Hidden files and folders are never uploaded: {part!r}")
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Symbolic links are never uploaded: {part!r}")
    if not candidate.is_file():
        raise ValueError("File not found in the upload folder")
    size = candidate.stat().st_size
    if size == 0:
        raise ValueError("Zenodo does not accept empty files")
    if size > max_bytes:
        raise ValueError(f"File is {size} bytes; the limit is {max_bytes}")
    return candidate


def md5_of(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()
