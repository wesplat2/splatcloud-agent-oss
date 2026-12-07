"""Discord presentation for authorization, ideas, and owner-reviewed shares."""

import re
import secrets
import shlex
import time
from collections import deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass

import discord

from access import AccessError, USER_PERMISSIONS, audit, canonical, discord_id
from ideas import MAX_DESCRIPTION, STATUSES
from nextcloud import NextcloudError
from nextcloud_discord import ConfirmationView, request_public_share
from routing import idea_action
from uploads import FOOTER

NC_HELP = {
    'nc_browse': '`!nc ls ["path"] [page]`', 'nc_search': '`!nc find "name" ["directory"]`',
    'nc_metadata': '`!nc stat "path"`', 'nc_quota': '`!nc quota`', 'nc_link': '`!nc link "path"`',
    'nc_share': '`!nc share "path"` (owner approval)',
}


def private(message):
    return message.channel.type == discord.ChannelType.private


class DirectReply:
    """Keep the original channel identity while delivering results privately."""

    def __init__(self, message, lease):
        self.author = message.author
        self.lease = lease
        self.guard = lease.current
        self.channel = self
        self.id = message.channel.id
        self.type = message.channel.type

    def typing(self):
        return nullcontext()

    async def destination(self):
        self.guard()
        channel = self.author.dm_channel or await self.author.create_dm()
        self.guard()
        return channel

    async def send(self, *args, **kwargs):
        channel = await self.destination()
        kwargs.setdefault('allowed_mentions', discord.AllowedMentions.none())
        await channel.send(*args, **kwargs)

    reply = send


class CommandBudget:
    """Bound concurrent and repeated remote work across legacy and v3 commands."""

    def __init__(self):
        self.active = set()
        self.recent = {False: deque(maxlen=36), True: deque(maxlen=12)}

    @contextmanager
    def claim(self, lease):
        now = time.monotonic()
        recent = self.recent[lease.owner]
        while recent and recent[0][0] <= now - 60:
            recent.popleft()
        if len(recent) == recent.maxlen or sum(user == lease.user for _, user in recent) >= 12:
            raise AccessError('Remote commands are rate limited. Try again in a minute.')
        if lease.user in self.active or not lease.owner and len(self.active) >= 2:
            raise AccessError('A remote command is already in progress. Try again shortly.')
        self.active.add(lease.user)
        recent.append((now, lease.user))
        try:
            yield
        finally:
            self.active.remove(lease.user)


async def private_destination(message):
    if isinstance(message, DirectReply):
        return await message.destination()
    if private(message):
        return message.channel
    raise AccessError('This confirmation requires a private response.')


def page_number(value):
    if not re.fullmatch('[1-9][0-9]{0,3}', value):
        raise AccessError('Use a page number from 1 to 9999.')
    return int(value)


def identifier(value):
    if not re.fullmatch('[1-9][0-9]{0,18}', value) or int(value) > 2**63 - 1:
        raise AccessError('Use a positive idea ID.')
    return int(value)


def embed(title, description=None):
    result = discord.Embed(title=title, description=description, colour=0x3498DB)
    result.set_footer(text=FOOTER)
    return result


def user_text(value, limit):
    # Break links as well as Markdown. Preserve the original submission in SQLite.
    escaped = discord.utils.escape_markdown(discord.utils.escape_mentions(value), ignore_links=False)
    escaped = re.sub(r'(?i)https?://', lambda match: match.group()[:5] + '\u200b' + match.group()[5:], escaped)
    return escaped.encode('utf-16-le', errors='replace')[:limit * 2].decode('utf-16-le', errors='ignore').rstrip('\\')


