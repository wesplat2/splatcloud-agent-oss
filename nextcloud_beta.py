"""Owner-only Discord commands for the synthetic Nextcloud metadata beta."""

import asyncio
import re
import shlex

import discord

from nextcloud_beta_reader import (
    MAX_PAGE, FileMetadata, InvalidQuery, MetadataLimit, MetadataMissing, MetadataReader,
)
from nextcloud_discord import safe_text

COMMAND = "!nc-beta"
TITLE = "Nextcloud metadata beta · synthetic data"
LIVE_TITLE = "Nextcloud owner catalogue"
HELP = (
    '`!nc-beta ls ["folder"] [page]`\n'
    '`!nc-beta find "filename fragment" ["folder"]`\n'
    '`!nc-beta stat "path"`'
)


def _row(item: FileMetadata, redact) -> str:
    name = safe_text(redact("/" + "/".join(item.parts)))
    # Keep URLs, mentions, and escapes inert even in clients that copy or reformat code.
    name = name.replace(":", r"\u003a").replace("@", r"\u0040").replace("<", r"\u003c").replace(">", r"\u003e")
    if len(name) > 144:
        name = name[:143] + "…"
    kind = "folder" if item.directory else "file"
    size = str(item.size_bytes) if item.size_bytes is not None else ""
    day = item.modified_at[:10] if item.modified_at else ""
    size = f" · {size if redact(size) == size else '[redacted]'} B" if size else ""
    modified = f" · {day if redact(day) == day else '[redacted]'} UTC" if day else ""
    return f"{kind} {name}{size}{modified}"


def _inline(entries, redact) -> str:
    if not entries:
        return "No entries to show."
    return "```\n" + "\n".join(_row(item, redact) for item in entries) + "\n```"


class NextcloudBeta:
    def __init__(self, owner_id: int, reader: MetadataReader | None, redact, *, phase2=None):
        self.owner_id = owner_id
        self.reader = reader
        self.redact = redact
        self.phase2 = phase2
        self._active = asyncio.Lock()

    async def _verified_channel(self, channel, fetch_channel, *, fresh=False):
        channel_id = channel.id
        if fresh or not channel.recipients:
            # discord.py's MESSAGE_CREATE channel can be a recipient-less placeholder.
            try:
                async with asyncio.timeout(5):
                    channel = await fetch_channel(channel_id)
            except Exception:
                return False
        return (isinstance(channel, discord.DMChannel) and channel.id == channel_id
                and len(channel.recipients) == 1 and channel.recipients[0].id == self.owner_id)

    async def handle(self, message: discord.Message, argument: str, fetch_channel) -> None:
        if (message.guild is not None or message.author.id != self.owner_id or message.webhook_id is not None
                or not isinstance(message.channel, discord.DMChannel) or self._active.locked()):
            return
        async with self._active:
            if not await self._verified_channel(message.channel, fetch_channel):
                return
            phase2 = self.phase2 if self.phase2 is not None and self.phase2.handles(argument) else None

            async def confirm_destination():
                return await self._verified_channel(message.channel, fetch_channel, fresh=True)

            if self.reader is None and phase2 is None:
                if argument.lower() not in ("", "help"):
                    return
                result = self.phase2.help_text
            else:
                result = None
            try:
                if phase2 is not None:
                    result = await phase2.run(argument, message.channel.id, confirm_destination, self.redact)
                elif self.reader is not None:
                    result = await self._run(argument)
                    if self.phase2 is not None and argument.lower() in ("", "help"):
                        result += "\n" + self.phase2.help_text
            except InvalidQuery:
                result = f"Enter a Files path, filename fragment, or page in the supported format.\n{HELP}"
            except MetadataMissing:
                result = "The requested item or folder could not be verified."
            except MetadataLimit:
                result = "Metadata limit reached. No entries shown. Try a smaller folder or a more specific search."
            except Exception:
                # Reader failures can contain raw paths, query text, provider bodies, or credentials.
                result = "The metadata reader is unavailable. Try again later."
            if result is None or (phase2 is not None and not await confirm_destination()):
                return
            try:
                async with asyncio.timeout(5):
                    await message.reply(f"**{TITLE if self.reader is not None else LIVE_TITLE}**\n{result}", allowed_mentions=discord.AllowedMentions.none(),
                                        suppress_embeds=True)
            except Exception:
                return

    async def _run(self, argument: str) -> str:
        try:
            action, *values = shlex.split(argument) or ["help"]
        except ValueError:
            return HELP
        match action.lower(), len(values):
            case "ls", 0 | 1 | 2:
                path = values[0] if values else "/"
                page_text = values[1] if len(values) == 2 else "1"
                if not re.fullmatch(r"[1-9][0-9]?", page_text) or int(page_text) > MAX_PAGE:
                    raise InvalidQuery
                page = int(page_text)
                result = await self.reader.list_folder(path, page)
                summary = f"Page {page}."
                if result.next_page:
                    summary += f" More entries on page {result.next_page}."
                if result.partial:
                    summary += " Partial listing. Some entries could not be verified."
                return f"{summary}\n{_inline(result.entries, self.redact)}"
            case "find", 1 | 2:
                result = await self.reader.find_files(values[0], values[1] if len(values) == 2 else "/")
                summary = "Partial results. Narrow the filename or folder." if result.partial else "Filename matches."
                return f"{summary}\n{_inline(result.entries, self.redact)}"
            case "stat", 1:
                item = await self.reader.stat(values[0])
                return _inline((item,), self.redact)
            case _:
                return HELP
