"""Isolated credential-owning DAV reader and peer-bound Unix socket client."""

import argparse
import asyncio
import hashlib
import json
import os
import socket
import stat
import struct
import sys
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict
from functools import partial
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import httpx

from nextcloud import DAV, RESOURCE_TYPE, encoded_path, properties
from nextcloud_beta_reader import MetadataLimit, MetadataMissing, MetadataUnavailable, _href_parts, _parts
from nextcloud_phase2_reader import (
    ETAG, FILE_ID, SIZE, AttachmentUnavailable, FileProof, FileVersion, OwnerDavMetadata,
    FolderSnapshot, UnverifiedFolder, VersionChanged, checked_chunks, conditional_headers, download_version,
    _proof, _rows,
)

REQUEST_BYTES = 16_384
REPLY_BYTES = 8 * 1024**2
TIMEOUT = 8
ERRORS = {
    "missing": MetadataMissing, "limit": MetadataLimit, "incomplete": UnverifiedFolder,
    "changed": VersionChanged, "unavailable": MetadataUnavailable,
}


class HttpsOwnerDav(OwnerDavMetadata):
    """Reads documented DAV metadata. Stock DAV provides no effective download grant."""

    def __init__(self, base, account, *, transport=None):
        url = httpx.URL(base)
        if (url.scheme != "https" or not url.host or url.userinfo or "@" in url.netloc.decode()
                or "?" in base or "#" in base or _parts(account) != (account,) or ":" in account):
            raise ValueError("Invalid owner DAV endpoint")
        base_path = unquote(url.raw_path.decode(), errors="strict")
        prefix = _parts(base_path.rstrip("/"))
        self.origin = url
        self.prefix = (*prefix, "remote.php", "dav", "files", account)
        self.root = f"https://{url.netloc.decode()}/" + encoded_path(self.prefix)
        self.binding = hashlib.sha256(self.root.encode()).hexdigest()
        self.account = account
        self.transport = transport
        self.http = None

    async def start(self, password):
        self.http = httpx.AsyncClient(
            transport=self.transport, auth=httpx.BasicAuth(self.account, password),
            follow_redirects=False, trust_env=False, timeout=TIMEOUT,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1, keepalive_expiry=10),
        )
        return self

    async def aclose(self):
        if self.http is not None:
            await self.http.aclose()

    def _decode(self, data, parts, *, children):
        resolver = partial(_href_parts, origin=self.origin, prefix=self.prefix)
        return _rows(data, parts, children=children, href_parts=resolver, row_limit=4096)

    def _row_proof(self, row, parts):
        return _proof(row, parts, authenticated_dav=True)

    async def _propfind(self, parts, depth, **_):
        self._path(parts)
        path = self.root + ("/" + encoded_path(parts) if parts else "")
        if depth == 1 or not parts:
            path += "/"
        body = ET.Element(DAV + "propfind")
        properties(body, (RESOURCE_TYPE, FILE_ID, ETAG, SIZE))
        try:
            async with asyncio.timeout(TIMEOUT), self.http.stream(
                "PROPFIND", path, headers={"Depth": str(depth), "Accept-Encoding": "identity",
                                           "Content-Type": "application/xml"},
                content=ET.tostring(body), follow_redirects=False,
            ) as response:
                if response.status_code in (403, 404, 410):
                    raise MetadataMissing
                if response.status_code == 507:
                    raise MetadataLimit
                if response.status_code != 207 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise MetadataUnavailable
                data = bytearray()
                if response.is_stream_consumed:
                    data.extend(response.content)
                else:
                    async for chunk in response.aiter_raw():
                        if len(data) + len(chunk) > self.max_xml_bytes:
                            raise MetadataLimit
                        data.extend(chunk)
                if len(data) > self.max_xml_bytes:
                    raise MetadataLimit
                return bytes(data)
        except (httpx.HTTPError, TimeoutError, OSError):
            raise MetadataUnavailable from None

    @asynccontextmanager
    async def open_file(self, proof):
        version = download_version(proof)
        current = await self.verify_file(version.parts)
        if download_version(current) != version:
            raise VersionChanged
        # Stock DAV never issues a positive proof, so the deployed socket exposes metadata only.
        target = self.root + "/" + encoded_path(version.parts)
        try:
            async with asyncio.timeout(25), self.http.stream(
                "GET", target, headers=conditional_headers(version), follow_redirects=False,
            ) as response:
                yield checked_chunks(response, version)
        except (httpx.HTTPError, TimeoutError, OSError):
            raise MetadataUnavailable from None


