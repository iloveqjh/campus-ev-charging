"""Free order quotes and independent tariff simulations for campus charging."""

from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

__all__ = [
    "DEMO_TARIFF",
    "MeterReading",
    "PriceBand",
    "Tariff",
    "estimate_charge",
    "free_quote",
    "get_tariff_snapshot",
    "tariff_from_snapshot",
    "tariff_preview",
]

_DRIVER_PERSONAS = ("campus", "staff", "visitor")
_MINUTES_PER_DAY = 24 * 60
_FEE_DIVISOR = 1000 * 100  # Wh per kWh times the percent denominator.
_SNAPSHOT_SCHEMA_VERSION = 1
_ROUNDING = "component-half-up-v1"


def _check_persona(persona: str) -> None:
    if persona not in _DRIVER_PERSONAS:
        raise ValueError("驾驶人身份须为 campus、staff 或 visitor")


def _check_int(value: object, name: str, minimum: int, maximum: int | None = None) -> None:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        limits = f"{minimum} 到 {maximum}" if maximum is not None else f"大于等于 {minimum} 的"
        raise ValueError(f"{name}须为{limits}整数")


def free_quote(persona: str) -> dict:
    """Return the zero-fen quote used by the local order service."""
    _check_persona(persona)
    return {
        "persona": persona,
        "payableFen": 0,
        "mode": "free",
        "ruleVersion": "free-demo-v1",
    }


@dataclass(frozen=True)
class PriceBand:
    """A daily half-open interval with campus and optional visitor base rates."""

    start_minute: int
    end_minute: int
    electricity_fen_per_kwh: int
    service_fen_per_kwh: int
    visitor_electricity_fen_per_kwh: int | None = None
    visitor_service_fen_per_kwh: int | None = None

    def __post_init__(self) -> None:
        _check_int(self.start_minute, "费率起点（分钟）", 0, _MINUTES_PER_DAY - 1)
        _check_int(self.end_minute, "费率终点（分钟）", self.start_minute + 1, _MINUTES_PER_DAY)
        _check_int(self.electricity_fen_per_kwh, "校园电费（分/kWh）", 0)
        _check_int(self.service_fen_per_kwh, "校园服务费（分/kWh）", 0)

        visitor_electricity = self.visitor_electricity_fen_per_kwh
        visitor_service = self.visitor_service_fen_per_kwh
        if visitor_electricity is None:
            visitor_electricity = self.electricity_fen_per_kwh
        if visitor_service is None:
            visitor_service = self.service_fen_per_kwh
        _check_int(visitor_electricity, "校外电费（分/kWh）", 0)
        _check_int(visitor_service, "校外服务费（分/kWh）", 0)
        object.__setattr__(self, "visitor_electricity_fen_per_kwh", visitor_electricity)
        object.__setattr__(self, "visitor_service_fen_per_kwh", visitor_service)


@dataclass(frozen=True)
class Tariff:
    """An immutable set of daily rates and staff discount rules."""

    version: str
    timezone_offset_minutes: int
    bands: tuple[PriceBand, ...]
    staff_electricity_percent: int = 80
    staff_service_percent: int = 80

    def __post_init__(self) -> None:
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("费率版本须为非空字符串")
        _check_int(self.timezone_offset_minutes, "UTC 偏移（分钟）", -1439, 1439)
        _check_int(self.staff_electricity_percent, "教职工电费应付比例", 0, 100)
        _check_int(self.staff_service_percent, "教职工服务费应付比例", 0, 100)

        try:
            bands = tuple(self.bands)
        except TypeError as exc:
            raise ValueError("费率须提供按时间排列的时段") from exc
        expected_start = 0
        for band in bands:
            if not isinstance(band, PriceBand) or band.start_minute != expected_start:
                raise ValueError("费率时段须按时间连续排列，不得重叠或留空")
            expected_start = band.end_minute
        if expected_start != _MINUTES_PER_DAY:
            raise ValueError("费率时段须覆盖完整的 24 小时")
        object.__setattr__(self, "bands", bands)


