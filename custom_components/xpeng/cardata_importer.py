"""Backfill trips and charges from an XPENG Data Act export.

The panel records from the moment it is enabled; a Data Act ZIP is the only way
to see the month before that. The owner requests it at `xpeng.com/data-act` (a
web form, not the app API), downloads the ZIP, and this module turns it into the
same rows the recorder writes.

Two rules shape everything:

* **Live drives win.** Every export trip and archive row whose end is after the
  oldest local sample is skipped, so a backfill only fills the gap before
  recording began and can never duplicate or overwrite a drive the car actually
  reported to us. Charges are the other way round: a measured charge replaces
  the live estimate it covers.
* **The file is read twice, not held twice.** The parser streams one zip member
  at a time; the 23 MB archive is opened for trips and again for charges rather
  than loaded into memory beside the integration.

The parsing itself is the vendored EVConduit pipeline in `cardata_export/`:
every threshold there was measured against a real month and is not re-derived
here. The export has no GPS, so backfilled trips carry no track; live trips
keep theirs.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from itertools import chain
from typing import IO, Any

from . import (
    cardata_analytics,
    cardata_derive,
    cardata_evconduit,
    cardata_gps,
    cardata_store,
)
from .cardata_export import (
    STATUS_MARKER,
    ArchiveStage,
    parse_archive,
    parse_sessions,
)
from .cardata_export.isotime import parse_iso

_LOGGER = logging.getLogger(__name__)

#: Seconds between folder scans. A monthly ZIP does not need a busy watcher.
SCAN_INTERVAL_SECONDS = 900

#: How often to ask EVConduit's data API for new export files. Exports are T-1,
#: so a few hours is responsive without spending the per-key rate limit.
EVCONDUIT_INTERVAL_SECONDS = 6 * 3600

#: How often a folder that could not be used is tried again.
DIRECTORY_RETRY_SECONDS = 60

#: Meta keys in the store.
_WATERMARK_KEY = "evconduit_watermark"
_SEEN_KEY = "evconduit_seen"
#: Ids of exports that could not be read once. The second time is the last.
_UNREADABLE_KEY = "evconduit_unreadable"

#: Two export sessions that start within this of each other are the same event
#: seen in two overlapping rolling-window exports.
DUPLICATE_WINDOW_SECONDS = 120

#: A charge below this is a plug-in blip, not a session. The same floor the live
#: pipeline uses; on the measured November ZIP it drops 11 of 54 "sessions".
MIN_IMPORT_CHARGE_KWH = 0.3

#: A hard cap on an uploaded file. The measured archive is ~23 MB; this leaves
#: room for several months without letting a stray upload fill the disk.
MAX_UPLOAD_BYTES = 250 * 1024 * 1024

#: A cap on the unpacked size of one ZIP. A measured month is up to 624 MB of
#: CSV, so this is about five years of one car.
MAX_UNPACKED_BYTES = 40 * 1024**3

STATUS_IDLE = "idle"
STATUS_PARSING = "parsing"

#: Files younger than this that are not a readable zip are assumed to still be
#: arriving (a Drive/sync copy) and are left for the next scan, not failed.
PARTIAL_FILE_GRACE_SECONDS = 900

_DATE_IN_NAME = re.compile(r"(\d{4})-(\d{2})(?:-(\d{2}))?")


def export_date(filename: str, tz: timezone) -> date | None:
    """The export's date from its filename, or None when it has none.

    XPENG names downloads `YYYY-MM-DD-HHMM-<id>.zip`; a monthly archive can be
    `YYYY-MM.zip`. The date is the window's **end**, which is all the coverage
    check needs.
    """
    match = _DATE_IN_NAME.search(os.path.basename(filename))
    if match is None:
        return None
    year, month, day = match.groups()
    try:
        if day is None:
            # A month-only name covers through the end of that month.
            first_next = date(int(year) + (int(month) == 12), 1 if month == "12" else int(month) + 1, 1)
            return first_next - timedelta(days=1)
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


# ── mapping ─────────────────────────────────────────────────


def _epoch(value: str | None) -> int | None:
    stamp = parse_iso(value)
    return int(stamp.timestamp()) if stamp is not None else None


def trip_row(trip, vin: str) -> dict[str, Any] | None:
    """One exported trip in the shape the store writes."""
    started = _epoch(trip.started_at)
    ended = _epoch(trip.ended_at)
    if started is None or ended is None or ended <= started:
        return None
    return {
        "id": f"export:trip:{vin}:{started}",
        "vin": vin,
        "started_at": started,
        "ended_at": ended,
        "distance_km": round(float(trip.distance_km or 0.0), 3),
        "duration_s": int(trip.duration_seconds or 0),
        "moving_s": int(trip.moving_seconds or 0),
        "energy_kwh": round(float(trip.energy_kwh or 0.0), 3),
        "soc_start": trip.soc_start,
        "soc_end": trip.soc_end,
        "odometer_start": trip.odometer_start,
        "odometer_end": trip.odometer_end,
        "max_speed_kmh": trip.max_speed_kmh,
        "avg_speed_kmh": trip.mean_moving_speed_kmh,
        "start_lat": None,
        "start_lon": None,
        "end_lat": None,
        "end_lon": None,
        # The export has no track of its own; live trips are the ones with GPS.
        "points": 0,
        "regen_kwh": trip.regen_kwh,
        "pack_temp_min": trip.pack_temp_min,
        "pack_temp_max": trip.pack_temp_max,
        "pack_temp_mean": trip.pack_temp_mean,
        "energy_coverage": round(trip.energy_coverage, 4),
        "max_long_accel": trip.max_long_accel,
        "min_long_accel": trip.min_long_accel,
        "max_lateral_accel": trip.max_lateral_accel,
        "max_steer_angle": trip.max_steer_angle,
    }


def charge_row(charge, vin: str) -> dict[str, Any] | None:
    """One exported charge in the shape the store writes.

    ``energy_dc_kwh`` is the energy that reached the cells, which is what the
    live recorder's state-of-charge estimate also describes. ``energy_input_kwh``
    (what the charger drew) is deliberately not used here: mixing the two would
    put a consistent ~8% step in the history at the join.
    """
    started = _epoch(charge.started_at)
    ended = _epoch(charge.ended_at)
    if started is None or ended is None or ended <= started:
        return None
    return {
        "id": f"export:charge:{vin}:{started}",
        "vin": vin,
        "started_at": started,
        "ended_at": ended,
        "energy_kwh": round(float(charge.energy_dc_kwh or 0.0), 3),
        "soc_start": charge.soc_start,
        "soc_end": charge.soc_end,
        "range_start_km": charge.range_start_km,
        "range_end_km": charge.range_end_km,
        "peak_power_kw": charge.peak_power_kw,
        "avg_power_kw": charge.mean_power_kw,
        "duration_s": int(charge.duration_seconds or 0),
        "is_dc": 1 if charge.is_dc_fast else 0,
        "odometer_km": None,
        "cost": None,
        "currency": None,
        "start_lat": None,
        "start_lon": None,
        # The export measures the charge; only a live charge without power is
        # an estimate.
        "estimated": 0,
        "energy_input_kwh": round(float(charge.energy_input_kwh or 0.0), 3),
        "pack_volt_start": charge.pack_volt_start,
        "pack_volt_end": charge.pack_volt_end,
        "pack_volt_min": charge.pack_volt_min,
        "pack_volt_max": charge.pack_volt_max,
        "pack_volt_mean": charge.pack_volt_mean,
        "pack_temp_min": charge.pack_temp_min,
        "pack_temp_max": charge.pack_temp_max,
        "coverage": round(charge.coverage, 4),
        "implied_pack_kwh": (
            round(charge.implied_pack_kwh, 1)
            if charge.implied_pack_kwh is not None else None
        ),
    }


def charge_curve(charge, row: dict[str, Any]) -> list[dict[str, Any]]:
    """The stored taper, from the export's columnar curve."""
    curve = getattr(charge, "curve", None)
    if not isinstance(curve, dict):
        return []
    seconds = curve.get("t") or []
    power = curve.get("input_kw") or []
    soc = curve.get("soc") or []
    points: list[dict[str, Any]] = []
    for index, offset in enumerate(seconds):
        try:
            ts = int(row["started_at"]) + int(offset)
        except (TypeError, ValueError):
            continue
        points.append({
            "ts": ts,
            "power_kw": power[index] if index < len(power) else None,
            "soc": soc[index] if index < len(soc) else None,
        })
    return points