class IdeaDeleteConfirmation(ConfirmationView):
    def __init__(self, lease, channel_id, ideas, suggestion, changed):
        super().__init__(timeout=120)
        self.lease = lease
        self.channel_id = channel_id
        self.ideas = ideas
        self.suggestion = suggestion
        self.changed = changed
        self.deadline = time.monotonic() + self.timeout

    async def interaction_check(self, interaction):
        if (interaction.user.id != self.lease.user or interaction.channel_id != self.channel_id
                or interaction.guild_id is not None):
            await interaction.response.send_message('Only the owner can use this confirmation.', ephemeral=True)
            return False
        return True

    @discord.ui.button(label='Delete suggestion', style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if not await self.interaction_check(interaction):
            return
        if self.is_finished() or time.monotonic() >= self.deadline:
            await interaction.response.send_message('This confirmation expired.', ephemeral=True)
            return
        self.lease.require('manage_ideas')
        self.stop()
        item = self.suggestion
        deleted = self.ideas.delete(item.id, item.revision)
        if deleted:
            self.changed()
        audit('idea_delete', self.lease.user, idea=item.id, applied=deleted)
        text = 'Suggestion deleted.' if deleted else 'The suggestion changed. Request a new confirmation.'
        await interaction.response.edit_message(content=text, view=None)

    @discord.ui.button(label='Cancel', style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if not await self.interaction_check(interaction):
            return
        if self.is_finished() or time.monotonic() >= self.deadline:
            await interaction.response.send_message('This confirmation expired.', ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(content='Deletion cancelled.', view=None)


class ResetConfirmation(ConfirmationView):
    def __init__(self, lease, dm_id, target, scope, reset):
        super().__init__(timeout=120)
        self.lease = lease
        self.dm_id = dm_id
        self.target = target
        self.scope = scope
        self.reset = reset
        self.deadline = time.monotonic() + self.timeout

    async def consume(self, interaction):
        if (not self.lease.owner or interaction.user.id != self.lease.user
                or interaction.channel_id != self.dm_id or interaction.guild_id is not None):
            await interaction.response.send_message('Only the owner can use this confirmation in their DM.',
                                                    ephemeral=True)
            return False
        if self.is_finished() or time.monotonic() >= self.deadline:
            await interaction.response.send_message('This confirmation expired or was already used.', ephemeral=True)
            return False
        self.lease.require('reset')
        self.stop()
        return True

    @discord.ui.button(label='Reset headquarters AI memory', style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if await self.consume(interaction):
            self.reset(self.target, self.scope)
            audit('memory_reset', self.lease.user, target=self.target, channel=self.scope)
            await interaction.response.edit_message(
                content=f'Headquarters AI memory cleared for Discord ID `{self.target}`.', view=None,
            )

    @discord.ui.button(label='Cancel', style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if await self.consume(interaction):
            await interaction.response.edit_message(content='AI memory reset cancelled.', view=None)


@dataclass(frozen=True)
class ShareRequest:
    lease: object
    path: str
    identity: tuple
    expires: float
    destination: discord.DMChannel


class AgentCommands:
    def __init__(self, access, ideas, redact, now, *, idea_changed=lambda: None):
        self.access, self.ideas, self.redact, self.now = access, ideas, redact, now
        self.shares = {}
        self.idea_changed = idea_changed

    async def users(self, message, lease, command, argument, cloud):
        lease.require('manage_users')
        if command == '!users':
            page = page_number(argument or '1')
            users = self.access.list_users(page)
            rows = [f'`{lease.user}` · Owner'] if page == 1 else []
            rows.extend(f'`{user}` · User' for user in users[:10])
            if len(users) > 10:
                rows.append(f'Next page `!users {page + 1}`')
            await message.reply(embed=embed(f'Splatcloud Users · Page {page}', '\n'.join(rows) or 'No users on this page.'))
            return
        try:
            values = shlex.split(argument)
        except ValueError:
            raise AccessError('Check the quotes around the directory.') from None
        if len(values) < 2:
            raise AccessError('Use `!user <action> <Discord ID or mention>` or see `!help`.')
        action, target, *args = values
        user = discord_id(target)
        if action == 'info':
            account = self.access.lease(user)
            if account is None:
                raise AccessError('This user is not authorized.')
            page = page_number(args[0]) if len(args) == 1 else 1
            if len(args) > 1:
                raise AccessError('Use `!user info <user> [path page]`.')
            granted = ', '.join(sorted(account.permissions))
            denied = ', '.join(sorted(USER_PERMISSIONS - account.permissions)) or 'None'
            result = embed(f'Splatcloud User · {user}', f'Role **{"Owner" if account.owner else "User"}**')
            result.add_field(name='Allowed', value=granted, inline=False)
            result.add_field(name='Denied', value=denied, inline=False)
            roots = account.roots[(page - 1) * 3:page * 3]
            for root in roots:
                result.add_field(name='Authorized directory', value=discord.utils.escape_markdown(self.redact('/' + '/'.join(root)))[:1024], inline=False)
            if not roots:
                result.add_field(name='Authorized directories', value='Entire application account' if account.owner else 'None on this page')
            if len(account.roots) > page * 3:
                result.add_field(name='Next path page', value=f'`!user info {user} {page + 1}`')
            if account.gemini_rpm is not None:
                result.add_field(name='Gemini requests per minute', value=str(account.gemini_rpm))
            if account.default_path:
                result.add_field(name='Default upload directory', value=discord.utils.escape_markdown(self.redact(account.default_path))[:1024], inline=False)
            await message.reply(embed=result)
            return
        arity = {'add': 0, 'remove': 0, 'grant': 1, 'revoke': 1, 'allowpath': 1, 'denypath': 1, 'uploadpath': 1, 'geminirpm': 1}
        if arity.get(action) != len(args):
            raise AccessError('Check `!help` for user management command syntax.')
        value = args[0] if args else None
        if action in ('uploadpath', 'geminirpm') and value == '--clear':
            value = None
        if action == 'geminirpm' and value is not None:
            if not re.fullmatch('[1-9][0-9]{0,2}', value):
                raise AccessError('Use a Gemini limit from 1 to 600 requests per minute or `--clear`.')
            value = int(value)
        if user == lease.user:
            raise AccessError('The owner role is protected.')
        if action in ('allowpath', 'uploadpath') and value is not None:
            value = canonical(value)
            target_lease = self.access.lease(user)
            if value == '/' or target_lease is None:
                raise AccessError('Choose a specific Nextcloud directory and an authorized user.')
            if cloud is None or (await cloud.stat(value)).get('type') != 'directory':
                raise AccessError('Choose an existing Nextcloud directory.')
            lease.require('manage_users')
            target_lease.current()
        self.access.change(lease.user, action, user, value)
        await message.reply(f'Updated access for Discord ID `{user}`.')

    async def idea(self, message, lease, command, argument):
        now = int(self.now().timestamp())
        author = None if lease.owner else lease.user
        if command == '!ideas':
            first, _, rest = argument.partition(' ')
            if first == 'all':
                lease.require('manage_ideas')
                page = page_number(rest.strip() or '1')
                prefix = '!ideas all'
                target = None
            else:
                lease.require('idea_view')
                page = page_number(argument or '1')
                prefix = '!ideas'
                target = lease.user
            ideas, more = self.ideas.list(page, target)
            result = embed(f'Splatcloud Ideas · Page {page}', 'No suggestions on this page.' if not ideas else None)
            for item in ideas:
                result.add_field(name=f'#{item.id} · {item.status}', value=user_text(self.redact(item.description), 500) or '—', inline=False)
            if more:
                result.add_field(name='Next page', value=f'`{prefix} {page + 1}`')
            await message.reply(embed=result)
            return
        action, _, value = argument.partition(' ')
        ref, _, words = value.strip().partition(' ')
        if action == 'set':
            lease.require('manage_ideas')
            state, _, response = words.strip().partition(' ')
            if state not in STATUSES:
                raise AccessError('Choose submitted, review, accept, develop, complete, or decline.')
            action, value = state, f'{ref} {response}'
        changing = action in STATUSES and idea_action(argument, lease.owner) == 'manage_ideas'
        if action in ('view', 'status', 'delete') or changing:
            viewing = action in ('view', 'status')
            if viewing:
                lease.require('idea_view')
            else:
                lease.require('manage_ideas')
            ref, _, response = value.strip().partition(' ') if action in STATUSES else (value.strip(), '', '')
            if len(response) > 500:
                raise AccessError('Limit the owner response to 500 characters.')
            idea_id = identifier(ref)
            item = self.ideas.get(idea_id, author)
            if item is None:
                raise AccessError('Suggestion not found.')
            if viewing:
                result = embed(f'Splatcloud Idea #{item.id} · {item.status}', user_text(self.redact(item.description), 3200))
                result.add_field(name='Author', value=f'`{item.author}`')
                result.add_field(name='Created', value=f'<t:{item.created_at}:f>')
                result.add_field(name='Updated', value=f'<t:{item.modified_at}:f>')
                if item.response:
                    result.add_field(name='Owner response', value=user_text(self.redact(item.response), 1000), inline=False)
                await message.reply(embed=result)
            elif action == 'delete':
                destination = await private_destination(message)
                await message.reply(f'Delete suggestion #{item.id}? Confirm within two minutes.',
                                    view=IdeaDeleteConfirmation(lease, destination.id, self.ideas, item, self.idea_changed))
            else:
                if not self.ideas.status(item.id, STATUSES[action], now, self.redact(response.strip())[:500] or None,
                                         revision=item.revision):
                    raise AccessError('The suggestion changed. Review its current state and try again.')
                self.idea_changed()
                audit('idea_status', lease.user, idea=item.id, status=STATUSES[action])
                await message.reply(f'Suggestion #{item.id} is now {STATUSES[action].lower()}.')
            return
        lease.require('idea_submit')
        if action == 'submit':
            argument = value.strip()
        if not 1 <= len(argument) <= MAX_DESCRIPTION:
            raise AccessError(f'Include a suggestion of up to {MAX_DESCRIPTION:,} characters.')
        idea_id = self.ideas.add(lease.user, self.redact(argument), now)
        self.idea_changed()
        await message.reply(f'Suggestion #{idea_id} saved for review.')

    def prune_shares(self):
        for key, share in list(self.shares.items()):
            try:
                share.lease.current()
            except AccessError:
                del self.shares[key]
                continue
            if time.monotonic() >= share.expires:
                del self.shares[key]

    async def share(self, message, lease, cloud, path):
        path = lease.path('nc_share', path)
        destination = await private_destination(message)
        if lease.owner:
            await request_public_share(message, path, cloud, self.redact, dm=destination,
                                       guard=lambda: lease.path('nc_share', path))
            return
        original = await cloud.share_target(path)
        lease.path('nc_share', path)
        if self.redact(original.path) != original.path:
            raise AccessError('Choose a path without credential text.')
        self.prune_shares()
        if len(self.shares) >= 25 or any(s.lease.user == lease.user for s in self.shares.values()):
            raise AccessError('A share request is already pending or the review queue is full.')
        key = secrets.token_hex(6)
        self.shares[key] = ShareRequest(lease, path, original.identity, time.monotonic() + 600, destination)
        audit('public_share_requested', lease.user)
        await message.reply(f'Public share request `{key}` is ready for owner review for ten minutes.')

    async def review_shares(self, message, lease, cloud, argument):
        lease.require('confirm_shares')
        self.prune_shares()
        if not argument:
            rows = [f'`!shares {key}` · Discord ID `{s.lease.user}`' for key, s in self.shares.items()]
            await message.reply(embed=embed('Splatcloud Share Requests', '\n'.join(rows) or 'No pending requests.'))
            return
        destination = await private_destination(message)
        request = self.shares.pop(argument, None)
        if request is None or cloud is None:
            raise AccessError('This share request is no longer available.')

        def guard():
            lease.require('confirm_shares')
            if time.monotonic() >= request.expires:
                raise AccessError('This share request expired.')
            request.lease.path('nc_share', request.path)

        async def deliver(url):
            request.lease.path('nc_share', request.path)
            await request.destination.send(f'Approved public read-only link\n<{url}>',
                                           suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none())

        await request_public_share(message, request.path, cloud, self.redact, guard=guard,
                                   dm=destination, expected=request.identity, deliver=deliver)
