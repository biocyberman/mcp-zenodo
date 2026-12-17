"""Tools that create and change Zenodo drafts.

They are registered only when ``ZENODO_ENABLE_DEPOSIT=true``. Three limits keep
a model from doing damage with them:

* files come only from the folder in ``ZENODO_UPLOAD_DIR`` (see ``uploads``);
* publishing needs ``ZENODO_ALLOW_PUBLISH=true``, which only the operator sets,
  and the caller must repeat the draft's exact title;
* drafts are discarded, never published, by default.
"""

from typing import Any, Dict, Optional

from ..config import config
from ..uploads import resolve_upload_path
from ..zenodo_client import MCPZenodoClient
from .registry import tool

_client = None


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
    return _summary(await _get_client().create_deposition(metadata))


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
    path = resolve_upload_path(file_path, config.upload_dir, config.max_upload_mb * 1024 * 1024)
    result = await _get_client().upload_to_deposition(deposition_id, path)
    return {
        "deposition_id": str(deposition_id),
        "filename": result.get("key") or path.name,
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
        "Publish a draft. THIS CANNOT BE UNDONE: the record, its files and its DOI stay public. "
        "Works only when the operator has set ZENODO_ALLOW_PUBLISH=true. Show the user the draft "
        "(get_deposition) and get their approval first."
    ),
    parameters={
        "type": "object",
        "properties": {
            "deposition_id": {"type": "string", "description": "The ID of the draft to publish"},
            "confirm_title": {
                "type": "string",
                "description": "The exact title of the draft, copied from get_deposition, to confirm which record is published",
            },
        },
        "required": ["deposition_id", "confirm_title"],
    },
)
async def publish_deposition(deposition_id: str, confirm_title: str) -> Dict[str, Any]:
    if not config.allow_publish:
        raise ValueError("Publishing is off: the operator must set ZENODO_ALLOW_PUBLISH=true")
    client = _get_client()
    draft = await client.get_deposition(deposition_id)
    if draft.get("submitted"):
        raise ValueError("The deposition is already published")
    title = (draft.get("metadata") or {}).get("title") or ""
    if not title or confirm_title != title:
        raise ValueError("confirm_title does not match the title of the draft; nothing was published")
    if not draft.get("files"):
        raise ValueError("The draft has no files; nothing was published")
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
        raise ValueError("Zenodo did not return the new draft")
    return _summary(await _get_client().get_deposition(new_id))
