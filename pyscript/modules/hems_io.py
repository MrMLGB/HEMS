"""I/O-helpers voor HEMS: state lezen, Modbus schrijven, statistieken ophalen.

Gebruikt de Pyscript-ingebouwde objecten state, service en log.
"""
from datetime import datetime, timedelta
from homeassistant.util import dt as dt_util

import hems_lib as H


def num(entity_id, default=None):
    """Numerieke state of default bij ontbrekend/unknown/unavailable."""
    try:
        value = state.get(entity_id)
    except NameError:
        return default
    if value is None or value in ("unknown", "unavailable", "none", ""):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def text(entity_id, default=""):
    try:
        value = state.get(entity_id)
    except NameError:
        return default
    if value is None or value in ("unknown", "unavailable"):
        return default
    return str(value)


def attrs(entity_id):
    try:
        found = state.getattr(entity_id)
    except NameError:
        return {}
    if found is None:
        return {}
    return found


def age_s(entity_id):
    """Seconden sinds de laatste meting (last_reported), ook als de waarde gelijk blijft."""
    try:
        updated = state.get(entity_id + ".last_reported")
    except NameError:
        return None
    if updated is None:
        return None
    return (dt_util.utcnow() - updated).total_seconds()


def write_block(block):
    """Schrijft het dispatch-blok (0x0880 e.v.) via de bestaande Hillview-hub."""
    service.call(
        "modbus",
        "write_register",
        hub=H.HUB,
        slave=H.SLAVE,
        address=H.DISPATCH_ADDR,
        value=block,
        blocking=False,
    )


def write_power(power_w):
    """Snelle route: alleen het actieve vermogen (0x0881) bijstellen terwijl dispatch loopt."""
    service.call(
        "modbus",
        "write_register",
        hub=H.HUB,
        slave=H.SLAVE,
        address=H.POWER_ADDR,
        value=H.build_power_words(power_w),
        blocking=False,
    )


def _to_dt(value, tz):
    if value is None:
        return None
    if type(value) in (int, float):
        seconds = value / 1000.0 if value > 100000000000 else float(value)
        return datetime.fromtimestamp(seconds, tz)
    parsed = dt_util.parse_datetime(str(value))
    if parsed is None:
        return None
    return parsed.astimezone(tz)


def daily_forecast(entity_id="weather.buienradar"):
    """Dagvoorspelling (min en max per dag) van een weer-entiteit, of een lege lijst."""
    try:
        result = service.call(
            "weather",
            "get_forecasts",
            entity_id=entity_id,
            type="daily",
            return_response=True,
        )
        return result[entity_id]["forecast"]
    except Exception as exc:
        log.warning("hems: weersvoorspelling niet beschikbaar: %s" % exc)
        return []


HEAT_STAT_PLUS = [
    "sensor.verbruik_net_daltarief",
    "sensor.verbruik_net_piektarief",
    "sensor.alphaess_total_energy_discharge_battery",
]
HEAT_STAT_MIN = [
    "sensor.teruglevering_net_dal",
    "sensor.teruglevering_net_piek",
    "sensor.alphaess_total_energy_charge_battery",
]
HEAT_STAT_PV = "sensor.envoy_122041077593_lifetime_energy_production"
HEAT_STAT_TEMP = "sensor.daikinap71457_climatecontrol_outdoor_temperature"


def calibrate_heating(now, ref_c, days=21):
    """Fit dagverbruik tegen buitentemperatuur uit de langetermijnstatistieken, of None.

    Dagverbruik = import - export + PV - batterij laden + batterij ontladen (kWh).
    """
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=days)
    ids = HEAT_STAT_PLUS + HEAT_STAT_MIN + [HEAT_STAT_PV, HEAT_STAT_TEMP]
    try:
        result = service.call(
            "recorder",
            "get_statistics",
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            statistic_ids=ids,
            period="day",
            types=["change", "mean"],
            return_response=True,
        )
        stats = result["statistics"]
    except Exception as exc:
        log.warning("hems: kalibratie statistieken niet beschikbaar: %s" % exc)
        return None

    per_day = {}
    for stat_id in ids:
        for item in stats.get(stat_id, []):
            key = str(item.get("start"))
            if key not in per_day:
                per_day[key] = {}
            if stat_id == HEAT_STAT_TEMP:
                per_day[key][stat_id] = item.get("mean")
            else:
                per_day[key][stat_id] = item.get("change")

    points = []
    for key in per_day:
        row = per_day[key]
        day_start = dt_util.parse_datetime(key)
        if day_start is None or day_start >= end:
            continue
        ok = True
        for stat_id in ids:
            if row.get(stat_id) is None:
                ok = False
        if not ok:
            continue
        kwh = 0.0
        for stat_id in HEAT_STAT_PLUS:
            kwh += float(row[stat_id])
        for stat_id in HEAT_STAT_MIN:
            kwh -= float(row[stat_id])
        kwh += float(row[HEAT_STAT_PV]) / 1000.0
        if kwh < 3.0 or kwh > 80.0:
            continue
        points.append((float(row[HEAT_STAT_TEMP]), kwh))
    return H.fit_heating(points, ref_c)


def stats_profile(now, night_default, day_default, days=14):
    """Gemiddeld nacht- en dagverbruik (W) uit langetermijnstatistieken, anders de helper-waarden."""
    tz = now.tzinfo
    end = dt_util.utcnow()
    start = end - timedelta(days=days)
    for stat_id in ["sensor.hems_huisverbruik"]:
        try:
            result = service.call(
                "recorder",
                "get_statistics",
                start_time=start.isoformat(),
                end_time=end.isoformat(),
                statistic_ids=[stat_id],
                period="hour",
                types=["mean"],
                return_response=True,
            )
            rows = result["statistics"].get(stat_id, [])
        except Exception as exc:
            log.warning("hems: statistieken van %s niet beschikbaar: %s" % (stat_id, exc))
            continue
        night = []
        day = []
        for item in rows:
            try:
                when = _to_dt(item.get("start"), tz)
                mean = item.get("mean")
                if when is None or mean is None:
                    continue
                if when.hour >= 23 or when.hour < 7:
                    night.append(float(mean))
                else:
                    day.append(float(mean))
            except Exception:
                continue
        if len(night) >= 24 and len(day) >= 48:
            return round(sum(night) / len(night)), round(sum(day) / len(day)), stat_id
    return night_default, day_default, "helpers"