def _before_live(row: dict[str, Any], live_since: int | None) -> bool:
    """Whether an export row predates local recording.

    Equal end/live-since is allowed: a drive that ended exactly when the first
    sample was taken has no overlap in practice.
    """
    if live_since is None:
        return True
    return int(row["ended_at"]) <= int(live_since)


def _remove_near(
    conn, vin: str, started_at: int, tolerance: int = DUPLICATE_WINDOW_SECONDS
) -> None:
    """Drop an export trip that describes the same drive within *tolerance*."""
    conn.execute(
        "DELETE FROM trips WHERE vin = ? AND origin = 'export' "
        "AND ABS(started_at - ?) <= ?",
        (vin, int(started_at), int(tolerance)),
    )


def _rebuild_daily(
    conn, vin: str, tz: timezone, first_epoch: int, last_epoch: int
) -> None:
    first_day = cardata_derive.local_day(first_epoch, tz)
    last_day = cardata_derive.local_day(last_epoch, tz)
    start, end = cardata_analytics.epoch_bounds(first_day, last_day, tz)
    trips = cardata_store.trips_between(conn, vin, start, end)
    charges = cardata_store.charges_between(conn, vin, start, end)
    rows = cardata_derive.daily_rows(trips, charges, vin=vin, tz=tz)
    cardata_store.replace_daily(conn, vin, first_day, last_day, rows)


def import_zip(
    path: str,
    *,
    store_path: str,
    vin: str,
    tz: timezone,
    live_since: int | None = None,
) -> dict[str, Any]:
    """Import one ZIP. Blocking; the runner calls it on its own thread."""
    folder = os.path.dirname(os.path.abspath(store_path))
    os.makedirs(folder, exist_ok=True)
    with tempfile.TemporaryFile("w+", encoding="utf-8", dir=folder) as waiting:
        return _import_zip(
            path, waiting, store_path=store_path, vin=vin, tz=tz, live_since=live_since
        )


