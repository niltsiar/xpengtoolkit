#!/usr/bin/env python3
"""The EVConduit auto-pull into XPENG Data, against a fake EVConduit.

    python3 tests/test_cardata_evconduit_pull.py

``urllib.request.urlopen`` is replaced by an in-process server that filters the
listing by ``updated_since``, pages it by cursor and serves each signed URL, so
the listing, the download, the coverage skip and the import all run for real.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_cardata_import as base  # noqa: E402

importer = base.importer
store = base.store
VIN = base.VIN
ZIP = base.export_zip()


def row(export_id, *, updated="2026-12-10T10:00:00Z", data_to="2026-12-09T23:59:59Z", **extra):
    return {
        "id": export_id, "status": "ready", "updated_at": updated,
        "data_to": data_to, "requested_at": data_to, "file_available": True,
        "download_url": f"https://files.test/dl/{export_id}?signature=x", **extra,
    }


class _Response(io.BytesIO):
    """A body that raises *error* once it has been read to the end."""

    def __init__(self, body, error=None):
        super().__init__(body)
        self.error = error

    def read(self, size=-1):
        data = super().read(size)
        if not data and self.error is not None:
            raise self.error
        return data


class FakeEvconduit:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.page_size = 100
        #: Listing call index -> exception raised while its body is read.
        self.broken_listings = {}
        #: Export id -> the body served instead of the export ZIP.
        self.bodies = {}
        #: Export id -> (bytes sent, exception raised after them).
        self.broken_downloads = {}
        self.listings = []
        self.downloads = []

    def __call__(self, request, timeout=None):
        url = urllib.parse.urlsplit(request.full_url)
        if url.path == "/api/v1/xpeng/export-files":
            return self._listing(dict(urllib.parse.parse_qsl(url.query)))
        export_id = url.path.rsplit("/", 1)[1]
        self.downloads.append(export_id)
        if export_id in self.broken_downloads:
            return _Response(*self.broken_downloads[export_id])
        return _Response(self.bodies.get(export_id, ZIP))

    def _listing(self, query):
        call = len(self.listings)
        self.listings.append(query)
        if call in self.broken_listings:
            return _Response(b"", self.broken_listings[call])
        since = query.get("updated_since") or ""
        rows = sorted(
            (item for item in self.rows if item["updated_at"] >= since),
            key=lambda item: item["updated_at"],
        )
        start = int(query.get("cursor") or 0)
        end = start + self.page_size
        more = end < len(rows)
        return _Response(json.dumps({
            "data": rows[start:end],
            "pagination": {"has_more": more, "next_cursor": str(end) if more else None},
        }).encode())


class PullTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.directory = os.path.join(tmp.name, "incoming")
        os.makedirs(self.directory)
        self.store_path = os.path.join(tmp.name, "cardata.db")
        self.server = FakeEvconduit()
        patcher = mock.patch.object(urllib.request, "urlopen", self.server)
        patcher.start()
        self.addCleanup(patcher.stop)

    def runner(self, **options):
        args = dict(
            store_path=self.store_path, vin=VIN, directory=self.directory,
            tz=timezone.utc, evconduit_enabled=True, evconduit_key="evc_test",
        )
        args.update(options)
        return importer.CardataImporter(**args)

    def meta(self, key):
        with store.opened(self.store_path) as conn:
            return store.get_meta(conn, key)

    def files(self):
        """Every file left under the import folder, relative to it."""
        return sorted(
            os.path.relpath(os.path.join(folder, name), self.directory)
            for folder, _, names in os.walk(self.directory)
            for name in names
        )

    def wait_for(self, condition, seconds=10):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not condition():
            time.sleep(0.2)
        return condition()

    def archive_days(self, last, days):
        """One archive row a day for *days* days, the newest at *last*."""
        with store.opened(self.store_path) as conn:
            for offset in range(days):
                store.insert_export_samples(
                    conn, [(VIN, last - offset * 86400, "power", "{}")]
                )

    def live_sample(self, ts):
        with store.opened(self.store_path) as conn:
            store.insert_samples(conn, [{"vin": VIN, "ts": ts}])


def epoch(text):
    return int(datetime.fromisoformat(text).timestamp())


class PullFlowTest(PullTest):
    def test_a_first_pull_imports_and_stores_the_watermark_and_the_id(self):
        self.server.rows = [row("a", updated="2026-12-10T10:00:00Z")]
        result = self.runner().pull_evconduit()
        self.assertEqual((result["downloaded"], result["error"]), (1, None))
        since = datetime.fromisoformat(self.server.listings[0]["updated_since"])
        self.assertAlmostEqual(
            (datetime.now(timezone.utc) - since).total_seconds() / 86400, 120, delta=1
        )
        self.assertEqual(self.meta("evconduit_watermark"), "2026-12-10T09:55:00Z")
        self.assertEqual(json.loads(self.meta("evconduit_seen")), ["a"])

    def test_a_seen_export_is_not_fetched_again(self):
        self.server.rows = [row("a", updated="2026-12-10T10:00:00Z")]
        runner = self.runner()
        runner.pull_evconduit()
        result = runner.pull_evconduit()
        self.assertEqual(self.server.listings[1]["updated_since"], "2026-12-10T09:55:00Z")
        self.assertEqual(self.server.downloads, ["a"])
        self.assertEqual((result["checked"], result["skipped"]), (1, 1))

    def test_nothing_is_listed_when_disabled_or_without_a_key(self):
        for options in (
            {"evconduit_enabled": False}, {"evconduit_key": None},
            {"evconduit_key": "   "},
        ):
            with self.subTest(**options):
                self.assertIsNone(self.runner(**options).pull_evconduit())
        self.assertEqual(self.server.listings, [])

    def test_the_worker_pulls_at_start_and_then_every_six_hours(self):
        runner = self.runner()
        pulls = []
        runner.pull_evconduit = lambda: pulls.append(clock[0])
        clock = [1_000_000.0]
        with mock.patch.object(importer.time, "time", lambda: clock[0]):
            runner.start()
            try:
                self.assertTrue(self.wait_for(lambda: len(pulls) == 1))
                clock[0] += 21600 - 10
                runner.request_scan()
                time.sleep(0.5)
                self.assertEqual(len(pulls), 1)
                clock[0] += 20
                runner.request_scan()
                self.assertTrue(self.wait_for(lambda: len(pulls) == 2))
            finally:
                runner.stop()


class NetworkErrorTest(PullTest):
    def test_a_dropped_connection_while_listing_is_reported(self):
        self.server.rows = [row("a")]
        self.server.broken_listings[0] = http.client.RemoteDisconnected(
            "Remote end closed connection without response"
        )
        result = self.runner().pull_evconduit()
        self.assertIn("RemoteDisconnected", result["error"])
        self.assertEqual(self.server.downloads, [])

    def test_a_read_error_mid_download_is_reported_and_leaves_no_part_file(self):
        self.server.rows = [row("a")]
        runner = self.runner()
        for error in (TimeoutError("read timed out"), http.client.IncompleteRead(b"")):
            with self.subTest(error=type(error).__name__):
                self.server.broken_downloads["a"] = (ZIP[:1000], error)
                result = runner.pull_evconduit()
                self.assertIn(type(error).__name__, result["error"])
                self.assertEqual(result["downloaded"], 0)
                self.assertEqual(self.files(), [])

    def test_a_failed_pull_does_not_stop_the_folder_watcher(self):
        runner = self.runner()

        def pull():
            raise ValueError("bad row")

        runner.pull_evconduit = pull
        runner.start()
        self.addCleanup(runner.stop)
        with open(os.path.join(self.root, "export.zip"), "wb") as handle:
            handle.write(ZIP)
        shutil.copy(os.path.join(self.root, "export.zip"), self.directory)
        runner.request_scan()
        imported = os.path.join(self.directory, "imported", "export.zip")
        self.assertTrue(self.wait_for(lambda: os.path.isfile(imported)))
        self.assertEqual(
            runner.stats["evconduit"]["last"]["error"], "ValueError: bad row"
        )


class SkipTest(PullTest):
    """An export is fetched only when it can add archive rows to the store."""

    def seen(self):
        return json.loads(self.meta("evconduit_seen"))

    def test_an_export_whose_last_day_is_archived_is_skipped_east_of_utc(self):
        # 23:59:59Z on 12-09 is already 12-10 in Madrid.
        self.archive_days(epoch("2026-12-09T12:00:00+00:00"), 26)
        self.server.rows = [row("a", data_to="2026-12-09T23:59:59Z")]
        self.runner(tz=ZoneInfo("Europe/Madrid")).pull_evconduit()
        self.assertEqual(self.server.downloads, [])
        self.assertEqual(self.seen(), ["a"])

    def test_a_mostly_archived_export_is_fetched_when_its_last_day_is_missing(self):
        self.archive_days(epoch("2026-12-09T12:00:00+00:00"), 26)
        self.server.rows = [row("a", data_to="2026-12-10T23:59:59Z")]
        self.runner().pull_evconduit()
        self.assertEqual(self.server.downloads, ["a"])

    def test_an_export_from_after_live_recording_began_is_skipped(self):
        # Live drives win, so the import would cut every row of this window.
        self.live_sample(epoch("2026-11-01T00:00:00+00:00"))
        self.server.rows = [row("a", data_to="2026-12-09T23:59:59Z")]
        self.runner().pull_evconduit()
        self.assertEqual(self.server.downloads, [])
        self.assertEqual(self.seen(), ["a"])

    def test_an_export_is_fetched_while_a_live_charge_waits_for_its_measurement(self):
        self.live_sample(epoch("2026-11-01T00:00:00+00:00"))
        started = epoch("2026-12-08T01:00:00+00:00")
        with store.opened(self.store_path) as conn:
            conn.execute(
                "INSERT INTO charges(id, vin, started_at, ended_at) VALUES('c', ?, ?, ?)",
                (VIN, started, started + 7200),
            )
        self.server.rows = [row("a", data_to="2026-12-09T23:59:59Z")]
        self.runner().pull_evconduit()
        self.assertEqual(self.server.downloads, ["a"])

    def test_an_export_across_live_start_is_skipped_when_the_archive_reaches_it(self):
        self.live_sample(epoch("2026-12-05T12:00:00+00:00"))
        self.archive_days(epoch("2026-12-05T06:00:00+00:00"), 26)
        self.server.rows = [row("a", data_to="2026-12-09T23:59:59Z")]
        self.runner().pull_evconduit()
        self.assertEqual(self.server.downloads, [])
        self.assertEqual(self.seen(), ["a"])

    def test_a_body_that_is_not_a_zip_is_an_error_and_is_fetched_again(self):
        self.server.rows = [row("a")]
        self.server.bodies["a"] = b"<html>expired signature</html>"
        runner = self.runner()
        result = runner.pull_evconduit()
        self.assertEqual(result["downloaded"], 0)
        self.assertTrue(result["error"])
        self.assertEqual(self.files(), [])
        runner.pull_evconduit()
        self.assertEqual(self.server.downloads, ["a", "a"])

    def test_an_export_whose_import_fails_is_not_taken_and_is_pulled_again(self):
        self.server.rows = [row("a", updated="2026-12-10T10:00:00Z")]
        runner = self.runner()
        with mock.patch.object(
            importer, "import_zip", side_effect=sqlite3.OperationalError("database is locked")
        ):
            result = runner.pull_evconduit()
        self.assertIn("database is locked", result["error"])
        self.assertEqual(result["downloaded"], 0)
        self.assertEqual(self.meta("evconduit_watermark"), "2026-12-10T09:55:00Z")
        self.assertEqual(json.loads(self.meta("evconduit_seen")), [])
        result = runner.pull_evconduit()
        self.assertEqual(self.server.downloads, ["a", "a"])
        self.assertEqual(result["downloaded"], 1)
        self.assertIsNone(result["error"])

    def test_an_unreadable_export_is_fetched_twice_and_kept_once(self):
        broken = io.BytesIO()
        with zipfile.ZipFile(broken, "w") as archive:
            archive.writestr("export_driving_power_energy_di.csv", b"timer,vin\n1,DAMAGED\n")
        damaged = broken.getvalue().replace(b"DAMAGED", b"damaged")
        with mock.patch.object(base, "VIN", "L1NNSGHA0SB111111"):
            two_other_cars = base.export_zip("L1NNSGHA0SB000000")
        for name, body in (("damaged", damaged), ("cars", two_other_cars)):
            with self.subTest(name):
                self.server.rows = [row(name, updated="2026-12-10T10:00:00Z")]
                self.server.bodies[name] = body
                self.server.downloads.clear()
                self.runner().pull_evconduit()
                result = self.runner().pull_evconduit()
                self.assertIn(f"Export {name} could not be read twice", result["error"])
                last = self.runner().pull_evconduit()
                self.assertEqual(self.server.downloads, [name] * 2)
                self.assertEqual((last["skipped"], last["error"]), (1, None))
        self.assertEqual(
            self.files(), ["failed/evconduit-cars.zip", "failed/evconduit-damaged.zip"]
        )

    def test_a_public_http_address_is_reported_and_gets_no_request(self):
        runner = self.runner(evconduit_url="http://backend.evconduit.com")
        self.assertIn("https://", runner.pull_evconduit()["error"])
        self.assertEqual(self.server.listings, [])
        self.assertIn("https://", runner.stats["evconduit"]["last"]["error"])

    def test_a_pulled_export_is_removed_after_it_is_imported(self):
        self.server.rows = [row("a")]
        result = self.runner().pull_evconduit()
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(self.files(), [])
        with store.opened(self.store_path) as conn:
            self.assertEqual(len(store.trips_between(conn, VIN, 0, 2**40)), 1)


class WatermarkTest(PullTest):
    """The next listing must still hold every export not taken yet."""

    def set_meta(self, key, value):
        with store.opened(self.store_path) as conn:
            store.set_meta(conn, key, value)

    def test_an_older_export_that_failed_is_fetched_again(self):
        self.server.rows = [
            row("a", updated="2026-12-10T03:00:00Z"),
            row("b", updated="2026-12-10T08:55:00Z"),
        ]
        self.server.broken_downloads["a"] = (b"", TimeoutError("read timed out"))
        runner = self.runner()
        runner.pull_evconduit()
        self.assertEqual(self.meta("evconduit_watermark"), "2026-12-10T02:55:00Z")
        del self.server.broken_downloads["a"]
        runner.pull_evconduit()
        self.assertEqual(self.server.downloads, ["a", "b", "a"])

    def test_a_listing_that_ends_early_keeps_the_watermark(self):
        self.set_meta("evconduit_watermark", "2026-12-01T00:00:00Z")
        self.server.rows = [
            row("a", updated="2026-12-10T10:00:00Z"),
            row("b", updated="2026-12-10T11:00:00Z"),
        ]
        self.server.page_size = 1
        self.server.broken_listings[1] = urllib.error.HTTPError(
            "https://backend.test", 500, "Server Error", {}, io.BytesIO(b"{}")
        )
        result = self.runner().pull_evconduit()
        self.assertEqual(result["error"], "HTTP 500")
        self.assertEqual(self.meta("evconduit_watermark"), "2026-12-01T00:00:00Z")

    def test_the_seen_list_keeps_the_newest_ids(self):
        older = [f"z{n:03d}" for n in range(500)]
        self.set_meta("evconduit_seen", json.dumps(older))
        self.server.rows = [row("a")]
        self.runner().pull_evconduit()
        self.assertEqual(
            json.loads(self.meta("evconduit_seen")), older[1:] + ["a"]
        )


class WorkerTest(PullTest):
    """The importer thread is the one place that pulls, parses and writes."""

    def test_pull_now_asked_twice_during_a_pull_runs_once_on_the_worker(self):
        runner = self.runner()
        release = threading.Event()
        pulls = []

        def pull():
            pulls.append(threading.current_thread().name)
            release.wait(10)

        runner.pull_evconduit = pull
        runner.start()
        self.addCleanup(runner.stop)
        self.assertTrue(self.wait_for(lambda: len(pulls) == 1))
        runner.request_pull()
        runner.request_pull()
        release.set()
        self.assertTrue(self.wait_for(lambda: len(pulls) == 2))
        time.sleep(0.5)
        runner.stop()
        self.assertEqual(pulls, [f"xpeng-cardata-import-{VIN}"] * 2)

    def test_stop_during_a_pull_stops_before_the_next_export(self):
        self.server.rows = [
            row("a", updated="2026-12-10T10:00:00Z"),
            row("b", updated="2026-12-10T11:00:00Z"),
            row("c", updated="2026-12-10T12:00:00Z"),
        ]
        runner = self.runner()
        server = self.server

        def stop_after_the_first_download(request, timeout=None):
            response = server(request, timeout)
            if server.downloads:
                runner.stop()
            return response

        with mock.patch.object(urllib.request, "urlopen", stop_after_the_first_download):
            runner.pull_evconduit()
        self.assertEqual(self.server.downloads, ["a"])
        self.assertEqual(json.loads(self.meta("evconduit_seen")), ["a"])


class LeftoverTest(PullTest):
    def test_start_removes_stale_pull_part_files_and_keeps_a_live_one(self):
        stale = os.path.join(self.directory, ".evconduit-old.part")
        live = os.path.join(self.directory, ".evconduit-new.part")
        for path in (stale, live):
            with open(path, "wb") as handle:
                handle.write(b"PK")
        old = time.time() - 2 * importer.PARTIAL_FILE_GRACE_SECONDS
        os.utime(stale, (old, old))
        runner = self.runner(evconduit_enabled=False)
        runner.start()
        runner.stop()
        self.assertEqual(self.files(), [".evconduit-new.part"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
