"""Scoped Nextcloud WebDAV metadata, verified uploads, and read-only OCS links."""

import asyncio
import hashlib
import base64
import json
import logging
import os
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, quote_plus, unquote, urlsplit
from xml.etree import ElementTree as ET

import httpx

DAV = "{DAV:}"
OC = "{http://owncloud.org/ns}"
RESOURCE_TYPE = DAV + "resourcetype"
AVAILABLE = DAV + "quota-available-bytes"
USED = DAV + "quota-used-bytes"
PROPERTIES = (
    RESOURCE_TYPE, DAV + "getcontentlength", OC + "size", DAV + "getlastmodified",
    DAV + "creationdate", DAV + "getcontenttype", DAV + "getetag", OC + "fileid",
)
LIST_PROPERTIES = (RESOURCE_TYPE, DAV + "getcontentlength", DAV + "getlastmodified")
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SEARCH_RESULTS = 100
RESERVED_BACKUP_SEGMENT = ".splatcloud-backups"
AUDIT = logging.getLogger('splatcloud.audit')


class NextcloudError(Exception):
    """An error whose message is safe to send to Discord or Gemini."""


class NextcloudHTTPError(NextcloudError):
    def __init__(self, status: int):
        self.status = status
        super().__init__({
            401: "Nextcloud rejected the configured credentials.",
            403: "Nextcloud denied access to this operation or path.",
            404: "The Nextcloud path or endpoint was not found.",
            405: "Nextcloud or its proxy does not allow this WebDAV method.",
            501: "Nextcloud or its proxy does not support this WebDAV method.",
        }.get(status, f"Nextcloud returned HTTP {status}."))


def credential_redactor(username: str, password: str):
    def variants(value: str) -> set[str]:
        if not value:
            return set()
        return {value, quote(value, safe=""), quote_plus(value),
                json.dumps(value, ensure_ascii=False)[1:-1], json.dumps(value, ensure_ascii=True)[1:-1]}

    secrets = variants(password)
    if username and password:
        secrets.add(base64.b64encode(f"{username}:{password}".encode()).decode())
    if not secrets and not username:
        return lambda text: text
    passwords = [re.escape(value) for value in sorted(secrets, key=len, reverse=True)]
    usernames = [rf"(?<!\w){re.escape(value)}(?!\w)"
                 for value in sorted(variants(username), key=len, reverse=True)]
    pattern = re.compile("|".join(passwords + usernames))
    return lambda text: pattern.sub("[redacted]", text)


def redact_metadata(value, redact):
    if isinstance(value, dict):
        return {key: redact_metadata(item, redact) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_metadata(item, redact) for item in value]
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, int) and str(value) != redact(str(value)):
        return "[redacted]"
    return value


def has_invalid_characters(value: str) -> bool:
    return any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF or ord(char) in (127, 0xFFFE, 0xFFFF)
               for char in value)


def _segment_key(part: str) -> str:
    return unicodedata.normalize("NFKC", part).strip().rstrip(" .").casefold()


def protected_segment(part: str) -> bool:
    key = _segment_key(part)
    if key == RESERVED_BACKUP_SEGMENT:
        return True
    configured = _segment_key(os.getenv("NEXTCLOUD_BACKUP_DIR_NAME", ""))
    return bool(configured) and key == configured


def path_parts(path: str) -> tuple[str, ...]:
    if path in ("", "/"):
        return ()
    parts = tuple(path.removeprefix("/").removesuffix("/").split("/"))
    if len(path) > 2_048 or any(
        part in ("", ".", "..") or "\\" in part or has_invalid_characters(part)
        or re.search(r"%[0-9a-fA-F]{2}", part) or protected_segment(part)
        or (normalized := unicodedata.normalize("NFKC", part)).strip().rstrip(" .") == ""
        or "/" in normalized or "\\" in normalized or re.search(r"%[0-9a-fA-F]{2}", normalized)
        for part in parts
    ):
        raise NextcloudError("Use a path relative to the Nextcloud files root.")
    return parts


