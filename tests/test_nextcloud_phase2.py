import asyncio
import json
import os
import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import httpx

import test_nextcloud_beta as beta
from app import SplatcloudBot, main
from nextcloud import DAV, RESOURCE_TYPE, encoded_path
from nextcloud_beta_reader import ACCOUNT_PATH, FIXTURE_ORIGIN
from nextcloud_phase2_discord import DiscordAttachmentPost, NextcloudPhase2, SingleAttemptDelivery
from nextcloud_phase2_index import FRESH_SECONDS, OwnerFilenameIndex
from nextcloud_phase2_reader import (
    DOWNLOAD, ETAG, FILE_ID, MAX_ATTACHMENT_BYTES, READ, SIZE, VISIBILITY, FixtureOwnerDav,
)
from routing import CHANNEL_SETTINGS


@dataclass
class Item:
    id: int = 0
    etag: str = '"fixture-1"'
    data: bytes = b"synthetic attachment"
    visibility: str = "visible"
    read: str = "allow"
    download: str = "allow"
    size: int | None = None

    @property
    def length(self):
        return len(self.data) if self.size is None else self.size


class DavFixture:
    def __init__(self):
        self.items = {(): Item(), ("Incoming",): Item(), ("Own",): Item(), ("Team",): Item()}
        for index in range(8):
            folder = ("Incoming", "Own", "Team")[index % 3]
            self.items[(folder, f"Note {index}.txt")] = Item(id=100 + index)
        self.calls = []
        self.override = None
        self.extra = {}

    def handle(self, request):
        assert request.url.scheme == "https" and request.url.host == "metadata-fixture.invalid"
        assert request.url.raw_path.startswith(ACCOUNT_PATH.encode() + b"/")
        assert "authorization" not in request.headers
        rest = unquote(request.url.raw_path.decode()[len(ACCOUNT_PATH):].strip("/"))
        path = tuple(rest.split("/")) if rest else ()
        depth = request.headers.get("Depth")
        self.calls.append((request.method, path, depth))
        if self.override and (answer := self.override(request, path, depth)) is not None:
            return answer
        item = self.items.get(path)
        if item is None:
            return httpx.Response(404)
        if request.method == "GET":
            assert request.headers["If-Match"] == item.etag
            assert request.headers["Accept-Encoding"] == "identity"
            return httpx.Response(200, headers={
                "Content-Length": str(item.length), "ETag": item.etag, "OC-FileId": str(item.id),
            }, content=item.data)
        assert request.method == "PROPFIND" and depth in ("0", "1")
        root = ET.Element(DAV + "multistatus")
        keys = [path]
        if depth == "1":
            # Deliberately emit reverse order to exercise local ordering.
            keys.extend(sorted((key for key in self.items if key and key[:-1] == path), reverse=True))
        for key in keys:
            root.append(self.row(key))
        root.extend(self.extra.get((path, depth), ()))
        return httpx.Response(207, content=ET.tostring(root))

    def row(self, path, *, href=None):
        item = self.items[path]
        response = ET.Element(DAV + "response")
        ET.SubElement(response, DAV + "href").text = href or ACCOUNT_PATH + "/" + encoded_path(path)
        propstat = ET.SubElement(response, DAV + "propstat")
        ET.SubElement(propstat, DAV + "status").text = "HTTP/1.1 200 OK"
        props = ET.SubElement(propstat, DAV + "prop")
        kind = ET.SubElement(props, RESOURCE_TYPE)
        ancestors = [self.items[path[:i]] for i in range(len(path)) if path[:i] in self.items]
        visibility = "hidden" if any(node.visibility == "hidden" for node in ancestors) else item.visibility
        read = "deny" if any(node.read == "deny" for node in ancestors) else item.read
        download = "deny" if any(node.download == "deny" for node in ancestors) else item.download
        for tag, value in ((VISIBILITY, visibility), (READ, read), (DOWNLOAD, download)):
            ET.SubElement(props, tag).text = value
        if item.id:
            ET.SubElement(props, FILE_ID).text = str(item.id)
            ET.SubElement(props, ETAG).text = item.etag
            ET.SubElement(props, SIZE).text = str(item.length)
        else:
            ET.SubElement(kind, DAV + "collection")
        return response


