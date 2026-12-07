"""Metadata-reader contract and fixture-only DAV adapter for the owner beta."""

import asyncio
import re
import unicodedata
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

import httpx

from nextcloud import (
    DAV, LIST_PROPERTIES, RESOURCE_TYPE, NextcloudError, date_value, encoded_path,
    has_invalid_characters, number, path_parts, properties, read_xml,
)

PAGE_SIZE = 8
MAX_ROWS = 512
MAX_PAGE = MAX_ROWS // PAGE_SIZE
SEARCH_LIMIT = 50
MAX_XML_BYTES = 256 * 1024
REQUEST_TIMEOUT = 5
FIXTURE_ORIGIN = "https://metadata-fixture.invalid"
DAV_PATH = "/cloud/remote.php/dav/"
ACCOUNT = ("files", "fixture-owner")
_SCOPE_ROOT = "/" + encoded_path(ACCOUNT)
ACCOUNT_PATH = DAV_PATH.rstrip("/") + _SCOPE_ROOT
_PREFIX = (*DAV_PATH.strip("/").split("/"), *ACCOUNT)
_ORIGIN = httpx.URL(FIXTURE_ORIGIN)
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")


class InvalidQuery(ValueError):
    pass


class MetadataLimit(Exception):
    pass


class MetadataMissing(Exception):
    pass


class MetadataUnavailable(Exception):
    pass


@dataclass(frozen=True)
class FileMetadata:
    parts: tuple[str, ...]
    directory: bool
    size_bytes: int | None
    modified_at: str | None


@dataclass(frozen=True)
class MetadataPage:
    entries: tuple[FileMetadata, ...]
    partial: bool
    next_page: int | None = None


class MetadataReader(Protocol):
    async def list_folder(self, path: str, page: int) -> MetadataPage: ...
    async def find_files(self, fragment: str, path: str) -> MetadataPage: ...
    async def stat(self, path: str) -> FileMetadata: ...


def _parts(path: str) -> tuple[str, ...]:
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", path):
        raise InvalidQuery
    try:
        parts = path_parts(path)
    except NextcloudError:
        raise InvalidQuery from None
    if any(unicodedata.normalize("NFKC", part).strip() in (".", "..") for part in parts):
        raise InvalidQuery
    return parts


def _href_parts(href: str, *, search: bool, origin=_ORIGIN, prefix=_PREFIX) -> tuple[str, ...] | None:
    if (not href or len(href) > 8_192 or href.startswith("//") or "?" in href or "#" in href
            or has_invalid_characters(href) or any(char.isspace() for char in href)):
        return None
    try:
        parsed = urlsplit(href)
        absolute = bool(parsed.scheme or parsed.netloc)
        if absolute:
            url = httpx.URL(href)
            if "@" in parsed.netloc or url.scheme != "https" or url.netloc != origin.netloc:
                return None
        if not parsed.path.startswith("/") or _BAD_ESCAPE.search(parsed.path):
            return None
        raw = parsed.path[1:].removesuffix("/").split("/")
        decoded = tuple(unquote(part, errors="strict") for part in raw)
        if any("/" in part for part in decoded) or _parts("/" + "/".join(decoded)) != decoded:
            return None
    except (ValueError, httpx.InvalidURL):
        return None
    if decoded[:len(prefix)] == prefix:
        return decoded[len(prefix):]
    # Nextcloud SEARCH can return hrefs relative to the DAV search endpoint.
    if search and not absolute and decoded[:len(ACCOUNT)] == ACCOUNT:
        return decoded[len(ACCOUNT):]
    return None


def _metadata(response: ET.Element, parts: tuple[str, ...]) -> FileMetadata | None:
    if response.find(DAV + "status") is not None:
        return None
    props = {}
    for propstat in response.findall(DAV + "propstat"):
        status = propstat.findtext(DAV + "status", "").split()
        prop = propstat.find(DAV + "prop")
        if prop is not None and len(status) >= 2 and status[0].startswith("HTTP/") and status[1] == "200":
            for item in prop:
                if item.tag in LIST_PROPERTIES:
                    if item.tag in props:
                        return None
                    props[item.tag] = item
    kind = props.get(RESOURCE_TYPE)
    if kind is None or (kind.text or "").strip():
        return None
    directory = len(kind) == 1 and kind[0].tag == DAV + "collection" and len(kind[0]) == 0
    if len(kind) and not directory:
        return None
    size = props.get(DAV + "getcontentlength")
    modified = props.get(DAV + "getlastmodified")
    return FileMetadata(
        parts, directory, number(size.text) if not directory and size is not None and len(size) == 0 else None,
        date_value(modified.text) if modified is not None and len(modified) == 0 else None,
    )