def encoded_path(parts: tuple[str, ...]) -> str:
    return "/".join(quote(part, safe="") for part in parts)


def nextcloud_url(value: str) -> httpx.URL:
    try:
        parsed = urlsplit(value)
        url = httpx.URL(value)
        if (url.scheme in ('http', 'https') and url.host and not url.userinfo and '@' not in parsed.netloc
                and not parsed.query and not parsed.fragment and '?' not in value and '#' not in value
                and not has_invalid_characters(value)):
            return url
    except (ValueError, httpx.InvalidURL):
        pass
    raise NextcloudError('Set a valid Nextcloud URL without credentials, a query, or a fragment.')


def properties(parent: ET.Element, names: tuple[str, ...]) -> None:
    prop = ET.SubElement(parent, DAV + "prop")
    for name in names:
        ET.SubElement(prop, name)


def read_xml(data: bytes) -> ET.Element:
    try:
        text = data.decode("utf-8-sig")
        # WebDAV responses do not need DTDs. Reject them before invoking the parser.
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            raise NextcloudError("Nextcloud returned unsupported WebDAV XML.")
        root = ET.fromstring(text)
    except (ET.ParseError, UnicodeError):
        raise NextcloudError("Nextcloud returned invalid WebDAV XML.") from None
    if root.tag != DAV + "multistatus":
        raise NextcloudError("Nextcloud did not return a WebDAV multistatus response.")
    return root


def number(value: str | None, minimum: int = 0) -> int | None:
    if value is not None and re.fullmatch(r"-?[0-9]{1,20}", value):
        result = int(value)
        if result >= minimum:
            return result
    return None


def strong_etag(value):
    if value and (match := re.fullmatch(r'"([!#-~]+)"|([!#-~]+)', value)):
        tag = match[1] or match[2]
        if not tag.startswith('W/'):
            return tag
    return None


def date_value(value: str | None, *, iso: bool = False) -> str | None:
    if not value or len(value) > 64:
        return None
    try:
        date = datetime.fromisoformat(value) if iso else parsedate_to_datetime(value)
        return date.astimezone(timezone.utc).isoformat() if date.tzinfo else None
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class Resource:
    parts: tuple[str, ...]
    props: dict[str, ET.Element]

    @property
    def path(self) -> str:
        return "/" + "/".join(self.parts)

    def text(self, prop: str) -> str | None:
        element = self.props.get(prop)
        return element.text if element is not None and len(element) == 0 else None

    @property
    def directory(self) -> bool:
        resource_type = self.props.get(RESOURCE_TYPE)
        return resource_type is not None and resource_type.find(DAV + "collection") is not None

    @property
    def file_id(self) -> int | None:
        return number(self.text(OC + "fileid"), minimum=1)

    @property
    def etag(self) -> str | None:
        value = self.text(DAV + "getetag")
        return value if value and len(value) <= 256 else None

    @property
    def identity(self) -> tuple[int | None, str | None, bool]:
        return self.file_id, self.etag, self.directory

    def metadata(self, *, detailed: bool = False) -> dict:
        size = number(self.text(DAV + "getcontentlength"))
        if size is None:
            size = number(self.text(OC + "size"))
        kind = "directory" if self.directory else "file"
        result = {
            "path": self.path,
            "type": kind if RESOURCE_TYPE in self.props else None,
            "size_bytes": size,
            "modified_at": date_value(self.text(DAV + "getlastmodified")),
        }
        if detailed:
            content_type = self.text(DAV + "getcontenttype")
            result.update(
                file_id=self.file_id,
                content_type=content_type if content_type and len(content_type) <= 128 else None,
                created_at=date_value(self.text(DAV + "creationdate"), iso=True),
                etag=self.etag,
            )
        return result