class Stream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, delay=0):
        self.chunks = chunks
        self.delay = delay
        self.closed = False

    async def __aiter__(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        for chunk in self.chunks:
            yield chunk
        if self.closed:
            raise AssertionError("Read after close")

    async def aclose(self):
        self.closed = True


class Phase2Gateway(unittest.IsolatedAsyncioTestCase):
    command = beta.GatewayTests.command
    response = beta.GatewayTests.response
    response_message = staticmethod(beta.GatewayTests.response_message)

    async def asyncSetUp(self):
        await beta.GatewayTests.asyncSetUp(self)
        self.time = 1000
        self.dav = DavFixture()
        self.reader = FixtureOwnerDav(self.dav.handle)
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(self.directory) / "index.db"
        self.delivered = []
        self.post_reply = None
        self.staged = []
        original = tempfile.TemporaryFile

        def record_temp(*args, **kwargs):
            file = original(*args, **kwargs)
            self.staged.append(file)
            return file

        self.enterContext(patch("nextcloud_phase2_discord.TemporaryFile", side_effect=record_temp))
        self.open_index()

    def open_index(self):
        self.db = self.enterContext(closing(sqlite3.connect(self.db_path)))
        self.index = OwnerFilenameIndex(self.db, beta.OWNER, self.reader, clock=lambda: self.time)
        post = DiscordAttachmentPost(httpx.MockTransport(self.handle_post))
        self.bot.nextcloud_beta.phase2 = NextcloudPhase2(
            self.index, SingleAttemptDelivery(post), clock=lambda: self.time,
        )

    def handle_post(self, request):
        self.assertEqual(request.method, "POST")
        self.assertEqual(str(request.url), f"https://discord.com/api/v10/channels/{beta.DM}/messages")
        message = BytesParser(policy=policy.default).parsebytes(
            ("Content-Type: " + request.headers["Content-Type"] + "\r\n\r\n").encode() + request.content,
        )
        metadata, upload = list(message.iter_parts())
        payload = json.loads(metadata.get_payload(decode=True))
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertEqual(payload["flags"], 4)
        self.assertTrue(payload["enforce_nonce"])
        self.assertIn("Discord receives a separate copy", payload["content"])
        self.assertEqual(len(payload["attachments"]), 1)
        self.assertEqual(upload.get_content_type(), "application/octet-stream")
        self.assertEqual(upload.get_param("name", header="content-disposition"), "files[0]")
        name = upload.get_filename()
        body = upload.get_payload(decode=True)
        self.assertRegex(name, r"^SPOILER_[A-Za-z0-9_-]{1,64}\.bin$")
        self.delivered.append((name, body))
        if self.post_reply is not None:
            if isinstance(self.post_reply, Exception):
                raise self.post_reply
            return self.post_reply
        return httpx.Response(200, json={
            "channel_id": str(beta.DM), "id": "900", "attachments": [{"filename": name, "size": len(body)}],
        })

    async def refresh(self):
        await self.command("!nc-beta index refresh")
        return self.response()

    async def complete(self):
        self.assertIn("resume", await self.refresh())
        self.assertIn("Index complete", await self.refresh())

    async def lookup(self, fragment):
        await self.command(f'!nc-beta lookup "{fragment}"')
        return self.response()

    def token(self, output):
        return re.search(r"\[([A-Za-z0-9_-]{16})\]", output)[1]

    async def test_bounded_refresh_resumes_after_restart_and_pages_stay_deterministic(self):
        first = await self.refresh()
        self.assertIn("Partial index", first)
        self.assertIn("Stale index", first)
        self.assertEqual(self.dav.calls, [("PROPFIND", (), "1"), ("PROPFIND", ("Incoming",), "1")])
        self.db.close()
        self.open_index()
        self.assertIn("Index complete", await self.refresh())
        self.assertEqual(self.dav.calls[2:], [("PROPFIND", ("Own",), "1"), ("PROPFIND", ("Team",), "1")])

        self.dav.calls.clear()
        page = await self.lookup("Note")
        self.assertEqual(len(self.dav.calls), 5)
        self.assertIn("Page 1", page)
        for index in range(5):
            self.assertIn(f"Note {index}.txt", page)
        self.assertNotIn("Note 5.txt", page)
        cursor = re.search(r"more ([A-Za-z0-9_-]{16})", page)[1]
        self.dav.items[("Team", "Note 5.txt")].etag = '"updated"'
        await self.command(f"!nc-beta more {cursor}")
        next_page = self.response()
        self.assertIn("Page 2", next_page)
        self.assertIn("Partial results", next_page)
        self.assertIn("Partial index", next_page)
        self.assertNotIn("Note 5.txt", next_page)
        self.assertIn("Note 6.txt", next_page)
        self.assertIn("Note 7.txt", next_page)
        self.assertEqual(len(self.dav.calls), 8)
        await self.command(f"!nc-beta more {cursor}")
        self.assertIn("already used", self.response())

        self.time += FRESH_SECONDS + 1
        result = await self.lookup("Note 0")
        self.assertIn("Stale index", result)
        self.assertIn("Note 0.txt", result)

    async def test_revoked_visibility_and_read_and_old_rename_are_purged(self):
        await self.complete()
        old = ("Incoming", "Note 0.txt")
        new = ("Incoming", "Renamed.txt")
        self.dav.items[new] = self.dav.items.pop(old)
        self.dav.items[("Team",)].visibility = "hidden"
        self.dav.items[("Own", "Note 1.txt")].read = "deny"
        for fragment in ("Note 0", "Note 1", "Note 2"):
            result = await self.lookup(fragment)
            self.assertIn("withheld", result)
            self.assertNotIn(fragment, result)
        self.assertFalse(self.index.search("Note 0", "/").entries)
        self.assertFalse(self.index.search("Note 2", "/").entries)
        self.assertFalse(self.index.search("Note 1", "/").entries)
        for _ in range(4):
            second = await self.refresh()
            if not self.index.status().active:
                break
        self.assertIn("Index complete", second)
        self.assertFalse(self.index.search("Note", "/Team").entries)
        self.assertIn("Renamed.txt", await self.lookup("Renamed"))

    async def test_pause_resume_and_malformed_or_foreign_rows(self):
        self.dav.override = lambda req, path, depth: httpx.Response(503, text=beta.SECRET) if path == ("Incoming",) else None
        answer = await self.refresh()
        self.assertIn("paused", answer)
        self.assertNotIn(beta.SECRET, answer)
        self.dav.override = None
        key = ("Incoming", "Note 0.txt")
        self.dav.extra[(("Incoming",), "1")] = (
            self.dav.row(key, href="https://foreign.invalid/" + beta.SECRET),
            self.dav.row(key, href=ACCOUNT_PATH + "/Incoming/%2F" + beta.SECRET),
            self.dav.row(key),  # Conflicting canonical row removes both observations.
        )
        await self.refresh()
        final = await self.refresh()
        self.assertTrue(any(call[1] == ("Incoming",) for call in self.dav.calls[2:]))
        self.assertIn("Partial index", final)
        self.assertNotIn(beta.SECRET, final)
        self.assertFalse(self.index.search("Note 0", "/").entries)

    async def test_ordinary_dav_permissions_do_not_supply_policy_proof(self):
        key = ("Incoming", "Note 0.txt")

        def insufficient(request, path, depth):
            if path != key:
                return None
            row = self.dav.row(key)
            props = row.find(f".//{DAV}prop")
            props.remove(props.find(DOWNLOAD))
            ET.SubElement(props, "{http://owncloud.org/ns}permissions").text = "R"
            root = ET.Element(DAV + "multistatus")
            root.append(row)
            return httpx.Response(207, content=ET.tostring(root))

        await self.refresh()
        self.assertEqual(self.dav.calls, [("PROPFIND", (), "1"), ("PROPFIND", ("Incoming",), "1")])
        self.dav.override = insufficient
        result = await self.lookup("Note 0")
        self.assertIn("Note 0.txt", result)
        self.assertIn("Attachment unavailable", result)
        self.assertNotRegex(result, r"\[[A-Za-z0-9_-]{16}\]")
        self.assertEqual(self.delivered, [])

    async def test_visible_file_is_indexed_without_download_permission_or_workarounds(self):
        key = ("Own", "Note 1.txt")
        self.dav.items[key].size = MAX_ATTACHMENT_BYTES + 1
        for download in ("deny", "unknown", "hidden"):
            with self.subTest(download=download):
                self.dav.items[key].download = download
                self.dav.calls.clear()
                await self.complete()
                self.assertTrue(self.index.search("Note 1", "/").entries)
                result = await self.lookup("Note 1")
                self.assertIn("Note 1.txt", result)
                self.assertIn("Attachment unavailable", result)
                self.assertNotRegex(result, r"\[[A-Za-z0-9_-]{16}\]")
                self.assertNotIn("https://", result)
                self.assertNotIn("!nc-beta attach", result)
                self.assertTrue(all(call[0] == "PROPFIND" for call in self.dav.calls))
                self.assertEqual(self.staged, [])
                self.assertEqual(self.delivered, [])
        self.dav.items[key].download = "allow"
        self.assertTrue(self.token(await self.lookup("Note 1")))

    async def test_successful_attachment_requires_selection_and_closes_one_temp(self):
        key = ("Own", "café @ everyone \x60 report.gif")
        self.dav.items[key] = Item(id=200, data=b"single synthetic copy")
        await self.complete()
        result = await self.lookup("café")
        self.assertIn("Discord receives a separate copy.", result)
        token = self.token(result)
        self.assertEqual(self.delivered, [])
        self.dav.calls.clear()
        await self.command(f"!nc-beta attach {token}")
        self.send.assert_not_awaited()
        self.assertEqual(self.delivered, [("SPOILER_cafe-everyone-report.bin", b"single synthetic copy")])
        self.assertEqual(self.dav.calls, [("PROPFIND", key, "0"), ("GET", key, None), ("PROPFIND", key, "0")])
        self.assertEqual(len(self.staged), 1)
        self.assertTrue(self.staged[0].closed)
        await self.command(f"!nc-beta attach {token}")
        self.assertIn("already used", self.response())
        self.assertEqual(len(self.delivered), 1)

    async def test_rechecks_file_id_etag_size_hidden_denied_and_unknown(self):
        key = ("Own", "Note 1.txt")
        await self.complete()
        for field, value in (
            ("id", 700), ("etag", '"next-version"'), ("size", 74),
            ("visibility", "hidden"), ("read", "deny"), ("download", "deny"), ("download", "unknown"),
        ):
            with self.subTest(field=field, value=value):
                self.dav.items[key] = Item(id=101)
                if not self.index.search("Note 1", "/").entries:
                    await self.complete()
                token = self.token(await self.lookup("Note 1"))
                setattr(self.dav.items[key], field, value)
                self.dav.calls.clear()
                await self.command(f"!nc-beta attach {token}")
                result = self.response()
                self.assertIn("Attachment unavailable" if field == "download" else "could not be verified", result)
                self.assertNotIn("https://", result)
                self.assertEqual(self.dav.calls, [("PROPFIND", key, "0")])
                self.assertEqual(self.staged, [])
                self.assertEqual(self.delivered, [])
                self.assertEqual(bool(self.index.search("Note 1", "/").entries), field == "download")

    async def test_oversize_only_returns_current_same_origin_sign_in_url(self):
        key = ("Own", "Large.bin")
        self.dav.items[key] = Item(id=450, size=MAX_ATTACHMENT_BYTES + 1)
        await self.complete()
        token = self.token(await self.lookup("Large"))
        self.dav.calls.clear()
        await self.command(f"!nc-beta attach {token}")
        body = self.response()
        self.assertIn(f"<{FIXTURE_ORIGIN}/cloud/index.php/f/450>", body)
        self.assertIn("Sign in", body)
        self.assertEqual(self.dav.calls, [("PROPFIND", key, "0"), ("PROPFIND", key, "0")])
        self.assertEqual(self.staged, [])
        self.assertEqual(self.delivered, [])
        token = self.token(await self.lookup("Large"))
        self.dav.items[key].download = "deny"
        self.dav.calls.clear()
        await self.command(f"!nc-beta attach {token}")
        result = self.response()
        self.assertIn("Attachment unavailable", result)
        self.assertNotIn("https://", result)
        self.assertEqual(self.dav.calls, [("PROPFIND", key, "0")])

    async def test_wrong_dm_nonowner_and_expired_selection_are_denied(self):
        await self.complete()
        token = self.token(await self.lookup("Note 1"))
        self.dav.calls.clear()
        await self.command(f"!nc-beta attach {token}", author=beta.OTHER)
        await self.command(f"!nc-beta attach {token}", guild_id="299")
        self.get_channel.return_value = beta.channel_data(beta.OWNER, beta.OTHER, kind=3)
        await self.command(f"!nc-beta attach {token}")
        self.get_channel.return_value = beta.channel_data(beta.OWNER, channel_id=beta.DM + 1)
        await self.command(f"!nc-beta attach {token}", channel_id=beta.DM + 1)
        self.send.assert_awaited_once()
        self.assertIn("expired", self.send.await_args.kwargs["params"].payload["content"])
        self.send.reset_mock()
        self.assertEqual(self.dav.calls, [])

        self.get_channel.return_value = beta.channel_data(beta.OWNER)
        self.time += 120
        await self.command(f"!nc-beta attach {token}")
        self.assertIn("expired", self.response())
        self.assertEqual(self.dav.calls, [])
        self.assertEqual(self.delivered, [])

    async def test_final_destination_is_rechecked_after_stream(self):
        await self.complete()
        token = self.token(await self.lookup("Note 1"))
        self.get_channel.side_effect = [beta.channel_data(beta.OWNER), beta.channel_data(beta.OWNER, beta.OTHER, kind=3)]
        await self.command(f"!nc-beta attach {token}")
        self.send.assert_not_awaited()
        self.assertEqual(self.delivered, [])
        self.assertEqual(len(self.staged), 1)
        self.assertTrue(self.staged[0].closed)

    async def test_dav_redirect_precondition_headers_and_stream_fail_closed(self):
        key = ("Own", "Note 1.txt")
        await self.complete()
        item = self.dav.items[key]
        cases = [
            (302, {"Location": "https://foreign.invalid/" + beta.SECRET}, []),
            (412, {}, []),
            (200, {"ETag": '"unexpected"'}, [item.data]),
            (200, {"Content-Length": str(item.length + 1)}, [item.data]),
            (200, {"OC-FileId": "999"}, [item.data]),
            (200, {}, [item.data[:-1]]),
            (200, {}, [item.data, b"excess"]),
        ]
        for status, changed, chunks in cases:
            with self.subTest(status=status, changed=changed, chunks=chunks):
                if not self.index.search("Note 1", "/").entries:
                    await self.complete()
                token = self.token(await self.lookup("Note 1"))
                stream = Stream(chunks)

                def response(request, path, depth):
                    if request.method == "GET":
                        headers = {"Content-Length": str(item.length), "ETag": item.etag, **changed}
                        return httpx.Response(status, headers=headers, stream=stream, request=request)
                    return None

                self.dav.override = response
                self.dav.calls.clear()
                with self.assertNoLogs(level="WARNING"), self.assertNoLogs("httpx", "DEBUG"):
                    await self.command(f"!nc-beta attach {token}")
                self.assertNotIn(beta.SECRET, self.response())
                self.assertEqual(sum(call[0] == "GET" for call in self.dav.calls), 1)
                self.assertTrue(stream.closed)
                self.assertTrue(self.staged[-1].closed)
                self.assertEqual(self.delivered, [])

    async def test_change_during_stream_and_deadline_clean_up(self):
        key = ("Own", "Note 1.txt")
        await self.complete()
        item = self.dav.items[key]
        token = self.token(await self.lookup("Note 1"))

        def change(request, path, depth):
            if request.method == "GET":
                response = httpx.Response(200, headers={
                    "ETag": item.etag, "Content-Length": str(item.length),
                }, content=item.data)
                item.download = "deny"
                return response
            return None

        self.dav.override = change
        await self.command(f"!nc-beta attach {token}")
        self.assertIn("Attachment unavailable", self.response())
        self.assertTrue(self.staged[-1].closed)
        self.assertEqual(self.delivered, [])
        item.download = "allow"
        await self.complete()
        token = self.token(await self.lookup("Note 1"))
        stream = Stream([item.data], delay=2)

        def slow(request, path, depth):
            if request.method == "GET":
                return httpx.Response(200, headers={
                    "ETag": item.etag, "Content-Length": str(item.length),
                }, stream=stream, request=request)
            return None

        self.dav.override = slow
        with patch("nextcloud_phase2_discord.ATTACH_DEADLINE", 0.05):
            await self.command(f"!nc-beta attach {token}")
        self.assertIn("could not be verified", self.response())
        self.assertTrue(stream.closed)
        self.assertTrue(self.staged[-1].closed)

    async def test_discord_ambiguity_and_redirect_never_resend_and_always_cleanup(self):
        await self.complete()
        for reply in (
            httpx.Response(502, text=beta.SECRET),
            httpx.Response(302, headers={"Location": "https://foreign.invalid/" + beta.SECRET}),
            httpx.Response(200, json={"unexpected": beta.SECRET}),
            httpx.ReadError(beta.SECRET),
        ):
            token = self.token(await self.lookup("Note 1"))
            before = len(self.delivered)
            self.post_reply = reply
            with self.assertNoLogs(level="WARNING"), self.assertNoLogs("httpx", "DEBUG"):
                await self.command(f"!nc-beta attach {token}")
            answer = self.response()
            self.assertIn("could not be confirmed", answer)
            self.assertNotIn(beta.SECRET, answer)
            self.assertEqual(len(self.delivered), before + 1)
            self.assertTrue(self.staged[-1].closed)
            await self.command(f"!nc-beta attach {token}")
            self.assertIn("already used", self.response())
            self.assertEqual(len(self.delivered), before + 1)


class Phase2Startup(unittest.IsolatedAsyncioTestCase):
    async def test_opt_in_and_owner_bound_durable_checkpoint(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {
            "DISCORD_TOKEN": "fixture-token", "OWNER_ID": str(beta.OWNER), "GEMINI_MODEL": "fixture-model",
            "GEMINI_API_KEY": "fixture-key", "SPLATCLOUD_DATA_DIR": str(directory),
        }
        env.update({key: str(index) for index, key in enumerate(CHANNEL_SETTINGS.values(), start=20)})
        db_path = directory / "rd008-fixture-index.db"

        async def capture(instance, token):
            if "SPLATCLOUD_NC_PHASE2_SYNTHETIC" not in os.environ:
                self.assertIsNone(instance.nextcloud_beta)
                self.assertFalse(db_path.exists())
            else:
                phase2 = instance.nextcloud_beta.phase2
                self.assertIsNone(phase2.delivery)
                self.assertTrue(db_path.is_file())
                self.assertTrue((await phase2.index.refresh()).active)

        with patch("app.load_dotenv"), patch.object(SplatcloudBot, "start", autospec=True, side_effect=capture):
            with patch.dict(os.environ, env, clear=True):
                await main()
            with patch.dict(os.environ, {**env, "SPLATCLOUD_NC_PHASE2_SYNTHETIC": "true"}, clear=True):
                await main()

        with closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("SELECT owner, active FROM scan_state").fetchone(), (str(beta.OWNER), 1))
            with self.assertRaisesRegex(ValueError, "owner mismatch"):
                OwnerFilenameIndex(db, beta.OTHER, FixtureOwnerDav(DavFixture().handle))