def _import_zip(
    path: str,
    waiting: IO[str],
    *,
    store_path: str,
    vin: str,
    tz: timezone,
    live_since: int | None,
) -> dict[str, Any]:
    started = time.time()
    filename = os.path.basename(path)
    digest = _digest(path)
    result: dict[str, Any] = {
        "filename": filename, "digest": digest, "trips": 0, "charges": 0,
        "skipped": 0, "archive": 0, "seconds": 0.0, "error": None,
    }
    try:
        with cardata_store.opened(store_path) as conn:
            if cardata_store.import_seen(conn, digest):
                result["seconds"] = round(time.time() - started, 2)
                result["duplicate_of"] = filename
                return result
            if live_since is None:
                live_since = cardata_store.oldest_sample(conn, vin)
        _check_unpacked_size(path)
        stage = ArchiveStage(waiting, live_since)
        trips, charges, own = parse_sessions(path, vin, stage)
    except Exception as err:  # noqa: BLE001 - a bad file is a recorded failure
        result["error"] = f"{type(err).__name__}: {err}"
        result["error_type"] = type(err).__name__
        result["unreadable"] = _is_unreadable(err)
        result["seconds"] = round(time.time() - started, 2)
        with cardata_store.opened(store_path) as conn:
            cardata_store.record_import(
                conn, filename=filename, imported_at=int(time.time()),
                trips=0, charges=0, skipped=0, archive=0,
                seconds=result["seconds"], error=result["error"], digest=digest,
            )
        return result

    with cardata_store.opened(store_path) as conn:
        trip_rows: list[dict[str, Any]] = []
        skipped = 0
        for trip in trips:
            row = trip_row(trip, vin)
            if row is None:
                skipped += 1
            elif not _before_live(row, live_since):
                skipped += 1
            else:
                _remove_near(conn, vin, row["started_at"])
                trip_rows.append(row)

        charge_rows: list[dict[str, Any]] = []
        curves: dict[str, list[dict[str, Any]]] = {}
        for charge in charges:
            row = charge_row(charge, vin)
            if row is None:
                skipped += 1
            elif float(row["energy_kwh"] or 0.0) < MIN_IMPORT_CHARGE_KWH:
                skipped += 1
            else:
                # A measured charge imported after a live session is better
                # than the app's lagging state of charge, so it supersedes the
                # live row instead of being skipped at the live boundary.
                charge_rows.append(row)
                curves[row["id"]] = charge_curve(charge, row)

        parsed = len(charge_rows)
        charge_rows, superseded = cardata_store.settle_export_charges(
            conn, vin, charge_rows, tolerance=DUPLICATE_WINDOW_SECONDS
        )
        skipped += parsed - len(charge_rows)
        curves = {row["id"]: curves[row["id"]] for row in charge_rows}
        cardata_store.upsert_export_trips(conn, trip_rows)
        cardata_store.upsert_export_charges(conn, charge_rows, curves)
        if superseded:
            _LOGGER.info(
                "XPENG cardata: %s measured export charge(s) replaced live estimates",
                superseded,
            )
        # The archive is written in parts. After a stop in the middle, this row
        # keeps the days already archived from passing for the whole file.
        cardata_store.record_import(
            conn, filename=filename, imported_at=int(time.time()),
            trips=len(trip_rows), charges=len(charge_rows), skipped=skipped,
            seconds=round(time.time() - started, 2),
            error=cardata_store.IMPORT_STARTED, digest=digest,
        )
        # Release the write transaction before the archive pass: that pass
        # streams a 500 MB CSV and must not hold the recorder's writer out.
        conn.commit()

        # Every remaining signal, one row per minute per dataset. Kept for the
        # questions the session tables cannot answer; the JSON is the original
        # CSV row, so no field is lost to a schema decision made today.
        archive = 0
        batch: list[tuple[str, int, str, str]] = []
        archive_stream = chain(
            stage.samples(own),
            parse_archive(path, live_since, own, markers=(STATUS_MARKER,)),
        )
        while True:
            try:
                dataset, ts, row = next(archive_stream)
            except StopIteration:
                break
            except Exception as err:  # noqa: BLE001 - a replaced/truncated file
                result["archive_error"] = f"{type(err).__name__}: {err}"
                result["unreadable"] = _is_unreadable(err)
                break
            batch.append((
                vin, ts, dataset,
                json.dumps(
                    {key: value for key, value in row.items() if key != "vin"},
                    ensure_ascii=False, separators=(",", ":"),
                ),
            ))
            if len(batch) >= 2000:
                archive += cardata_store.insert_export_samples(conn, batch)
                conn.commit()
                batch.clear()
        if batch:
            archive += cardata_store.insert_export_samples(conn, batch)
        result["archive"] = archive
        if trip_rows or charge_rows:
            first = min(row["started_at"] for row in trip_rows + charge_rows)
            last = max(row["ended_at"] for row in trip_rows + charge_rows)
            _rebuild_daily(conn, vin, tz, first, last)
        result.update(trips=len(trip_rows), charges=len(charge_rows), skipped=skipped)
        result["seconds"] = round(time.time() - started, 2)
        error = result.get("archive_error")
        cardata_store.record_import(
            conn, filename=filename, imported_at=int(time.time()),
            trips=len(trip_rows), charges=len(charge_rows), skipped=skipped,
            archive=result.get("archive", 0),
            seconds=result["seconds"],
            error=error and f"{cardata_store.IMPORT_STARTED}: {error}", digest=digest,
        )
    return result


