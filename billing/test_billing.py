import json
import unittest
from datetime import datetime, timedelta

from billing import (
    DEMO_TARIFF,
    MeterReading,
    PriceBand,
    Tariff,
    estimate_charge,
    free_quote,
    get_tariff_snapshot,
    tariff_from_snapshot,
    tariff_preview,
)


def all_day_tariff(
    electricity_rate=100,
    service_rate=50,
    staff_electricity_percent=80,
    staff_service_percent=80,
    version="test-v1",
):
    return Tariff(
        version,
        480,
        (PriceBand(0, 1440, electricity_rate, service_rate),),
        staff_electricity_percent=staff_electricity_percent,
        staff_service_percent=staff_service_percent,
    )


def segmented_tariff():
    return Tariff(
        "test-segmented-v1",
        480,
        (
            PriceBand(0, 420, 30, 10),
            PriceBand(420, 1320, 100, 50),
            PriceBand(1320, 1440, 40, 20),
        ),
    )


def daytime_readings():
    return (
        MeterReading("2026-12-02T12:00:00+08:00", 10_000),
        MeterReading("2026-12-02T12:30:00+08:00", 11_000),
    )


class FreeQuoteTests(unittest.TestCase):
    def test_all_driver_personas_pay_zero_and_receive_fresh_dicts(self):
        for persona in ("campus", "staff", "visitor"):
            with self.subTest(persona=persona):
                quote = free_quote(persona)
                self.assertEqual(quote["persona"], persona)
                self.assertEqual(quote["mode"], "free")
                self.assertIs(type(quote["payableFen"]), int)
                self.assertEqual(quote["payableFen"], 0)
                self.assertTrue(quote["ruleVersion"])
                self.assertEqual(quote, free_quote(persona))
                quote["payableFen"] = 100
                self.assertEqual(free_quote(persona)["payableFen"], 0)

    def test_non_driver_persona_is_rejected(self):
        for persona in ("operator", "unknown", "", None, True):
            with self.subTest(persona=persona), self.assertRaises(ValueError):
                free_quote(persona)


class TariffPreviewTests(unittest.TestCase):
    def test_operator_preview_returns_three_prices_for_the_same_metered_usage(self):
        preview = tariff_preview()
        self.assertEqual(set(preview), {"ruleVersion", "sample", "rows"})
        self.assertEqual(preview["ruleVersion"], DEMO_TARIFF.version)
        self.assertIn("高峰用电 500 Wh", preview["sample"])
        self.assertIn("晚间用电 1,500 Wh", preview["sample"])
        self.assertIn("校园基准服务费八折", preview["sample"])

        rows = preview["rows"]
        self.assertEqual([row["persona"] for row in rows], ["campus", "staff", "visitor"])
        for row, amounts in zip(rows, ((130, 50, 180), (130, 40, 170), (150, 70, 220))):
            with self.subTest(persona=row["persona"]):
                fields = ("energyWh", "electricityFen", "serviceFen", "totalFen")
                self.assertEqual(set(row), {"persona", *fields})
                self.assertEqual(tuple(row[field] for field in fields), (2000, *amounts))
                self.assertTrue(all(type(row[field]) is int for field in fields))
                self.assertEqual(free_quote(row["persona"])["payableFen"], 0)
        self.assertEqual(tariff_preview(), preview)