@dataclass(frozen=True)
class MeterReading:
    """A timestamped cumulative meter value in Wh."""

    at: datetime | str
    cumulative_wh: int

    def __post_init__(self) -> None:
        reading_at = self.at
        if isinstance(reading_at, str):
            if reading_at.endswith("Z"):
                reading_at = reading_at[:-1] + "+00:00"
            try:
                reading_at = datetime.fromisoformat(reading_at)
            except ValueError as exc:
                raise ValueError("读数时间须为带时区的 ISO 8601 字符串") from exc
        if not isinstance(reading_at, datetime) or reading_at.utcoffset() is None:
            raise ValueError("读数时间须带时区")
        _check_int(self.cumulative_wh, "累计电量（Wh）", 0)
        object.__setattr__(self, "at", reading_at)


# Synthetic rates in fen/kWh for UTC+08:00. Free orders never use this tariff.
DEMO_TARIFF = Tariff(
    "sim-campus-ev-v1",
    8 * 60,
    (
        PriceBand(0, 420, 50, 20, 60, 30),
        PriceBand(420, 1020, 80, 30, 90, 40),
        PriceBand(1020, 1260, 110, 40, 120, 50),
        PriceBand(1260, 1440, 50, 20, 60, 30),
    ),
    staff_electricity_percent=100,
    staff_service_percent=80,
)
_DEMO_READINGS = (
    MeterReading("2026-12-02T20:30:00+08:00", 10_000),
    MeterReading("2026-12-02T21:00:00+08:00", 10_500),
    MeterReading("2026-12-03T00:30:00+08:00", 12_000),
)


def get_tariff_snapshot(tariff: Tariff) -> dict:
    """Return a detached, JSON-serializable copy of the complete tariff."""
    return {
        "schemaVersion": _SNAPSHOT_SCHEMA_VERSION,
        "ruleVersion": tariff.version,
        "timezoneOffsetMinutes": tariff.timezone_offset_minutes,
        "staffElectricityPercent": tariff.staff_electricity_percent,
        "staffServicePercent": tariff.staff_service_percent,
        "rounding": _ROUNDING,
        "bands": [
            {
                "startMinute": band.start_minute,
                "endMinute": band.end_minute,
                "electricityFenPerKwh": band.electricity_fen_per_kwh,
                "serviceFenPerKwh": band.service_fen_per_kwh,
                "visitorElectricityFenPerKwh": band.visitor_electricity_fen_per_kwh,
                "visitorServiceFenPerKwh": band.visitor_service_fen_per_kwh,
            }
            for band in tariff.bands
        ],
    }


def tariff_from_snapshot(snapshot: dict) -> Tariff:
    """Rebuild the tariff from saved data, without consulting the active tariff."""
    if not isinstance(snapshot, dict):
        raise ValueError("费率快照须为 JSON 对象")
    schema_version = snapshot.get("schemaVersion")
    if type(schema_version) is not int or schema_version != _SNAPSHOT_SCHEMA_VERSION:
        raise ValueError("不支持的费率快照格式版本")
    if snapshot.get("rounding") != _ROUNDING:
        raise ValueError("不支持的费率快照取整方式")

    try:
        raw_bands = snapshot["bands"]
        if not isinstance(raw_bands, list):
            raise ValueError("快照费率时段须为 JSON 数组")
        bands = []
        for band in raw_bands:
            visitor_electricity = band["visitorElectricityFenPerKwh"]
            visitor_service = band["visitorServiceFenPerKwh"]
            if visitor_electricity is None or visitor_service is None:
                raise ValueError("快照须包含明确的校外费率")
            bands.append(PriceBand(
                band["startMinute"],
                band["endMinute"],
                band["electricityFenPerKwh"],
                band["serviceFenPerKwh"],
                visitor_electricity,
                visitor_service,
            ))
        return Tariff(
            snapshot["ruleVersion"],
            snapshot["timezoneOffsetMinutes"],
            tuple(bands),
            snapshot["staffElectricityPercent"],
            snapshot["staffServicePercent"],
        )
    except (KeyError, TypeError) as exc:
        raise ValueError("费率快照缺少必要字段或字段结构错误") from exc


def _rate_numerators(persona: str, tariff: Tariff, band: PriceBand) -> tuple[int, int]:
    if persona == "staff":
        return (
            band.electricity_fen_per_kwh * tariff.staff_electricity_percent,
            band.service_fen_per_kwh * tariff.staff_service_percent,
        )
    if persona == "visitor":
        return band.visitor_electricity_fen_per_kwh * 100, band.visitor_service_fen_per_kwh * 100
    return band.electricity_fen_per_kwh * 100, band.service_fen_per_kwh * 100


