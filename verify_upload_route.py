"""Operator-only WebDAV reservation check using an isolated synthetic collection."""

import argparse
import asyncio
import hashlib
import os
import secrets
from xml.etree import ElementTree as ET

import httpx

from access import canonical
from nextcloud import (
    DAV, OC, RESOURCE_TYPE, Nextcloud, NextcloudError, NextcloudHTTPError, encoded_path,
    path_parts, properties, read_xml, strong_etag,
)
from uploads import reservation_path, reserved_file

CANARY_FILENAME = 'splatcloud-verification.txt'
REJECTS_REUSE = {405, 412}


class ProbeInterrupted(Exception):
    pass


def digest(content):
    return hashlib.sha256(content).hexdigest()


def dav_url(cloud, path):
    return cloud.dav_url + encoded_path(cloud.account + path_parts(path))


async def cleanup_canary(cloud, directory, file_id, uploaded):
    # The operator keeps this synthetic collection exclusive for the duration of the probe.
    # Nextcloud does not honor a matching If-Match on collections. The bot never calls this helper.
    if not file_id or (await cloud.stat(directory))['file_id'] != file_id:
        raise NextcloudError('The synthetic reservation identity changed. Inspect it manually.')
    if uploaded is not None:
        path, content, etag = uploaded
        tag = strong_etag(etag)
        if path != reserved_file(directory, CANARY_FILENAME) or not tag:
            raise NextcloudError('The synthetic file cannot be identified. Inspect it manually.')
        await cloud.verify_upload(path, len(content), digest(content), etag, lambda: None)
        await cloud._request('DELETE', dav_url(cloud, path), expected=(204,), headers={'If-Match': f'"{tag}"'})

    body = ET.Element(DAV + 'propfind')
    properties(body, (RESOURCE_TYPE, OC + 'fileid'))
    raw = await cloud._request('PROPFIND', dav_url(cloud, directory) + '/', expected=(207,),
                               headers={'Depth': '1', 'Content-Type': 'application/xml'},
                               content=ET.tostring(body, encoding='utf-8'))
    entries = read_xml(raw).findall(DAV + 'response')
    if len(entries) != 1:
        raise NextcloudError('The synthetic reservation has unexpected contents. Inspect it manually.')
    entry = cloud._resources(raw).get(path_parts(directory))
    if entry is None or entry.file_id != file_id or not entry.directory:
        raise NextcloudError('The empty synthetic reservation cannot be identified. Inspect it manually.')
    await cloud._request('DELETE', dav_url(cloud, directory), expected=(204,))
    await cloud.require_new_upload_path(directory, lambda: None)


async def verify_route(cloud, directory, canary=None):
    directory = canonical(directory)
    if directory == '/' or (await cloud.stat(directory)).get('type') != 'directory':
        raise NextcloudError('Choose an existing destination directory.')
    candidate = canary or reservation_path(directory)
    parts = path_parts(candidate)
    if len(parts) == 0 or parts[:-1] != path_parts(directory) or len(parts[-1]) != 32 \
            or any(ch not in '0123456789abcdef' for ch in parts[-1]):
        raise NextcloudError('The synthetic reservation must have a random name directly below the destination.')
    await cloud.require_new_upload_path(candidate, lambda: None)

    gate = asyncio.Event()

    async def reserve():
        await gate.wait()
        try:
            await cloud.reserve_upload_directory(candidate, lambda: None)
        except NextcloudHTTPError as error:
            return error.status
        return 201

    async def write(path, content, *, interrupt=False):
        async def body():
            if interrupt:
                yield content[:8]
                raise ProbeInterrupted()
            yield content

        return await cloud.write_new(path, body(), len(content), digest(content), lambda: None)

    owned_id = None
    uploaded = None
    async with asyncio.timeout(70):
        try:
            a, b = asyncio.create_task(reserve()), asyncio.create_task(reserve())
            gate.set()
            statuses = await asyncio.gather(a, b)
            if statuses.count(201) != 1 or not all(code in REJECTS_REUSE | {201, 423} for code in statuses):
                raise NextcloudError(f'Concurrent MKCOL did not establish a single exclusive creator (HTTP {statuses[0]}, {statuses[1]}). Inspect the reservation.')
            metadata = await cloud.stat(candidate)
            if metadata['type'] != 'directory' or not metadata['file_id']:
                raise NextcloudError('Nextcloud did not identify the reserved directory.')
            owned_id = metadata['file_id']

            path = reserved_file(candidate, CANARY_FILENAME)
            interrupted = reserved_file(candidate, 'interrupted.txt')
            winner, contender = secrets.token_bytes(128), secrets.token_bytes(128)
            await cloud.require_new_upload_path(path, lambda: None)
            etag = await write(path, winner)
            if not strong_etag(etag):
                raise NextcloudError('Nextcloud did not acknowledge the synthetic file with a strong ETag.')
            await cloud.verify_upload(path, len(winner), digest(winner), etag, lambda: None)
            uploaded = path, winner, etag

            if await reserve() not in REJECTS_REUSE:
                raise NextcloudError('Nextcloud accepted an attempt to reuse the reservation.')
            try:
                await write(path, contender)
            except NextcloudHTTPError as error:
                if error.status != 412:
                    raise
            else:
                raise NextcloudError('Nextcloud accepted a conditional PUT against the existing synthetic file.')
            try:
                await write(interrupted, secrets.token_bytes(128), interrupt=True)
            except ProbeInterrupted:
                pass
            else:
                raise NextcloudError('The interrupted synthetic transfer was not observed.')
            await cloud.require_new_upload_path(interrupted, lambda: None)
            await cloud.verify_upload(path, len(winner), digest(winner), etag, lambda: None)
        finally:
            if owned_id:
                # Cleanup proceeds only while the server still identifies the same reservation
                # and the only object being deleted matches the complete synthetic payload.
                await cleanup_canary(cloud, candidate, owned_id, uploaded)
    return tuple(statuses)


async def main(directory):
    try:
        directory = canonical(directory)
        settings = [os.environ[key] for key in ('NEXTCLOUD_URL', 'NEXTCLOUD_USERNAME', 'NEXTCLOUD_APP_PASSWORD')]
        if directory == '/':
            raise NextcloudError('Choose a specific destination directory.')
        async with httpx.AsyncClient(timeout=httpx.Timeout(15, connect=5), trust_env=False) as http:
            cloud = Nextcloud(http, *settings)
            canary = reservation_path(directory)
            print('Synthetic reservation basename:', canary.rsplit('/', 1)[-1], flush=True)
            statuses = await verify_route(cloud, directory, canary)
    except (KeyError, ValueError, NextcloudError, httpx.HTTPError, OSError, TimeoutError) as error:
        detail = str(error) if isinstance(error, NextcloudError) else type(error).__name__
        raise SystemExit('Route check failed (' + detail + '). Leave this directory disabled.') from None
    print(f'Concurrent MKCOL returned {statuses[0]} and {statuses[1]}.')
    print('Reservation reuse rejected. Existing-file PUT returned 412. Winning bytes and ETag verified.')
    print('Interrupted transfer left no file. Verified synthetic artifacts removed.')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--exclusive-canary', action='store_true',
                     help='Confirm no other clients will write inside the synthetic collection during the check and cleanup')
    cli.add_argument('directory')
    args = cli.parse_args()
    if not args.exclusive_canary:
        cli.error('Use --exclusive-canary only when other clients will leave the synthetic collection untouched.')
    asyncio.run(main(args.directory))
