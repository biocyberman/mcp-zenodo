"""Tools that create and change Zenodo drafts.

They are registered only when ``ZENODO_ENABLE_DEPOSIT=true``. The limits sit in
the server, because a model calls these tools and a prompt hidden in something
it read could steer it:

* files come only from the folder in ``ZENODO_UPLOAD_DIR`` (see ``uploads``);
* the tools that change or delete a draft work only on drafts this server
  created (see ``ledger``), never on work started by hand in the web page;
* publishing needs the operator's approval of that exact draft. ``get_deposition``
  returns a fingerprint of the metadata and files; the operator checks the draft
  on Zenodo and puts the fingerprint in ``ZENODO_PUBLISH_APPROVED`` (then
  restarts the server). Any later change to the draft changes the fingerprint,
  and a model cannot set an environment variable of the running server.
"""

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Optional

from .. import ledger
from ..config import config
from ..uploads import open_upload
from ..zenodo_client import MCPZenodoClient
from .registry import tool

_client = None


def _ledger_path() -> Path:
    base = config.state_dir or Path.home() / ".zenodo_cache"
    return Path(base).expanduser() / "deposit_drafts.json"


def fingerprint(deposition: Dict[str, Any]) -> str:
    """A short hash of what would become public: metadata and file checksums."""
    files = sorted(
        (f.get("filename") or "", str(f.get("checksum") or "").removeprefix("md5:"))
        for f in deposition.get("files", [])
    )
    body = json.dumps({"metadata": deposition.get("metadata") or {}, "files": files}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _get_client() -> MCPZenodoClient:
    global _client
    if _client is None:
        _client = MCPZenodoClient()
    return _client


def _summary(deposition: Dict[str, Any]) -> Dict[str, Any]:
    """The parts of a deposition a caller needs; links and tokens stay out."""
    metadata = deposition.get("metadata") or {}
    prereserved = (metadata.get("prereserve_doi") or {}).get("doi")
    return {
        "deposition_id": str(deposition.get("id", "")),
        "state": deposition.get("state"),
        "submitted": bool(deposition.get("submitted")),
        "title": metadata.get("title"),
        "doi": deposition.get("doi") or prereserved or None,
        "conceptdoi": deposition.get("conceptdoi") or None,
        "files": [
            {"id": f.get("id"), "filename": f.get("filename"), "size": f.get("filesize"), "checksum": f.get("checksum")}
            for f in deposition.get("files", [])
        ],
        "html_url": (deposition.get("links") or {}).get("html"),
        "fingerprint": fingerprint(deposition),
    }


@tool(
    name="create_deposition",
    description="Open a new empty draft on Zenodo. Nothing is public until it is published.",
    parameters={
        "type": "object",
        "properties": {
            "metadata": {
                "type": "object",
                "description": "Optional Zenodo metadata for the draft (title, upload_type, creators, description, license, ...)",
            }
        },
        "required": [],
    },
)
async def create_deposition(metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    created = await _get_client().create_deposition(metadata)
    ledger.add(_ledger_path(), created["id"])
    return _summary(created)


@tool(
    name="update_deposition_metadata",
    description="Replace the metadata of a draft. Send the complete metadata, not only the changes.",
    parameters={
        "type": "object",
        "properties": {
            "deposition_id": {"type": "string", "description": "The ID of the draft"},
            "metadata": {
                "type": "object",
                "description": "Complete Zenodo metadata: title, upload_type, description, creators, license, version, keywords, grants, related_identifiers, access_right, ...",
            },
        },
        "required": ["deposition_id", "metadata"],
    },
)
async def update_deposition_metadata(deposition_id: str, metadata: Dict[str, Any]) -> Dict[str, Any]:
    ledger.require(_ledger_path(), deposition_id)
    return _summary(await _get_client().update_deposition(deposition_id, metadata))


@tool(
    name="upload_deposition_file",
    description=(
        "Upload one local file to a draft. The file must be inside the folder the operator "
        "set in ZENODO_UPLOAD_DIR; hidden files, symbolic links and files over the size limit are refused."
    ),
    parameters={
        "type": "object",
        "properties": {
            "deposition_id": {"type": "string", "description": "The ID of the draft"},
            "file_path": {
                "type": "string",
                "description": "Path of the file, relative to the upload folder or absolute inside it",
            },
        },
        "required": ["deposition_id", "file_path"],
    },
)
async def upload_deposition_file(deposition_id: str, file_path: str) -> Dict[str, Any]:
    ledger.require(_ledger_path(), deposition_id)
    upload = await asyncio.to_thread(
        open_upload, file_path, config.upload_dir, config.max_upload_mb * 1024 * 1024
    )
    with upload:
        result = await _get_client().upload_to_deposition(deposition_id, upload)
    return {
        "deposition_id": str(deposition_id),
        "filename": result.get("key") or upload.name,
        "size": result.get("size"),
        "checksum": result.get("checksum"),
    }


@tool(
    name="get_deposition",
    description="Show a draft: state, title, files with checksums and the reserved DOI.",
    parameters={
        "type": "object",
        "properties": {"deposition_id": {"type": "string", "description": "The ID of the draft or deposition"}},
        "required": ["deposition_id"],
    },
)
async def get_deposition(deposition_id: str) -> Dict[str, Any]:
    return _summary(await _get_client().get_deposition(deposition_id))


@tool(
    name="publish_deposition",
    description=(
        "Publish a draft this server created. THIS CANNOT BE UNDONE: the record, its files and its DOI "
        "stay public. It works only after the operator has checked the draft on Zenodo and approved its "
        "fingerprint (ZENODO_PUBLISH_APPROVED). Call get_deposition, show the user the draft and its "
        "fingerprint, and let them approve; do not try to approve it yourself."
    ),
    parameters={
        "type": "object",
        "properties": {"deposition_id": {"type": "string", "description": "The ID of the draft to publish"}},
        "required": ["deposition_id"],
    },
)
async def publish_deposition(deposition_id: str) -> Dict[str, Any]:
    ledger.require(_ledger_path(), deposition_id)
    client = _get_client()
    draft = await client.get_deposition(deposition_id)
    if draft.get("submitted"):
        raise ValueError("The deposition is already published")
    if not draft.get("files"):
        raise ValueError("The draft has no files; nothing was published")
    current = fingerprint(draft)
    if current not in config.publish_approved:
        raise ValueError(
            f"Not approved. The draft's fingerprint is {current}. The operator must check the draft on "
            "Zenodo, set ZENODO_PUBLISH_APPROVED to this fingerprint and restart the server. "
            "Nothing was published."
        )
    return _summary(await client.publish_deposition(deposition_id))


@tool(
    name="discard_deposition",
    description="Delete a draft that was never published. Zenodo refuses for published records.",
    parameters={
        "type": "object",
        "properties": {"deposition_id": {"type": "string", "description": "The ID of the draft to delete"}},
        "required": ["deposition_id"],
    },
)
async def discard_deposition(deposition_id: str) -> Dict[str, Any]:
    ledger.require(_ledger_path(), deposition_id)
    await _get_client().delete_deposition(deposition_id)
    return {"deposition_id": str(deposition_id), "deleted": True}


@tool(
    name="create_new_version",
    description="Open a draft for the next version of a published record. Publishing it needs the same steps as a first release.",
    parameters={
        "type": "object",
        "properties": {"deposition_id": {"type": "string", "description": "The ID of the published record to build on"}},
        "required": ["deposition_id"],
    },
)
async def create_new_version(deposition_id: str) -> Dict[str, Any]:
    result = await _get_client().new_version(deposition_id)
    draft_url = (result.get("links") or {}).get("latest_draft", "")
    new_id = draft_url.rstrip("/").rsplit("/", 1)[-1]
    if not new_id.isdigit():
        raise ValueError(
            f"Zenodo did not return the new draft's ID; check the Zenodo account for a new draft of record {deposition_id}"
        )
    ledger.add(_ledger_path(), new_id)
    return _summary(await _get_client().get_deposition(new_id))


@tool(
    name="delete_deposition_file",
    description="Remove one file from a draft this server created, by file name. Zenodo refuses for published records.",
    parameters={
        "type": "object",
        "properties": {
            "deposition_id": {"type": "string", "description": "The ID of the draft"},
            "file_name": {"type": "string", "description": "The name of the file in the draft, as get_deposition shows it"},
        },
        "required": ["deposition_id", "file_name"],
    },
)
async def delete_deposition_file(deposition_id: str, file_name: str) -> Dict[str, Any]:
    ledger.require(_ledger_path(), deposition_id)
    await _get_client().delete_deposition_file(deposition_id, file_name)
    return _summary(await _get_client().get_deposition(deposition_id))