class EstimateTests(unittest.TestCase):
    def assert_priced(self, result, energy_wh, electricity_fen, service_fen):
        self.assertEqual(result["mode"], "simulation")
        self.assertEqual(result["status"], "priced")
        self.assertEqual(result["missingBoundaries"], [])
        self.assertEqual(result["energyWh"], energy_wh)
        self.assertEqual(result["electricityFen"], electricity_fen)
        self.assertEqual(result["serviceFen"], service_fen)
        self.assertEqual(result["payableFen"], electricity_fen + service_fen)
        for key in ("energyWh", "electricityFen", "serviceFen", "payableFen"):
            self.assertIs(type(result[key]), int)

    def test_positive_simulation_cannot_change_operational_free_quote(self):
        tariff = all_day_tariff()
        readings = daytime_readings()
        result = estimate_charge("visitor", tariff, readings)
        self.assert_priced(result, 1000, 100, 50)
        self.assertEqual(result["persona"], "visitor")
        self.assertEqual(result["ruleVersion"], "test-v1")
        self.assertEqual(result, estimate_charge("visitor", tariff, readings))
        quote = free_quote("visitor")
        self.assertEqual(quote["payableFen"], 0)
        self.assertNotEqual(quote["ruleVersion"], result["ruleVersion"])

    def test_staff_scope_is_independently_configurable_for_each_component(self):
        readings = daytime_readings()
        for electric_pct, service_pct, expected_electric, expected_service in (
            (80, 80, 80, 40),
            (80, 100, 80, 50),
            (100, 80, 100, 40),
        ):
            with self.subTest(electric=electric_pct, service=service_pct):
                tariff = all_day_tariff(
                    staff_electricity_percent=electric_pct,
                    staff_service_percent=service_pct,
                )
                self.assert_priced(
                    estimate_charge("staff", tariff, readings),
                    1000,
                    expected_electric,
                    expected_service,
                )
                self.assert_priced(estimate_charge("visitor", tariff, readings), 1000, 100, 50)

    def test_zero_rates_allow_positive_usage_with_zero_due(self):
        tariff = all_day_tariff(electricity_rate=0, service_rate=0)
        self.assert_priced(estimate_charge("campus", tariff, daytime_readings()), 1000, 0, 0)

    def test_visitor_rates_can_be_configured_without_changing_campus_or_staff(self):
        tariff = Tariff(
            "visitor-v1",
            480,
            (
                PriceBand(
                    0,
                    1440,
                    100,
                    50,
                    visitor_electricity_fen_per_kwh=175,
                    visitor_service_fen_per_kwh=0,
                ),
            ),
        )
        readings = daytime_readings()
        self.assert_priced(estimate_charge("campus", tariff, readings), 1000, 100, 50)
        self.assert_priced(estimate_charge("staff", tariff, readings), 1000, 80, 40)
        self.assert_priced(estimate_charge("visitor", tariff, readings), 1000, 175, 0)

    def test_round_half_up_per_component_once_across_meter_intervals(self):
        tariff = all_day_tariff(electricity_rate=1, service_rate=1)
        first, _ = daytime_readings()
        middle = MeterReading("2026-12-02T12:15:00+08:00", 10_250)
        last = MeterReading("2026-12-02T12:30:00+08:00", 10_500)
        self.assert_priced(estimate_charge("visitor", tariff, (first, middle, last)), 500, 1, 1)
        self.assert_priced(estimate_charge("visitor", tariff, (first, last)), 500, 1, 1)
        below_half = MeterReading("2026-12-02T12:30:00+08:00", 10_499)
        self.assert_priced(estimate_charge("visitor", tariff, (first, below_half)), 499, 0, 0)

    def test_staff_discount_retains_fractional_rates_until_amount_rounding(self):
        tariff = all_day_tariff(electricity_rate=1, service_rate=1)
        first, _ = daytime_readings()
        readings = (first, MeterReading("2026-12-02T12:30:00+08:00", 10_500))
        self.assert_priced(estimate_charge("staff", tariff, readings), 500, 0, 0)
        readings = (first, MeterReading("2026-12-02T12:30:00+08:00", 10_625))
        self.assert_priced(estimate_charge("staff", tariff, readings), 625, 1, 1)

    def test_peak_night_and_midnight_use_metered_deltas_at_each_boundary(self):
        readings = (
            MeterReading("2026-12-02T21:30:00+08:00", 4000),
            MeterReading(datetime.fromisoformat("2026-12-02T14:00:00+00:00"), 5000),
            MeterReading("2026-12-02T16:00:00+00:00", 7000),
            MeterReading("2026-12-03T00:30:00+08:00", 10_000),
        )
        self.assert_priced(estimate_charge("visitor", segmented_tariff(), readings), 6000, 270, 120)

    def test_midnight_boundary_is_required_only_where_effective_rates_change(self):
        tariff = Tariff(
            "midnight-v1",
            480,
            (
                PriceBand(0, 420, 40, 20),
                PriceBand(420, 1320, 100, 50),
                PriceBand(1320, 1440, 40, 20, visitor_service_fen_per_kwh=30),
            ),
        )
        readings = (
            MeterReading("2026-12-02T23:00:00+08:00", 1000),
            MeterReading("2026-12-03T00:30:00+08:00", 2000),
        )
        self.assert_priced(estimate_charge("campus", tariff, readings), 1000, 40, 20)
        result = estimate_charge("visitor", tariff, readings)
        self.assertEqual(result["status"], "insufficient_readings")
        self.assertEqual(result["missingBoundaries"], ["2026-12-03T00:00:00+08:00"])
        self.assertIsNone(result["payableFen"])

    def test_equal_wall_times_with_distinct_offsets_are_distinct_instants(self):
        readings = (
            MeterReading("2026-12-02T12:00:00+08:00", 1000),
            MeterReading("2026-12-02T12:00:00+07:00", 2000),
        )
        self.assert_priced(estimate_charge("visitor", all_day_tariff(), readings), 1000, 100, 50)

    def test_missing_positive_delta_boundaries_leave_all_amounts_unpriced(self):
        readings = (
            MeterReading("2026-12-02T20:00:00+08:00", 1000),
            MeterReading("2026-12-02T21:30:00+08:00", 2000),
            MeterReading("2026-12-03T00:30:00+08:00", 5000),
        )
        result = estimate_charge("visitor", segmented_tariff(), readings)
        self.assertEqual(result["status"], "insufficient_readings")
        self.assertEqual(result["energyWh"], 4000)
        for key in ("electricityFen", "serviceFen", "payableFen"):
            self.assertIsNone(result[key])
        boundaries = [datetime.fromisoformat(value) for value in result["missingBoundaries"]]
        self.assertEqual(
            [value.isoformat() for value in boundaries],
            ["2026-12-02T22:00:00+08:00", "2026-12-03T00:00:00+08:00"],
        )
        self.assertTrue(all(value.utcoffset() == timedelta(hours=8) for value in boundaries))

    def test_zero_use_can_cross_boundaries_without_ambiguous_allocation(self):
        first = MeterReading("2026-12-02T21:30:00+08:00", 1000)
        last = MeterReading("2026-12-03T00:30:00+08:00", 1000)
        tariff = segmented_tariff()
        self.assert_priced(estimate_charge("visitor", tariff, (first, last)), 0, 0, 0)
        final = MeterReading("2026-12-03T01:00:00+08:00", 2000)
        self.assert_priced(estimate_charge("visitor", tariff, (first, last, final)), 1000, 30, 10)

    def test_snapshot_replays_original_result_after_a_new_rate_is_published(self):
        tariff = all_day_tariff(staff_service_percent=100)
        readings = daytime_readings()
        original = estimate_charge("staff", tariff, readings)
        self.assert_priced(original, 1000, 80, 50)
        published_snapshot = get_tariff_snapshot(tariff)
        serialized = json.dumps(published_snapshot)
        self.assertEqual(original["tariffSnapshot"], published_snapshot)
        published_snapshot["bands"][0]["electricityFenPerKwh"] = 999
        self.assertEqual(original["tariffSnapshot"], json.loads(serialized))
        self.assertEqual(get_tariff_snapshot(tariff), json.loads(serialized))
        changed_tariff = all_day_tariff(electricity_rate=150, version="test-v2")
        self.assert_priced(estimate_charge("staff", changed_tariff, readings), 1000, 120, 40)
        replay = tariff_from_snapshot(json.loads(serialized))
        self.assertEqual(estimate_charge("staff", replay, readings), original)
        demo_snapshot = json.loads(json.dumps(get_tariff_snapshot(DEMO_TARIFF)))
        self.assertEqual(get_tariff_snapshot(tariff_from_snapshot(demo_snapshot)), demo_snapshot)

    def test_original_tariff_and_band_objects_are_immutable(self):
        tariff = all_day_tariff()
        with self.assertRaises(AttributeError):
            tariff.version = "changed"
        with self.assertRaises(AttributeError):
            tariff.bands[0].electricity_fen_per_kwh = 999


