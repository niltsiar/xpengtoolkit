"""The XPENG Data Act export pipeline, vendored from EVConduit.

XPENG documents none of this file's values, so every rule here comes from a
measured month of one G6: current is negative into the pack, charging is
``ldcu_chrgpwr`` rather than the sign of the current, CAN sentinels are absence,
gear 4 is Park, and the odometer only ticks in whole kilometres. The reasoning
and the measurements live in EVConduit's ``docs/xpeng-data-export.md``; this
package is the same code with its imports made local so the integration can
parse a ZIP with the standard library alone.

Modules:
    isotime     - `timer` -> epoch seconds, with implausible dates refused
    model_codes - OEM project code -> model name
    parse       - charging sessions from driving_power_energy
    trips       - drives with energy from driving_operation
    archive     - every column of all three datasets at one row per minute
"""

import zipfile
from typing import Callable

from .archive import ArchiveStage, iter_archive_samples, parse_archive
from .parse import (
    POWER_ENERGY_MARKER,
    ChargingSession,
    find_charging_sessions,
    iter_power_samples,
    own_rows,
    parse_export,
    parse_export_bytes,
)
from .trips import (
    OPERATION_MARKER,
    Trip,
    TripEnergy,
    find_trips,
    iter_motion_samples,
    parse_trips,
    parse_trips_bytes,
)

#: The dataset that has only archive rows.
STATUS_MARKER = "driving_status"


def parse_sessions(
    path: str, vin: str, stage: ArchiveStage
) -> tuple[list[Trip], list[ChargingSession], Callable[[str | None], bool]]:
    """The trips and charges of the car ``vin``, and which rows are its own.

    Reads the operation and the power dataset once each, and gives their rows to
    ``stage``.
    """
    vins: set[str] = set()
    with zipfile.ZipFile(path) as source:
        trips = find_trips(
            iter_motion_samples(source, vins, stage.reader(OPERATION_MARKER))
        )
        energy = TripEnergy(trips)
        archive = stage.reader(POWER_ENERGY_MARKER)

        def power_row(ts: int, row: dict[str, str | None]) -> None:
            energy.add(ts, row)
            archive(ts, row)

        charges = find_charging_sessions(iter_power_samples(source, vins, power_row))
    energy.finish()
    own = own_rows(vins, vin)
    return (
        [trip for trip in trips if own(trip.vin)],
        [charge for charge in charges if own(charge.vin)],
        own,
    )


__all__ = [
    "ArchiveStage",
    "ChargingSession",
    "Trip",
    "parse_export",
    "parse_export_bytes",
    "parse_trips",
    "parse_trips_bytes",
    "iter_archive_samples",
    "parse_archive",
    "parse_sessions",
    "STATUS_MARKER",
]