def _entries(data: bytes, in_scope, *, search: bool = False):
    try:
        root = read_xml(data)
    except NextcloudError:
        raise MetadataUnavailable from None
    entries = {}
    duplicates = set()
    partial = False
    rows = 0
    for response in root:
        if response.tag == DAV + "responsedescription":
            continue
        if response.tag != DAV + "response":
            partial = True
            continue
        rows += 1
        if search and rows > SEARCH_LIMIT:
            partial = True
            break
        if rows > MAX_ROWS:
            raise MetadataLimit
        hrefs = response.findall(DAV + "href")
        parts = (
            _href_parts(hrefs[0].text or "", search=search)
            if len(hrefs) == 1 and len(hrefs[0]) == 0 else None
        )
        if parts is None or not in_scope(parts):
            partial = True
            continue
        item = _metadata(response, parts)
        if item is None or parts in duplicates:
            partial = True
            continue
        if parts in entries:
            partial = True
            del entries[parts]
            duplicates.add(parts)
            continue
        entries[parts] = item
    return entries, partial or (search and rows >= SEARCH_LIMIT)


def _sort_key(item: FileMetadata):
    return not item.directory, tuple(part.casefold() for part in item.parts), item.parts


class FixtureDavReader:
    """Exercise the wire format without a network transport or credential."""

    max_xml_bytes = MAX_XML_BYTES

    def __init__(self, handler):
        self._transport = httpx.MockTransport(handler)

    async def _request(self, method, parts, body, *, depth=None, missing_statuses=(404,)):
        headers = {"Accept-Encoding": "identity", "Content-Type": "application/xml"}
        if method == "PROPFIND" and depth in (0, 1):
            url = FIXTURE_ORIGIN + ACCOUNT_PATH
            if parts:
                url += "/" + encoded_path(parts)
            if not parts or depth == 1:
                url += "/"
            headers["Depth"] = str(depth)
        elif method == "SEARCH" and depth is None:
            url = FIXTURE_ORIGIN + DAV_PATH
        else:
            raise InvalidQuery
        request = httpx.Request(method, url, headers=headers, content=ET.tostring(body, encoding="utf-8"))
        async with asyncio.timeout(REQUEST_TIMEOUT):
            response = await self._transport.handle_async_request(request)
            try:
                if response.status_code == 507:
                    raise MetadataLimit
                if response.status_code in missing_statuses:
                    raise MetadataMissing
                if response.status_code != 207 or response.headers.get("Content-Encoding", "identity") != "identity":
                    raise MetadataUnavailable
                data = bytearray()
                if response.is_stream_consumed:
                    if len(response.content) > self.max_xml_bytes:
                        raise MetadataLimit
                    return response.content
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > self.max_xml_bytes:
                        raise MetadataLimit
                    data.extend(chunk)
                return bytes(data)
            finally:
                await response.aclose()

    async def _propfind(self, parts, depth, *, names=LIST_PROPERTIES, missing_statuses=(404,)):
        body = ET.Element(DAV + "propfind")
        properties(body, names)
        return await self._request("PROPFIND", parts, body, depth=depth, missing_statuses=missing_statuses)

    async def list_folder(self, path: str, page: int) -> MetadataPage:
        if not 1 <= page <= MAX_PAGE:
            raise InvalidQuery
        parts = _parts(path)
        data = await self._propfind(parts, 1)
        entries, partial = _entries(data, lambda key: key == parts or key[:-1] == parts)
        folder = entries.pop(parts, None)
        if folder is None or not folder.directory:
            raise MetadataMissing
        children = sorted(entries.values(), key=_sort_key)
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        return MetadataPage(tuple(children[start:end]), partial, page + 1 if end < len(children) else None)

    async def find_files(self, fragment: str, path: str) -> MetadataPage:
        if not fragment.strip() or len(fragment) > 128 or has_invalid_characters(fragment):
            raise InvalidQuery
        parts = _parts(path)
        body = ET.Element(DAV + "searchrequest")
        query = ET.SubElement(body, DAV + "basicsearch")
        properties(ET.SubElement(query, DAV + "select"), LIST_PROPERTIES)
        scope = ET.SubElement(ET.SubElement(query, DAV + "from"), DAV + "scope")
        ET.SubElement(scope, DAV + "href").text = _SCOPE_ROOT + ("/" + encoded_path(parts) if parts else "")
        ET.SubElement(scope, DAV + "depth").text = "infinity"
        conditions = ET.SubElement(ET.SubElement(query, DAV + "where"), DAV + "and")
        ET.SubElement(ET.SubElement(conditions, DAV + "not"), DAV + "is-collection")
        like = ET.SubElement(conditions, DAV + "like", {"caseless": "yes"})
        properties(like, (DAV + "displayname",))
        escaped = fragment.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        ET.SubElement(like, DAV + "literal").text = f"%{escaped}%"
        ET.SubElement(ET.SubElement(query, DAV + "limit"), DAV + "nresults").text = str(SEARCH_LIMIT)
        data = await self._request("SEARCH", parts, body)
        entries, partial = _entries(
            data, lambda key: len(key) > len(parts) and key[:len(parts)] == parts, search=True,
        )
        filename = fragment.casefold()
        matches = sorted(
            (item for item in entries.values() if not item.directory and filename in item.parts[-1].casefold()),
            key=_sort_key,
        )
        return MetadataPage(tuple(matches[:PAGE_SIZE]), partial or len(matches) != len(entries) or len(matches) > PAGE_SIZE)

    async def stat(self, path: str) -> FileMetadata:
        parts = _parts(path)
        data = await self._propfind(parts, 0)
        entries, partial = _entries(data, lambda key: key == parts)
        if partial or parts not in entries:
            raise MetadataMissing
        return entries[parts]


