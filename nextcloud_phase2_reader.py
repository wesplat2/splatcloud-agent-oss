"""Owner Files reader contract and a fixture-only implementation for R&D-008."""

import re
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import httpx

from nextcloud import DAV, OC, RESOURCE_TYPE, NextcloudError, encoded_path, read_xml
from nextcloud_beta_reader import (
    ACCOUNT_PATH, DAV_PATH, FIXTURE_ORIGIN, FixtureDavReader, MetadataLimit,
    MetadataMissing, MetadataUnavailable, _FIXTURE_FILES, _FIXTURE_FOLDERS, _href_parts, _parts,
)

MAX_ATTACHMENT_BYTES = 8 * 1024**2
_POLICY = "{urn:splatcloud:rd008:fixture-only}"
VISIBILITY, READ, DOWNLOAD = (_POLICY + field for field in ("visibility", "read", "download"))
FILE_ID, ETAG, SIZE = OC + "fileid", DAV + "getetag", DAV + "getcontentlength"
PROOF_PROPERTIES = (RESOURCE_TYPE, FILE_ID, ETAG, SIZE, VISIBILITY, READ, DOWNLOAD)
MISSING = (403, 404, 410)
_STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e]{1,126}"')
_STATUS = re.compile(r"HTTP/[123](?:\.[0-9])? ([1-5][0-9]{2})(?: [^\r\n]*)?")


@dataclass(frozen=True)
class FileVersion:
    parts: tuple[str, ...]
    file_id: int
    etag: str
    size: int


@dataclass(frozen=True)
class FileProof:
    version: FileVersion
    download_allowed: bool


@dataclass(frozen=True)
class FolderSnapshot:
    folders: tuple[tuple[str, ...], ...]
    files: tuple[FileVersion, ...]
    revoked: tuple[tuple[str, ...], ...]
    partial: bool


class VersionChanged(Exception):
    """The selected version is no longer current."""


class AttachmentUnavailable(Exception):
    """Effective download permission is denied or unverified."""


class UnverifiedFolder(MetadataUnavailable):
    """The folder response did not establish a trustworthy root."""


class OwnerFilesReader(Protocol):
    async def scan_folder(self, parts: tuple[str, ...]) -> FolderSnapshot: ...
    async def verify_file(self, parts: tuple[str, ...]) -> FileProof: ...
    def open_file(self, proof: FileProof) -> AbstractAsyncContextManager[AsyncIterator[bytes]]: ...


def _text(element):
    return element.text if element is not None and len(element) == 0 else None


def _status(element):
    status = _text(element)
    match = _STATUS.fullmatch(status) if status else None
    return int(match[1]) if match else None


def _int64(value, *, minimum=0):
    if value is None or not re.fullmatch(r"(?:0|[1-9][0-9]{0,18})", value):
        return None
    value = int(value)
    return value if minimum <= value < 2**63 else None


def _proof(response, parts, *, authenticated_dav=False):
    """Decode one scope-checked row. Unknown evidence cannot grant access."""
    statuses = response.findall(DAV + "status")
    if statuses:
        if len(statuses) == 1 and not response.findall(DAV + "propstat") and _status(statuses[0]) in MISSING:
            raise MetadataMissing
        raise MetadataUnavailable

    props = {}
    download_conflict = False
    for propstat in response.findall(DAV + "propstat"):
        statuses = propstat.findall(DAV + "status")
        prop = propstat.findall(DAV + "prop")
        if len(statuses) != 1 or len(prop) != 1:
            raise MetadataUnavailable
        if _status(statuses[0]) == 200:
            for item in prop[0]:
                if item.tag in PROOF_PROPERTIES:
                    if item.tag in props:
                        if item.tag != DOWNLOAD:
                            raise MetadataUnavailable
                        download_conflict = True
                    props[item.tag] = item

    kind = props.get(RESOURCE_TYPE)
    if kind is None or (kind.text or "").strip():
        raise MetadataUnavailable
    directory = len(kind) == 1 and kind[0].tag == DAV + "collection" and len(kind[0]) == 0
    if len(kind) and not directory:
        raise MetadataUnavailable
    visibility, read, download = (_text(props.get(name)) for name in (VISIBILITY, READ, DOWNLOAD))
    if not authenticated_dav and (visibility == "hidden" or read == "deny"):
        raise MetadataMissing
    if not authenticated_dav and (visibility != "visible" or read != "allow"):
        raise MetadataUnavailable
    if directory:
        return None

    file_id = _int64(_text(props.get(FILE_ID)), minimum=1)
    size = _int64(_text(props.get(SIZE)))
    etag = _text(props.get(ETAG))
    if file_id is None or size is None or etag is None or not _STRONG_ETAG.fullmatch(etag):
        raise MetadataUnavailable
    return FileProof(FileVersion(parts, file_id, etag, size), not authenticated_dav and not download_conflict and download == "allow")


