"""Owner-DM index commands and a single-attempt attachment delivery boundary."""

import asyncio
import json
import os
import re
import secrets
import shlex
import time
import unicodedata
from dataclasses import dataclass
from tempfile import TemporaryFile
from typing import Protocol

import discord
import httpx
from discord.http import MultipartParameters, handle_message_parameters

from nextcloud_beta import _inline, _row
from nextcloud_beta_reader import FileMetadata, InvalidQuery, MetadataMissing, MetadataUnavailable, _parts
from nextcloud_phase2_index import OwnerFilenameIndex
from nextcloud_phase2_reader import (
    DAV_PATH, FIXTURE_ORIGIN, MAX_ATTACHMENT_BYTES, AttachmentUnavailable, FileVersion, VersionChanged,
)

COMMANDS = {"index", "lookup", "more", "attach"}
HELP = (
    '`!nc-beta index [refresh]`\n'
    '`!nc-beta lookup "filename fragment" ["folder"]`\n'
    '`!nc-beta more <page ID>`\n'
    '`!nc-beta attach <result ID>` sends a separate copy to Discord.'
)
PAGE_SIZE = 5
TOKEN_SECONDS = 120
ATTACH_DEADLINE = 25
_TOKEN = re.compile(r"[A-Za-z0-9_-]{16}")
_COPY_NOTICE = "Discord receives a separate copy of this synthetic file."
_MISSING = "That version could not be verified. Run a new lookup."
_ATTACH_UNAVAILABLE = "Attachment unavailable. Download access is denied or could not be verified."
_UNCONFIRMED = "Discord delivery could not be confirmed. Check this DM before requesting a new result."


class AttachmentPost(Protocol):
    async def __call__(self, channel_id: int, *, params: MultipartParameters) -> None:
        """Perform one authenticated multipart POST without retry or redirect."""


class SingleAttemptDelivery:
    def __init__(self, post: AttachmentPost):
        self._post = post

    async def send_once(self, channel_id: int, attachment: discord.File, content: str) -> None:
        flags = discord.MessageFlags()
        flags.suppress_embeds = True
        with handle_message_parameters(
            content=content, file=attachment, flags=flags, allowed_mentions=discord.AllowedMentions.none(),
            nonce=secrets.token_hex(12),
        ) as params:
            await self._post(channel_id, params=params)


