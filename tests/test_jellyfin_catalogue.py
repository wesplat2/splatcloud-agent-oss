import io
import json
import os
import unittest
from email.message import Message
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

from jellyfin_catalogue import CatalogueError, JellyfinCatalogue


ORIGIN = "https://catalogue.example.invalid"
ACCOUNT = "00000000-0000-4000-a000-000000000001"
TOKEN = "synthetic-session-token"


def reply(body, *, status=200, location=None):
    headers = Message()
    if location:
        headers["Location"] = location
    response = addinfourl(io.BytesIO(body), headers, ORIGIN, status)
    response.msg = "Synthetic response"
    return response


class JellyfinCatalogueTests(unittest.TestCase):
    def setUp(self):
        # Exercise the real opener and intercept traffic at its HTTPS handler.
        self.https = self.enterContext(patch.object(HTTPSHandler, "https_open", autospec=True))

    def catalogue(self, **overrides):
        return JellyfinCatalogue(**({
            "enabled": True,
            "origin": ORIGIN,
            "user_id": ACCOUNT,
            "session_token": TOKEN,
        } | overrides))

    def request_query(self, *, endpoint):
        request = self.https.call_args.args[1]
        url = urlsplit(request.full_url)
        self.assertEqual((url.scheme, url.netloc), ("https", "catalogue.example.invalid"))
        self.assertEqual(url.path, endpoint)
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.get_header("Authorization"), f'MediaBrowser Token="{TOKEN}"')
        self.assertNotIn(TOKEN, request.full_url)
        return parse_qs(url.query)

    def test_disabled_by_default(self):
        for action in (lambda: JellyfinCatalogue().search("film"), JellyfinCatalogue().recent):
            with self.assertRaisesRegex(CatalogueError, "^Jellyfin catalogue is disabled"):
                action()
        self.https.assert_not_called()

    def test_search_encodes_term_and_exposes_only_safe_titles(self):
        self.https.return_value = reply(json.dumps({"Items": [
            {"Name": "  Film\u202e   One  ", "Path": "/media/private", "AccessToken": TOKEN},
            {"Name": r"C:\private\film"},
            {"Name": f"token {TOKEN.upper()}"},
            {"Name": "Long " + "x" * 170},
            {"Name": "Beyond limit"},
        ], "TotalRecordCount": 500}).encode())
        self.assertEqual(self.catalogue().search(" film & userId=other/ ", limit=4), [
            "Film One", "Long " + "x" * 155,
        ])
        self.assertEqual(self.request_query(endpoint="/Items"), {
            "searchTerm": ["film & userId=other/"],
            "recursive": ["true"],
            "enableTotalRecordCount": ["false"],
            "userId": [ACCOUNT],
            "limit": ["4"],
            "enableImages": ["false"],
            "enableUserData": ["false"],
        })

    def test_recent_accepts_array_and_disables_grouping(self):
        self.https.return_value = reply(b'[{"Name":"New Film","Path":"/private"}]')
        self.assertEqual(self.catalogue().recent(), ["New Film"])
        self.assertEqual(self.request_query(endpoint="/Items/Latest"), {
            "groupItems": ["false"],
            "userId": [ACCOUNT],
            "limit": ["10"],
            "enableImages": ["false"],
            "enableUserData": ["false"],
        })

    def test_ignores_environment_proxies(self):
        with patch.dict(os.environ, {"https_proxy": "http://proxy.invalid:8080", "no_proxy": ""}):
            self.https.return_value = reply(b"[]")
            self.assertEqual(self.catalogue().recent(limit=20), [])
        self.assertFalse(self.https.call_args.args[1].has_proxy())
        self.assertEqual(self.request_query(endpoint="/Items/Latest")["limit"], ["20"])

    def test_rejects_invalid_input_before_transport(self):
        for origin in (
            "http://catalogue.example.invalid", f"{ORIGIN}/prefix", f"{ORIGIN}?x=1",
            "https://user:password@catalogue.example.invalid", f"{ORIGIN}:65536",
        ):
            with self.subTest(origin=origin), self.assertRaisesRegex(CatalogueError, "^Invalid"):
                self.catalogue(origin=origin)
        for overrides in ({"session_token": 'invalid"token'}, {"user_id": str(0)}):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(CatalogueError, "^Invalid"):
                self.catalogue(**overrides)
        client = self.catalogue()
        for limit in (True, 0, 21, "2"):
            with self.subTest(limit=limit), self.assertRaisesRegex(CatalogueError, "limit"):
                client.recent(limit=limit)
        for term in (" ", "x" * 121, "abc\r\n", TOKEN):
            with self.subTest(term=term), self.assertRaises(CatalogueError):
                client.search(term)
        self.https.assert_not_called()

    def test_never_follows_redirects(self):
        client = self.catalogue()
        for status in (301, 302, 303, 307, 308):
            for destination in (f"{ORIGIN}/other", "https://other.example.invalid/"):
                with self.subTest(status=status, destination=destination):
                    self.https.reset_mock()
                    self.https.return_value = reply(b"", status=status, location=destination)
                    with self.assertRaisesRegex(CatalogueError, "^Jellyfin catalogue request failed"):
                        client.recent()
                    self.https.assert_called_once()
                    self.request_query(endpoint="/Items/Latest")

    def test_rejects_bad_payloads_and_hides_transport_details(self):
        client = self.catalogue()
        for payload in (b'{', b'[' + b' ' * (256 * 1024) + b']', b'{"Items": []}'):
            self.https.return_value = reply(payload)
            with self.assertRaises(CatalogueError):
                client.recent()
        self.https.return_value = reply(b"[]")
        with self.assertRaisesRegex(CatalogueError, "^Invalid Jellyfin catalogue response"):
            client.search("film")
        for status in (401, 403):
            self.https.return_value = reply(f"/private {TOKEN}".encode(), status=status)
            with self.assertRaisesRegex(CatalogueError, "^Jellyfin catalogue request failed\\.$"):
                client.recent()
        self.https.side_effect = TimeoutError(f"{ORIGIN}/private {TOKEN}")
        with self.assertRaisesRegex(CatalogueError, "^Jellyfin catalogue request failed\\.$") as raised:
            client.recent()
        self.assertIsNone(raised.exception.__context__)