def _is_unreadable(err: Exception) -> bool:
    """Whether the file caused *err*, not the store, the disk or the memory."""
    return not isinstance(err, (sqlite3.Error, OSError, MemoryError))


def _check_unpacked_size(path: str) -> None:
    """Refuse a ZIP that unpacks to more than any real export.

    The sizes in the headers are a true limit: ``zipfile`` never reads a member
    past its stated size, and a member that is longer fails its checksum.
    """
    with zipfile.ZipFile(path) as source:
        size = sum(info.file_size for info in source.infolist())
    if size > MAX_UNPACKED_BYTES:
        raise ValueError(
            f"the ZIP unpacks to {size / 1024**3:.0f} GB, over the limit of "
            f"{MAX_UNPACKED_BYTES // 1024**3} GB; nothing was imported"
        )


def _file_key(path: str) -> tuple[str, int, int]:
    """This content of *path*: a file that changes gets another key."""
    try:
        stat = os.stat(path)
    except OSError:
        return path, 0, 0
    return path, stat.st_size, stat.st_mtime_ns


def _digest(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


# ── the folder watcher ──────────────────────────────────────

#: The running importers by VIN, and the result of each for a file that another
#: one still has to try. Two cars share the default folder, and one export can
#: hold both of them.
_RUNNING: dict[str, CardataImporter] = {}
_RESULTS: dict[tuple[str, int, int], dict[str, str]] = {}
_SHARED_LOCK = threading.Lock()


class CardataImporter:
    """Watch a folder for ZIPs and import them on a background thread.

    The folder is the sync point for Google Drive: an `rclone copy` (or any
    other sync) drops exports into it and the next scan imports whatever is
    there, moving each file into `imported/` or `failed/`. Uploads arrive on the
    same queue, so there is exactly one parser and one place that writes.
    """

    def __init__(
        self,
        *,
        store_path: str,
        vin: str,
        directory: str,
        tz: timezone,
        gps_db: str | None = None,
        gps_device: str | None = None,
        directory_is_default: bool = False,
        evconduit_enabled: bool = False,
        evconduit_url: str = cardata_evconduit.DEFAULT_BASE_URL,
        evconduit_key: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        self.store_path = store_path
        self.vin = vin
        self.directory = directory
        self.directory_is_default = directory_is_default
        self.tz = tz
        self.gps_db = gps_db
        self.gps_device = gps_device
        self._gps_last: dict[str, Any] | None = None
        self.evconduit_enabled = bool(evconduit_enabled)
        self.evconduit_url = evconduit_url
        self.evconduit_key = (evconduit_key or "").strip() or None
        self.user_agent = user_agent or cardata_evconduit.DEFAULT_USER_AGENT
        self._evconduit_last: dict[str, Any] | None = None
        self._directory_ready = False
        #: Whether the last file failed because of its own content.
        self._last_unreadable = False
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._status = STATUS_IDLE
        self._current: str | None = None
        self._last_error: str | None = None
        self._imported = 0
        self._scan_requested = True
        self._pull_requested = False
        #: Fresh files left in place after a failed parse, by (size, mtime_ns).
        self._held_failures: dict[str, tuple[int, int]] = {}

    # lifecycle

    def start(self) -> None:
        beside_database = os.path.join(os.path.dirname(self.store_path), "imports")
        if self.directory_is_default and not (
            os.path.ismount(self.directory)
            or os.path.ismount(os.path.dirname(self.directory))
        ):
            # A Container install with neither /share nor the folder mounted: a
            # container running as root creates them in its own layer, outside
            # the config backup and gone with the next image.
            self.directory = beside_database
        if self.directory_is_default:
            try:
                os.makedirs(self.directory, exist_ok=True)
            except OSError:
                # A Container install has no /share. Keep the feature working by
                # falling back beside the database, which is always writable.
                self.directory = beside_database
        self._prepare_directory()
        with _SHARED_LOCK:
            _RUNNING[self.vin] = self
        self._thread = threading.Thread(
            target=self._run, name=f"xpeng-cardata-import-{self.vin}", daemon=True
        )
        self._thread.start()

    def _prepare_directory(self) -> None:
        """Make the watched folder ready, or report why it is not.

        A folder that the owner set can be a network share that is mounted
        later. It is never replaced: each scan tries again until it is there.
        """
        try:
            for name in ("imported", "failed", "covered"):
                os.makedirs(os.path.join(self.directory, name), exist_ok=True)
        except OSError as err:
            message = f"The import folder {self.directory} cannot be used: {err}"
            if message != self._last_error:
                _LOGGER.warning("XPENG cardata: %s", message)
            self._last_error = message
            return
        if self._last_error and not self._directory_ready:
            self._last_error = None
        self._directory_ready = True
        # Part files of uploads and pulls cut off by a restart. Another entry
        # that watches the same folder can be mid-upload, so only idle files go.
        incoming = os.path.join(self.directory, ".uploads")
        if os.path.isdir(incoming) and not os.access(
            incoming, os.R_OK | os.W_OK | os.X_OK
        ):
            # Upstream 0.7.x created it with mode 0o001 (makedirs got True as
            # its mode), which blocks every upload where HA does not run as root.
            try:
                os.chmod(incoming, 0o755)
            except OSError as err:
                _LOGGER.warning("XPENG cardata cannot use %s: %s", incoming, err)
        cutoff = time.time() - PARTIAL_FILE_GRACE_SECONDS
        try:
            paths = [os.path.join(incoming, name) for name in os.listdir(incoming)]
        except OSError:
            paths = []
        try:
            paths += [
                os.path.join(self.directory, name)
                for name in os.listdir(self.directory)
                if name.startswith(".evconduit-") and name.endswith(".part")
            ]
        except OSError:
            pass
        for path in paths:
            try:
                if os.path.getmtime(path) < cutoff:
                    os.unlink(path)
            except OSError:
                continue

    def stop(self) -> None:
        self._stop.set()
        with _SHARED_LOCK:
            if _RUNNING.get(self.vin) is self:
                del _RUNNING[self.vin]
        self._queue.put(None)
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def submit(self, path: str) -> None:
        self._queue.put(path)

    def attach_gps(self) -> dict[str, Any] | None:
        """Attach GPSLogger tracks to backfilled trips. Safe to call any time."""
        if not self.gps_db:
            return None
        try:
            result = cardata_gps.attach_tracks(
                store_path=self.store_path,
                vin=self.vin,
                gps_path=self.gps_db,
                device=self.gps_device,
            )
        except Exception as err:  # noqa: BLE001 - GPS is an optional enrichment
            _LOGGER.warning("XPENG cardata GPS attach failed: %s", err)
            return None
        self._gps_last = result
        if result.get("attached"):
            _LOGGER.info(
                "XPENG cardata: attached GPSLogger tracks to %s trip(s)",
                result["attached"],
            )
        return result

    def pull_evconduit(self) -> dict[str, Any] | None:
        """Ask EVConduit for new export files and import any that are new.

        The API key is only used for the listing; each file is fetched through
        its short-lived signed URL, which needs no credential. Files whose
        rolling window is already covered are never downloaded.
        """
        if not self.evconduit_enabled or not self.evconduit_key:
            return None
        result: dict[str, Any] = {
            "checked": 0, "downloaded": 0, "skipped": 0, "error": None,
        }
        try:
            base = cardata_evconduit.normalize_base(self.evconduit_url)
        except cardata_evconduit.EvconduitError as err:
            result.update(error=str(err), at=int(time.time()))
            self._evconduit_last = result
            _LOGGER.warning("XPENG cardata EVConduit pull: %s", err)
            return result
        try:
            with cardata_store.opened(self.store_path) as conn:
                watermark = cardata_store.get_meta(conn, _WATERMARK_KEY)
                raw_seen = cardata_store.get_meta(conn, _SEEN_KEY) or "[]"
                raw_unreadable = cardata_store.get_meta(conn, _UNREADABLE_KEY) or "[]"
            if not watermark:
                start = datetime.now(tz=timezone.utc) - timedelta(
                    days=cardata_evconduit.INITIAL_LOOKBACK_DAYS
                )
                watermark = start.strftime("%Y-%m-%dT%H:%M:%SZ")
            # Insertion order, so the newest ids are the ones kept.
            try:
                seen = dict.fromkeys(json.loads(raw_seen))
            except (TypeError, ValueError):
                seen = {}
            try:
                unreadable = dict.fromkeys(json.loads(raw_unreadable))
            except (TypeError, ValueError):
                unreadable = {}
        except Exception as err:  # noqa: BLE001 - store trouble is reported
            result["error"] = f"{type(err).__name__}: {err}"
            self._evconduit_last = {**result, "at": int(time.time())}
            return result

        cursor: str | None = None
        seen_items: list[cardata_evconduit.ExportFile] = []
        failed: list[cardata_evconduit.ExportFile] = []
        complete = False
        for _ in range(cardata_evconduit.MAX_PAGES):
            if self._stop.is_set():
                break
            try:
                items, has_more, cursor = cardata_evconduit.fetch_page(
                    base,
                    self.evconduit_key,
                    updated_since=watermark,
                    cursor=cursor,
                    user_agent=self.user_agent,
                )
            except cardata_evconduit.EvconduitError as err:
                result["error"] = str(err)
                break
            seen_items.extend(items)
            result["checked"] += len(items)

            for item in cardata_evconduit.choose(items):
                if self._stop.is_set():
                    break
                if item.id in seen:
                    result["skipped"] += 1
                    continue
                end_epoch = cardata_evconduit.data_to_epoch(item)
                if end_epoch is not None:
                    try:
                        with cardata_store.opened(self.store_path) as conn:
                            covered = self._pull_adds_nothing(conn, end_epoch)
                    except Exception:  # noqa: BLE001 - fall through and import
                        covered = False
                    if covered:
                        seen[item.id] = None
                        result["skipped"] += 1
                        continue

                target = os.path.join(
                    self.directory, f".evconduit-{item.id}.part"
                )
                final = os.path.join(self.directory, f"evconduit-{item.id}.zip")
                try:
                    cardata_evconduit.download(
                        item.download_url or "",
                        target,
                        user_agent=self.user_agent,
                    )
                    if not zipfile.is_zipfile(target):
                        raise cardata_evconduit.EvconduitError(
                            "Downloaded export file is not a ZIP"
                        )
                    os.replace(target, final)
                except cardata_evconduit.EvconduitError as err:
                    result["error"] = str(err)
                    failed.append(item)
                    continue
                except OSError as err:
                    result["error"] = f"{type(err).__name__}: {err}"
                    failed.append(item)
                    continue
                finally:
                    try:
                        os.unlink(target)
                    except OSError:
                        pass

                # The normal import path, with GPS. EVConduit keeps the source.
                if not self._process(final, keep_imported=False):
                    result["error"] = self._last_error or f"Import of {item.id} failed"
                    if not self._last_unreadable:
                        failed.append(item)
                    elif item.id not in unreadable:
                        unreadable[item.id] = None
                        failed.append(item)
                    else:
                        del unreadable[item.id]
                        seen[item.id] = None
                        # A damaged ZIP can still wait in the folder for a retry.
                        if self._held_failures.pop(final, None):
                            self._move(final, "failed")
                        result["error"] = (
                            f"Export {item.id} could not be read twice and is not "
                            f"fetched again. The file is in {self.directory}/failed. "
                            f"Last error: {self._last_error}"
                        )
                    continue
                unreadable.pop(item.id, None)
                seen[item.id] = None
                result["downloaded"] += 1

            if not has_more:
                complete = True
                break
            if not cursor:
                break

        # The listing filters on updated_since, so the watermark must not pass
        # an export that was not listed or not taken.
        new_watermark = None
        if complete and not self._stop.is_set():
            stamps = [cardata_evconduit.watermark_after(seen_items)] + [
                cardata_evconduit.watermark_after([item]) for item in failed
            ]
            new_watermark = min((stamp for stamp in stamps if stamp), default=None)
        try:
            with cardata_store.opened(self.store_path) as conn:
                if new_watermark:
                    cardata_store.set_meta(conn, _WATERMARK_KEY, new_watermark)
                cardata_store.set_meta(
                    conn, _SEEN_KEY, json.dumps(list(seen)[-500:])
                )
                cardata_store.set_meta(
                    conn, _UNREADABLE_KEY, json.dumps(list(unreadable)[-500:])
                )
        except Exception as err:  # noqa: BLE001
            result["error"] = result["error"] or f"{type(err).__name__}: {err}"

        result["at"] = int(time.time())
        self._evconduit_last = result
        if result["downloaded"]:
            _LOGGER.info(
                "XPENG cardata: pulled %s export(s) from EVConduit",
                result["downloaded"],
            )
        if result["error"]:
            _LOGGER.warning("XPENG cardata EVConduit pull: %s", result["error"])
        return result

    def request_pull(self) -> None:
        """Pull from EVConduit on the worker thread, which also parses."""
        self._pull_requested = True
        self._queue.put("")

    def request_scan(self) -> None:
        # Wake the thread as well as flag the scan: the loop otherwise sleeps
        # for up to five seconds on an idle queue, and "Scan now" should not.
        self._scan_requested = True
        self._queue.put("")

    # reporting

    @property
    def stats(self) -> dict[str, Any]:
        pending = 0
        try:
            with cardata_store.opened(self.store_path) as conn:
                # The history is a list of import runs, newest run first. It used
                # to be capped at 10, which showed only the last batch - in one
                # real folder that was nine September files and hid October to
                # December behind them.
                history = cardata_store.imports_recent(conn, 50)
                imports_total = cardata_store.imports_total(conn)
                imported_trips = cardata_store.imported_trip_count(conn, self.vin)
                imported_charges = cardata_store.imported_charge_count(conn, self.vin)
                archive_samples = cardata_store.export_sample_count(conn, self.vin)
                gps_tracks = cardata_store.gps_track_count(conn, self.vin)
        except Exception:  # noqa: BLE001 - status must not raise
            history, imports_total = [], 0
            imported_trips, imported_charges, archive_samples = 0, 0, 0
            gps_tracks = 0
        try:
            evconduit_url = cardata_evconduit.normalize_base(self.evconduit_url)
        except cardata_evconduit.EvconduitError:
            evconduit_url = self.evconduit_url
        try:
            pending = len(self._pending_files())
        except OSError:
            pending = 0
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "status": self._status,
            "current": self._current,
            "pending": pending,
            "imported_trips": imported_trips,
            "imported_charges": imported_charges,
            "archive_samples": archive_samples,
            "gps": {
                "path": self.gps_db,
                "available": cardata_gps.available(self.gps_db),
                "device": self.gps_device,
                "devices": cardata_gps.devices(self.gps_db) if self.gps_db else [],
                "tracks": gps_tracks,
                "last": self._gps_last,
            },
            "evconduit": {
                "enabled": self.evconduit_enabled,
                "configured": bool(self.evconduit_key),
                "url": evconduit_url,
                "last": self._evconduit_last,
            },
            "last_error": self._last_error,
            "directory": self.directory,
            "history": history,
            "imports": imports_total,
        }

    # internals

    def _pending_files(self) -> list[str]:
        try:
            names = os.listdir(self.directory)
        except OSError:
            return []
        paths = [
            os.path.join(self.directory, name)
            for name in names
            if name.lower().endswith(".zip")
            and os.path.isfile(os.path.join(self.directory, name))
            and not self._waits_for_another_car(os.path.join(self.directory, name))
        ]
        # Newest first: the newest rolling export covers the last 30 days, and
        # every older download is then either a subset (skipped) or the next
        # uncovered month.
        paths.sort(
            key=lambda path: export_date(path, self.tz) or date.min, reverse=True
        )
        return paths

    def _run(self) -> None:
        # Existing backfilled trips may predate this deploy (or the GPS file may
        # have arrived later); attach once before watching for new files.
        self.attach_gps()
        next_evconduit = 0.0
        next_scan = 0.0
        while not self._stop.is_set():
            if not self._directory_ready:
                self._prepare_directory()
                if not self._directory_ready:
                    self._stop.wait(DIRECTORY_RETRY_SECONDS)
                    continue
            now = time.time()
            if (
                self.evconduit_enabled
                and self.evconduit_key
                and (self._pull_requested or now >= next_evconduit)
            ):
                self._pull_requested = False
                try:
                    self.pull_evconduit()
                except Exception as err:  # noqa: BLE001 - the watcher must never die
                    _LOGGER.warning("XPENG cardata EVConduit pull failed: %s", err)
                    self._evconduit_last = {
                        "error": f"{type(err).__name__}: {err}", "at": int(time.time()),
                    }
                next_evconduit = time.time() + EVCONDUIT_INTERVAL_SECONDS
                now = time.time()
            if self._scan_requested or now >= next_scan:
                self._scan_requested = False
                next_scan = now + SCAN_INTERVAL_SECONDS
                self._queue_next()
            try:
                item = self._queue.get(timeout=5)
            except queue.Empty:
                continue
            if item is None or self._stop.is_set():
                break
            self._process(item)
        # Drain anything already queued before leaving.
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if item is not None and not self._stop.is_set():
                self._process(item)

    #: How far back a rolling export is assumed to reach. XPENG's manual window
    #: is 30 days; one extra day absorbs a filename stamped after midnight.
    COVERAGE_DAYS = 31

    #: Distinct archived days that count as "this window is already here". A
    #: real export covers ~30 days at 90%+ coverage, so 25 is comfortably above
    #: a window that only overlaps an adjacent import at its edge.
    COVERAGE_MIN_DAYS = 25

    def _queue_next(self) -> None:
        """Queue the newest file whose window is not already covered."""
        pending = self._pending_files()
        if not pending:
            return
        try:
            with cardata_store.opened(self.store_path) as conn:
                for path in pending:
                    when = export_date(path, self.tz)
                    if when is None or not self._window_covered(conn, when):
                        self._queue.put(path)
                        return
                    _LOGGER.info(
                        "XPENG cardata: %s is already covered, skipping archive",
                        os.path.basename(path),
                    )
                    self._finish(path, "covered")
        except Exception:  # noqa: BLE001 - a status problem must not stop the watcher
            _LOGGER.debug("XPENG cardata coverage check failed", exc_info=True)
            if pending:
                self._queue.put(pending[0])

    def _pull_adds_nothing(self, conn, end: int) -> bool:
        """Whether an export whose window ends at *end* adds no row.

        From the oldest live sample on, an import can only replace a live charge
        with its measured one, so a window adds something there when it holds
        such a charge. The part before live start must be mostly archived, its
        own last day included: a new daily export exists to add exactly that day.
        """
        window = self.COVERAGE_DAYS * 86400
        live = cardata_store.oldest_sample(conn, self.vin)
        if cardata_store.live_charge_between(conn, self.vin, end - window, end):
            return False
        if live is not None and end - window >= live:
            return True
        limit = end if live is None else min(end, live)
        return (
            cardata_store.archive_day_count(conn, self.vin, limit - window, limit)
            >= self.COVERAGE_MIN_DAYS
            and cardata_store.archive_day_count(conn, self.vin, limit - 86400, limit)
            > 0
        )

    def _window_covered(self, conn, when: date) -> bool:
        """Whether the days before *when* are archived, each one completely."""
        for name in cardata_store.partial_imports(conn):
            partial = export_date(name, self.tz)
            if partial is None or abs((partial - when).days) <= self.COVERAGE_DAYS:
                return False
        end = int(
            datetime(when.year, when.month, when.day, 23, 59, 59, tzinfo=self.tz)
            .timestamp()
        )
        start = end - self.COVERAGE_DAYS * 86400
        days = cardata_store.archive_day_count(conn, self.vin, start, end)
        return days >= self.COVERAGE_MIN_DAYS

    def _process(self, path: str, *, keep_imported: bool = True) -> bool:
        """Import one file; True when it is imported (a duplicate counts)."""
        self._last_unreadable = False
        if not os.path.isfile(path):
            return False
        try:
            stat = os.stat(path)
        except OSError:
            return False
        size = stat.st_size
        fresh = time.time() - stat.st_mtime < PARTIAL_FILE_GRACE_SECONDS
        signature = (size, stat.st_mtime_ns)
        if self._held_failures.get(path) == signature:
            # Parsing an unchanged file again gives the same failure.
            if fresh:
                return False
            del self._held_failures[path]
            self._scan_requested = self._finish(path, "failed")
            return False
        self._held_failures.pop(path, None)
        if size == 0 or not zipfile.is_zipfile(path):
            if fresh:
                # A Drive copy still arriving. Leave it in place and try again
                # rather than moving a good file to failed/.
                _LOGGER.debug(
                    "XPENG cardata: %s is not a complete zip yet, retrying later",
                    os.path.basename(path),
                )
                # Do not rescan immediately: a Drive copy may take minutes, and
                # a self-scheduled rescan would spin on the same partial file.
                return False
            self._last_error = f"{os.path.basename(path)} is not a readable zip"
            self._scan_requested = self._finish(path, "failed")
            return False
        imported = False
        self._status = STATUS_PARSING
        self._current = os.path.basename(path)
        try:
            result = import_zip(
                path, store_path=self.store_path, vin=self.vin, tz=self.tz
            )
            if result.get("error") or result.get("archive_error"):
                self._last_error = result.get("error") or result.get("archive_error")
                self._last_unreadable = bool(result.get("unreadable"))
                if fresh and result.get("error_type") in (
                    "EOFError", "BadZipFile", "LargeZipFile"
                ):
                    # The file changed while it was being read (a sync replace).
                    # Leave it for the next scan; the session rows are committed
                    # and a retry only adds what is missing.
                    self._held_failures[path] = signature
                    return False
                if fresh and result.get("archive_error"):
                    self._held_failures[path] = signature
                    return False
                self._scan_requested = self._finish(path, "failed")
            else:
                imported = True
                self._imported += 1
                self._last_error = None
                if result.get("duplicate_of"):
                    _LOGGER.info(
                        "XPENG cardata: %s was already imported, skipping",
                        result["filename"],
                    )
                finished = True
                if keep_imported:
                    finished = self._finish(path, "imported")
                else:
                    os.unlink(path)
                self.attach_gps()
                # Coverage changed (or the file was a duplicate): look again.
                self._scan_requested = finished
            _LOGGER.info(
                "XPENG cardata import %s: %s trips, %s charges, %s skipped",
                result["filename"], result["trips"], result["charges"], result["skipped"],
            )
        except Exception as err:  # noqa: BLE001 - the watcher must never die
            self._last_error = f"{type(err).__name__}: {err}"
            _LOGGER.warning("XPENG cardata import failed for %s: %s", path, err)
            self._finish(path, "failed")
        finally:
            self._status = STATUS_IDLE
            self._current = None
        return imported

    def _others(self, results: dict[str, str]) -> list[CardataImporter]:
        """The importers of this folder that have no result for a file yet."""
        return [
            other for vin, other in _RUNNING.items()
            if vin not in results and other.directory == self.directory
        ]

    def _waits_for_another_car(self, path: str) -> bool:
        with _SHARED_LOCK:
            results = _RESULTS.get(_file_key(path), {})
            return self.vin in results and bool(self._others(results))

    def _finish(self, path: str, folder: str) -> bool:
        """Move a file once each car that watches the folder has tried it.

        The best result names the folder. False when the file is still there.
        """
        key = _file_key(path)
        with _SHARED_LOCK:
            results = _RESULTS.setdefault(key, {})
            results[self.vin] = folder
            others = self._others(results)
            if not others:
                del _RESULTS[key]
        for other in others:
            other.request_scan()
        if others:
            return False
        return self._move(
            path,
            next(
                name for name in ("imported", "covered", "failed")
                if name in results.values()
            ),
        )

    def _move(self, path: str, folder: str) -> bool:
        target_dir = os.path.join(self.directory, folder)
        try:
            os.makedirs(target_dir, exist_ok=True)
            name = os.path.basename(path)
            target = os.path.join(target_dir, name)
            if folder == "failed" and name.startswith("evconduit-"):
                # The same export again: keep only this copy.
                copies = re.compile(rf"(\d{{8}}-\d{{6}}-)?{re.escape(name)}")
                for old in filter(copies.fullmatch, os.listdir(target_dir)):
                    os.unlink(os.path.join(target_dir, old))
            if os.path.exists(target):
                stamp = datetime.now(tz=self.tz).strftime("%Y%m%d-%H%M%S")
                target = os.path.join(target_dir, f"{stamp}-{os.path.basename(path)}")
            shutil.move(path, target)
        except OSError as err:
            _LOGGER.warning("Could not move imported file %s: %s", path, err)
            return False
        return True
