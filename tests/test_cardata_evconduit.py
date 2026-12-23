#!/usr/bin/env python3
"""EVConduit export-file discovery and download, without a network.

    python3 tests/test_cardata_evconduit.py

The HTTP opener is injected, so the parsing, the candidate rules and the signed
URL download are exercised directly. The live API is tested separately on the
box; here the contract in docs/xpeng-data-api.md §11 is what is pinned.
"""
from __future__ import annotations

import email.message
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
import urllib.response

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


evc = _load("xpengtest.cardata_evconduit", PKG / "cardata_evconduit.py")

ITEM = {
    "id": "5f0c0000-0000-0000-0000-000000000001",
    "status": "ready",
    "origin": "api",
    "requested_at": "2026-10-01T03:00:00Z",
    "completed_at": "2026-10-01T03:01:12Z",
    "data_to": "2026-09-30T23:59:59Z",
    "updated_at": "2026-10-01T03:02:40Z",
    "filename": "xpeng-export-2026-10-01.zip",
    "file_bytes": 24117248,
    "file_available": True,
    "download_url": "https://example.test/download?expires=1&signature=x",
    "parse_error": None,
}


class FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, size: int | None = None):
        if size is None:
            data, self._body = self._body, b""
            return data
        data, self._body = self._body[:size], self._body[size:]
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, body: bytes):
        self.body = body
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        return FakeResponse(self.body)


class UrlTest(unittest.TestCase):
    def test_base_is_normalised(self):
        self.assertEqual(evc.normalize_base(None), evc.DEFAULT_BASE_URL)
        self.assertEqual(evc.normalize_base("https://x.test/"), "https://x.test")
        self.assertEqual(evc.normalize_base("x.test"), "https://x.test")

    def test_plain_http_is_only_for_a_local_host(self):
        for host in ("localhost", "127.0.0.1", "192.168.1.5:8000", "100.64.0.9",
                     "[fd00::5]:8000", "evconduit", "nas.local", "nas.lan"):
            with self.subTest(host=host):
                self.assertEqual(evc.normalize_base(f"http://{host}/"), f"http://{host}")
        for host in ("backend.evconduit.com", "8.8.8.8", "[2001:4860:4860::8888]",
                     "[::ffff:8.8.8.8]", "local.example.com", "[broken"):
            with self.subTest(host=host), self.assertRaises(evc.EvconduitError):
                evc.normalize_base(f"http://{host}")

    def test_url_carries_the_window_and_cursor(self):
        url = evc.export_files_url(
            "https://x.test/", updated_since="2026-10-01T00:00:00Z", cursor="abc"
        )
        self.assertIn("/api/v1/xpeng/export-files?", url)
        self.assertIn("updated_since=2026-10-01T00%3A00%3A00Z", url)
        self.assertIn("cursor=abc", url)

    def test_a_page_request_carries_the_base_window_cursor_and_limit(self):
        opener = FakeOpener(b'{"data": []}')
        evc.fetch_page(
            "https://x.test/", "key", updated_since="2026-10-01T00:00:00Z",
            cursor="abc", opener=opener,
        )
        url = urllib.parse.urlsplit(opener.requests[0].full_url)
        self.assertEqual(
            (url.scheme, url.netloc, url.path),
            ("https", "x.test", "/api/v1/xpeng/export-files"),
        )
        self.assertEqual(
            urllib.parse.parse_qs(url.query),
            {"limit": ["100"], "updated_since": ["2026-10-01T00:00:00Z"], "cursor": ["abc"]},
        )

    def test_the_callers_user_agent_is_sent(self):
        agent = "HomeAssistant/2030.1.0"
        opener = FakeOpener(b'{"data": []}')
        evc.fetch_page("https://x.test", "key", opener=opener, user_agent=agent)
        with tempfile.TemporaryDirectory() as tmp:
            evc.download(
                "https://x.test/file", f"{tmp}/x.zip", opener=opener, user_agent=agent
            )
        self.assertEqual(
            [request.get_header("User-agent") for request in opener.requests],
            [agent, agent],
        )


