"""Print a reproducible demonstration with synthetic charging readings."""

import json

from . import DEMO_TARIFF, _DEMO_READINGS, estimate_charge, free_quote, get_tariff_snapshot, tariff_preview


def main() -> None:
    preview = tariff_preview()
    incomplete = estimate_charge("staff", DEMO_TARIFF, (_DEMO_READINGS[0], _DEMO_READINGS[-1]))
    del incomplete["tariffSnapshot"]
    print(json.dumps({
        "freeQuotes": [free_quote(row["persona"]) for row in preview["rows"]],
        "meterReadings": [
            {"at": reading.at.isoformat(), "cumulativeWh": reading.cumulative_wh}
            for reading in _DEMO_READINGS
        ],
        "tariffPreview": preview,
        "estimateWithoutPeakBoundaryReading": incomplete,
        "tariffSnapshot": get_tariff_snapshot(DEMO_TARIFF),
    }, indent=2))


if __name__ == "__main__":
    main()
