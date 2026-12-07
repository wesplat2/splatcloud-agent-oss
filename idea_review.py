"""Private, persistent Discord review of ideas recorded in SQLite."""

import asyncio
from datetime import datetime, timezone
import logging
import sqlite3

import discord

from access import audit
from agent_commands import embed, user_text
from ideas import PENDING_REVIEW
from nextcloud_discord import ConfirmationView

LOG = logging.getLogger("splatcloud.idea_review")
NO_MENTIONS = discord.AllowedMentions.none()
DELIVERY_ERRORS = (discord.HTTPException, TimeoutError, OSError)
REQUIRED_PERMISSIONS = ("view_channel", "send_messages", "embed_links", "read_message_history")


class ReviewButtons(ConfirmationView):
    def __init__(self, review, *, disabled=False):
        super().__init__(timeout=None)
        self.review = review
        for button in self.children:
            button.disabled = disabled

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success, custom_id="splatcloud:idea:accept")
    async def accept(self, interaction, button):
        await self.review.decide(interaction, "Accepted")

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.danger, custom_id="splatcloud:idea:reject")
    async def reject(self, interaction, button):
        await self.review.decide(interaction, "Declined")


class IdeaReview:
    def __init__(self, bot, ideas, channel_id):
        self.bot = bot
        self.ideas = ideas
        self.channel_id = channel_id
        self.wakeup = asyncio.Event()
        self.channel_verified = False

    def changed(self):
        self.wakeup.set()

    async def destination(self):
        if self.bot.command_guild_id is None:
            return None
        channel = await self.bot.fetch_channel(self.channel_id)
        if (not isinstance(channel, discord.TextChannel) or channel.id != self.channel_id
                or channel.guild.id != self.bot.command_guild_id
                or channel.guild.me is None or not await self.bot.owner_only_text_channel(channel)):
            return None
        permissions = channel.permissions_for(channel.guild.me)
        return channel if all(getattr(permissions, flag) for flag in REQUIRED_PERMISSIONS) else None

    async def decide(self, interaction, decision):
        lease = self.bot.access.lease(interaction.user.id)
        message = interaction.message
        if (lease is None or not lease.owner or "manage_ideas" not in lease.permissions
                or interaction.channel_id != self.channel_id or interaction.guild_id != self.bot.command_guild_id
                or self.bot.command_guild_id is None or message is None or message.author.id != self.bot.user.id):
            await interaction.response.send_message("Only the owner can decide ideas in the review channel.",
                                                    ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with asyncio.timeout(10):
                channel = await self.destination()
        except DELIVERY_ERRORS:
            channel = None
        if channel is None:
            await interaction.edit_original_response(content="The private review channel could not be verified.")
            return
        review = self.ideas.review_for_message(message.id)
        idea = self.ideas.get(review.idea_id) if review is not None else None
        if (idea is None or idea.status not in PENDING_REVIEW or review.rendered_revision != idea.revision
                or not self.ideas.status(idea.id, decision, int(self.bot.clock().timestamp()), revision=idea.revision)):
            await interaction.edit_original_response(content="This idea changed or already has a decision.")
            return
        audit("idea_status", lease.user, idea=idea.id, status=decision)
        self.changed()
        word = "accepted" if decision == "Accepted" else "rejected"
        await interaction.edit_original_response(content=f"Idea #{idea.id} was {word}.")

    def render(self, idea_id, idea):
        result = embed(f"Idea #{idea_id}", self.description(idea) if idea else None)
        result.set_footer(text=f"Splatcloud idea review {idea_id}")
        if idea:
            result.timestamp = datetime.fromtimestamp(idea.created_at, timezone.utc)
            result.add_field(name="Submitter", value=f"<@{idea.author}> · `{idea.author}`", inline=False)
            result.add_field(name="State", value=idea.status)
            if idea.status in ("Accepted", "Declined"):
                result.colour = discord.Colour.green() if idea.status == "Accepted" else discord.Colour.red()
        else:
            result.add_field(name="State", value="Deleted")
        return result

    def description(self, idea):
        return user_text(self.bot.redact(idea.description), 3_800)

    async def find_post(self, channel, review):
        # A prior send can have succeeded before its message ID reached SQLite.
        # Identify the existing bot post before retrying with the same enforced nonce.
        since = datetime.fromtimestamp(review.attempted_at - 1, timezone.utc)
        count = 0
        async for message in channel.history(limit=101, after=since, oldest_first=True):
            count += 1
            if (message.author.id == self.bot.user.id and
                    any(item.footer.text == f"Splatcloud idea review {review.idea_id}" for item in message.embeds)):
                return message.id
        if count == 101:
            # The bounded scan could not prove that a previous post was absent.
            raise TimeoutError
        return None

    async def publish(self, channel, review):
        idea = self.ideas.get(review.idea_id)
        result = self.render(review.idea_id, idea)
        revision = idea.revision if idea else -2
        view = ReviewButtons(self, disabled=idea is None or idea.status not in PENDING_REVIEW)
        message_id = int(review.message_id) if review.message_id is not None else None
        if message_id is None and review.attempted_at is not None:
            message_id = await self.find_post(channel, review)
            channel = await self.destination()
            if channel is None:
                return
        if message_id is None and idea is not None:
            if review.attempted_at is None and not self.ideas.claim_review(idea.id, int(self.bot.clock().timestamp())):
                return
            message = await channel.send(embed=result, view=view, nonce=f"i{idea.id}", allowed_mentions=NO_MENTIONS)
            message_id = message.id
        elif message_id is not None:
            try:
                await channel.get_partial_message(message_id).edit(embed=result, view=view, allowed_mentions=NO_MENTIONS)
            except discord.NotFound as error:
                if error.code != 10008:
                    raise
                LOG.warning("Idea #%s review message was deleted", review.idea_id)
        self.ideas.render_review(review.idea_id, message_id, revision)

    async def notify(self, idea_id, decision):
        idea = self.ideas.get(idea_id)
        if idea is None or not self.ideas.claim_notice(idea_id, decision):
            return
        accepted = decision == "Accepted"
        result = embed("Your idea was accepted" if accepted else "Your idea was rejected", self.description(idea))
        result.colour = discord.Colour.green() if accepted else discord.Colour.red()
        result.add_field(name="Idea ID", value=f"#{idea_id}")
        delivered = False
        try:
            async with asyncio.timeout(10):
                user = self.bot.get_user(int(idea.author)) or await self.bot.fetch_user(int(idea.author))
                await user.send(embed=result, allowed_mentions=NO_MENTIONS, nonce=f"{'a' if accepted else 'r'}{idea_id}")
                delivered = True
        except DELIVERY_ERRORS as error:
            LOG.warning("Idea #%s decision DM could not be confirmed (%s)", idea_id, type(error).__name__)
        self.ideas.finish_notice(idea_id, decision, delivered)

    async def flush(self):
        jobs = self.ideas.pending_reviews()
        if jobs or not self.channel_verified:
            try:
                async with asyncio.timeout(10):
                    channel = await self.destination()
            except DELIVERY_ERRORS:
                channel = None
            if channel is None:
                if self.bot.command_guild_id is not None:
                    LOG.warning("Idea review channel could not be verified. Review messages remain queued.")
                self.channel_verified = False
            else:
                if not self.channel_verified:
                    LOG.info("Owner-only idea review channel verified")
                self.channel_verified = True
                for index, review in enumerate(jobs):
                    try:
                        async with asyncio.timeout(10):
                            # Verify current overwrites before each publication.
                            if index and (channel := await self.destination()) is None:
                                break
                            await self.publish(channel, review)
                    except DELIVERY_ERRORS as error:
                        LOG.warning("Idea #%s review delivery deferred (%s)", review.idea_id, type(error).__name__)
        for idea_id, decision in self.ideas.pending_notices():
            await self.notify(idea_id, decision)

    async def run(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            self.wakeup.clear()
            try:
                await self.flush()
            except sqlite3.Error as error:
                LOG.warning("Idea review state unavailable (%s)", type(error).__name__)
            try:
                await asyncio.wait_for(self.wakeup.wait(), 30)
            except TimeoutError:
                pass
