"""Bounded transfers from Discord's attachment CDN to Nextcloud."""

import asyncio
import errno
import hashlib
import json
import re
import secrets
import sqlite3
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

import discord
import httpx

from access import AccessChanged, audit, canonical
from nextcloud import NextcloudError, NextcloudHTTPError, path_parts, strong_etag

MIB = 1024 * 1024
MAX_FILE_MIB = 20
CHUNK = 64 * 1024
FOOTER = 'Prepared by Splatcloud Management™'
CDN_HOSTS = {'cdn.discordapp.com', 'media.discordapp.net'}
CDN_ENCODINGS = {'identity', 'gzip', 'deflate', 'br', 'zstd', 'compress'}
TRANSIENT_CDN_STATUS = {502, 503, 504}
SCRATCH_SPACE_ERRORS = {errno.ENOSPC, errno.EDQUOT}
CDN_URL = re.compile(r'https?://(?:cdn\.discordapp\.com|media\.discordapp\.net)/attachments/[^\s<>`]+', re.I)


def redact_cdn_urls(text):
    return CDN_URL.sub('[Discord attachment URL]', text)


def env_int(env, key, default, minimum, maximum):
    value = env.get(key, str(default))
    if not re.fullmatch(r'[0-9]{1,9}', value) or not minimum <= int(value) <= maximum:
        raise ValueError(f'{key} must be between {minimum} and {maximum}.')
    return int(value)


def display_size(size):
    mib, remainder = divmod(size, MIB)
    return f'{size:,} bytes' if remainder else f'{mib} MiB'


@dataclass(frozen=True)
class UploadSettings:
    owner_path: str = '/Uploads'
    verified_dirs: frozenset[str] = frozenset()
    file_bytes: int = MAX_FILE_MIB * MIB
    batch_bytes: int = 24 * MIB
    concurrent: int = 2
    per_user: int = 1
    timeout: int = 90
    channel_id: int | None = None

    @classmethod
    def from_env(cls, env):
        option = 'SPLATCLOUD_UPLOAD_VERIFIED_DIRS'
        try:
            raw = env.get(option, '[]')
            if len(raw) > 32768:
                raise ValueError
            paths = json.loads(raw)
            if not isinstance(paths, list) or len(paths) > 64 or any(not isinstance(p, str) for p in paths):
                raise ValueError
            dirs = frozenset(canonical(p) for p in paths)
            if any(p == '/' for p in dirs):
                raise ValueError
            owner_path = canonical(env.get('SPLATCLOUD_OWNER_UPLOAD_DIR', '/Uploads'))
            if owner_path == '/':
                raise ValueError
        except (ValueError, TypeError, NextcloudError, RecursionError):
            raise ValueError(f'{option} must list specific directories and SPLATCLOUD_OWNER_UPLOAD_DIR must be valid.') from None
        channel = env.get('UPLOAD_CHANNEL_ID', '').strip()
        if channel and (not re.fullmatch(r'[1-9][0-9]{0,19}', channel) or int(channel) >= 2**64):
            raise ValueError('UPLOAD_CHANNEL_ID must be a positive Discord channel ID.')
        settings = cls(
            owner_path, dirs,
            env_int(env, 'SPLATCLOUD_UPLOAD_FILE_MIB', MAX_FILE_MIB, 1, MAX_FILE_MIB) * MIB,
            env_int(env, 'SPLATCLOUD_UPLOAD_BATCH_MIB', 24, 1, 80) * MIB,
            env_int(env, 'SPLATCLOUD_UPLOAD_CONCURRENT', 2, 1, 3),
            env_int(env, 'SPLATCLOUD_UPLOAD_PER_USER', 1, 1, 3),
            env_int(env, 'SPLATCLOUD_UPLOAD_TIMEOUT', 90, 10, 300),
            channel_id=int(channel) if channel else None,
        )
        if settings.per_user > settings.concurrent or settings.batch_bytes < settings.file_bytes:
            raise ValueError('Upload limits must fit within the global concurrency and batch limits.')
        return settings


class TransferError(NextcloudError):
    pass


