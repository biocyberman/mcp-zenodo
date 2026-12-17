"""Which local files the upload tool may send to Zenodo.

A draft can be published, and anything published stays public. The tools are
called by a language model, so a prompt hidden in a record or a web page could
ask for ``~/.ssh/id_ed25519``. The rule is therefore narrow: files come from
one folder the operator names in ``ZENODO_UPLOAD_DIR``, nothing hidden, no
symbolic links, regular files with one hard link and a bounded size.

The checks and the read use one open file: the folder is walked with
``O_NOFOLLOW`` from a directory descriptor, and the descriptor that passed the
checks is the one that is hashed and uploaded. Nothing is looked up by name
again, so swapping a path for a link after the check changes nothing.
"""

import errno
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Optional

_CHUNK = 1024 * 1024


@dataclass
class OpenUpload:
    """A file that passed every check, open for reading."""

    name: str
    size: int
    stream: BinaryIO

    def __enter__(self) -> "OpenUpload":
        return self

    def __exit__(self, *exc) -> None:
        self.stream.close()

    def md5(self) -> str:
        """Hash the whole file, then rewind it for the upload."""
        digest = hashlib.md5(usedforsecurity=False)
        self.stream.seek(0)
        while chunk := self.stream.read(_CHUNK):
            digest.update(chunk)
        self.stream.seek(0)
        return digest.hexdigest()


def open_upload(file_path: str, upload_dir: Optional[str], max_bytes: int) -> OpenUpload:
    """Return the file to upload, open, or raise ``ValueError`` saying why not."""
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise ValueError("Uploading needs a platform with O_NOFOLLOW (Linux or macOS)")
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
    if not isinstance(file_path, str) or not file_path or "\0" in file_path:
        raise ValueError("Invalid file path")

    candidate = Path(os.path.abspath(root / Path(file_path)))
    try:
        parts = candidate.relative_to(root).parts
    except ValueError:
        raise ValueError(f"The file is outside the upload folder ({root})") from None
    if not parts:
        raise ValueError("Give a file, not the upload folder itself")
    for part in parts:
        if part.startswith("."):
            raise ValueError(f"Hidden files and folders are never uploaded: {part!r}")

    descriptors = []
    try:
        current = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        descriptors.append(current)
        for part in parts[:-1]:
            current = _open_at(part, current, os.O_DIRECTORY)
            descriptors.append(current)
        # O_NONBLOCK: opening a named pipe must not wait for a writer
        file_descriptor = _open_at(parts[-1], current, os.O_NONBLOCK)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)

    try:
        info = os.fstat(file_descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Not a regular file")
        if info.st_nlink != 1:
            raise ValueError("Files with several hard links are never uploaded")
        if info.st_size == 0:
            raise ValueError("Zenodo does not accept empty files")
        if info.st_size > max_bytes:
            raise ValueError(f"File is {info.st_size} bytes; the limit is {max_bytes}")
        stream = os.fdopen(file_descriptor, "rb")
    except BaseException:
        os.close(file_descriptor)
        raise
    return OpenUpload(name=parts[-1], size=info.st_size, stream=stream)


def _open_at(name: str, directory: int, extra: int) -> int:
    """Open ``name`` inside ``directory`` without following a link."""
    try:
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | extra, dir_fd=directory)
    except FileNotFoundError:
        raise ValueError("File not found in the upload folder") from None
    except OSError as error:
        # O_NOFOLLOW on a link fails with ELOOP; a link opened as a folder fails with ENOTDIR
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"Symbolic links and special files are never uploaded: {name!r}") from error
        raise ValueError(f"Cannot open {name!r}: {error.strerror}") from error
