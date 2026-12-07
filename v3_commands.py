"""Discord workflows added in v3. All replies use the dispatcher's response target."""

import asyncio
import io
import json
import re
import shlex
import time
from datetime import datetime

import discord

from access import AccessError, audit
from agent_commands import NC_HELP, embed, page_number, user_text
from nextcloud import NextcloudError, NextcloudHTTPError, has_invalid_characters, strong_etag
from nextcloud_discord import send_result
from routing import ANY_COMMAND_CHANNEL, HQ, UPLOADS, route_for
from services import BACKUP_MARKER, JELLYFIN_BACKUP_MARKER, backup_status
from uploads import TransferError, filename

DOWNLOAD_CAP = 8 * 1024 * 1024
REFERENCE = re.compile(r'[0-9a-f]{16}')

HELP = {
    'help': '`!help [command]` shows commands for this department.',
    'whoami': '`!whoami` shows your role and permissions.',
    'ai': '`!ai <request>` replies in this channel using your public headquarters history.',
    'nc': '`!nc` shows Nextcloud syntax for this department.',
    'nc ls': NC_HELP['nc_browse'],
    'nc find': NC_HELP['nc_search'],
    'nc stat': NC_HELP['nc_metadata'],
    'nc link': NC_HELP['nc_link'],
    'nc share': NC_HELP['nc_share'] + '. The owner approves the request using a private confirmation.',
    'nc quota': NC_HELP['nc_quota'],
    'search': '`!search "file name" ["/directory"]` searches authorized folders.',
    'download': '`!download "/path"` or `!download <upload reference>` delivers a file privately. '
                'Large files use a sign-in link when permitted.',
    'quota': '`!quota` is an alias for `!nc quota`.',
    'upload': '`!upload ["directory"]` takes 1–10 attachments. {upload_default} '
              'Maximum {file_limit} MiB per file and {batch_limit} MiB per batch.',
    'myuploads': '`!myuploads [page]` lists your recent uploads.',
    'recent': '`!recent [page]` lists uploads you may view.',
    'uploadinfo': '`!uploadinfo <reference>` reports the recorded outcome and current availability.',
    'reset': '`!reset [Discord ID or mention]` requests a private confirmation to clear only that user’s '
             'public headquarters AI history. Omit the user to select yourself.',
    'services': '`!services` shows agent response, cached health and public playback verification status.',
    'uptime': '`!uptime` shows monitoring coverage and incident history.',
    'changelog': '`!changelog [page]` shows published updates.',
    'briefing': '`!briefing` sends a private preview.',
    'briefing last': '`!briefing last` or `!briefing YYYY-MM-DD` opens the archive.',
    'status': '`!status` reports system resource usage.',
    'health': '`!health` checks Nextcloud health.',
    'idea': '`!idea <description>` or `!idea submit <description>` saves a suggestion.',
    'ideas': '`!ideas [page]` lists your own suggestions.',
    'idea view': '`!idea view <ID>` or `!idea status <ID>` shows the current state.',
    'feedback': '`!feedback <message>` submits private feedback to the owner.',
    'users': '`!users [page]` lists authorized users.',
    'user': '`!user add|remove|info <user>` · `!user grant|revoke <user> <permission>` · '
            '`!user allowpath|denypath|uploadpath <user> "directory"` · '
            '`!user geminirpm <user> <limit>`. Use `--clear` for upload paths or Gemini limits.',
    'shares': '`!shares [request ID]` reviews public share requests. Confirm a specific share in DM.',
    'ideas all': '`!ideas all [page]` lists all suggestions.',
    'idea set': '`!idea set <ID> <submitted|review|accept|develop|complete|decline> [response]`. '
                'Direct state names and the `approve` and `reject` aliases also work.',
    'idea delete': '`!idea delete <ID>` requests a private deletion confirmation.',
    'maintenance': '`!maintenance start "Reason" [ISO-8601 time]` · `!maintenance status` · `!maintenance end`.',
    'changelog publish': '`!changelog publish [--announce] <version> "Title" "Description"`.',
    'feedback inbox': '`!feedback inbox [page]` lists private feedback.',
    'stats': '`!stats` shows operational metrics and the last confirmed agent and Jellyfin backup timestamps.',
}