def _rows(data, scope, *, children, href_parts=_href_parts, row_limit=None):
    try:
        root = read_xml(data)
    except NextcloudError:
        raise MetadataUnavailable from None
    rows = {}
    duplicates = set()
    partial = False
    count = 0
    for row in root:
        if row.tag == DAV + "responsedescription":
            continue
        count += 1
        if row_limit is not None and count > row_limit:
            raise MetadataLimit
        hrefs = row.findall(DAV + "href") if row.tag == DAV + "response" else []
        href = _text(hrefs[0]) if len(hrefs) == 1 else None
        parts = href_parts(href, search=False) if href is not None else None
        if parts is None or (parts != scope and (not children or parts[:-1] != scope)):
            partial = True
        elif parts in rows or parts in duplicates:
            rows.pop(parts, None)
            duplicates.add(parts)
            partial = True
        else:
            rows[parts] = row
    return rows, partial


class OwnerDavMetadata:
    """Shared scope checks for depth-zero and depth-one owner DAV metadata."""

    @staticmethod
    def _path(parts):
        path = "/" + "/".join(parts)
        if _parts(path) != parts:
            raise MetadataUnavailable
        return path

    max_xml_bytes = 4 * 1024**2

    async def scan_folder(self, parts):
        self._path(parts)
        try:
            data = await self._propfind(parts, 1, names=PROOF_PROPERTIES, missing_statuses=MISSING)
        except httpx.HTTPError:
            raise MetadataUnavailable from None
        try:
            rows, partial = self._decode(data, parts, children=True)
            parent = rows.pop(parts, None)
            if parent is None or self._row_proof(parent, parts) is not None:
                raise MetadataUnavailable
        except MetadataUnavailable:
            raise UnverifiedFolder from None

        folders, files, revoked = [], [], []
        for key in sorted(rows):
            try:
                item = self._row_proof(rows[key], key)
            except MetadataMissing:
                revoked.append(key)
            except MetadataUnavailable:
                partial = True
            else:
                if item is None:
                    folders.append(key)
                else:
                    files.append(item.version)
        return FolderSnapshot(tuple(folders), tuple(files), tuple(revoked), partial)

    async def verify_file(self, parts):
        self._path(parts)
        data = await self._propfind(parts, 0, names=PROOF_PROPERTIES, missing_statuses=MISSING)
        rows, partial = self._decode(data, parts, children=False)
        if partial or parts not in rows:
            raise MetadataUnavailable
        proof = self._row_proof(rows[parts], parts)
        if proof is None:
            raise VersionChanged
        return proof

def download_version(proof):
    if not proof.download_allowed:
        raise AttachmentUnavailable
    version = proof.version
    if (not version.parts or version.file_id < 1 or not _STRONG_ETAG.fullmatch(version.etag)
            or not 0 <= version.size <= MAX_ATTACHMENT_BYTES):
        raise MetadataUnavailable
    return version


def conditional_headers(version):
    return {"If-Match": version.etag, "Accept-Encoding": "identity"}