class ParseTest(unittest.TestCase):
    def test_a_page_parses_into_items(self):
        opener = FakeOpener(json.dumps({
            "data": [ITEM],
            "pagination": {"has_more": True, "next_cursor": "next"},
        }).encode())
        items, has_more, cursor = evc.fetch_page(
            "https://x.test", "key", opener=opener
        )
        self.assertEqual(len(items), 1)
        self.assertTrue(has_more)
        self.assertEqual(cursor, "next")
        self.assertTrue(items[0].downloadable)
        self.assertEqual(items[0].window_end, "2026-09-30T23:59:59Z")
        self.assertEqual(evc.data_to_epoch(items[0]), 1790812799)
        self.assertIn("Bearer key", opener.requests[0].get_header("Authorization"))
        self.assertEqual(
            opener.requests[0].get_header("User-agent"), evc.DEFAULT_USER_AGENT
        )

    def test_an_expired_row_is_not_downloadable(self):
        row = dict(ITEM, status="expired", file_available=False, download_url=None)
        item = evc.ExportFile.from_item(row)
        self.assertFalse(item.downloadable)
        self.assertEqual(evc.choose([item]), [])

    def test_a_missing_download_url_is_not_downloadable(self):
        item = evc.ExportFile.from_item(dict(ITEM, download_url=None))
        self.assertFalse(item.downloadable)

    def test_a_row_whose_file_is_gone_is_not_downloadable(self):
        for availability in (False, None):
            with self.subTest(file_available=availability):
                item = evc.ExportFile.from_item(dict(ITEM, file_available=availability))
                self.assertFalse(item.downloadable)

    def test_an_id_that_is_unsafe_in_a_file_name_is_dropped(self):
        for unsafe in ("../x", "/../../escaped", "a\x00b", "x" * 65):
            with self.subTest(id=unsafe):
                self.assertIsNone(evc.ExportFile.from_item(dict(ITEM, id=unsafe)))
        self.assertEqual(evc.ExportFile.from_item(ITEM).id, ITEM["id"])

    def test_http_401_becomes_a_readable_error(self):
        def opener(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized", {},
                io.BytesIO(b'{"detail": "Invalid API key"}'),
            )

        with self.assertRaises(evc.EvconduitError) as caught:
            evc.fetch_page("https://x.test", "bad", opener=opener)
        self.assertEqual(caught.exception.status, 401)
        self.assertIn("Invalid API key", str(caught.exception))

    def test_a_non_json_body_is_an_error(self):
        opener = FakeOpener(b"<html>cloudflare</html>")
        with self.assertRaises(evc.EvconduitError):
            evc.fetch_page("https://x.test", "key", opener=opener)

    def test_the_key_is_not_sent_to_a_redirect_target(self):
        requests = []

        class Server(urllib.request.BaseHandler):
            handler_order = 100  # before the real HTTPS handler

            def https_open(self, request):
                requests.append((request.host, dict(request.header_items())))
                headers = email.message.Message()
                if request.host == "x.test":
                    headers["Location"] = "https://other.test/export-files"
                    response = urllib.response.addinfourl(
                        io.BytesIO(b""), headers, request.full_url, 302
                    )
                else:
                    response = urllib.response.addinfourl(
                        io.BytesIO(b'{"data": []}'), headers, request.full_url, 200
                    )
                response.msg = "OK"
                return response

        opener = urllib.request.build_opener(Server)
        evc.fetch_page("https://x.test", "key", opener=opener.open)
        self.assertEqual([host for host, _ in requests], ["x.test", "other.test"])
        self.assertEqual(requests[0][1].get("Authorization"), "Bearer key")
        self.assertNotIn("Authorization", requests[1][1])


class WatermarkTest(unittest.TestCase):
    def test_watermark_is_the_newest_update_minus_overlap(self):
        older = evc.ExportFile.from_item(dict(ITEM, updated_at="2026-10-01T03:00:00Z"))
        newer = evc.ExportFile.from_item(dict(ITEM, updated_at="2026-10-01T03:10:00Z"))
        self.assertEqual(
            evc.watermark_after([older, newer]), "2026-10-01T03:05:00Z"
        )

    def test_no_timestamps_means_no_new_watermark(self):
        self.assertIsNone(evc.watermark_after([]))


    def test_a_stamp_that_cannot_be_converted_gives_no_watermark(self):
        item = evc.ExportFile.from_item(
            dict(ITEM, updated_at="9999-12-31T23:59:59-14:00")
        )
        self.assertIsNone(evc.watermark_after([item]))


class DownloadTest(unittest.TestCase):
    def test_download_streams_to_disk(self):
        payload = b"PK\x03\x04" + b"x" * 5000
        opener = FakeOpener(payload)
        with tempfile.TemporaryDirectory() as tmp:
            target = f"{tmp}/nested/export.zip"
            written = evc.download(
                "https://example.test/file", target, opener=opener
            )
            self.assertEqual(written, len(payload))
            self.assertEqual(pathlib.Path(target).read_bytes(), payload)

    def test_a_download_over_several_reads_is_written_whole(self):
        payload = bytes(range(256)) * 3000  # 768 000 bytes
        with tempfile.TemporaryDirectory() as tmp:
            target = f"{tmp}/export.zip"
            written = evc.download(
                "https://example.test/file", target, opener=FakeOpener(payload)
            )
            self.assertEqual(written, len(payload))
            self.assertEqual(pathlib.Path(target).read_bytes(), payload)

    def test_a_download_over_the_size_limit_is_refused(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            evc, "MAX_DOWNLOAD_BYTES", 300_000
        ):
            with self.assertRaises(evc.EvconduitError):
                evc.download(
                    "https://example.test/file", f"{tmp}/export.zip",
                    opener=FakeOpener(b"x" * 600_000),
                )

    def test_an_empty_download_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(evc.EvconduitError):
                evc.download(
                    "https://example.test/file", f"{tmp}/export.zip",
                    opener=FakeOpener(b""),
                )

    def test_a_url_urllib_cannot_use_is_an_error_not_a_crash(self):
        for url in ("http://[::1/x", f"https://{'a' * 70}.test/x"):
            with self.subTest(url=url), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(evc.EvconduitError):
                    evc.download(url, f"{tmp}/export.zip")

    def test_download_refuses_a_non_http_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(evc.EvconduitError):
                evc.download("file:///etc/passwd", f"{tmp}/x.zip")


if __name__ == "__main__":
    unittest.main(verbosity=2)