HELP_ALIASES = {
    'idea status': 'idea view', 'idea submit': 'idea', 'briefing archive': 'briefing last',
    **{f'idea {action}': 'idea set' for action in
       ('submitted', 'review', 'accept', 'develop', 'complete', 'decline', 'approve', 'reject')},
}


def arguments(value):
    try:
        return shlex.split(value)
    except ValueError:
        raise AccessError('Check the quotes around command arguments.') from None


def clipped(value, limit):
    encoded = value.encode('utf-16-le', errors='replace')
    if len(encoded) <= limit * 2:
        return value
    return encoded[:(limit - 1) * 2].decode('utf-16-le', errors='ignore') + '…'


def next_page(result, more, prefix, page):
    if more and page < 9999:
        result.add_field(name='Next page', value=f'`{prefix} {page + 1}`', inline=False)


class V3Commands:
    def __init__(self, bot, store, services, settings):
        self.bot, self.store, self.services, self.settings = bot, store, services, settings
        self.handlers = {
            '!myuploads': self.upload_history, '!recent': self.upload_history, '!uploadinfo': self.upload_history,
            '!search': self.search, '!quota': self.quota, '!download': self.download,
            '!services': self.service_status, '!uptime': self.uptime, '!maintenance': self.maintenance,
            '!changelog': self.changelog, '!feedback': self.feedback, '!stats': self.stats,
        }
        self.searching = asyncio.Lock()
        self.downloading = asyncio.Lock()
        self.publishing = asyncio.Lock()
        self.collecting = asyncio.Lock()

    def now(self):
        return int(self.bot.clock().timestamp())

    def safe(self, value, limit):
        return clipped(self.bot.redact(value), limit)

    def cloud(self):
        if self.bot.nextcloud is None:
            raise AccessError('Nextcloud commands are unavailable.')
        return self.bot.nextcloud

    async def help(self, message, lease, _, argument):
        department = next(name for name, channel in self.bot.departments.items() if channel == message.channel.id)
        commands = {}
        for name, syntax in HELP.items():
            command, _, action = name.partition(' ')
            route = route_for('!' + command, action, lease.owner)
            if (route and route.department in (department, ANY_COMMAND_CHANNEL)
                    and (not route.permission or self.bot.command_available(lease, route.permission))):
                commands[name] = syntax

        privacy = 'The bot deletes command messages and sends replies privately by DM.'
        if department == HQ:
            privacy += ' AI prompts and answers stay in this channel.'
        if department == UPLOADS:
            privacy += (' Upload progress and basic confirmations appear here. Attachment messages are removed '
                        'after the whole batch is verified and recorded. Detailed receipts arrive by DM.')
            upload = self.bot.uploads.settings
            default = upload.owner_path if lease.owner else lease.default_path
            if default is None and ('Uploads',) in lease.roots:
                default = '/Uploads'
            if 'upload' in commands:
                commands['upload'] = commands['upload'].format(
                    upload_default=f'Default {self.safe(default, 150)}.' if default else 'Specify an authorized destination.',
                    file_limit=upload.file_bytes // 1048576, batch_limit=upload.batch_bytes // 1048576,
                )

        result = embed(f'Splatcloud Help · #{department}')
        if argument:
            name = ' '.join(argument.lower().lstrip('!').split())
            syntax = commands.get(HELP_ALIASES.get(name, name))
            if syntax is None:
                raise AccessError('That command is unavailable here. Use `!help` to see your commands.')
            result.description = f'{syntax}\n\n{privacy}'
        else:
            result.description = privacy + '\n\n' + '\n'.join(commands.values())
        await message.reply(embed=result)

    def lookup(self, lease, reference, *, own=False):
        if not REFERENCE.fullmatch(reference):
            raise AccessError('Use a 16-character upload reference.')
        record = self.store.get_upload(reference, None if lease.owner and not own else lease.user)
        if record is None:
            raise AccessError('Upload reference not found.')
        return record

    @staticmethod
    def same_file(record, resource):
        return (record.etag is not None and record.etag == strong_etag(resource.etag)
                and record.file_id == str(resource.file_id)
                and record.size == resource.metadata()['size_bytes'])

    async def upload_history(self, message, lease, command, argument):
        lease.require('upload_history')
        if command != '!uploadinfo':
            page = page_number(argument or '1')
            uploader = None if lease.owner and command == '!recent' else lease.user
            records, more = self.store.uploads(page, uploader)
            result = embed(f'Splatcloud Upload History · Page {page}', None if records else 'No uploads recorded on this page.')
            for record in records:
                result.add_field(name=f'{record.reference} · {record.outcome.capitalize()}',
                                 value=f'{self.safe(record.name, 475)} · <t:{record.created_at}:f>', inline=False)
            next_page(result, more, command, page)
            await message.reply(embed=result)
            return
        record = self.lookup(lease, argument.lower())
        # The original uploader can see their historical data. A live lookup needs a current path grant.
        result = embed(f'Splatcloud Upload · {record.reference}', self.safe(record.name, 500))
        result.add_field(name='Outcome', value=record.outcome.capitalize())
        result.add_field(name='Size', value='Unavailable' if record.size is None else f'{record.size:,} bytes')
        result.add_field(name='Recorded', value=f'<t:{record.created_at}:f>')
        if lease.owner:
            result.add_field(name='Uploader', value=f'`{record.uploader}`')
        result.add_field(name='Recorded destination', value=self.safe(record.destination, 500), inline=False)
        if record.sha256:
            result.add_field(name='SHA-256', value=f'`{record.sha256}`', inline=False)
        status = 'Unverified'
        if record.outcome == 'verified':
            status = 'Unknown'
            if self.bot.nextcloud is not None and 'nc_metadata' in lease.permissions:
                try:
                    async with asyncio.timeout(5):
                        cloud = self.bot.nextcloud
                        resource = await self.bot.cloud_call(lease, 'nc_metadata', cloud.download_target,
                                                             record.destination, path=record.destination)
                    status = 'Present at the recorded path' if self.same_file(record, resource) else 'Recorded file is no longer at this path'
                except NextcloudHTTPError as error:
                    if error.status == 404:
                        status = 'Recorded path unavailable'
                except (NextcloudError, TimeoutError):
                    pass
        lease.current()
        result.add_field(name='Current availability', value=status, inline=False)
        await message.reply(embed=result)

    async def search(self, message, lease, _, argument):
        lease.require('nc_search')
        args = arguments(argument)
        if not args:
            raise AccessError('Use `!search "file name" ["/directory"]`.')
        cloud = self.cloud()
        if len(args) > 1 and args[-1].startswith('/'):
            roots = [args.pop()]
        elif lease.owner:
            roots = ['/']
        else:
            roots = ['/' + '/'.join(root) for root in lease.roots
                     if not any(other != root and root[:len(other)] == other for other in lease.roots)]
            if not roots:
                raise AccessError('Ask the owner to authorize a Nextcloud directory.')
        if self.searching.locked():
            raise AccessError('A file search is in progress. Try again shortly.')
        entries, truncated = [], False
        query = ' '.join(args)
        try:
            async with self.searching, asyncio.timeout(12):
                for root in roots:
                    matches = await self.bot.cloud_call(lease, 'nc_search', cloud.search, query, root, path=root)
                    entries.extend(matches['entries'])
                    truncated |= matches['truncated']
                    if len(entries) > 20 or (len(entries) == 20 and root != roots[-1]):
                        truncated = True
                        break
        except TimeoutError:
            raise AccessError('The search took too long. Try a specific authorized directory.') from None
        lease.current()
        await send_result(message, {'entries': entries[:20], 'truncated': truncated}, self.bot.redact)

    async def quota(self, message, lease, _, argument):
        lease.require('nc_quota')
        if argument:
            raise AccessError('Use `!quota` without arguments.')
        await self.bot.nextcloud_command(message, lease, 'quota')

    async def download(self, message, lease, _, argument):
        lease.require('nc_download')
        args = arguments(argument)
        if len(args) != 1:
            raise AccessError('Use `!download "/Nextcloud path"` or provide an upload reference.')
        path = args[0]
        record = None
        if REFERENCE.fullmatch(path.lower()):
            lease.require('upload_history')
            record = self.lookup(lease, path.lower())
            if record.outcome != 'verified' or not record.sha256:
                raise AccessError('This upload has no verified file to download.')
            path = record.destination
        if re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', path) or has_invalid_characters(path):
            raise AccessError('Provide a Nextcloud path or upload reference.')
        path = lease.path('nc_download', path)
        if self.downloading.locked():
            raise AccessError('A download is in progress. Try again shortly.')
        cloud = self.cloud()

        def guard():
            lease.path('nc_download', path)

        try:
            # A single bounded in-memory buffer leaves the existing upload tmpfs budget intact.
            async with self.downloading, asyncio.timeout(25):
                resource = await self.bot.cloud_call(lease, 'nc_download', cloud.download_target, path, path=path)
                if record is not None and not self.same_file(record, resource):
                    raise AccessError('The recorded file changed or moved. Ask the owner to confirm the current path.')
                size = resource.metadata()['size_bytes']
                if size is None or size > DOWNLOAD_CAP:
                    lease.path('nc_link', path)
                    link = cloud.resource_link(resource)
                    if self.bot.redact(link) != link:
                        raise AccessError('The sign-in link could not be displayed.')
                    await message.reply(f'Use Nextcloud sign-in to retrieve this file.\n<{link}>', suppress_embeds=True)
                    return
                with io.BytesIO() as data:
                    await cloud.download_file(resource, data, DOWNLOAD_CAP, guard,
                                              expected_digest=record.sha256 if record else None)
                    name = self.bot.redact(resource.parts[-1])
                    try:
                        name = filename(name)
                    except TransferError:
                        name = 'nextcloud-download.bin'
                    guard()
                    attachment = discord.File(data, filename=name)
                    try:
                        await message.reply('Nextcloud file', file=attachment)
                    finally:
                        attachment.close()
        except TimeoutError:
            raise AccessError('The download timed out.') from None

    async def service_status(self, message, lease, _, argument):
        lease.require('services')
        if argument:
            raise AccessError('Use `!services` without arguments.')
        result = embed('Splatcloud Services')
        now = self.bot.clock()
        for name, status in self.services.states(now, bool(self.bot.status_url)):
            result.add_field(name=name, value=status, inline=False)
        await message.reply(embed=result)

    async def uptime(self, message, lease, _, argument):
        lease.require('services')
        if argument:
            raise AccessError('Use `!uptime` without arguments.')
        now = self.bot.clock()
        result = embed('Splatcloud Nextcloud Uptime', 'Estimates use recorded five-minute health checks.')
        for hours, title in ((24, 'Last 24 hours'), (168, 'Last 7 days'), (720, 'Last 30 days')):
            result.add_field(name=title, value=self.services.availability(now, hours * 3600), inline=False)
        incident = self.bot.health_history.latest_incident(now)
        if incident is None:
            result.add_field(name='Most recent confirmed incident', value='None in retained monitoring records', inline=False)
        else:
            detail = f'<t:{incident.confirmed_at}:f>'
            if lease.owner:
                detail += f' · First failure <t:{incident.first_failure}:f>'
            result.add_field(name='Most recent confirmed incident', value=detail, inline=False)
        if incident and incident.recovered_at is None:
            status = 'Open' if self.bot.health_history.ongoing_failure(now) else 'Open · current health unknown'
        else:
            latest = self.bot.health_history.current(now)
            status = 'No open incident' if latest and latest.state != 'unknown' else 'Current health unknown'
        result.add_field(name='Current incident status', value=status, inline=False)
        await message.reply(embed=result)

    async def announce(self, announcement):
        channel_id = self.settings.announcements_channel
        if channel_id is None:
            return 'Configure ANNOUNCEMENTS_CHANNEL_ID for channel announcements.'
        try:
            async with asyncio.timeout(10):
                channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                if (channel.type != discord.ChannelType.text or channel.guild.id != self.bot.command_guild_id
                        or channel.guild.owner_id != self.bot.owner_id):
                    return 'The configured announcements destination is unavailable.'
                await channel.send(embed=announcement, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, TimeoutError):
            return 'Announcement delivery could not be confirmed.'
        return 'Announcement sent.'

    async def maintenance(self, message, lease, _, argument):
        lease.require('manage_service')
        args = arguments(argument)
        if not args or args == ['status']:
            maintenance = self.store.maintenance()
            result = embed('Splatcloud Maintenance', maintenance.reason if maintenance else 'No planned maintenance is active.')
            if maintenance:
                result.add_field(name='Started', value=f'<t:{maintenance.started_at}:f>')
                if maintenance.expected_end:
                    result.add_field(name='Expected completion', value=f'<t:{maintenance.expected_end}:f>')
            await message.reply(embed=result)
            return
        if self.publishing.locked():
            raise AccessError('An announcement is in progress. Try again shortly.')
        async with self.publishing:
            if args == ['end']:
                if not self.store.end_maintenance():
                    raise AccessError('No maintenance is active.')
                result = embed('Splatcloud Planned Maintenance Ended')
            elif args[0] == 'start' and len(args) in (2, 3) and 1 <= len(args[1].strip()) <= 500:
                now, expected = self.now(), None
                if len(args) == 3:
                    try:
                        given = datetime.fromisoformat(args[2])
                        expected = int(given.timestamp()) if given.tzinfo else None
                        if expected is None or not now < expected <= now + 366 * 86400:
                            raise ValueError
                    except (ValueError, OverflowError, OSError):
                        raise AccessError('Enter a future ISO-8601 completion time with a time zone.') from None
                reason = self.safe(args[1].strip(), 500)
                if not self.store.start_maintenance(reason, now, expected):
                    raise AccessError('Maintenance is already active. End it before starting a new one.')
                result = embed('Splatcloud Planned Maintenance Started', reason)
                if expected:
                    result.add_field(name='Expected completion', value=f'<t:{expected}:f>')
            else:
                raise AccessError('Use `!maintenance start "reason" [ISO-8601 time]`, `status`, or `end`.')
            audit('maintenance_' + args[0], lease.user)
            delivery = await self.announce(result)
            await message.reply(delivery, embed=result)

    async def changelog(self, message, lease, _, argument):
        args = arguments(argument)
        if args and args[0] == 'publish':
            lease.require('manage_service')
            announce = len(args) > 1 and args[1] == '--announce'
            fields = args[2:] if announce else args[1:]
            if (len(fields) != 3 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.+_-]{0,39}', fields[0])
                    or any(not item.strip() for item in fields) or len(fields[1]) > 120 or len(fields[2]) > 900):
                raise AccessError('Use `!changelog publish [--announce] <version> "title" "description"`.')
            if self.publishing.locked():
                raise AccessError('An announcement is in progress. Try again shortly.')
            async with self.publishing:
                version, title, description = (self.safe(item.strip(), limit) for item, limit in zip(fields, (40, 120, 900)))
                now = self.now()
                if not self.store.publish(version, now, title, description):
                    raise AccessError('This version already has a published entry.')
                audit('changelog_publish', lease.user)
                result = embed(f'Splatcloud Update {version} · {title}', description)
                result.add_field(name='Published', value=f'<t:{now}:D>')
                delivery = await self.announce(result) if announce else 'Changelog entry published.'
                await message.reply(delivery, embed=result)
            return
        lease.require('services')
        page = page_number(argument or '1')
        rows, more = self.store.changelog(page)
        result = embed(f'Splatcloud Changelog · Page {page}', None if rows else 'No updates on this page.')
        for version, at, title, description in rows:
            result.add_field(name=f'{version} · {title}', value=f'<t:{at}:D>\n{description}', inline=False)
        next_page(result, more, '!changelog', page)
        await message.reply(embed=result)

    async def feedback(self, message, lease, _, argument):
        first, _, rest = argument.partition(' ')
        if first == 'inbox':
            lease.require('manage_service')
            page = page_number(rest.strip() or '1')
            rows, more = self.store.feedback(page)
            result = embed(f'Splatcloud Feedback · Page {page}', None if rows else 'No feedback on this page.')
            for reference, author, at, body, delivered in rows:
                state = 'Forwarded' if delivered else 'Saved'
                result.add_field(name=f'#{reference} · {state}',
                                 value=f'Discord ID `{author}` · <t:{at}:f>\n{user_text(body, 800)}',
                                 inline=False)
            next_page(result, more, '!feedback inbox', page)
            await message.reply(embed=result)
            return
        lease.require('feedback')
        if not 1 <= len(argument) <= 800:
            raise AccessError('Include a feedback message of up to 800 characters.')
        body = self.safe(argument, 800)
        reference = self.store.add_feedback(lease.user, self.now(), body)
        try:
            async with asyncio.timeout(10):
                owner = self.bot.get_user(self.bot.owner_id) or await self.bot.fetch_user(self.bot.owner_id)
                lease.current()
                result = embed(f'Splatcloud Feedback #{reference}', user_text(body, 1600))
                result.add_field(name='Discord ID', value=f'`{lease.user}`')
                await owner.send(embed=result, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, TimeoutError):
            audit('feedback_delivery', lease.user, outcome='unavailable')
        else:
            self.store.delivered(reference)
        await message.reply(f'Feedback #{reference} saved for the owner.', allowed_mentions=discord.AllowedMentions.none())

    async def stats(self, message, lease, _, argument):
        lease.require('manage_service')
        if argument:
            raise AccessError('Use `!stats` without arguments.')
        if self.collecting.locked():
            raise AccessError('Statistics are being prepared. Try again shortly.')
        db = self.store.db
        count, = db.execute('SELECT count(*) FROM authorized_users WHERE active=1').fetchone()
        pages, = db.execute('PRAGMA page_count').fetchone()
        page_size, = db.execute('PRAGMA page_size').fetchone()
        recorded, = db.execute('SELECT count(*) FROM nextcloud_health_checks').fetchone()
        incidents, = db.execute('SELECT count(*) FROM nextcloud_incidents').fetchone()
        totals = self.store.upload_totals()
        verified, volume = totals.get('verified', (0, 0))
        result = embed('Splatcloud Administrative Statistics')
        duration = round(time.monotonic() - self.bot.started_at)
        result.add_field(name='Agent uptime', value=f'{duration // 3600}h {duration % 3600 // 60}m {duration % 60}s')
        result.add_field(name='Release', value=self.settings.version)
        result.add_field(name='Authorized users', value=str(count + 1))
        result.add_field(name='Tracked uploads', value=f'{verified:,} verified · {volume:,} bytes\n'
                         f"{totals.get('failed', (0, 0))[0]:,} failed · {totals.get('uncertain', (0, 0))[0]:,} uncertain · "
                         f"{totals.get('unattempted', (0, 0))[0]:,} unattempted", inline=False)
        result.add_field(name='Monitoring history', value=f'{recorded:,} checks · {incidents:,} confirmed incidents', inline=False)
        result.add_field(name='SQLite allocated size', value=f'{pages * page_size:,} bytes')
        now = self.bot.clock()
        result.add_field(name='Agent backup', value=backup_status(now, BACKUP_MARKER))
        result.add_field(name='Jellyfin backup', value=backup_status(now, JELLYFIN_BACKUP_MARKER))
        resources, storage = 'Unavailable', 'Unavailable'
        async with self.collecting:
            try:
                async with asyncio.timeout(4):
                    metrics = json.loads(await self.bot.system_status())
                resources = (f"CPU {metrics['cpu_percent']}% · Process RAM {metrics['process_ram_mb']} MiB\n"
                             f"Visible free disk {metrics['visible_disk_free_gb']} GB")
            except (TimeoutError, OSError, ValueError, KeyError, TypeError):
                pass
            if self.bot.nextcloud is not None:
                try:
                    async with asyncio.timeout(6):
                        quota = await self.bot.nextcloud.quota()
                    if quota['used_bytes'] is not None:
                        storage = f"{quota['used_bytes']:,} bytes used"
                        if quota['total_bytes'] is not None:
                            storage += f" of {quota['total_bytes']:,} bytes"
                except (NextcloudError, TimeoutError):
                    pass
        result.add_field(name='Agent resources', value=resources, inline=False)
        result.add_field(name='Nextcloud storage', value=storage, inline=False)
        await message.reply(embed=result)