class CDNReadError(TransferError):
    def __init__(self, reason, message, *, retryable=False):
        super().__init__(message)
        self.reason = reason
        self.retryable = retryable


@dataclass
class DownloadAttempt:
    received: int = 0
    status: int | None = None
    encoding: str = 'unavailable'
    content_length: int | None = None


class UploadAccessChanged(AccessChanged):
    def __init__(self, message, results):
        super().__init__(message)
        self.outcomes = tuple(result.outcome for result in results)


def attachment_url(value):
    try:
        if not isinstance(value, str) or any(ord(c) < 33 or ord(c) == 127 for c in value):
            raise ValueError
        parsed = urlsplit(value)
        url = httpx.URL(value)
        if (len(value) > 4096 or parsed.scheme != 'https' or parsed.hostname not in CDN_HOSTS
                or parsed.netloc.lower() not in CDN_HOSTS or parsed.fragment or url.host != parsed.hostname
                or not re.fullmatch(r'/attachments/[0-9]{1,20}/[0-9]{1,20}/[^/]+', parsed.path)):
            raise ValueError
        name = unquote(parsed.path.rsplit('/', 1)[-1], errors='strict')
        filename(name)
        return url
    except (ValueError, TypeError, UnicodeError, httpx.InvalidURL, NextcloudError):
        raise TransferError('The attachment URL is outside Discord’s trusted attachment CDN.') from None


def filename(value):
    try:
        if (not isinstance(value, str) or len(value) > 255 or value != value.strip() or value.endswith('.')
                or value.startswith('.') or any(c in value for c in '/\\<>:"|?*')
                or unicodedata.normalize('NFC', value) != value or path_parts(value) != (value,)
                or len(value.encode('utf-8')) > 255):
            raise ValueError
        return value
    except (ValueError, UnicodeError, NextcloudError):
        raise TransferError('The attachment filename is unsupported.') from None


def reservation_path(directory):
    name = secrets.token_hex(16)
    if not re.fullmatch(r'[a-f0-9]{32}', name):
        raise ValueError('Invalid upload reservation identifier.')
    return canonical(directory.rstrip('/') + '/' + name)


def reserved_file(directory, name):
    parts = path_parts(directory)
    path = canonical(directory + '/' + filename(name))
    if path_parts(path) != (*parts, name):
        raise TransferError('The attachment path leaves its upload reservation.')
    return path


@dataclass
class UploadBatch:
    received: int = 0
    names: set[str] = field(default_factory=set)
    reservation: str | None = None
    reservation_error: str | None = None
    history_unavailable: bool = False

    @property
    def reference(self):
        return self.reservation.rsplit('/', 1)[-1] if self.reservation else '-'


@dataclass
class Result:
    name: str | None = None
    path: str | None = None
    size: int | None = None
    seconds: float = 0
    status: str = 'The transfer did not start.'
    link: str | None = None
    outcome: str = 'unattempted'
    reference: str | None = None
    sha256: str | None = None
    etag: str | None = None
    file_id: str | None = None

    def embed(self, redact, *, position=None, shared=False):
        embed = discord.Embed(title='Splatcloud Upload', colour=0x3498DB)
        if position is not None:
            embed.set_author(name=f'Attachment {position}')
        embed.add_field(name='Outcome', value=self.outcome.capitalize(), inline=False)
        if not shared:
            embed.add_field(name='Status', value=self.status, inline=False)
        if self.name is not None:
            embed.add_field(name='Original filename', value=discord.utils.escape_markdown(redact(self.name))[:512] or 'Unknown', inline=False)
        if self.path and not shared:
            shown = discord.utils.escape_markdown(redact(self.path))
            encoded = shown.encode('utf-16-le')
            if len(encoded) <= 2048:
                embed.add_field(name='Destination', value=shown, inline=False)
            else:
                # The path normally fits in the description. Redaction can expand it.
                embed.description = (shown if len(encoded) <= 8192 else
                                     encoded[:8190].decode('utf-16-le', errors='ignore').rstrip('\\') + '…')
                embed.add_field(name='Destination', value='See the path above.', inline=False)
        embed.add_field(name='Size', value=f'{self.size:,} bytes' if self.size is not None else 'Unavailable')
        embed.add_field(name='Duration', value=f'{self.seconds:.1f} s')
        if self.reference:
            embed.add_field(name='Reference', value=f'`{self.reference}`')
        if not shared and self.link and redact(self.link) == self.link:
            link = f'[Open with Nextcloud sign-in]({self.link})'
            if len(link.encode('utf-16-le')) <= 2048:
                embed.add_field(name='Nextcloud', value=link, inline=False)
        embed.set_footer(text=FOOTER)
        return embed