def _peer_uid(writer):
    connection = writer.get_extra_info("socket")
    if sys.platform == "darwin":
        # Darwin LOCAL_PEERCRED at SOL_LOCAL (0) returns struct xucred.
        # Only version 0 has the expected leading uint32 version and uid.
        credentials = connection.getsockopt(0, socket.LOCAL_PEERCRED, 256)
        if len(credentials) < 8:
            raise OSError("Truncated peer credentials")
        version, uid = struct.unpack_from("=II", credentials)
        if version != 0:
            raise OSError("Unsupported peer credentials")
        return uid
    return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]


def _parts_from_wire(value):
    if not isinstance(value, list) or not all(isinstance(part, str) for part in value):
        raise ValueError("Invalid path")
    parts = tuple(value)
    if _parts("/" + "/".join(parts)) != parts:
        raise ValueError("Invalid path")
    return parts


def _version(value):
    parts = _parts_from_wire(value["parts"])
    if (not parts or type(value["file_id"]) is not int or not 0 < value["file_id"] < 2**63
            or type(value["size"]) is not int or not 0 <= value["size"] < 2**63
            or not isinstance(value["etag"], str) or len(value["etag"]) > 128):
        raise ValueError("Invalid version")
    return FileVersion(parts, value["file_id"], value["etag"], value["size"])


async def _close_writer(writer):
    writer.close()
    try:
        async with asyncio.timeout(1):
            await writer.wait_closed()
    except (OSError, TimeoutError):
        writer.transport.abort()


async def _read_json(reader, cap):
    data = await reader.readuntil(b"\n")
    if len(data) > cap:
        raise ValueError("Message exceeds budget")
    return json.loads(data)


async def _write_json(writer, message, cap):
    data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(data) > cap:
        raise MetadataLimit
    writer.write(data)
    await writer.drain()


class SocketOwnerReader:
    def __init__(self, path, expected_uid, binding):
        if not Path(path).is_absolute() or expected_uid < 0 or len(binding) != 64:
            raise ValueError("Invalid reader socket configuration")
        int(binding, 16)
        self.path, self.expected_uid, self.binding = path, expected_uid, binding
        self._lock = asyncio.Lock()

    async def _request(self, operation, parts):
        try:
            async with asyncio.timeout(TIMEOUT + 1), self._lock:
                reader, writer = await asyncio.open_unix_connection(self.path, limit=REPLY_BYTES)
                try:
                    if _peer_uid(writer) != self.expected_uid:
                        raise MetadataUnavailable
                    await _write_json(writer, {"binding": self.binding, "op": operation, "parts": parts}, REQUEST_BYTES)
                    result = await _read_json(reader, REPLY_BYTES)
                finally:
                    await _close_writer(writer)
            if result["binding"] != self.binding:
                raise MetadataUnavailable
            if "error" in result:
                raise ERRORS.get(result["error"], MetadataUnavailable)
            return result["data"]
        except (OSError, TimeoutError, ValueError, TypeError, KeyError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError):
            raise MetadataUnavailable from None

    async def scan_folder(self, parts):
        result = await self._request("scan", parts)
        try:
            folders = tuple(_parts_from_wire(row) for row in result["folders"])
            files = tuple(_version(row) for row in result["files"])
            revoked = tuple(_parts_from_wire(row) for row in result["revoked"])
            partial = result["partial"] is not False
        except (TypeError, ValueError, KeyError):
            raise MetadataUnavailable from None
        if any(not path or path[:-1] != parts for path in (*folders, *(row.parts for row in files), *revoked)):
            raise MetadataUnavailable
        return FolderSnapshot(folders, files, revoked, partial)

    async def verify_file(self, parts):
        result = await self._request("verify", parts)
        try:
            version = _version(result["version"])
        except (TypeError, ValueError, KeyError):
            raise MetadataUnavailable from None
        if version.parts != parts:
            raise MetadataUnavailable
        return FileProof(version, False)

    def open_file(self, proof):
        raise AttachmentUnavailable