def _boundaries_between(
    start: datetime, end: datetime, transition_minutes: tuple[int, ...]
) -> Iterator[datetime]:
    if not transition_minutes:
        return

    day = start.date()
    last_day = end.date()
    while True:
        midnight = datetime.combine(day, time.min, start.tzinfo)
        for minute in transition_minutes:
            boundary = midnight + timedelta(minutes=minute)
            if start < boundary < end:
                yield boundary
        if day == last_day:
            return
        day += timedelta(days=1)


def estimate_charge(persona: str, tariff: Tariff, readings: Iterable[MeterReading]) -> dict:
    """Price cumulative meter deltas and report missing tariff boundary reads."""
    _check_persona(persona)
    if not isinstance(tariff, Tariff):
        raise ValueError("试算须提供 Tariff 费率")
    try:
        meter_readings = tuple(readings)
    except TypeError as exc:
        raise ValueError("电表读数须为 MeterReading 序列") from exc
    if len(meter_readings) < 2 or any(not isinstance(reading, MeterReading) for reading in meter_readings):
        raise ValueError("至少需要两条 MeterReading 电表读数")

    local_zone = timezone(timedelta(minutes=tariff.timezone_offset_minutes))
    local_times = tuple(reading.at.astimezone(local_zone) for reading in meter_readings)
    counts = tuple(reading.cumulative_wh for reading in meter_readings)
    starts = tuple(band.start_minute for band in tariff.bands)
    rates = tuple(_rate_numerators(persona, tariff, band) for band in tariff.bands)
    transitions = tuple(start for index, start in enumerate(starts) if rates[index - 1] != rates[index])

    missing_boundaries = []
    electricity_total = service_total = 0
    for start, end, before, after in zip(local_times, local_times[1:], counts, counts[1:]):
        if start >= end:
            raise ValueError("读数时间须按实际时刻严格递增")
        if before > after:
            raise ValueError("累计电表读数下降，无法试算该段电量")
        used_wh = after - before
        if used_wh == 0:
            continue

        missing = list(_boundaries_between(start, end, transitions))
        if missing:
            missing_boundaries.extend(boundary.isoformat() for boundary in missing)
            continue

        minute = start.hour * 60 + start.minute
        electricity_rate, service_rate = rates[bisect_right(starts, minute) - 1]
        electricity_total += used_wh * electricity_rate
        service_total += used_wh * service_rate

    electricity_fen = service_fen = payable_fen = None
    if not missing_boundaries:
        electricity_fen = (electricity_total + _FEE_DIVISOR // 2) // _FEE_DIVISOR
        service_fen = (service_total + _FEE_DIVISOR // 2) // _FEE_DIVISOR
        payable_fen = electricity_fen + service_fen

    return {
        "mode": "simulation",
        "ruleVersion": tariff.version,
        "persona": persona,
        "energyWh": counts[-1] - counts[0],
        "electricityFen": electricity_fen,
        "serviceFen": service_fen,
        "payableFen": payable_fen,
        "status": "insufficient_readings" if missing_boundaries else "priced",
        "missingBoundaries": missing_boundaries,
        "tariffSnapshot": get_tariff_snapshot(tariff),
    }


def tariff_preview() -> dict:
    """Price the same synthetic meter readings for each driver persona."""
    rows = []
    for persona in _DRIVER_PERSONAS:
        result = estimate_charge(persona, DEMO_TARIFF, _DEMO_READINGS)
        if result["status"] != "priced":
            raise RuntimeError("运营预览样例缺少模拟费率分界读数")
        rows.append({
            "persona": persona,
            "energyWh": result["energyWh"],
            "electricityFen": result["electricityFen"],
            "serviceFen": result["serviceFen"],
            "totalFen": result["payableFen"],
        })
    return {
        "ruleVersion": DEMO_TARIFF.version,
        "sample": (
            "演示用电共 2,000 Wh，其中 20:30–21:00 高峰用电 500 Wh，"
            "21:00–次日 00:30 晚间用电 1,500 Wh。"
            "教职工按校园基准服务费八折，电费按校园基准价试算。"
        ),
        "rows": rows,
    }