class ValidationTests(unittest.TestCase):
    def test_invalid_readings_are_rejected(self):
        first, last = daytime_readings()
        tariff = all_day_tariff()
        for label, make_readings in (
            ("empty", lambda: ()),
            ("missing", lambda: None),
            ("single", lambda: (first,)),
            ("same instant", lambda: (first, MeterReading("2026-12-02T04:00:00+00:00", 10_200))),
            ("out of order", lambda: (last, first)),
            ("counter rollback", lambda: (first, MeterReading("2026-12-02T12:30:00+08:00", 9999))),
            ("naive timestamp", lambda: (first, MeterReading("2026-12-02T12:30:00", 11_000))),
            ("invalid timestamp", lambda: (first, MeterReading("invalid", 11_000))),
            ("negative Wh", lambda: (first, MeterReading("2026-12-02T12:30:00+08:00", -1))),
            ("fractional Wh", lambda: (first, MeterReading("2026-12-02T12:30:00+08:00", 11_000.5))),
            ("boolean Wh", lambda: (first, MeterReading("2026-12-02T12:30:00+08:00", True))),
        ):
            with self.subTest(label=label), self.assertRaises(ValueError):
                estimate_charge("visitor", tariff, make_readings())

    def test_invalid_tariff_fields_are_rejected(self):
        for label, make_tariff in (
            ("missing", lambda: None),
            ("empty version", lambda: all_day_tariff(version="")),
            ("gap", lambda: Tariff("gap", 480, (PriceBand(0, 719, 1, 1), PriceBand(720, 1440, 1, 1)))),
            ("overlap", lambda: Tariff("overlap", 480, (PriceBand(0, 721, 1, 1), PriceBand(720, 1440, 1, 1)))),
            ("off-day end", lambda: Tariff("end", 480, (PriceBand(0, 1441, 1, 1),))),
            ("negative rate", lambda: all_day_tariff(electricity_rate=-1)),
            ("fractional rate", lambda: all_day_tariff(service_rate=1.5)),
            ("boolean rate", lambda: all_day_tariff(service_rate=True)),
            ("boolean discount", lambda: all_day_tariff(staff_service_percent=True)),
            ("out of range discount", lambda: all_day_tariff(staff_service_percent=101)),
        ):
            with self.subTest(label=label), self.assertRaises(ValueError):
                estimate_charge("visitor", make_tariff(), daytime_readings())

    def test_non_driver_persona_cannot_run_simulation(self):
        with self.assertRaises(ValueError):
            estimate_charge("operator", all_day_tariff(), daytime_readings())

    def test_unsupported_snapshot_rules_and_missing_rates_are_rejected(self):
        for field, value in (("schemaVersion", 99), ("rounding", "unsupported"), ("bands", [])):
            with self.subTest(field=field), self.assertRaises(ValueError):
                snapshot = get_tariff_snapshot(all_day_tariff())
                snapshot[field] = value
                tariff_from_snapshot(snapshot)
        snapshot = get_tariff_snapshot(all_day_tariff())
        del snapshot["bands"][0]["visitorElectricityFenPerKwh"]
        with self.assertRaises(ValueError):
            tariff_from_snapshot(snapshot)


if __name__ == "__main__":
    unittest.main()