class DiscordAttachmentPost:
    """One fixed request on an injected transport. Startup supplies no live transport."""

    def __init__(self, transport: httpx.AsyncBaseTransport, *, bot_token=None):
        self._transport = transport
        self._bot_token = bot_token

    @classmethod
    def authenticated(cls, token):
        if not token or not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
            raise ValueError("Invalid Discord bot credential")
        return cls(httpx.AsyncHTTPTransport(retries=0, trust_env=False), bot_token=token)

    async def aclose(self):
        await self._transport.aclose()

    async def __call__(self, channel_id, *, params):
        if not 0 < channel_id < 2**64 or not params.multipart or len(params.multipart) != 2:
            raise ValueError("Invalid attachment request")
        payload, upload = params.multipart
        filename = upload["filename"]
        size = os.fstat(upload["value"].fileno()).st_size
        headers = {"Accept-Encoding": "identity"}
        if self._bot_token is not None:
            headers["Authorization"] = "Bot " + self._bot_token
        request = httpx.Request(
            "POST", f"https://discord.com/api/v10/channels/{channel_id}/messages",
            headers=headers,
            files=[
                ("payload_json", (None, payload["value"], "application/json")),
                ("files[0]", (filename, upload["value"], "application/octet-stream")),
            ],
        )
        response = await self._transport.handle_async_request(request)
        try:
            if (response.status_code not in (200, 201)
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                raise ValueError("Attachment confirmation unavailable")
            data = bytearray()
            if response.is_stream_consumed:
                data.extend(response.content)
            else:
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > 32_768:
                        raise ValueError("Attachment confirmation unavailable")
                    data.extend(chunk)
            if len(data) > 32_768:
                raise ValueError("Attachment confirmation unavailable")
            result = json.loads(data)
            attachment, = result["attachments"]
            if (result["channel_id"] != str(channel_id) or not re.fullmatch(r"[1-9][0-9]{0,19}", result["id"])
                    or attachment["filename"] != filename or type(attachment["size"]) is not int
                    or attachment["size"] != size):
                raise ValueError("Attachment confirmation unavailable")
        finally:
            await response.aclose()


@dataclass(frozen=True)
class _Cursor:
    channel: int
    expires: float
    page: int
    fragment: str
    folder: str
    after: tuple[str, str]


@dataclass(frozen=True)
class _Selection:
    channel: int
    expires: float
    version: FileVersion


def _save_token(tokens, record, maximum, now):
    for key, item in tuple(tokens.items()):
        if item.expires <= now:
            del tokens[key]
    if len(tokens) >= maximum:
        del tokens[next(iter(tokens))]
    key = secrets.token_urlsafe(12)
    tokens[key] = record
    return key


def _take_token(tokens, key, channel, now):
    if not _TOKEN.fullmatch(key):
        return None
    item = tokens.get(key)
    if item is None or item.channel != channel:
        return None
    del tokens[key]
    return item if now < item.expires else None


def _index_notes(status):
    notes = []
    if status.partial:
        notes.append("Partial index.")
    if status.stale:
        notes.append("Stale index. A recent complete pass is unavailable.")
    if status.capped:
        notes.append("Incomplete folder coverage. A DAV response exceeded its budget.")
    if status.disk_full:
        notes.append("Refresh paused at the catalogue disk budget.")
    elif status.paused:
        notes.append("Refresh paused. Run refresh again to retry.")
    elif status.active:
        notes.append("Refresh in progress. Run refresh again to resume.")
    return " ".join(notes) or "Index complete."


def _safe_name(name, redact):
    redacted = redact(name)
    stem = redacted.rsplit(".", 1)[0] if "." in redacted else redacted
    ascii_name = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    plain = re.sub(r"[^A-Za-z0-9_-]+", "-", ascii_name).strip("-_")[:64]
    # Use a neutral extension and a spoiler attachment, independent of source MIME and filename.
    candidate = plain + ".bin" if plain else "attachment.bin"
    return candidate if redact("SPOILER_" + candidate) == "SPOILER_" + candidate else "attachment.bin"


class NextcloudPhase2:
    @property
    def help_text(self):
        return HELP if self.synthetic else HELP + '\n`!nc-beta ls ["folder"] [page]` · `!nc-beta stat "file"`'

    def handles(self, argument):
        if not argument:
            return False
        action = argument.split(maxsplit=1)[0].lower()
        return action in COMMANDS or (not self.synthetic and action in {"ls", "find", "stat"})

    def __init__(self, index: OwnerFilenameIndex, delivery: SingleAttemptDelivery | None = None, *,
                 clock=time.monotonic, synthetic=True):
        self.index = index
        self.delivery = delivery
        self.clock = clock
        self.synthetic = synthetic
        self._cursors = {}
        self._selections = {}

    async def run(self, argument, channel, confirm_destination, redact):
        try:
            action, *args = shlex.split(argument)
        except ValueError:
            return HELP
        match action.lower(), args:
            case "index", []:
                return _index_notes(self.index.status())
            case "index", ["refresh"]:
                return _index_notes(await self.index.refresh())
            case "lookup" | "find", [fragment] | [fragment, _]:
                return await self._page(fragment, args[1] if len(args) == 2 else "/", None, 1, channel, redact)
            case "ls", [] | [_] | [_, _]:
                path = args[0] if args else "/"
                page = args[1] if len(args) == 2 else "1"
                if not re.fullmatch(r"[1-9][0-9]{0,5}", page):
                    raise InvalidQuery
                return await self._browse(path, int(page), redact)
            case "stat", [path]:
                proof = await self.index.reader.verify_file(_parts(path))
                return _inline((FileMetadata(proof.version.parts, False, proof.version.size, None),), redact)
            case "more", [token]:
                cursor = _take_token(self._cursors, token, channel, self.clock())
                if cursor is None:
                    return "That page ID expired or was already used. Run a new lookup."
                return await self._page(cursor.fragment, cursor.folder, cursor.after, cursor.page, channel, redact)
            case "attach", [token]:
                selection = _take_token(self._selections, token, channel, self.clock())
                if selection is None:
                    return "That result ID expired or was already used. Run a new lookup."
                return await self._attach(selection.version, channel, confirm_destination, redact)
            case _:
                return self.help_text

    async def _browse(self, path, page, redact):
        snapshot = await self.index.reader.scan_folder(_parts(path))
        items = [FileMetadata(parts, True, None, None) for parts in snapshot.folders]
        items.extend(FileMetadata(version.parts, False, version.size, None) for version in snapshot.files)
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        summary = f"Page {page}."
        if snapshot.partial:
            summary += " Partial folder coverage."
        if end < len(items):
            summary += f" More entries on page {page + 1}."
        return summary + "\n" + _inline(items[start:end], redact)

    async def _current(self, expected):
        try:
            proof = await self.index.reader.verify_file(expected.parts)
        except (MetadataMissing, VersionChanged):
            self.index.forget(expected)
            return None
        if proof.version != expected:
            self.index.forget(expected)
            return None
        return proof

    async def _download_proof(self, version):
        proof = await self._current(version)
        if proof is None:
            raise VersionChanged
        if not proof.download_allowed:
            raise AttachmentUnavailable
        return proof

    async def _page(self, fragment, folder, after, page, channel, redact):
        try:
            window = self.index.search(fragment, folder, after=after, limit=PAGE_SIZE)
        except InvalidQuery:
            return "Enter a filename fragment and an optional Files folder.\n" + HELP
        rows = []
        withheld = False
        selectable = False
        try:
            async with asyncio.timeout(12):
                for version in window.entries:
                    try:
                        proof = await self._current(version)
                    except Exception:
                        proof = None
                    if proof is None:
                        withheld = True
                        continue
                    item = FileMetadata(version.parts, False, version.size, None)
                    label = "Attachment unavailable"
                    if proof.download_allowed:
                        now = self.clock()
                        token = _save_token(self._selections, _Selection(channel, now + TOKEN_SECONDS, version), 64, now)
                        label = f"[{token}]"
                        selectable = True
                    rows.append(f"{_row(item, redact)} · {label}")
        except TimeoutError:
            withheld = True

        blocks = [f"Page {page}. {_index_notes(self.index.status())}"]
        if withheld:
            blocks.append("Partial results. Unverified matches were withheld.")
        if rows:
            blocks.append("```\n" + "\n".join(rows) + "\n```")
            if selectable:
                blocks.append("Use `!nc-beta attach <result ID>` within two minutes. Discord receives a separate copy.")
        else:
            blocks.append("No verified matches on this page.")
        if window.after is not None:
            now = self.clock()
            token = _save_token(self._cursors, _Cursor(channel, now + TOKEN_SECONDS, page + 1, fragment, folder, window.after), 8, now)
            blocks.append(f"Continue with `!nc-beta more {token}`.")
        return "\n".join(blocks)

    async def _attach(self, version, channel, confirm_destination, redact):
        attempted = False
        try:
            async with asyncio.timeout(ATTACH_DEADLINE):
                proof = await self._download_proof(version)
                if version.size > MAX_ATTACHMENT_BYTES:
                    if not self.synthetic:
                        return "The file exceeds the attachment limit."
                    if not await confirm_destination():
                        return None
                    await self._download_proof(version)
                    url = FIXTURE_ORIGIN + DAV_PATH.removesuffix("/remote.php/dav/") + f"/index.php/f/{version.file_id}"
                    if redact(url) != url:
                        return _MISSING
                    return f"Over the attachment limit. Sign in to the verified account to open this item.\n<{url}>"
                if self.delivery is None:
                    return "The single-attempt attachment transport is unavailable in this runtime."
                with TemporaryFile(mode="w+b") as target:
                    count = 0
                    async with self.index.reader.open_file(proof) as chunks:
                        async for chunk in chunks:
                            count += len(chunk)
                            if count > version.size or count > MAX_ATTACHMENT_BYTES:
                                raise MetadataUnavailable
                            target.write(chunk)
                    target.flush()
                    if count != version.size or os.fstat(target.fileno()).st_size != version.size:
                        return _MISSING
                    await self._download_proof(version)
                    if not await confirm_destination():
                        return None
                    target.seek(0)
                    attachment = discord.File(target, filename=_safe_name(version.parts[-1], redact), spoiler=True)
                    try:
                        attempted = True
                        await self.delivery.send_once(channel, attachment, _COPY_NOTICE if self.synthetic else
                                                      "Discord receives a separate copy of this file.")
                    finally:
                        attachment.close()
        except AttachmentUnavailable:
            return _UNCONFIRMED if attempted else _ATTACH_UNAVAILABLE
        except (MetadataMissing, VersionChanged):
            if attempted:
                return _UNCONFIRMED
            self.index.forget(version)
            return _MISSING
        except Exception:
            return _UNCONFIRMED if attempted else _MISSING
        return None
