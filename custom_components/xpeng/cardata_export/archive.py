"""Every export signal, kept at one row per minute per dataset.

The trip and charge parsers read a handful of columns and throw the rest away,
which is right for the panel but loses doors, windows, motor temperatures,
accelerations and steering. This module keeps **all** of them, downsampled: the
first row of every minute of each of the three datasets, as the original row.

Why one minute and not 1 Hz: the measured month is 526 MB of CSV and 2.3 million
rows per dataset. At one row a minute the same month is around 36 MB of JSON,
still answers "what were the tyre pressures on that drive?" and keeps the import
to a single streaming pass per dataset. The ZIP itself is retained anyway, so a
question this archive cannot answer can be taken back to the raw file.

Rows are stored verbatim (every CSV column), because a future panel improvement
should not need a re-import to read a field that was already on disk.
"""
from __future__ import annotations

import json
import zipfile
from itertools import groupby
from operator import itemgetter
from typing import IO, Callable, Iterable, Iterator

from .isotime import read_epoch
from .parse import RowReader, read_rows

#: Dataset marker -> short name used in the store.
DATASETS: dict[str, str] = {
    "driving_operation": "operation",
    "driving_power_energy": "power",
    "driving_status": "status",
}

#: Seconds between kept rows. One minute matches the archived claim in the docs.
SAMPLE_INTERVAL_SECONDS = 60


def _members(source: zipfile.ZipFile, marker: str) -> list[zipfile.ZipInfo]:
    return [
        info
        for info in source.infolist()
        if marker in info.filename and not info.is_dir()
    ]


def _one_per_minute(
    rows: Iterable[tuple[int, dict[str, str | None]]],
    own: Callable[[str | None], bool] | None,
) -> Iterator[tuple[int, dict[str, str | None]]]:
    """First own row of every minute, in the order of *rows*."""
    kept: set[int] = set()
    for ts, row in rows:
        bucket = ts // SAMPLE_INTERVAL_SECONDS
        if bucket in kept or (own is not None and not own(row.get("vin"))):
            continue
        kept.add(bucket)
        yield ts, row


def _dataset_rows(
    source: zipfile.ZipFile, marker: str, cutoff: int | None
) -> Iterator[tuple[int, dict[str, str | None]]]:
    """Every dated row before *cutoff*, in file order, across all split members."""
    for info in _members(source, marker):
        with source.open(info) as handle:
            for row in read_rows(handle):
                ts = read_epoch(row.get("timer"))
                if ts is not None and (cutoff is None or ts < cutoff):
                    yield ts, row


def iter_archive_samples(
    source: zipfile.ZipFile, cutoff: int | None = None,
    own: Callable[[str | None], bool] | None = None,
    markers: Iterable[str] = tuple(DATASETS),
) -> Iterator[tuple[str, int, dict[str, str | None]]]:
    """Yield ``(dataset, ts, row)`` for the datasets, in file order per set."""
    for marker in markers:
        for ts, row in _one_per_minute(_dataset_rows(source, marker, cutoff), own):
            yield DATASETS[marker], ts, row


def parse_archive(
    path: str, cutoff: int | None = None,
    own: Callable[[str | None], bool] | None = None,
    markers: Iterable[str] = tuple(DATASETS),
):
    """Same, from a file path. The importer walks this iterator in batches."""
    with zipfile.ZipFile(path) as source:
        yield from iter_archive_samples(source, cutoff, own, markers)


class ArchiveStage:
    """The archive rows of a dataset that another parser reads.

    Whose rows they are is known only after the last row, so one row a minute of
    each VIN waits in *file*.
    """

    def __init__(self, file: IO[str], cutoff: int | None) -> None:
        self._file = file
        self._cutoff = cutoff

    def reader(self, marker: str) -> RowReader:
        """Give this the dated rows of the dataset, in file order."""
        kept: set[tuple[str | None, int]] = set()

        def add(ts: int, row: dict[str, str | None]) -> None:
            key = (row.get("vin"), ts // SAMPLE_INTERVAL_SECONDS)
            if key in kept or (self._cutoff is not None and ts >= self._cutoff):
                return
            kept.add(key)
            self._file.write(json.dumps([marker, ts, row]) + "\n")

        return add

    def samples(
        self, own: Callable[[str | None], bool]
    ) -> Iterator[tuple[str, int, dict[str, str | None]]]:
        """As ``iter_archive_samples``, from the waiting rows."""
        self._file.seek(0)
        for marker, lines in groupby(map(json.loads, self._file), key=itemgetter(0)):
            for ts, row in _one_per_minute((line[1:] for line in lines), own):
                yield DATASETS[marker], ts, row


def archive_row_count(path: str, cutoff: int | None = None) -> int:
    """Cheap count for tests and for a dry run."""
    return sum(1 for _ in parse_archive(path, cutoff))
