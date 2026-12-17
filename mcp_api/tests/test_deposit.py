"""Deposit tools against a local stand-in for the Zenodo deposit API."""

import sys
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from deposit_stub import DepositStub
from server.config import ZenodoConfig
from server.tools import deposit_tool
from server.uploads import resolve_upload_path
from server.zenodo_client import MCPZenodoClient
from zenodo_stub import DEPOSIT_TOOL_NAMES, TOOL_NAMES, start_stub

SERVER = Path(__file__).resolve().parents[2] / "mcp_sdk_core" / "server" / "server.py"
META = {"title": "PANRISK open data", "upload_type": "dataset", "description": "<p>x</p>",
        "creators": [{"name": "NOVODAN ApS"}], "license": "cc-by-4.0", "version": "1.0.0"}


class UploadPathTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "data.zip").write_bytes(b"abc")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "a.csv").write_bytes(b"1")
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        self.outside = Path(outside.name).resolve()
        (self.outside / "secret").write_bytes(b"s")

    def resolve(self, name, limit=1000):
        return resolve_upload_path(name, str(self.root), limit)

    def test_accepts_relative_and_absolute_files_inside(self):
        self.assertEqual(self.resolve("data.zip"), self.root / "data.zip")
        self.assertEqual(self.resolve(str(self.root / "sub" / "a.csv")), self.root / "sub" / "a.csv")

    def test_refuses_without_an_upload_folder(self):
        with self.assertRaisesRegex(ValueError, "Uploading is off"):
            resolve_upload_path("data.zip", None, 1000)

    def test_refuses_paths_that_leave_the_folder(self):
        for bad in ["../x", str(self.outside / "secret"), "/etc/passwd", "sub/../../x", "~/.ssh/id_rsa"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.resolve(bad)

    def test_refuses_hidden_files_and_folders(self):
        (self.root / ".env").write_bytes(b"k=v")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_bytes(b"c")
        for bad in [".env", ".git/config"]:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Hidden"):
                self.resolve(bad)

    def test_refuses_symbolic_links_to_files_and_folders(self):
        (self.root / "link").symlink_to(self.outside / "secret")
        (self.root / "dirlink").symlink_to(self.outside, target_is_directory=True)
        for bad in ["link", "dirlink/secret"]:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Symbolic"):
                self.resolve(bad)

    def test_refuses_folders_missing_empty_and_oversized_files(self):
        (self.root / "empty").write_bytes(b"")
        for bad in ["sub", ".", "missing", "empty"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.resolve(bad)
        with self.assertRaisesRegex(ValueError, "limit"):
            self.resolve("data.zip", limit=2)


class DepositToolTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stub = DepositStub()
        origin = await self.stub.start(self.addAsyncCleanup)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        (self.folder / "release.zip").write_bytes(b"PK-data")
        self.client = MCPZenodoClient(api_token="secret", base_url=f"{origin}/api")
        self.addAsyncCleanup(self.client._close_session)
        self.use(allow_publish=False)

    def use(self, allow_publish):
        config = ZenodoConfig(enable_deposit=True, upload_dir=str(self.folder), allow_publish=allow_publish)
        for target in (patch.object(deposit_tool, "config", config), patch.object(deposit_tool, "_client", self.client)):
            target.start()
            self.addCleanup(target.stop)

    async def test_draft_upload_and_summary(self):
        draft = await deposit_tool.create_deposition(META)
        self.assertEqual(draft["doi"], f"10.5281/zenodo.{draft['deposition_id']}")
        did = draft["deposition_id"]
        uploaded = await deposit_tool.upload_deposition_file(did, "release.zip")
        self.assertEqual(uploaded["size"], 7)
        shown = await deposit_tool.get_deposition(did)
        self.assertEqual([f["filename"] for f in shown["files"]], ["release.zip"])
        self.assertEqual(self.stub.bodies["release.zip"], b"PK-data")
        self.assertNotIn("links", shown)

    async def test_token_goes_to_the_api_and_the_bucket(self):
        did = (await deposit_tool.create_deposition(META))["deposition_id"]
        await deposit_tool.upload_deposition_file(did, "release.zip")
        self.assertTrue(self.stub.requests)
        self.assertTrue(all(auth == "Bearer secret" for _, _, auth in self.stub.requests))

    async def test_upload_to_a_bucket_on_another_host_is_refused_without_the_token(self):
        other = DepositStub()
        other_origin = await other.start(self.addAsyncCleanup)
        self.stub.bucket_on_other_host = f"{other_origin}/api/files/bucket-100"
        did = (await deposit_tool.create_deposition(META))["deposition_id"]
        with self.assertRaisesRegex(ValueError, "another host"):
            await deposit_tool.upload_deposition_file(did, "release.zip")
        self.assertEqual(other.requests, [])

    async def test_corrupted_upload_is_reported(self):
        self.stub.corrupt_checksum = True
        did = (await deposit_tool.create_deposition(META))["deposition_id"]
        with self.assertRaisesRegex(ValueError, "different file"):
            await deposit_tool.upload_deposition_file(did, "release.zip")

    async def test_files_outside_the_upload_folder_never_reach_zenodo(self):
        did = (await deposit_tool.create_deposition(META))["deposition_id"]
        before = len(self.stub.requests)
        with self.assertRaises(ValueError):
            await deposit_tool.upload_deposition_file(did, "/etc/hosts")
        self.assertEqual(len(self.stub.requests), before)

    async def test_publish_is_off_by_default(self):
        did = (await deposit_tool.create_deposition(META))["deposition_id"]
        await deposit_tool.upload_deposition_file(did, "release.zip")
        with self.assertRaisesRegex(ValueError, "ZENODO_ALLOW_PUBLISH"):
            await deposit_tool.publish_deposition(did, META["title"])
        self.assertFalse(self.stub.depositions[int(did)]["submitted"])

    async def test_publish_needs_the_exact_title_and_a_file(self):
        self.use(allow_publish=True)
        did = (await deposit_tool.create_deposition(META))["deposition_id"]
        with self.assertRaisesRegex(ValueError, "no files"):
            await deposit_tool.publish_deposition(did, META["title"])
        await deposit_tool.upload_deposition_file(did, "release.zip")
        with self.assertRaisesRegex(ValueError, "confirm_title"):
            await deposit_tool.publish_deposition(did, "Some other title")
        self.assertFalse(self.stub.depositions[int(did)]["submitted"])
        done = await deposit_tool.publish_deposition(did, META["title"])
        self.assertTrue(done["submitted"])
        self.assertEqual(done["doi"], f"10.5281/zenodo.{did}")
        with self.assertRaisesRegex(ValueError, "already published"):
            await deposit_tool.publish_deposition(did, META["title"])

    async def test_metadata_rejects_unknown_fields_and_bad_ids(self):
        did = (await deposit_tool.create_deposition(META))["deposition_id"]
        with self.assertRaisesRegex(ValueError, "Unsupported metadata fields: doi"):
            await deposit_tool.update_deposition_metadata(did, {**META, "doi": "10.1/x"})
        for bad in ["../records/1", "1/actions/publish", ""]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await deposit_tool.get_deposition(bad)

    async def test_discard_and_new_version(self):
        did = (await deposit_tool.create_deposition(META))["deposition_id"]
        self.assertTrue((await deposit_tool.discard_deposition(did))["deleted"])
        self.assertNotIn(int(did), self.stub.depositions)
        self.use(allow_publish=True)
        first = (await deposit_tool.create_deposition(META))["deposition_id"]
        await deposit_tool.upload_deposition_file(first, "release.zip")
        await deposit_tool.publish_deposition(first, META["title"])
        draft = await deposit_tool.create_new_version(first)
        self.assertNotEqual(draft["deposition_id"], first)
        self.assertFalse(draft["submitted"])

    async def test_token_is_required(self):
        anonymous = MCPZenodoClient(api_token=None, base_url=self.client.base_url)
        with self.assertRaisesRegex(ValueError, "token"):
            await anonymous.create_deposition(META)


class RegistrationTests(IsolatedAsyncioTestCase):
    async def tools(self, **extra):
        origin = await start_stub(self.addAsyncCleanup)
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = {"HOME": home.name, "ZENODO_API_URL": f"{origin}/api", "ZENODO_API_TOKEN": "t", **extra}
        parameters = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=env, cwd=home.name)
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = (await session.list_tools()).tools
                for tool in listed:
                    for name, schema in tool.inputSchema["properties"].items():
                        self.assertTrue(schema.get("description"), f"{tool.name}.{name}")
                return {tool.name for tool in listed}

    async def test_server_is_read_only_by_default(self):
        self.assertEqual(await self.tools(), TOOL_NAMES)

    async def test_deposit_tools_appear_only_when_enabled(self):
        self.assertEqual(await self.tools(ZENODO_ENABLE_DEPOSIT="true"), TOOL_NAMES | DEPOSIT_TOOL_NAMES)
