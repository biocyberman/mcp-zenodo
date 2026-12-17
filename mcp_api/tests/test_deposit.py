"""Deposit tools against a local stand-in for the Zenodo deposit API."""

import os
import sys
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from deposit_stub import DepositStub
from server import ledger
from server.config import ZenodoConfig, load_config
from server.tools import deposit_tool
from server.uploads import open_upload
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
        """The file's name once it passed every check."""
        with open_upload(name, str(self.root), limit) as upload:
            return upload.name

    def test_accepts_relative_and_absolute_files_inside(self):
        self.assertEqual(self.resolve("data.zip"), "data.zip")
        self.assertEqual(self.resolve(str(self.root / "sub" / "a.csv")), "a.csv")

    def test_unknown_home_folder_form_is_an_error_not_a_crash(self):
        with self.assertRaises(ValueError):
            self.resolve("~nosuchuser/x")

    def test_refuses_without_an_upload_folder(self):
        with self.assertRaisesRegex(ValueError, "Uploading is off"):
            open_upload("data.zip", None, 1000)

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
        (self.root / "inside").symlink_to(self.root / "data.zip")
        for bad in ["link", "dirlink/secret", "inside"]:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Symbolic"):
                self.resolve(bad)

    def test_refuses_folders_missing_empty_and_oversized_files(self):
        (self.root / "empty").write_bytes(b"")
        for bad in ["sub", ".", "missing", "empty"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.resolve(bad)
        with self.assertRaisesRegex(ValueError, "limit"):
            self.resolve("data.zip", limit=2)

    def test_refuses_hard_links_and_named_pipes(self):
        os.link(self.outside / "secret", self.root / "linked")
        os.mkfifo(self.root / "pipe")
        with self.assertRaisesRegex(ValueError, "hard links"):
            self.resolve("linked")
        with self.assertRaisesRegex(ValueError, "regular file"):
            self.resolve("pipe")

    def test_swapping_the_path_after_the_check_does_not_change_what_is_read(self):
        with open_upload("data.zip", str(self.root), 1000) as upload:
            (self.root / "data.zip").unlink()
            (self.root / "data.zip").symlink_to(self.outside / "secret")
            self.assertEqual(upload.stream.read(), b"abc")
            self.assertEqual(upload.md5(), "900150983cd24fb0d6963f7d28e17f72")


class DepositToolTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stub = DepositStub()
        origin = await self.stub.start(self.addAsyncCleanup)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        (self.folder / "release.zip").write_bytes(b"PK-data")
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.ledger = Path(state.name) / "drafts.json"
        self.client = MCPZenodoClient(api_token="secret", base_url=f"{origin}/api")
        self.addAsyncCleanup(self.client._close_session)
        self.use([])
        patcher = patch.object(deposit_tool, "_ledger_path", lambda: self.ledger)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use(self, approved):
        config = ZenodoConfig(enable_deposit=True, upload_dir=str(self.folder), publish_approved=approved)
        for target in (patch.object(deposit_tool, "config", config), patch.object(deposit_tool, "_client", self.client)):
            target.start()
            self.addCleanup(target.stop)

    async def draft(self, upload=True):
        did = (await deposit_tool.create_deposition(META))["deposition_id"]
        if upload:
            await deposit_tool.upload_deposition_file(did, "release.zip")
        return did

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
        await self.draft()
        self.assertTrue(self.stub.requests)
        self.assertTrue(all(auth == "Bearer secret" for _, _, auth in self.stub.requests))

    async def test_upload_to_a_bucket_on_another_host_is_refused_without_the_token(self):
        other = DepositStub()
        other_origin = await other.start(self.addAsyncCleanup)
        self.stub.bucket_on_other_host = f"{other_origin}/api/files/bucket-100"
        did = await self.draft(upload=False)
        with self.assertRaisesRegex(ValueError, "another host"):
            await deposit_tool.upload_deposition_file(did, "release.zip")
        self.assertEqual(other.requests, [])

    async def test_a_redirect_on_the_upload_is_not_followed(self):
        other = DepositStub()
        other_origin = await other.start(self.addAsyncCleanup)
        self.stub.redirect_to = f"{other_origin}/elsewhere"
        did = await self.draft(upload=False)
        with self.assertRaisesRegex(ValueError, "redirected"):
            await deposit_tool.upload_deposition_file(did, "release.zip")
        self.assertEqual(other.requests, [])

    async def test_corrupted_upload_is_reported(self):
        self.stub.corrupt_checksum = True
        did = await self.draft(upload=False)
        with self.assertRaisesRegex(ValueError, "differs from the local file"):
            await deposit_tool.upload_deposition_file(did, "release.zip")

    async def test_files_outside_the_upload_folder_never_reach_zenodo(self):
        did = await self.draft(upload=False)
        before = len(self.stub.requests)
        for bad in ["/etc/hosts", 42]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await deposit_tool.upload_deposition_file(did, bad)
        self.assertEqual(len(self.stub.requests), before)

    async def test_a_second_file_with_the_same_name_is_refused(self):
        did = await self.draft()
        with self.assertRaisesRegex(ValueError, "already has a file named"):
            await deposit_tool.upload_deposition_file(did, "release.zip")

    async def test_delete_a_file_from_a_draft(self):
        did = await self.draft()
        shown = await deposit_tool.delete_deposition_file(did, "release.zip")
        self.assertEqual(shown["files"], [])
        with self.assertRaisesRegex(ValueError, "No file named"):
            await deposit_tool.delete_deposition_file(did, "release.zip")

    async def test_drafts_made_elsewhere_cannot_be_changed_published_or_discarded(self):
        other = (await self.client.create_deposition(META))["id"]  # made by hand, not through the tools
        self.use([deposit_tool.fingerprint(self.stub.depositions[other])])
        for call in (
            deposit_tool.update_deposition_metadata(str(other), META),
            deposit_tool.upload_deposition_file(str(other), "release.zip"),
            deposit_tool.delete_deposition_file(str(other), "x"),
            deposit_tool.publish_deposition(str(other)),
            deposit_tool.discard_deposition(str(other)),
        ):
            with self.assertRaisesRegex(ValueError, "not created by this server"):
                await call
        self.assertIn(other, self.stub.depositions)
        self.assertEqual((await deposit_tool.get_deposition(str(other)))["deposition_id"], str(other))

    async def test_publish_needs_the_operators_approval_of_this_exact_draft(self):
        did = await self.draft()
        with self.assertRaisesRegex(ValueError, "Not approved"):
            await deposit_tool.publish_deposition(did)
        fingerprint = (await deposit_tool.get_deposition(did))["fingerprint"]
        self.use([fingerprint])
        # a change after the operator looked at the draft voids the approval
        await deposit_tool.update_deposition_metadata(did, {**META, "description": "<p>changed</p>"})
        with self.assertRaisesRegex(ValueError, "Not approved"):
            await deposit_tool.publish_deposition(did)
        self.assertFalse(self.stub.depositions[int(did)]["submitted"])
        approved = (await deposit_tool.get_deposition(did))["fingerprint"]
        self.use([approved])
        done = await deposit_tool.publish_deposition(did)
        self.assertTrue(done["submitted"])
        self.assertEqual(done["doi"], f"10.5281/zenodo.{did}")
        with self.assertRaisesRegex(ValueError, "already published"):
            await deposit_tool.publish_deposition(did)

    async def test_a_draft_without_files_is_not_published(self):
        did = await self.draft(upload=False)
        self.use([(await deposit_tool.get_deposition(did))["fingerprint"]])
        with self.assertRaisesRegex(ValueError, "no files"):
            await deposit_tool.publish_deposition(did)

    async def test_metadata_rejects_unknown_fields_and_bad_ids(self):
        did = await self.draft(upload=False)
        with self.assertRaisesRegex(ValueError, "Unsupported metadata fields: doi"):
            await deposit_tool.update_deposition_metadata(did, {**META, "doi": "10.1/x"})
        for bad in ["../records/1", "1/actions/publish", ""]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await deposit_tool.get_deposition(bad)

    async def test_discard_and_new_version(self):
        did = await self.draft(upload=False)
        self.assertTrue((await deposit_tool.discard_deposition(did))["deleted"])
        self.assertNotIn(int(did), self.stub.depositions)
        first = await self.draft()
        self.use([(await deposit_tool.get_deposition(first))["fingerprint"]])
        await deposit_tool.publish_deposition(first)
        draft = await deposit_tool.create_new_version(first)
        self.assertNotEqual(draft["deposition_id"], first)
        self.assertFalse(draft["submitted"])
        # the new draft was made by this server, so it can be edited
        await deposit_tool.update_deposition_metadata(draft["deposition_id"], META)

    async def test_token_is_required(self):
        anonymous = MCPZenodoClient(api_token=None, base_url=self.client.base_url)
        with self.assertRaisesRegex(ValueError, "token"):
            await anonymous.create_deposition(META)


class ConfigAndLedgerTests(TestCase):
    def test_bad_upload_limits_fall_back_to_the_default(self):
        for raw, expected in [("", 2048), ("0", 2048), ("-5", 2048), ("2GB", 2048), ("1.5", 2048), ("10", 10)]:
            with self.subTest(raw=raw), patch.dict(os.environ, {"ZENODO_MAX_UPLOAD_MB": raw}):
                self.assertEqual(load_config().max_upload_mb, expected)

    def test_a_damaged_draft_list_is_an_error_not_a_reset(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "drafts.json"
        ledger.add(path, "1")
        for damaged in ["{not json", '{"a": 1}']:
            path.write_text(damaged)
            with self.subTest(damaged=damaged):
                with self.assertRaisesRegex(ValueError, "damaged"):
                    ledger.add(path, "2")
                with self.assertRaisesRegex(ValueError, "damaged"):
                    ledger.require(path, "1")
                self.assertEqual(path.read_text(), damaged)

    def test_ids_accumulate(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "drafts.json"
        ledger.add(path, "1")
        ledger.add(path, 2)
        ledger.require(path, "1")
        ledger.require(path, "2")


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