_FIXTURE_FOLDERS = ((), ("Reports",), ("Incoming share",), ("Team folder",))
_FIXTURE_FILES = {
    ("Incoming share", "Design brief.pdf"): 40_000,
    ("Team folder", "Design notes.txt"): 2_400,
    **{("Reports", f"Review note {index:02}.txt"): index * 177 for index in range(1, 11)},
}
_FIXTURE_ITEMS = _FIXTURE_FOLDERS + tuple(_FIXTURE_FILES)


def _fixture_response(request: httpx.Request) -> httpx.Response:
    if request.method == "PROPFIND":
        suffix = unquote(request.url.raw_path.decode("ascii").removeprefix(ACCOUNT_PATH).strip("/"))
        target = tuple(suffix.split("/")) if suffix else ()
        if target not in _FIXTURE_ITEMS:
            return httpx.Response(404)
        keys = [target]
        if request.headers["Depth"] == "1":
            keys.extend(key for key in _FIXTURE_ITEMS if key and key[:-1] == target)
    elif request.method == "SEARCH":
        query = ET.fromstring(request.content)
        scope = query.findtext(f".//{DAV}scope/{DAV}href")
        suffix = unquote(scope.removeprefix(_SCOPE_ROOT).strip("/"))
        target = tuple(suffix.split("/")) if suffix else ()
        literal = query.findtext(f".//{DAV}literal")[1:-1]
        fragment = re.sub(r"\\([\\%_])", r"\1", literal).casefold()
        keys = [
            key for key in _FIXTURE_FILES
            if len(key) > len(target) and key[:len(target)] == target and fragment in key[-1].casefold()
        ]
        keys = keys[:int(query.findtext(f".//{DAV}nresults"))]
    else:
        return httpx.Response(405)

    root = ET.Element(DAV + "multistatus")
    for key in keys:
        item = ET.SubElement(root, DAV + "response")
        ET.SubElement(item, DAV + "href").text = ACCOUNT_PATH + "/" + encoded_path(key)
        propstat = ET.SubElement(item, DAV + "propstat")
        ET.SubElement(propstat, DAV + "status").text = "HTTP/1.1 200 OK"
        props = ET.SubElement(propstat, DAV + "prop")
        kind = ET.SubElement(props, RESOURCE_TYPE)
        if key in _FIXTURE_FOLDERS:
            ET.SubElement(kind, DAV + "collection")
        else:
            ET.SubElement(props, DAV + "getcontentlength").text = str(_FIXTURE_FILES[key])
        ET.SubElement(props, DAV + "getlastmodified").text = "Mon, 30 Nov 2026 09:00:00 GMT"
    return httpx.Response(207, content=ET.tostring(root, encoding="utf-8"))


def synthetic_reader() -> MetadataReader:
    return FixtureDavReader(_fixture_response)
