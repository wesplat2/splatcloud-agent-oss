"""Direct Discord commands and the administrator approval for public links."""

import io
import json
import shlex
import time

import discord

from access import audit
from nextcloud import Nextcloud, NextcloudError, Resource, redact_metadata

def safe_text(value: str) -> str:
    # A JSON string makes invisible characters and path boundaries visible. Escaping
    # backticks keeps untrusted filenames inside the Discord code block.
    return json.dumps(value, ensure_ascii=True).replace("`", r"\u0060")


class ConfirmationView(discord.ui.View):
    async def on_error(self, interaction, error, item):
        audit('discord_confirmation_error', interaction.user.id, error=type(error).__name__)


class ShareConfirmation(ConfirmationView):
    def __init__(self, cloud: Nextcloud, target: Resource, owner_id: int, channel_id: int, redact, guard, deliver=None):
        super().__init__(timeout=120)
        self.cloud = cloud
        self.target = target
        self.owner_id = owner_id
        self.channel_id = channel_id
        self.redact = redact
        self.guard = guard
        self.deliver = deliver
        self.deadline = time.monotonic() + self.timeout

    async def _consume(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id or interaction.channel_id != self.channel_id or interaction.guild_id:
            await interaction.response.send_message("Only the requesting administrator can use this confirmation.",
                                                    ephemeral=True)
            return False
        if self.is_finished() or time.monotonic() >= self.deadline:
            await interaction.response.send_message("This confirmation expired or was already used.", ephemeral=True)
            return False
        # Discord callbacks run on the event loop. Stop the view before the first await
        # in the authorized path so simultaneous clicks cannot use it twice.
        self.stop()
        return True

    @discord.ui.button(label="Create read-only public link", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._consume(interaction):
            return
        await interaction.response.defer()
        try:
            url = await self.cloud._create_confirmed_share(self.target, self.guard)
        except NextcloudError as error:
            audit("public_share_result", self.owner_id, outcome="failed_or_uncertain")
            result = self.redact(str(error))
        else:
            audit("public_share_result", self.owner_id, outcome="created")
            result = (f"Public read-only link\n<{url}>" if self.redact(url) == url else
                      "The share result could not be displayed. Check Nextcloud.")
        await interaction.edit_original_response(
            content=result, view=None, attachments=[], allowed_mentions=discord.AllowedMentions.none(),
        )
        if self.deliver is not None and result.startswith('Public read-only link'):
            try:
                await self.deliver(url)
            except (NextcloudError, discord.HTTPException):
                audit('public_share_delivery', self.owner_id, outcome='not_delivered')

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._consume(interaction):
            await interaction.response.edit_message(content="Public share cancelled.", view=None, attachments=[])


async def request_public_share(message: discord.Message, path: str, cloud: Nextcloud, redact, *, guard,
                               dm=None, expected=None, deliver=None) -> None:
    dm = message.channel if dm is None else dm
    if dm.type != discord.ChannelType.private:
        raise NextcloudError("Public shares must be confirmed in your DM with the bot.")
    guard()
    target = await cloud.share_target(path)
    guard()
    if expected is not None and target.identity != expected:
        raise NextcloudError("The item changed. Request a fresh public share.")
    if redact(target.path) != target.path:
        raise NextcloudError("Choose a share path that does not contain credential text.")
    view = ShareConfirmation(cloud, target, message.author.id, dm.id, redact, guard, deliver)
    scope = "directory and its contents" if target.directory else "file"
    warning = (f"Create a public read-only link for this {scope}? Anyone with the link may be able to view "
               "or download the shared data. Confirm within two minutes.")
    path_preview = safe_text(target.path)
    if len(path_preview) <= 1_500:
        await message.reply(f"{warning}\n```\n{path_preview}\n```", view=view, suppress_embeds=True)
    else:
        attachment = discord.File(io.BytesIO(path_preview.encode()), filename="nextcloud-share-path.txt")
        await message.reply(f"{warning}\nReview the exact path in the attachment.", view=view, file=attachment,
                            suppress_embeds=True)


async def run_command(command: str, cloud: Nextcloud, *, help_text, authorize, authorize_path, share_handler) -> str | dict | None:
    try:
        args = shlex.split(command)
    except ValueError:
        return "Check the quotes around the Nextcloud path or file name."
    if not args:
        return help_text
    action, *values = args
    authorize(action.lower())
    match action.lower(), len(values):
        case "ls", 0 | 1 | 2:
            path = values[0] if values else "/"
            page = values[1] if len(values) == 2 else "1"
            if not page.isascii() or not page.isdecimal() or not 1 <= len(page) <= 5 or int(page) < 1:
                return "Use a positive page number."
            authorize_path("ls", path)
            return await cloud.browse(path, page=int(page))
        case "find", 1 | 2:
            path = values[1] if len(values) == 2 else "/"
            authorize_path("find", path)
            return await cloud.search(values[0], path)
        case "stat", 1:
            authorize_path("stat", values[0])
            return await cloud.stat(values[0])
        case "quota", 0:
            return await cloud.quota()
        case "link", 1:
            authorize_path("link", values[0])
            url = await cloud.login_link(values[0])
            return f"Nextcloud sign-in and file access required.\n<{url}>"
        case "share", 1:
            await share_handler(values[0])
            return None
        case _:
            return help_text


async def send_result(message: discord.Message, result: str | dict, redact) -> None:
    if isinstance(result, str):
        await message.reply(redact(result), suppress_embeds=True)
        return
    encoded = json.dumps(redact_metadata(result, redact), ensure_ascii=True, indent=2).replace("`", r"\u0060")
    if len(encoded) <= 1_850:
        await message.reply(f"```json\n{encoded}\n```", suppress_embeds=True)
    else:
        attachment = discord.File(io.BytesIO(encoded.encode()), filename="nextcloud-result.json")
        await message.reply("Nextcloud result attached.", file=attachment, suppress_embeds=True)