class Nextcloud:
    def __init__(self, http: httpx.AsyncClient, base_url: str, username: str, app_password: str):
        self.http = http
        try:
            url = nextcloud_url(base_url)
            if url.scheme != "https":
                raise ValueError
            if path_parts(username) != (username,) or ":" in username or not app_password:
                raise ValueError
        except (httpx.InvalidURL, ValueError, NextcloudError):
            raise NextcloudError("WebDAV needs an HTTPS Nextcloud base URL and valid app credentials.") from None
        self.base_url = str(url).rstrip("/")
        self.origin = url.scheme, url.host, url.port
        self.dav_url = self.base_url + "/remote.php/dav/"
        self.account = ("files", username)
        self.dav_prefix = tuple(unquote(part) for part in url.raw_path.decode().strip("/").split("/") if part)
        self.dav_prefix += ("remote.php", "dav", *self.account)
        self._auth = httpx.BasicAuth(username, app_password)

    async def _request(self, method: str, url: str, *, expected: tuple[int, ...], headers=None, **kwargs) -> bytes:
        try:
            async with asyncio.timeout(15):
                async with self.http.stream(
                    method, url, auth=self._auth, follow_redirects=False,
                    headers={"Accept-Encoding": "identity", **(headers or {})}, **kwargs,
                ) as response:
                    if response.status_code not in expected:
                        raise NextcloudHTTPError(response.status_code)
                    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise NextcloudError("Nextcloud returned an unsupported response encoding.")
                    data = bytearray()
                    # Some transports provide an already-buffered body.
                    if response.is_stream_consumed:
                        data.extend(response.content)
                    else:
                        async for chunk in response.aiter_raw():
                            if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                                raise NextcloudError("Nextcloud returned too much metadata. Choose a narrower path.")
                            data.extend(chunk)
                    if len(data) > MAX_RESPONSE_BYTES:
                        raise NextcloudError("Nextcloud returned too much metadata. Choose a narrower path.")
                    return bytes(data)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
            raise NextcloudError("Nextcloud could not be reached or the request timed out.") from None

    def _resource_path(self, href: str, *, search_result: bool) -> tuple[str, ...] | None:
        # Hrefs identify results. Requests are always built from the configured base URL.
        if has_invalid_characters(href):
            return None
        try:
            parsed = urlsplit(href)
            if parsed.scheme or parsed.netloc:
                url = httpx.URL(href)
                if url.userinfo or (url.scheme, url.host, url.port) != self.origin:
                    return None
            if not parsed.path.startswith("/") or parsed.query or parsed.fragment:
                return None
            raw_parts = parsed.path.removeprefix("/").removesuffix("/").split("/")
            decoded = tuple(unquote(part, errors="strict") for part in raw_parts)
            if any("/" in part for part in decoded) or path_parts("/" + "/".join(decoded)) != decoded:
                return None
        except (httpx.InvalidURL, UnicodeError, ValueError, NextcloudError):
            return None
        prefix_length = len(self.dav_prefix)
        if decoded[:prefix_length] == self.dav_prefix:
            return decoded[prefix_length:]
        # Search results may identify resources relative to the DAV search arbiter.
        if search_result and not parsed.netloc and not parsed.scheme and decoded[:2] == self.account:
            return decoded[2:]
        return None

    def _resources(self, data: bytes, *, search_result: bool = False) -> dict[tuple[str, ...], Resource]:
        resources = {}
        for response in read_xml(data).findall(DAV + "response"):
            parts = self._resource_path(response.findtext(DAV + "href", ""), search_result=search_result)
            if parts is None:
                continue
            props = {}
            for propstat in response.findall(DAV + "propstat"):
                status = propstat.findtext(DAV + "status", "").split()
                prop = propstat.find(DAV + "prop")
                if prop is not None and len(status) >= 2 and status[1] == "200":
                    props.update((element.tag, element) for element in prop)
            if props:
                resources.setdefault(parts, Resource(parts, props))
        return resources

    async def _propfind(self, parts: tuple[str, ...], depth: int, names: tuple[str, ...]):
        body = ET.Element(DAV + "propfind")
        properties(body, names)
        url = self.dav_url + encoded_path(self.account + parts)
        if not parts or depth == 1:
            url += "/"
        data = await self._request(
            "PROPFIND", url, expected=(207,), headers={"Depth": str(depth), "Content-Type": "application/xml"},
            content=ET.tostring(body, encoding="utf-8"),
        )
        return self._resources(data)

    async def browse(self, path: str = "/", *, page: int = 1, page_size: int = 20) -> dict:
        parts = path_parts(path)
        resources = await self._propfind(parts, 1, LIST_PROPERTIES)
        folder = resources.get(parts)
        if folder is None or not folder.directory:
            raise NextcloudError("The requested Nextcloud path is not a readable directory.")
        children = sorted(
            (resource for key, resource in resources.items() if key[:-1] == parts and key != parts),
            key=lambda resource: (not resource.directory, resource.path.casefold(), resource.path),
        )
        start = (page - 1) * page_size
        return {
            "entries": [child.metadata() for child in children[start:start + page_size]],
            "page": page,
            "next_page": page + 1 if len(children) > start + page_size else None,
        }

    async def search(self, name: str, path: str = "/", *, limit: int = 20) -> dict:
        if not name.strip() or len(name) > 255 or has_invalid_characters(name):
            raise NextcloudError("Provide a file name or name fragment up to 255 characters.")
        parts = path_parts(path)
        root = ET.Element(DAV + "searchrequest")
        query = ET.SubElement(root, DAV + "basicsearch")
        properties(ET.SubElement(query, DAV + "select"), LIST_PROPERTIES)
        scope = ET.SubElement(ET.SubElement(query, DAV + "from"), DAV + "scope")
        ET.SubElement(scope, DAV + "href").text = "/" + encoded_path(self.account + parts)
        ET.SubElement(scope, DAV + "depth").text = "infinity"
        conditions = ET.SubElement(ET.SubElement(query, DAV + "where"), DAV + "and")
        ET.SubElement(ET.SubElement(conditions, DAV + "not"), DAV + "is-collection")
        like = ET.SubElement(conditions, DAV + "like", {"caseless": "yes"})
        properties(like, (DAV + "displayname",))
        escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        ET.SubElement(like, DAV + "literal").text = f"%{escaped}%"
        ET.SubElement(ET.SubElement(query, DAV + "limit"), DAV + "nresults").text = str(MAX_SEARCH_RESULTS)
        data = await self._request(
            "SEARCH", self.dav_url, expected=(207,), headers={"Content-Type": "application/xml"},
            content=ET.tostring(root, encoding="utf-8"),
        )
        resources = self._resources(data, search_result=True)
        filename = name.casefold()
        matches = [
            resource.metadata() for key, resource in resources.items()
            if len(key) > len(parts) and key[:len(parts)] == parts
            and RESOURCE_TYPE in resource.props and not resource.directory and filename in key[-1].casefold()
        ]
        return {"entries": matches[:limit], "truncated": len(matches) > limit or len(resources) >= MAX_SEARCH_RESULTS}

    async def _stat(self, path: str, names: tuple[str, ...]) -> Resource:
        parts = path_parts(path)
        resources = await self._propfind(parts, 0, names)
        resource = resources.get(parts)
        if resource is None:
            raise NextcloudError("Nextcloud did not return metadata for the requested path.")
        return resource

    async def stat(self, path: str) -> dict:
        resource = await self._stat(path, PROPERTIES)
        return resource.metadata(detailed=True)

    async def quota(self) -> dict:
        resource = await self._stat("/", (AVAILABLE, USED))
        available = number(resource.text(AVAILABLE), minimum=-3)
        used = number(resource.text(USED))
        status = {-3: "unlimited", -2: "unknown", -1: "uncomputed", None: "unknown"}.get(available, "measured")
        return {
            "available_bytes": available if status == "measured" else None,
            "used_bytes": used,
            "total_bytes": used + available if used is not None and status == "measured" else None,
            "availability": status,
        }

    async def login_link(self, path: str) -> str:
        resource = await self._stat(path, (OC + "fileid",))
        return self.resource_link(resource)

    def resource_link(self, resource: Resource) -> str:
        if resource.file_id is None:
            raise NextcloudError("Nextcloud did not return a file ID for the requested path.")
        return f"{self.base_url}/index.php/f/{resource.file_id}"

    async def download_target(self, path: str) -> Resource:
        resource = await self._stat(path, PROPERTIES)
        if RESOURCE_TYPE not in resource.props or resource.directory:
            raise NextcloudError("Choose a specific Nextcloud file.")
        return resource

    async def download_file(self, resource, destination, limit, guard, *, expected_digest=None):
        """Stream a stat-checked file from this client's WebDAV origin."""
        size = resource.metadata()["size_bytes"]
        etag = strong_etag(resource.etag)
        if size is None or size > limit or not etag:
            raise NextcloudError("Nextcloud could not prepare a bounded download of this file.")
        url = self.dav_url + encoded_path(self.account + resource.parts)
        headers = {"Accept-Encoding": "identity", "If-Match": f'"{etag}"'}
        digest = hashlib.sha256()
        received = 0
        guard()
        try:
            async with self.http.stream("GET", url, auth=self._auth, follow_redirects=False,
                                        headers=headers) as response:
                if (response.status_code != 200 or strong_etag(response.headers.get("etag")) != etag
                        or response.headers.get("content-encoding", "identity").lower() != "identity"):
                    raise NextcloudError("Nextcloud could not deliver this file or its version changed.")
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    guard()
                    received += len(chunk)
                    if received > size:
                        raise NextcloudError("The downloaded size did not match Nextcloud metadata.")
                    digest.update(chunk)
                    destination.write(chunk)
        except (httpx.HTTPError, httpx.InvalidURL):
            raise NextcloudError("Nextcloud could not deliver the download.") from None
        guard()
        if received != size or expected_digest and digest.hexdigest() != expected_digest:
            raise NextcloudError("The downloaded file did not match its recorded size or integrity hash.")
        destination.seek(0)

    async def share_target(self, path: str) -> Resource:
        if not path_parts(path):
            raise NextcloudError("Choose a specific file or directory to share.")
        resource = await self._stat(path, (RESOURCE_TYPE, OC + "fileid", DAV + "getetag"))
        if resource.file_id is None or resource.etag is None or RESOURCE_TYPE not in resource.props:
            raise NextcloudError("Nextcloud could not identify this item for confirmation.")
        return resource

    async def _create_confirmed_share(self, original: Resource, guard) -> str:
        """Called by the Discord approval handler after consuming a confirmation."""
        guard()
        current = await self.share_target(original.path)
        if current.identity != original.identity:
            raise NextcloudError("The item changed. Request a new confirmation before sharing it.")
        guard()
        path = self.base_url + "/ocs/v2.php/apps/files_sharing/api/v1/shares"
        label = 'Splatcloud ' + secrets.token_hex(10)
        password = secrets.token_urlsafe(32) + 'aA7!'

        async def share_request(method, url, payload):
            data = await self._request(
                method, url,
                expected=(200, 201), params={"format": "json"},
                headers={"OCS-APIRequest": "true", "Accept": "application/json"},
                data=payload,
            )
            ocs = json.loads(data)["ocs"]
            status = str(ocs["meta"]["statuscode"])
            if status not in ("100", "200"):
                raise NextcloudHTTPError(int(status))
            share = ocs["data"]
            token, identifier = share["token"], str(share["id"])
            if (str(share["share_type"]) != "3" or str(share["permissions"]) != "1"
                    or str(share["file_source"]) != str(original.file_id) or share["label"] != label
                    or not re.fullmatch(r'[1-9][0-9]{0,18}', identifier)
                    or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token)):
                raise ValueError
            return identifier, token, share['password']

        uncertain = f"The share result could not be verified. Check Nextcloud for the label {label} before retrying."
        try:
            # OCS creates links by path. Lock the provisional link so a path swap can
            # never make a different file public while we verify the resulting node ID.
            AUDIT.info('public_share_stage label=%s', label)
            identifier, token, protection = await share_request("POST", path, {
                "path": original.path, "shareType": "3", "permissions": "1", "publicUpload": "false",
                "password": password, "label": label,
            })
            if protection != 'redacted':
                raise ValueError
            guard()
            current = await self.share_target(original.path)
            guard()
            if current.identity != original.identity:
                raise ValueError
            activated = await share_request("PUT", f"{path}/{identifier}", {"password": ""})
            guard()
            if activated != (identifier, token, None):
                raise ValueError
        except NextcloudHTTPError as error:
            if 400 <= error.status < 500:
                raise NextcloudError(uncertain + " Check the server's sharing policy.") from None
            raise NextcloudError(uncertain) from None
        except (KeyError, TypeError, ValueError, RecursionError):
            raise NextcloudError(uncertain) from None
        except NextcloudError:
            # A timeout or revocation after a write requires owner reconciliation.
            raise NextcloudError(uncertain) from None
        return f"{self.base_url}/index.php/s/{token}"

    async def reserve_upload_directory(self, path, guard):
        url = self.dav_url + encoded_path(self.account + path_parts(path))
        guard()
        await self._request("MKCOL", url, expected=(201,))
        guard()

    async def require_new_upload_path(self, path, guard):
        # Catch a target that already exists even if a previously verified proxy
        # has started ignoring conditional headers. PUT still needs its atomic condition.
        guard()
        try:
            await self._stat(path, (RESOURCE_TYPE,))
        except NextcloudHTTPError as error:
            if error.status != 404:
                raise
        else:
            raise NextcloudError("A file or folder with this name already exists.")
        guard()

    async def write_new(self, path, content, size, sha256, guard):
        """Write a new file within a verified reservation, with the conditional header intact."""
        url = self.dav_url + encoded_path(self.account + path_parts(path))
        guard()
        async with self.http.stream(
            "PUT", url, auth=self._auth, follow_redirects=False, content=content,
            headers={"If-None-Match": "*", "Content-Length": str(size),
                     "Content-Type": "application/octet-stream", "OC-Checksum": f"SHA256:{sha256}"},
        ) as response:
            if response.status_code != 201:
                raise NextcloudHTTPError(response.status_code)
            return response.headers.get("etag")

    async def verify_upload(self, path, size, sha256, created_etag, guard):
        guard()
        resource = await self._stat(path, PROPERTIES)
        guard()
        etag = strong_etag(resource.etag)
        if (RESOURCE_TYPE not in resource.props or resource.directory or resource.file_id is None
                or resource.metadata()["size_bytes"] != size or not etag
                or strong_etag(created_etag) != etag):
            raise NextcloudError("The uploaded file could not be verified.")
        url = self.dav_url + encoded_path(self.account + path_parts(path))
        headers = {"Accept-Encoding": "identity", "If-Match": f'"{etag}"'}
        digest = hashlib.sha256()
        received = 0
        async with self.http.stream("GET", url, auth=self._auth, follow_redirects=False, headers=headers) as response:
            if response.status_code != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise NextcloudError("The uploaded file could not be read back.")
            returned_etag = response.headers.get("etag")
            if strong_etag(returned_etag) != etag:
                raise NextcloudError("The uploaded file changed during verification.")
            async for chunk in response.aiter_bytes(chunk_size=65536):
                guard()
                received += len(chunk)
                if received > size:
                    raise NextcloudError("The uploaded file did not match the transferred bytes.")
                digest.update(chunk)
        guard()
        if received != size or digest.hexdigest() != sha256:
            raise NextcloudError("The uploaded file did not match the transferred bytes.")
        return f"{self.base_url}/index.php/f/{resource.file_id}"