async def checked_chunks(response, version):
    if response.status_code in MISSING:
        raise MetadataMissing
    if response.status_code == 412:
        raise VersionChanged
    lengths = response.headers.get_list("Content-Length")
    ids = response.headers.get_list("OC-FileId")
    if (response.status_code != 200 or response.headers.get_list("ETag") != [version.etag]
            or len(lengths) != 1 or _int64(lengths[0]) != version.size
            or response.headers.get("Content-Encoding", "identity").lower() != "identity"
            or "Content-Range" in response.headers or (ids and ids != [str(version.file_id)])):
        raise MetadataUnavailable

    if response.is_stream_consumed:
        if len(response.content) != version.size:
            raise MetadataUnavailable
        yield response.content
        return

    count = 0
    async for chunk in response.aiter_raw():
        count += len(chunk)
        if count > version.size:
            raise MetadataUnavailable
        yield chunk
    if count != version.size:
        raise MetadataUnavailable


class FixtureOwnerDav(OwnerDavMetadata, FixtureDavReader):
    """No real transport or credential. Fixture policy fields are synthetic evidence."""

    def _decode(self, data, parts, *, children):
        return _rows(data, parts, children=children, row_limit=4096)

    def _row_proof(self, row, parts):
        return _proof(row, parts)

    @asynccontextmanager
    async def open_file(self, proof):
        version = download_version(proof)
        self._path(version.parts)
        target = FIXTURE_ORIGIN + ACCOUNT_PATH + "/" + encoded_path(version.parts)
        request = httpx.Request("GET", target, headers=conditional_headers(version))
        response = await self._transport.handle_async_request(request)
        try:
            yield checked_chunks(response, version)
        finally:
            await response.aclose()


def _fixture_phase2(request):
    suffix = unquote(request.url.raw_path.decode("ascii").removeprefix(ACCOUNT_PATH).strip("/"))
    target = tuple(suffix.split("/")) if suffix else ()
    folders = _FIXTURE_FOLDERS
    files = {**_FIXTURE_FILES, ("Reports", "Large sample.bin"): MAX_ATTACHMENT_BYTES + 1}
    keys = sorted((*folders, *files))
    if target not in keys:
        return httpx.Response(404)
    file_ids = {key: index for index, key in enumerate(keys, 1)}
    etag = f'"fixture-{file_ids[target]}-1"'
    if request.method == "GET":
        if request.headers.get("If-Match") != etag:
            return httpx.Response(412)
        if target not in files or files[target] > MAX_ATTACHMENT_BYTES:
            return httpx.Response(403)
        content = (b"Synthetic Nextcloud file.\n" + b"." * files[target])[:files[target]]
        return httpx.Response(200, headers={
            "ETag": etag, "OC-FileId": str(file_ids[target]), "Content-Length": str(len(content)),
        }, content=content)
    if request.method != "PROPFIND":
        return httpx.Response(405)

    root = ET.Element(DAV + "multistatus")
    matches = [target]
    if request.headers["Depth"] == "1":
        matches.extend(key for key in keys if key and key[:-1] == target)
    for key in matches:
        row = ET.SubElement(root, DAV + "response")
        ET.SubElement(row, DAV + "href").text = ACCOUNT_PATH + "/" + encoded_path(key)
        propstat = ET.SubElement(row, DAV + "propstat")
        ET.SubElement(propstat, DAV + "status").text = "HTTP/1.1 200 OK"
        prop = ET.SubElement(propstat, DAV + "prop")
        kind = ET.SubElement(prop, RESOURCE_TYPE)
        for tag, value in ((VISIBILITY, "visible"), (READ, "allow"), (DOWNLOAD, "allow")):
            ET.SubElement(prop, tag).text = value
        if key in files:
            ET.SubElement(prop, FILE_ID).text = str(file_ids[key])
            ET.SubElement(prop, ETAG).text = f'"fixture-{file_ids[key]}-1"'
            ET.SubElement(prop, SIZE).text = str(files[key])
        else:
            ET.SubElement(kind, DAV + "collection")
    return httpx.Response(207, content=ET.tostring(root))


def synthetic_owner_reader() -> OwnerFilesReader:
    return FixtureOwnerDav(_fixture_phase2)