@asynccontextmanager
async def owner_socket(path, reader, bot_uid):
    lock = asyncio.Lock()
    connections = set()
    parent = Path(path).parent.stat()
    if not Path(path).is_absolute() or parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
        raise ValueError("Reader socket directory must be private and reader-owned")
    if os.path.lexists(path):
        raise ValueError("Reader socket path is already occupied")

    async def handle(incoming, outgoing):
        task = asyncio.current_task()
        connections.add(task)
        try:
            if _peer_uid(outgoing) != bot_uid or lock.locked():
                return
            async with asyncio.timeout(TIMEOUT), lock:
                answer = {"binding": reader.binding}
                try:
                    request = await _read_json(incoming, REQUEST_BYTES)
                    if request["binding"] != reader.binding:
                        return
                    parts = _parts_from_wire(request["parts"])
                    match request["op"]:
                        case "scan":
                            result = await reader.scan_folder(parts)
                        case "verify":
                            result = await reader.verify_file(parts)
                        case _:
                            return
                    answer["data"] = asdict(result)
                except Exception as error:
                    answer["error"] = next((name for name, kind in ERRORS.items() if type(error) is kind), "unavailable")
                try:
                    await _write_json(outgoing, answer, REPLY_BYTES)
                except MetadataLimit:
                    await _write_json(outgoing, {"binding": reader.binding, "error": "limit"}, REPLY_BYTES)
        except Exception:
            pass
        finally:
            try:
                await _close_writer(outgoing)
            finally:
                connections.discard(task)

    previous_umask = os.umask(0o117)
    try:
        server = await asyncio.start_unix_server(handle, path=path, limit=REQUEST_BYTES, backlog=4)
    finally:
        os.umask(previous_umask)
    inode = os.lstat(path).st_ino
    try:
        async with server:
            yield
    finally:
        server.close()
        await server.wait_closed()
        tasks = tuple(connections)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with suppress(FileNotFoundError):
            if os.lstat(path).st_ino == inode:
                os.unlink(path)


def read_password(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("Reader secret must be reader-owned and private")
        value = os.read(fd, 4097)
        if not value or len(value) > 4096:
            raise ValueError("Reader secret has invalid length")
        password = value.decode().rstrip("\r\n")
        if not password or any(ord(c) < 32 or ord(c) == 127 for c in password):
            raise ValueError("Reader secret has invalid contents")
        return password
    finally:
        os.close(fd)


async def _serve(args, reader):
    import signal

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    try:
        await reader.start(read_password(args.secret_file))
        async with owner_socket(args.socket, reader, args.bot_uid):
            await stop.wait()
    finally:
        await reader.aclose()


def main():
    import logging

    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    parser = argparse.ArgumentParser(description="Serve owner DAV metadata over a private Unix socket")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--socket")
    parser.add_argument("--secret-file")
    parser.add_argument("--bot-uid", type=int)
    parser.add_argument("--print-binding", action="store_true")
    args = parser.parse_args()
    try:
        reader = HttpsOwnerDav(args.base_url, args.account)
        if args.print_binding:
            print(reader.binding)
        elif not args.socket or not args.secret_file or args.bot_uid is None or args.bot_uid == os.geteuid():
            raise ValueError("Reader requires a separate Unix identity")
        else:
            asyncio.run(_serve(args, reader))
    except Exception:
        raise SystemExit("Owner DAV reader could not start or stopped unexpectedly.") from None


if __name__ == "__main__":
    main()
