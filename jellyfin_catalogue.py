"""Standalone Jellyfin catalogue reads for one provisioned, non-admin account."""

import http.client
import json
import re
import unicodedata
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

_MAX_RESULTS = 20
_MAX_SEARCH_LENGTH = 120
_MAX_TITLE_LENGTH = 160
_MAX_BODY_BYTES = 256 * 1024
_TIMEOUT_SECONDS = 5


class CatalogueError(RuntimeError):
    """Public, payload-free catalogue error."""


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class JellyfinCatalogue:
    """Enable explicitly with one HTTPS origin and a regular user's session token.

    Jellyfin tokens are opaque. The caller provisions a matching non-admin user ID
    and session token for that origin.
    """

    def __init__(self, *, enabled=False, origin=None, user_id=None, session_token=None):
        self._enabled = enabled is True
        if not self._enabled:
            return

        try:
            parsed = urlsplit(origin or "")
            account = UUID(user_id or "")
            port = parsed.port
        except (ValueError, TypeError, AttributeError):
            raise CatalogueError("Invalid Jellyfin catalogue configuration.") from None

        if (
            not isinstance(origin, str)
            or not re.fullmatch(r"https://[A-Za-z0-9.\-]+(?::[0-9]+)?/?", origin)
            or parsed.hostname is None
            or port == 0
            or not account.int
            or not isinstance(session_token, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", session_token)
        ):
            raise CatalogueError("Invalid Jellyfin catalogue configuration.")

        self._origin = origin.rstrip("/")
        self._user_id = str(account)
        self._session_token = session_token
        self._opener = build_opener(ProxyHandler({}), _NoRedirects())

    def search(self, term, *, limit=10):
        """Return catalogue matches from the bound Jellyfin account."""
        self._check_limit(limit)
        if not isinstance(term, str) or len(term) > _MAX_SEARCH_LENGTH or not term.strip():
            raise CatalogueError("Enter a search term of 1 to 120 characters.")
        if any(unicodedata.category(char).startswith("C") for char in term):
            raise CatalogueError("Search terms must contain printable characters.")
        if self._session_token.casefold() in term.casefold():
            raise CatalogueError("Enter a catalogue title to search.")
        return self._items("/Items", limit, {
            "searchTerm": term.strip(),
            "recursive": "true",
            "enableTotalRecordCount": "false",
        })

    def recent(self, *, limit=10):
        """Return recently added items as shown to the bound Jellyfin account."""
        self._check_limit(limit)
        return self._items("/Items/Latest", limit, {"groupItems": "false"})

    def _check_limit(self, limit):
        if not self._enabled:
            raise CatalogueError("Jellyfin catalogue is disabled.")
        if type(limit) is not int or not 1 <= limit <= _MAX_RESULTS:
            raise CatalogueError("Jellyfin catalogue limit must be an integer from 1 to 20.")

    def _items(self, path, limit, query):
        query.update(userId=self._user_id, limit=limit, enableImages="false", enableUserData="false")
        payload = self._get_json(path, query)
        if path == "/Items":
            payload = payload.get("Items") if isinstance(payload, dict) else None
        if not isinstance(payload, list):
            raise CatalogueError("Invalid Jellyfin catalogue response.")

        titles = []
        for item in payload[:limit]:
            name = item.get("Name") if isinstance(item, dict) else None
            if not isinstance(name, str):
                continue
            name = " ".join("".join(
                char for char in name if not unicodedata.category(char).startswith("C")
            ).split())
            if (
                name
                and not any(char in name for char in "/\\")
                and not re.match(r"^[A-Za-z]:", name)
                and self._session_token.casefold() not in name.casefold()
            ):
                titles.append(name[:_MAX_TITLE_LENGTH])
        return titles

    def _get_json(self, path, query):
        request = Request(
            f"{self._origin}{path}?{urlencode(query)}",
            headers={
                "Accept": "application/json",
                "Authorization": f'MediaBrowser Token="{self._session_token}"',
            },
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=_TIMEOUT_SECONDS) as response:
                if response.status == 200:
                    body = response.read(_MAX_BODY_BYTES + 1)
                    if len(body) <= _MAX_BODY_BYTES:
                        return json.loads(body)
        except HTTPError as error:
            error.close()
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            pass
        raise CatalogueError("Jellyfin catalogue request failed.")