class Uploads:
    def __init__(self, settings, http, *, history=None, clock=None):
        self.settings = settings
        self.http = http
        self.history = history
        self.clock = clock
        self.active = {}
        self.reservations = set()
        self.disabled_dirs = set()

    async def run(self, lease, cloud, directory, attachments, *, progress=None):
        if directory is None:
            directory = self.settings.owner_path if lease.owner else lease.default_path
            if directory is None and self.settings.channel_id is not None:
                directory = '/Uploads'
        if directory is None:
            raise TransferError('Ask the owner to configure your default upload directory, or specify an authorized directory.')
        directory = lease.path('upload', directory)
        if not attachments or len(attachments) > 10:
            raise TransferError('Attach one to ten files to `!upload`.')
        if directory in self.disabled_dirs or directory not in self.settings.verified_dirs or self.http is None:
            raise TransferError('Uploads are unavailable here until the owner verifies directory reservation support for this destination.')
        user = lease.user
        active = self.active.get(user, 0)
        if active >= self.settings.per_user or sum(self.active.values()) >= self.settings.concurrent:
            raise TransferError('Upload capacity is busy. Try again when an active upload finishes.')
        self.active[user] = active + 1
        batch = UploadBatch()
        results = [Result() for _ in attachments]
        deadline = asyncio.get_running_loop().time() + self.settings.timeout
        try:
            lease.path('upload', directory)
            if self.history is not None:
                now = int(self.clock().timestamp())
                for attachment, result in zip(attachments, results):
                    try:
                        name = filename(getattr(attachment, 'filename', ''))
                    except TransferError:
                        name = 'Invalid filename'
                    size = getattr(attachment, 'size', None)
                    if type(size) is not int or not 0 <= size <= self.settings.file_bytes:
                        size = None
                    result.name, result.size = name, size
                    try:
                        result.reference = self.history.start_upload(user, name, directory, size, now)
                    except sqlite3.Error as error:
                        audit('upload_history_unavailable', user, error=type(error).__name__)
                        raise TransferError('Upload history could not be saved. Try again later.') from None
            try:
                async with asyncio.timeout_at(deadline):
                    target = await cloud.stat(directory)
            except TimeoutError:
                raise TransferError('The upload batch timed out while checking the directory.') from None
            lease.path('upload', directory)
            if target.get('type') != 'directory':
                raise TransferError('The upload destination must be an existing directory.')
            if progress is not None:
                try:
                    async with asyncio.timeout_at(deadline):
                        await progress()
                except TimeoutError:
                    raise TransferError('Upload progress delivery could not be confirmed.') from None
                lease.path('upload', directory)
            for index, (attachment, result) in enumerate(zip(attachments, results)):
                lease.current()
                reason = None
                if batch.history_unavailable:
                    reason = 'The batch stopped because upload history could not be saved.'
                elif batch.reservation_error:
                    reason = 'The batch stopped after a directory reservation problem.'
                elif directory in self.disabled_dirs:
                    reason = 'Nextcloud uploads are paused for this directory.'
                elif asyncio.get_running_loop().time() >= deadline:
                    reason = 'The upload batch timed out before this file started.'
                if reason:
                    for remaining in results[index:]:
                        remaining.status = reason
                    break
                await self.transfer(lease, cloud, directory, attachment, batch, deadline, result)
            return results
        except AccessChanged as error:
            raise UploadAccessChanged(str(error), results) from None
        finally:
            audit('upload_batch', user, reservation=batch.reference,
                  outcomes=','.join(result.outcome for result in results))
            if batch.reservation is not None:
                self.reservations.remove(batch.reservation)
            self.active[user] -= 1
            if not self.active[user]:
                del self.active[user]

    async def reserve(self, lease, cloud, parent, batch, name):
        candidate = reservation_path(parent)
        target = reserved_file(candidate, name)
        lease.path('upload', target)
        if parent in self.disabled_dirs:
            raise TransferError('Nextcloud uploads are paused for this directory.')
        if candidate in self.reservations:
            batch.reservation_error = 'Reservation name is already in use. No files from this batch were uploaded.'
            raise TransferError(batch.reservation_error)
        self.reservations.add(candidate)
        batch.reservation = candidate
        audit('upload_reservation', lease.user, reservation=batch.reference)

        def guard():
            lease.path('upload', candidate)

        # A timeout or cancellation could arrive after the server created the collection.
        # Preserve the name for inspection and issue no second reservation or DELETE.
        batch.reservation_error = 'Reservation outcome uncertain. Inspect the destination before retrying.'
        try:
            await cloud.reserve_upload_directory(candidate, guard)
        except NextcloudHTTPError as error:
            if 400 <= error.status < 500:
                batch.reservation_error = {
                    401: 'Nextcloud rejected the application account.',
                    403: 'Nextcloud denied directory creation.',
                    404: 'The parent upload directory is unavailable.',
                    405: 'Nextcloud refused to create a new reservation. Existing directories are never reused.',
                    409: 'Nextcloud reported a directory reservation conflict.',
                    412: 'The reservation already exists and was not reused.',
                    423: 'The reservation or parent directory is locked.',
                }.get(error.status, 'Nextcloud rejected the upload reservation.')
            elif error.status == 507:
                batch.reservation_error = 'Nextcloud has insufficient storage for the reservation.'
            else:
                if 200 <= error.status < 400 or error.status == 501:
                    self.disabled_dirs.add(parent)
                    audit('upload_route_disabled', lease.user, status=error.status)
            raise TransferError(batch.reservation_error) from None
        except AccessChanged:
            raise
        except (NextcloudError, httpx.HTTPError, OSError):
            raise TransferError(batch.reservation_error) from None
        batch.reservation_error = None
        return target

    async def transfer(self, lease, cloud, directory, attachment, batch, deadline, result):
        start = time.monotonic()
        result.name = 'Invalid filename'
        result.outcome = 'failed'
        reference = result.reference or secrets.token_urlsafe(12)
        write_started = False
        write_accepted = False
        try:
            name = filename(getattr(attachment, 'filename', ''))
            result.name = name
            advertised = getattr(attachment, 'size', None)
            if type(advertised) is not int or advertised < 0:
                raise TransferError('The attachment has invalid size metadata.')
            if advertised > self.settings.file_bytes:
                raise TransferError(f'The attachment exceeds the per-file size limit of {display_size(self.settings.file_bytes)}.')
            result.size = advertised
            if advertised > self.settings.batch_bytes - batch.received:
                raise TransferError('This attachment exceeds the remaining batch size limit. '
                                    f'The message allows {display_size(self.settings.batch_bytes)} total.')
            key = unicodedata.normalize('NFKC', name).casefold()
            if key in batch.names:
                raise TransferError('Duplicate filename in this request. Send it in a separate upload.')
            batch.names.add(key)

            def guard():
                lease.path('upload', result.path or directory)

            audit('upload_begin', lease.user, reference=reference, bytes=advertised)
            async with asyncio.timeout_at(deadline):
                # Finish downloading before making a reservation or sending bytes to Nextcloud.
                with tempfile.TemporaryFile(dir='/tmp', buffering=0) as pending:
                    size, digest = await self.download(attachment.url, pending, advertised, batch, guard,
                                                       actor=lease.user, reference=reference)
                    result.size = size
                    result.sha256 = digest
                    pending.seek(0)
                    if batch.reservation is None:
                        result.path = await self.reserve(lease, cloud, directory, batch, name)
                    else:
                        result.path = reserved_file(batch.reservation, name)

                    async def body():
                        guard()
                        while chunk := pending.read(CHUNK):
                            guard()
                            yield chunk
                        guard()

                    if directory in self.disabled_dirs:
                        raise TransferError('Nextcloud uploads are paused for this directory.')
                    await cloud.require_new_upload_path(result.path, guard)
                    if directory in self.disabled_dirs:
                        raise TransferError('Nextcloud uploads are paused for this directory.')
                    if result.reference:
                        # Commit before the write. An abrupt exit leaves a reconciliable record.
                        self.history.update_upload(result, outcome='uncertain')
                    write_started = True
                    etag = await cloud.write_new(result.path, body(), size, digest, guard)
                    write_accepted = True
                    link = await cloud.verify_upload(result.path, size, digest, etag, guard)
                    result.etag = strong_etag(etag)
                    result.file_id = link.rsplit('/', 1)[-1]
                    if 'nc_link' in lease.permissions:
                        result.link = link
            result.status = 'Uploaded and verified'
            result.outcome = 'verified'
        except (AccessChanged, asyncio.CancelledError):
            if write_started or batch.reservation_error:
                result.outcome = 'uncertain'
                result.path = result.path or batch.reservation
            result.status = 'The transfer was interrupted.'
            raise
        except NextcloudHTTPError as error:
            if write_started and not write_accepted and (200 <= error.status < 400 or error.status in (405, 501)):
                self.disabled_dirs.add(directory)
                audit('upload_route_disabled', lease.user, status=error.status)
            statuses = {400: 'Nextcloud rejected the upload.', 401: 'Nextcloud rejected the application account.',
                        403: 'Nextcloud denied writes to this directory.', 404: 'The destination directory is unavailable.',
                        409: 'Nextcloud reported a destination conflict.', 412: 'A file with this name already exists.',
                        413: 'Nextcloud rejected the file size.', 423: 'The destination is locked.',
                        507: 'Nextcloud has insufficient storage.'}
            if not write_accepted and error.status in statuses:
                result.status = statuses[error.status]
            elif write_started:
                result.outcome = 'uncertain'
                result.status = 'Upload outcome uncertain. Check Nextcloud before retrying.'
            else:
                result.status = 'Nextcloud could not verify the destination filename.'
        except sqlite3.Error as error:
            batch.history_unavailable = True
            audit('upload_state_unavailable', lease.user, reference=reference, error=type(error).__name__)
            if write_started:
                result.outcome = 'uncertain'
                result.status = 'Upload verification could not finish. Check Nextcloud before retrying.'
            else:
                result.status = 'Upload state could not be saved before writing the file.'
        except (NextcloudError, httpx.HTTPError, httpx.InvalidURL, OSError, TimeoutError) as error:
            if write_started:
                result.outcome = 'uncertain'
                result.status = 'Upload outcome uncertain. Check Nextcloud before retrying.'
            elif batch.reservation_error:
                result.path = batch.reservation
                result.status = batch.reservation_error
                if result.status.startswith('Reservation outcome uncertain'):
                    result.outcome = 'uncertain'
            elif isinstance(error, OSError) and error.errno in SCRATCH_SPACE_ERRORS:
                result.status = 'Upload scratch space is full. Try again later.'
                audit('upload_scratch_full', lease.user, reference=reference)
            elif isinstance(error, NextcloudError):
                result.status = str(error)
            else:
                result.status = 'The transfer was interrupted before the file write.'
        finally:
            result.seconds = time.monotonic() - start
            if result.reference:
                try:
                    self.history.update_upload(result)
                except sqlite3.Error as error:
                    batch.history_unavailable = True
                    audit('upload_history_unavailable', lease.user, reference=reference, error=type(error).__name__)
                    if write_started:
                        result.outcome = 'uncertain'
                        result.link = None
                        result.status = 'Upload history could not be saved. Check Nextcloud before retrying.'
            audit('upload_result', lease.user, reservation=batch.reference,
                  outcome=result.outcome, bytes=result.size or 0)

    async def download(self, value, pending, advertised, batch, guard, *, actor, reference):
        for attempt in (1, 2):
            reply = DownloadAttempt()

            def log_rejection(reason, *, retry=False):
                audit('upload_download_rejected', actor, reference=reference, attempt=attempt,
                      advertised_bytes=advertised, received_bytes=reply.received,
                      cdn_content_length=reply.content_length if reply.content_length is not None else 'unavailable',
                      http_status=reply.status or 'unavailable', encoding=reply.encoding,
                      reason=reason, retry=retry)

            try:
                return await self.download_once(value, pending, advertised, batch, guard, reply)
            except (AccessChanged, asyncio.CancelledError) as error:
                log_rejection('cancelled' if isinstance(error, asyncio.CancelledError) else 'access_changed')
                raise
            except OSError as error:
                log_rejection('scratch_full' if error.errno in SCRATCH_SPACE_ERRORS else 'scratch_io')
                raise
            except TransferError as error:
                retry = (attempt == 1 and isinstance(error, CDNReadError) and error.retryable
                         and advertised <= self.settings.batch_bytes - batch.received)
                reason = error.reason if isinstance(error, CDNReadError) else 'attachment_url'
                log_rejection(reason, retry=retry)
                if not retry:
                    raise
                pending.seek(0)
                pending.truncate(0)

    async def download_once(self, value, pending, advertised, batch, guard, reply):
        url = attachment_url(value)
        identity = url.path.split('/')[2:4]
        digest = hashlib.sha256()
        try:
            for redirects in range(3):
                guard()
                reply.status = None
                reply.encoding = 'unavailable'
                reply.content_length = None
                async with self.http.stream('GET', url, follow_redirects=False,
                                            headers={'Accept-Encoding': 'identity'}) as response:
                    reply.status = response.status_code
                    encoding = response.headers.get('Content-Encoding', 'identity').strip().lower()
                    reply.encoding = encoding if encoding in CDN_ENCODINGS else 'other'
                    length = response.headers.get('Content-Length', '')
                    if re.fullmatch(r'[0-9]{1,19}', length):
                        reply.content_length = int(length)
                    if reply.status in (301, 302, 303, 307, 308):
                        if redirects == 2 or 'location' not in response.headers:
                            raise TransferError('The attachment CDN returned too many redirects.')
                        try:
                            redirect = url.join(response.headers['location'])
                        except (httpx.InvalidURL, ValueError):
                            raise TransferError('The attachment CDN returned an invalid redirect.') from None
                        url = attachment_url(str(redirect))
                        if url.path.split('/')[2:4] != identity:
                            raise TransferError('The attachment CDN redirected to a different attachment.')
                        continue
                    if reply.status != 200:
                        raise CDNReadError('http_status', 'Discord could not provide the original attachment bytes.',
                                           retryable=reply.status in TRANSIENT_CDN_STATUS)
                    if encoding != 'identity':
                        raise CDNReadError('encoding', 'Discord could not provide the original attachment bytes.')
                    # Preserve the exact bytes observed even when the stream fails mid-chunk.
                    async for chunk in response.aiter_bytes():
                        reply.received += len(chunk)
                        batch.received += len(chunk)
                        guard()
                        if reply.received > self.settings.file_bytes:
                            raise CDNReadError('file_limit', 'The transferred bytes exceeded the per-file size limit '
                                               f'of {display_size(self.settings.file_bytes)}.')
                        if batch.received > self.settings.batch_bytes:
                            raise CDNReadError('batch_limit', 'The transferred bytes exceeded the batch size limit '
                                               f'of {display_size(self.settings.batch_bytes)}.')
                        if reply.received > advertised:
                            raise CDNReadError('excess_bytes', 'The transferred bytes did not match the attachment size.')
                        if pending.write(chunk) != len(chunk):
                            raise OSError(errno.ENOSPC, 'Incomplete write to upload scratch space.')
                        digest.update(chunk)
                    if reply.received != advertised:
                        raise CDNReadError('short_read', 'The attachment download was incomplete.', retryable=True)
                    return reply.received, digest.hexdigest()
        except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError):
            raise CDNReadError('interrupted', 'The transfer was interrupted before the file write.',
                               retryable=True) from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise CDNReadError('transport', 'The transfer was interrupted before the file write.') from None
        raise TransferError('The attachment CDN redirect could not be verified.')
