"""HEMS-bibliotheek voor de AlphaESS VitaPower 3600 AC.

Pure logica zonder Home Assistant-aanroepen, zodat de code ook buiten Pyscript
getest kan worden. Bewust zonder generator-expressies, yield of star-args,
omdat de Pyscript-interpreter die niet ondersteunt.

Tekenconventie in dit hele pakket:
  batterijvermogen / setpoint : + = ontladen, - = laden
  netvermogen (P1)            : + = import, - = export
"""
import json
import math
from datetime import datetime

# ---------------------------------------------------------------------------
# Modbus / hardware
# ---------------------------------------------------------------------------
HUB = "modbuspvsystem"
# Zelfde waarde als secret alphaess_modbus_slaveId (0x55). Pyscript kan
# secrets.yaml niet lezen, dus staat het adres hier.
SLAVE = 85
DISPATCH_ADDR = 0x0880
# Hillview-config heeft geen "swap": int32 gaat high word eerst.
HIGH_WORD_FIRST = True
POWER_OFFSET = 32000
# Para5 CutoffSOC: Alpha Micro Register Reference Note29: CutoffSOC(1%) * 2.5.
SOC_RAW_PER_PCT = 2.5
SOC_RAW_MAX = 250
# Para4 = 2: State of Charge control (Note7: 2, 6 en 7 zijn de gedocumenteerde waarden).
DISPATCH_MODE_SOC = 2
# Para7 (0x0889) en Para8 (0x088A): de referentie noemt 0-5 (energy flow) en 1/2 (PV switch).
# Op deze unit draaien Hillview en Omnibattery aantoonbaar met 255 en 0 (zie dispatch-historie
# tot 20-11); die waarden zijn hier overgenomen. Pas aan als AlphaESS iets anders voorschrijft.
FLOW_DIRECTION = 255
PV_SWITCH = 0
# Uit de dispatch-historie van deze unit blijkt dat Para2 het 32000-offset gebruikt
# (32000 - W laden, 32000 + W ontladen), ook al noemt de referentie dat niet.
HARD_MAX_POWER_W = 3600
POWER_ADDR = 0x0881

# Note5: toegestane omvormer-werkmodi voor dispatch (0 wait, 1 online).
WORK_MODE_NAMES = {
    0: "Wait", 1: "Online", 2: "UPS", 3: "Bypass", 4: "Fault", 5: "DC",
    6: "SelfTest", 7: "Check", 8: "Update Master", 9: "Update Slave", 10: "Update ARM",
}
WORK_MODES_OK = [0, 1]

# Note4 (batterijfout, 0x011E) en Note6 (systeemfout, 0x08D4), bits 0-16.
BATTERY_FAULT_BITS = [
    "temperatuursensor", "mos", "stroomonderbreker open", "dial-switch inconsistent",
    "slave-batterij communicatie weg", "sn ontbreekt", "master-batterij communicatie weg",
    "firmwareversies inconsistent", "meerdere masters", "mos te warm", "isolatiefout",
    "totaaldruk abnormaal", "mos feedback", "prefill mislukt", "17823 communicatie",
    "17841 communicatie", "mos-temperatuursensor",
]
SYSTEM_FAULT_BITS = [
    "netwerkkaart", "RTC", "EEPROM", "INV-communicatie", "netmeter weg", "PV-meter weg",
    "BMS weg", "UPS-batterijspanning laag", "backup overbelast", "INV slave weg",
    "INV master weg", "parallel communicatie", "parallel modus verschilt", "flash",
    "SDRAM", "extension CAN", "inverter type niet ingesteld",
]

# ---------------------------------------------------------------------------
# Regelaar
# ---------------------------------------------------------------------------
LOOP_S = 10
NOM_DEADBAND_W = 40
NOM_GAIN = 0.5
HOLDOFF_S = 12
STALE_REUSE_S = 30
MANUAL_MAX_W = 3600
DEADMAN_S = 120
REFRESH_S = 60
SOC_TARGET_MARGIN = 0.3
P1_STALE_S = 180
SENSOR_STALE_S = 90
RECOVERY_S = 30
ECHO_WAIT_S = 20
MAX_UNCONFIRMED = 3
RETRY_S = 300

# ---------------------------------------------------------------------------
# Economie en planning
# ---------------------------------------------------------------------------
CAPACITY_KWH = 12.0
RTE = 0.85
ETA = math.sqrt(RTE)
LOSS_FRACTION = 0.15
WEAR_EUR_KWH = 0.04
SOLAR_SAFETY = 0.8
EXPENSIVE_QUANTILE = 0.70
PEAK_QUANTILE = 0.90
DAY_SOLAR_START_H = 8
DAY_SOLAR_END_H = 16
COST_EPS = 0.005
MIN_COVERAGE = 0.8
HEAT_REF_C = 15.0
HEAT_SLOPE_DEFAULT_W = 31.0
HEAT_SLOPE_MAX_W = 150.0
HEAT_BASE_MIN_W = 200.0
HEAT_BASE_MAX_W = 1500.0
HEAT_MIN_DAYS = 7
TEMP_MIN_HOUR = 7
TEMP_MAX_HOUR = 15
AI_MAX_EXTRA_COST_RATIO = 0.15
AI_MAX_ATTEMPTS = 3
MODES = ["nom", "charge_grid", "hold", "discharge_grid"]

SYSTEM_PROMPT = (
    "You are the tactical planner of a home battery (AlphaESS VitaPower 3600 AC, "
    "12 kWh gross, max 3600 W, round-trip efficiency about 85%) in the Netherlands. "
    "The household has 12 Enphase micro-inverters and a dynamic hourly tariff (all-in prices "
    "in EUR/kWh, including tax and VAT). A fast local controller handles zero-on-the-meter "
    "(NOM) in real time; you only choose the mode per hour.\n"
    "Modes per hour block:\n"
    "- nom: zero-on-the-meter. PV surplus charges the battery, deficits are served by the battery.\n"
    "- hold: never discharge, but PV surplus may still charge the battery. Use it to save energy "
    "for later, more expensive hours.\n"
    "- charge_grid: force charging from the grid up to target_soc at max_power_w.\n"
    "- discharge_grid: force discharging (export) down to target_soc. Only for extreme price peaks.\n"
    "Hard rules (violations are corrected or the whole plan is rejected):\n"
    "1. Never use charge_grid in the most expensive hours (top 30% of prices).\n"
    "2. Use charge_grid only if a later hour (within 24 h) has a price above "
    "charge_price * 1.15 + 0.04 EUR/kWh.\n"
    "3. Do not use charge_grid during daytime hours (08:00-16:59) when the PV forecast is enough "
    "to fill the battery before the evening.\n"
    "4. target_soc must stay between min_soc_pct and max_soc_pct. max_power_w must not exceed "
    "max_power_w from the battery context.\n"
    "5. Keep room in the battery for expected PV surplus; do not charge from the grid when the "
    "sun will fill the battery for free.\n"
    "6. Each hour has temp_c (outdoor temperature) and load_kwh. The load already includes the extra "
    "heat-pump demand that rises when the temperature drops below the heating limit, so cold hours "
    "(especially cold nights and mornings) need more stored energy. Plan to have enough energy in the "
    "battery before cold, expensive hours and prefer charging in cheap hours before them.\n"
    "7. Return one entry for EVERY hour in the hours list, in order, using the exact start "
    "timestamp from that list as \"hour\".\n"
    "Answer with ONE strict JSON object and nothing else, in this exact shape:\n"
    "{\"plan\": [{\"hour\": \"<start timestamp>\", \"mode\": \"nom|charge_grid|hold|discharge_grid\", "
    "\"target_soc\": <number 0-100>, \"max_power_w\": <integer>, "
    "\"reasoning\": \"<Dutch, at most 2 short sentences>\"}], \"summary\": \"<Dutch, 1-2 sentences>\"}"
)


# ---------------------------------------------------------------------------
# Modbus-hulpfuncties
# ---------------------------------------------------------------------------
def split_int32(value):
    """Splits een (u)int32 in twee 16-bit woorden volgens de word-order."""
    u = int(value) & 0xFFFFFFFF
    hi = (u >> 16) & 0xFFFF
    lo = u & 0xFFFF
    if HIGH_WORD_FIRST:
        return [hi, lo]
    return [lo, hi]


def soc_to_raw(pct):
    raw = int(round(float(pct) * SOC_RAW_PER_PCT))
    return max(0, min(SOC_RAW_MAX, raw))


def build_dispatch_block(power_w, cutoff_soc_pct, time_s=DEADMAN_S):
    """Blok van 11 registers 0x0880-0x088A (start, actief, reactief, modus, SoC, tijd, flow, PV)."""
    power = int(round(power_w))
    power = max(-HARD_MAX_POWER_W, min(HARD_MAX_POWER_W, power))
    block = [1]
    block += split_int32(POWER_OFFSET + power)
    block += split_int32(POWER_OFFSET)
    block += [DISPATCH_MODE_SOC, soc_to_raw(cutoff_soc_pct)]
    block += split_int32(int(time_s))
    block += [FLOW_DIRECTION, PV_SWITCH]
    return block


def build_power_words(power_w):
    """Alleen Para2 (0x0881-0x0882), om het vermogen tijdens een lopende dispatch bij te stellen."""
    power = int(round(power_w))
    power = max(-HARD_MAX_POWER_W, min(HARD_MAX_POWER_W, power))
    return split_int32(POWER_OFFSET + power)


def decode_fault(value, names):
    """Zet een foutbitveld om in leesbare tekst."""
    code = int(value)
    found = []
    for bit in range(32):
        if code & (1 << bit):
            if bit < len(names):
                found.append(names[bit])
            else:
                found.append("bit %d" % bit)
    return ", ".join(found)


def build_exit_block():
    """Dispatch stoppen en terug naar de eigen modus van de omvormer (zelfde als Hillview Reset)."""
    block = [0]
    block += split_int32(POWER_OFFSET)
    block += split_int32(POWER_OFFSET)
    block += [0, 0]
    block += split_int32(90)
    block += [FLOW_DIRECTION, 0]
    return block


# ---------------------------------------------------------------------------
# Tijd en data-parsing
# ---------------------------------------------------------------------------
def parse_dt(value):
    return datetime.fromisoformat(str(value))


def hour_of(ts, tz):
    return datetime.fromtimestamp(ts, tz).hour


def hour_floor(dt):
    return dt.replace(minute=0, second=0, microsecond=0)


def ts_of(dt):
    return int(hour_floor(dt).timestamp())


def parse_prices(forecast):
    """Zonneplan-attribuut forecast: electricity_price is een geheel getal x 10^7 (all-in EUR/kWh)."""
    out = {}
    for item in forecast or []:
        try:
            start = parse_dt(item.get("start_date") or item.get("datetime"))
            price = float(item["electricity_price"]) / 10000000.0
        except Exception:
            continue
        out[ts_of(start)] = round(price, 5)
    return out


def parse_pv_hourly(detailed_hourly):
    """Solcast-attribuut detailedHourly: pv_estimate is kWh per uur."""
    out = {}
    for item in detailed_hourly or []:
        try:
            ts = ts_of(parse_dt(item["period_start"]))
            out[ts] = out.get(ts, 0.0) + float(item["pv_estimate"])
        except Exception:
            continue
    return out


def load_w_for_hour(hour, night_w, day_w):
    if hour >= 23 or hour < 7:
        return float(night_w)
    return float(day_w)


def hourly_temps(now, daily, horizon_h=72):
    """Uurtemperatuur (ts -> graden C) uit een dagvoorspelling met min en max per dag.

    Minimum rond 07:00 en maximum rond 15:00, halve cosinus ertussen.
    """
    points = []
    for item in daily or []:
        try:
            day = parse_dt(item["datetime"])
            tmax = float(item["temperature"])
            tmin = float(item.get("templow", tmax))
        except Exception:
            continue
        base = day.replace(hour=0, minute=0, second=0, microsecond=0)
        points.append((int(base.timestamp()) + TEMP_MIN_HOUR * 3600, tmin))
        points.append((int(base.timestamp()) + TEMP_MAX_HOUR * 3600, tmax))
    points.sort()
    out = {}
    if len(points) < 2:
        return out
    start_ts = ts_of(now)
    for i in range(horizon_h):
        ts = start_ts + 3600 * i
        if ts <= points[0][0]:
            out[ts] = points[0][1]
        elif ts >= points[-1][0]:
            out[ts] = points[-1][1]
        else:
            for j in range(len(points) - 1):
                t0 = points[j][0]
                t1 = points[j + 1][0]
                if t0 <= ts <= t1:
                    frac = (ts - t0) / float(t1 - t0)
                    w = (1.0 - math.cos(math.pi * frac)) / 2.0
                    out[ts] = points[j][1] + (points[j + 1][1] - points[j][1]) * w
                    break
    return out


def heat_deficit(temp_c, ref_c):
    if temp_c is None:
        return 0.0
    return max(0.0, float(ref_c) - float(temp_c))


def fit_heating(days, ref_c):
    """Lineaire fit dagverbruik (kWh) tegen stookgraden. days = [(temp_c, kwh)]. Geeft dict of None."""
    pts = []
    for d in days:
        pts.append((heat_deficit(d[0], ref_c), float(d[1])))
    n = len(pts)
    if n < HEAT_MIN_DAYS:
        return None
    mx = sum([p[0] for p in pts]) / n
    my = sum([p[1] for p in pts]) / n
    sxx = sum([(p[0] - mx) ** 2 for p in pts])
    if sxx < 1.0:
        return None
    sxy = sum([(p[0] - mx) * (p[1] - my) for p in pts])
    b = sxy / sxx
    a = my - b * mx
    ss_res = sum([(p[1] - (a + b * p[0])) ** 2 for p in pts])
    ss_tot = sum([(p[1] - my) ** 2 for p in pts])
    r2 = 0.0
    if ss_tot > 0:
        r2 = 1.0 - ss_res / ss_tot
    slope_w = b / 24.0 * 1000.0
    base_w = a / 24.0 * 1000.0
    if slope_w <= 0:
        return None
    return {
        "base_w": round(min(HEAT_BASE_MAX_W, max(HEAT_BASE_MIN_W, base_w))),
        "slope_w": round(min(HEAT_SLOPE_MAX_W, slope_w), 1),
        "ref_c": float(ref_c),
        "r2": round(r2, 2),
        "days": n,
    }


def build_rows(now, prices, pv, night_w, day_w, max_hours=48, temps=None, heat=None):
    """Uurrijen vanaf het huidige uur zolang er prijzen zijn.

    Met temps en heat wordt het verbruik temperatuurafhankelijk: een basis (volgens de
    nacht/dag-verhouding) plus stookvraag die oploopt onder de stookgrens.
    """
    start_ts = ts_of(now)
    tz = now.tzinfo
    avg_nd = (8.0 * float(night_w) + 16.0 * float(day_w)) / 24.0
    if avg_nd <= 0:
        avg_nd = 1.0
    rows = []
    for i in range(max_hours):
        ts = start_ts + 3600 * i
        if ts not in prices:
            break
        dt = datetime.fromtimestamp(ts, tz)
        temp = None
        if temps is not None and ts in temps:
            temp = temps[ts]
        if heat is not None and temp is not None:
            shape = load_w_for_hour(dt.hour, night_w, day_w) / avg_nd
            load_w = float(heat["base_w"]) * shape + float(heat["slope_w"]) * heat_deficit(temp, heat["ref_c"])
        else:
            load_w = load_w_for_hour(dt.hour, night_w, day_w)
        row = {
            "ts": ts,
            "dt": dt,
            "start": dt.isoformat(),
            "hour": dt.hour,
            "price": prices[ts],
            "pv_kwh": round(pv.get(ts, 0.0), 4),
            "load_kwh": round(load_w / 1000.0, 4),
            "temp_c": None,
        }
        if temp is not None:
            row["temp_c"] = round(temp, 1)
        rows.append(row)
    return rows


def percentile(values, q):
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = int(math.floor(q * (len(ordered) - 1)))
    return ordered[idx]


def mean(values):
    if not values:
        return 0.0
    return sum(values) / len(values)


# ---------------------------------------------------------------------------
# Simulatie
# ---------------------------------------------------------------------------
def step(soc_kwh, row, mode, target_soc, pmax_w, min_soc, max_soc):
    """Een uur simuleren. Geeft (nieuwe soc kWh, import kWh, export kWh, laden kWh, ontladen kWh)."""
    cap = CAPACITY_KWH
    lo = min_soc / 100.0 * cap
    hi = max_soc / 100.0 * cap
    pmax = min(float(pmax_w), float(HARD_MAX_POWER_W)) / 1000.0
    net = row["pv_kwh"] * SOLAR_SAFETY - row["load_kwh"]
    ch = 0.0
    dis = 0.0
    if mode == "charge_grid":
        tgt = min(hi, target_soc / 100.0 * cap)
        ch = min(pmax, max(0.0, (tgt - soc_kwh) / ETA))
    elif mode == "discharge_grid":
        tgt = max(lo, target_soc / 100.0 * cap)
        dis = min(pmax, max(0.0, (soc_kwh - tgt) * ETA))
    else:
        if net > 0:
            ch = min(net, pmax, max(0.0, (hi - soc_kwh) / ETA))
        elif mode == "nom":
            dis = min(-net, pmax, max(0.0, (soc_kwh - lo) * ETA))
    bus = net + dis - ch
    imp = max(0.0, -bus)
    exp = max(0.0, bus)
    new_soc = soc_kwh + ch * ETA - dis / ETA
    return new_soc, imp, exp, ch, dis


def plan_cost(rows, plan, soc0, min_soc, max_soc, feed_factor):
    """Totale kosten van een plan (EUR) met eindwaarde voor opgeslagen energie."""
    cap = CAPACITY_KWH
    soc = soc0 / 100.0 * cap
    lo = min_soc / 100.0 * cap
    cost = 0.0
    socs = []
    for i in range(len(rows)):
        row = rows[i]
        slot = plan[i]
        soc, imp, exp, ch, dis = step(soc, row, slot["mode"], slot["target_soc"], slot["max_power_w"], min_soc, max_soc)
        cost += imp * row["price"] - exp * row["price"] * feed_factor + dis * WEAR_EUR_KWH
        socs.append(round(soc / cap * 100.0, 1))
    p_term = mean([r["price"] for r in rows]) * 0.9
    cost -= max(0.0, soc - lo) * ETA * p_term
    return cost, socs


def spread_ok(rows, i, window=24):
    """Prijsspread-eis: later uur duurder dan laadprijs * (1 + 15%) + EUR 0,04."""
    p = rows[i]["price"]
    limit = p * (1.0 + LOSS_FRACTION) + WEAR_EUR_KWH
    for j in range(i + 1, min(len(rows), i + 1 + window)):
        if rows[j]["price"] > limit:
            return True
    return False


def solar_covers(rows, i, soc_kwh, max_soc):
    """True als het verwachte zonoverschot de rest van de dag de batterij vult."""
    day = rows[i]["dt"].date()
    room = max(0.0, max_soc / 100.0 * CAPACITY_KWH - soc_kwh)
    surplus = 0.0
    for j in range(i, len(rows)):
        if rows[j]["dt"].date() != day:
            break
        surplus += max(0.0, rows[j]["pv_kwh"] * SOLAR_SAFETY - rows[j]["load_kwh"])
    return surplus >= (room / ETA) * 1.1


# ---------------------------------------------------------------------------
# Deterministische fallback-planner
# ---------------------------------------------------------------------------
def _reason_for(slot, row, expensive, peak_price):
    mode = slot["mode"]
    price = row["price"]
    if mode == "charge_grid":
        return "Goedkoop uur (%.3f EUR/kWh): laden uit het net voor duurdere uren later (tot %.3f EUR/kWh)." % (price, peak_price)
    if mode == "hold":
        return "Niet ontladen: later is stroom duurder (tot %.3f EUR/kWh), dus energie bewaren." % peak_price
    if row["pv_kwh"] * SOLAR_SAFETY > row["load_kwh"]:
        return "Zonoverschot laadt de batterij; nul-op-de-meter."
    if expensive:
        return "Duur uur (%.3f EUR/kWh): batterij dekt het huisverbruik." % price
    return "Nul-op-de-meter: batterij dekt het huisverbruik."


def fallback_plan(rows, soc0, min_soc, max_soc, max_power_w, feed_factor):
    """Nul-op-de-meter als basis, netladen en hold alleen als de totale kosten aantoonbaar dalen."""
    n = len(rows)
    plan = []
    for r in rows:
        plan.append({"mode": "nom", "target_soc": float(max_soc), "max_power_w": int(max_power_w)})
    if n == 0:
        return plan, [], 0.0
    best, socs = plan_cost(rows, plan, soc0, min_soc, max_soc, feed_factor)
    expensive_limit = percentile([r["price"] for r in rows], EXPENSIVE_QUANTILE)
    order = [pair[1] for pair in sorted([(rows[k]["price"], k) for k in range(n)])]

    for round_no in range(3):
        for i in order:
            if plan[i]["mode"] != "nom":
                continue
            if round_no == 1:
                candidate = {"mode": "hold", "target_soc": float(max_soc), "max_power_w": int(max_power_w)}
            else:
                if rows[i]["price"] >= expensive_limit:
                    continue
                if not spread_ok(rows, i):
                    continue
                candidate = {"mode": "charge_grid", "target_soc": float(max_soc), "max_power_w": int(max_power_w)}
            old = plan[i]
            plan[i] = candidate
            cost, socs_try = plan_cost(rows, plan, soc0, min_soc, max_soc, feed_factor)
            if cost < best - COST_EPS:
                best = cost
                socs = socs_try
            else:
                plan[i] = old

    for i in range(n - 1, -1, -1):
        if plan[i]["mode"] == "nom":
            continue
        old = plan[i]
        plan[i] = {"mode": "nom", "target_soc": float(max_soc), "max_power_w": int(max_power_w)}
        cost, socs_try = plan_cost(rows, plan, soc0, min_soc, max_soc, feed_factor)
        if cost > best + COST_EPS * 0.2:
            plan[i] = old
        else:
            best = cost

    cost, socs = plan_cost(rows, plan, soc0, min_soc, max_soc, feed_factor)
    for i in range(n):
        slot = plan[i]
        slot["target_soc"] = float(round(max(float(min_soc), min(float(max_soc), socs[i]))))
        later = [rows[j]["price"] for j in range(i + 1, min(n, i + 25))]
        peak_price = max(later) if later else rows[i]["price"]
        slot["reasoning"] = _reason_for(slot, rows[i], rows[i]["price"] >= expensive_limit, peak_price)
    return plan, socs, cost


# ---------------------------------------------------------------------------
# LLM-antwoord valideren
# ---------------------------------------------------------------------------
def extract_json(text):
    """Haalt het JSON-object uit een modelantwoord (ook als er codeblokken omheen staan)."""
    s = str(text).strip()
    if s.startswith("```"):
        s = s.strip("`")
        if s.lower().startswith("json"):
            s = s[4:]
        s = s.strip()
    first = s.find("{")
    last = s.rfind("}")
    if first < 0 or last <= first:
        raise ValueError("geen JSON-object in antwoord")
    return json.loads(s[first:last + 1])


def _is_number(value):
    return type(value) in (int, float)


def _fail(message):
    return {"ok": False, "error": message, "warnings": [], "plan": None}


def validate_plan(raw, rows, soc0, min_soc, max_soc, max_power_w, allow_grid_discharge):
    """Valideert schema, datatypes en logische grenzen. Geeft {ok, error, warnings, plan}."""
    n = len(rows)
    if n == 0:
        return _fail("geen horizon (prijzen ontbreken)")
    if not isinstance(raw, dict):
        return _fail("antwoord is geen JSON-object")
    items = raw.get("plan")
    if not isinstance(items, list) or len(items) == 0:
        return _fail("veld plan ontbreekt of is leeg")

    tz = rows[0]["dt"].tzinfo
    known = {}
    for r in rows:
        known[r["ts"]] = True
    warnings = []
    by_ts = {}
    for idx in range(len(items)):
        item = items[idx]
        if not isinstance(item, dict):
            return _fail("planitem %d is geen object" % idx)
        for key in ["hour", "mode", "target_soc", "max_power_w", "reasoning"]:
            if key not in item:
                return _fail("planitem %d mist veld %s" % (idx, key))
        mode = item["mode"]
        if not isinstance(mode, str) or mode not in MODES:
            return _fail("planitem %d heeft ongeldige mode" % idx)
        target = item["target_soc"]
        power = item["max_power_w"]
        if not _is_number(target) or target < 0 or target > 100:
            return _fail("planitem %d heeft ongeldige target_soc" % idx)
        if not _is_number(power) or power < 0:
            return _fail("planitem %d heeft ongeldige max_power_w" % idx)
        reasoning = item["reasoning"]
        if not isinstance(reasoning, str) or len(reasoning.strip()) == 0:
            return _fail("planitem %d heeft geen reasoning" % idx)
        try:
            dt = parse_dt(item["hour"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            ts = ts_of(dt)
        except Exception:
            return _fail("planitem %d heeft ongeldige hour" % idx)
        if ts not in known:
            warnings.append("uur buiten horizon genegeerd: %s" % item["hour"])
            continue
        if ts in by_ts:
            warnings.append("dubbel uur genegeerd: %s" % item["hour"])
            continue
        by_ts[ts] = {
            "mode": mode,
            "target_soc": float(target),
            "max_power_w": float(power),
            "reasoning": reasoning.strip()[:240],
        }

    if len(by_ts) < MIN_COVERAGE * n:
        return _fail("plan dekt slechts %d van %d uren" % (len(by_ts), n))

    prices = [r["price"] for r in rows]
    expensive_limit = percentile(prices, EXPENSIVE_QUANTILE)
    peak_limit = percentile(prices, PEAK_QUANTILE)
    cap = CAPACITY_KWH
    soc = soc0 / 100.0 * cap
    plan = []
    violations = 0
    for i in range(n):
        row = rows[i]
        slot = by_ts.get(row["ts"])
        if slot is None:
            slot = {"mode": "nom", "target_soc": float(max_soc), "max_power_w": float(max_power_w),
                    "reasoning": "Geen advies van het model voor dit uur; nul-op-de-meter."}
            warnings.append("uur %s aangevuld met nom" % row["start"])
        if slot["max_power_w"] > max_power_w:
            slot["max_power_w"] = float(max_power_w)
        if slot["target_soc"] < min_soc:
            slot["target_soc"] = float(min_soc)
        if slot["target_soc"] > max_soc:
            slot["target_soc"] = float(max_soc)

        mode = slot["mode"]
        if mode == "charge_grid":
            problem = None
            if row["price"] >= expensive_limit:
                problem = "netladen in duur uur geblokkeerd"
            elif not spread_ok(rows, i):
                problem = "netladen zonder voldoende prijsspread geblokkeerd"
            elif DAY_SOLAR_START_H <= row["hour"] <= DAY_SOLAR_END_H and solar_covers(rows, i, soc, max_soc):
                problem = "netladen overdag geblokkeerd: zon vult de batterij"
            if problem is not None:
                violations += 1
                warnings.append("%s (%s)" % (problem, row["start"]))
                slot["mode"] = "nom"
                slot["reasoning"] = "Netladen geblokkeerd door veiligheidsregel; nul-op-de-meter."
        elif mode == "discharge_grid":
            problem = None
            if not allow_grid_discharge:
                problem = "ontladen naar net niet toegestaan"
            elif row["price"] < peak_limit:
                problem = "ontladen naar net buiten prijspiek geblokkeerd"
            if problem is not None:
                violations += 1
                warnings.append("%s (%s)" % (problem, row["start"]))
                slot["mode"] = "nom"
                slot["reasoning"] = "Ontladen naar het net geblokkeerd door veiligheidsregel; nul-op-de-meter."

        soc, imp, exp, ch, dis = step(soc, row, slot["mode"], slot["target_soc"], slot["max_power_w"], min_soc, max_soc)
        plan.append(slot)

    if violations > max(3, int(0.25 * n)):
        return {"ok": False, "error": "te veel regelovertredingen (%d)" % violations, "warnings": warnings, "plan": None}
    return {"ok": True, "error": "", "warnings": warnings, "plan": plan}


# ---------------------------------------------------------------------------
# Plan -> opgeslagen slots
# ---------------------------------------------------------------------------
def finalize_slots(rows, plan, soc0, min_soc, max_soc, feed_factor):
    cost, socs = plan_cost(rows, plan, soc0, min_soc, max_soc, feed_factor)
    slots = []
    for i in range(len(rows)):
        target = plan[i]["target_soc"]
        if plan[i]["mode"] in ("nom", "hold"):
            # Bij nom en hold is de doel-SoC alleen informatief: toon het verwachte verloop.
            target = socs[i]
        slots.append({
            "start": rows[i]["start"],
            "ts": rows[i]["ts"],
            "mode": plan[i]["mode"],
            "target_soc": round(target, 1),
            "max_power_w": int(round(plan[i]["max_power_w"])),
            "reasoning": plan[i]["reasoning"],
            "planned_soc": socs[i],
            "price": rows[i]["price"],
            "temp_c": rows[i].get("temp_c"),
            "load_w": int(round(rows[i]["load_kwh"] * 1000.0)),
        })
    return slots, cost


def find_slot(slots, now_ts):
    for s in slots or []:
        if s["ts"] <= now_ts < s["ts"] + 3600:
            return s
    return None


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------
def build_context(now, rows, soc, min_soc, max_soc, max_power_w, night_w, day_w, feed_factor, totals, weather=None):
    cap = CAPACITY_KWH
    hours = []
    for r in rows:
        item = {"start": r["start"], "price": r["price"], "pv_kwh": r["pv_kwh"], "load_kwh": r["load_kwh"]}
        if r.get("temp_c") is not None:
            item["temp_c"] = r["temp_c"]
        hours.append(item)
    return {
        "now": now.isoformat(),
        "battery": {
            "soc_pct": round(soc, 1),
            "capacity_kwh_gross": cap,
            "min_soc_pct": min_soc,
            "max_soc_pct": max_soc,
            "usable_kwh_now": round(max(0.0, (soc - min_soc) / 100.0 * cap), 2),
            "free_kwh_to_max": round(max(0.0, (max_soc - soc) / 100.0 * cap), 2),
            "max_power_w": int(max_power_w),
            "round_trip_efficiency": RTE,
            "wear_eur_per_kwh": WEAR_EUR_KWH,
        },
        "household": {"avg_night_load_w": night_w, "avg_day_load_w": day_w, "night_hours": "23:00-06:59"},
        "feed_in_price_factor": feed_factor,
        "pv_forecast_totals_kwh": totals,
        "weather": weather,
        "hours": hours,
    }


def build_messages(context):
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(context, separators=(",", ":"))},
    ]


# ---------------------------------------------------------------------------
# Real-time beslissing
# ---------------------------------------------------------------------------
def clamp_power(target, max_charge_w, max_discharge_w, soc, min_soc, max_soc):
    t = float(target)
    if t > 0:
        t = min(t, float(max_discharge_w))
        if soc <= min_soc:
            t = 0.0
    elif t < 0:
        t = max(t, -float(max_charge_w))
        if soc >= max_soc:
            t = 0.0
    return int(round(t))


def decide(mode, soc, batt_w, p1_w, max_charge_w, max_discharge_w, min_soc, max_soc, slot_power_w, slot_target):
    """Geeft (setpoint W, cutoff-SoC %, label). Setpoint + = ontladen, - = laden.

    mode: nom | hold | charge_grid | discharge_grid | force_charge
    """
    nom_target = float(batt_w) + NOM_GAIN * float(p1_w)
    label = mode
    raw = nom_target
    if mode == "hold":
        raw = min(nom_target, 0.0)
    elif mode == "charge_grid" or mode == "force_charge":
        goal = float(max_soc)
        if mode == "charge_grid":
            goal = min(float(max_soc), float(slot_target))
        if soc >= goal - SOC_TARGET_MARGIN:
            raw = min(nom_target, 0.0)
            label = "hold"
        else:
            raw = -min(float(slot_power_w), float(max_charge_w))
    elif mode == "discharge_grid":
        goal = max(float(min_soc), float(slot_target))
        if soc <= goal + SOC_TARGET_MARGIN:
            raw = nom_target
            label = "nom"
        else:
            raw = min(float(slot_power_w), float(max_discharge_w))
    power = clamp_power(raw, max_charge_w, max_discharge_w, soc, min_soc, max_soc)
    if power > 0:
        cutoff = float(min_soc)
        if mode == "discharge_grid" and label == mode:
            cutoff = max(float(min_soc), float(slot_target))
    else:
        cutoff = float(max_soc)
        if mode in ("charge_grid",) and label == mode:
            cutoff = min(float(max_soc), float(slot_target))
    return power, cutoff, label


# ---------------------------------------------------------------------------
# Modelkeuze (OpenRouter): capabele, kleine modellen binnen een prijsband rond Haiku
# ---------------------------------------------------------------------------
MODEL_DEFAULT = "anthropic/claude-haiku-5.5"
MODEL_BAND_LOW = 0.5
MODEL_BAND_HIGH = 2.5
MODEL_MIN_CONTEXT = 128000
MODEL_CREATED_AFTER = 1748736000
MODEL_ALLOW = (
    "anthropic/claude-haiku-",
    "openai/gpt-5-nano", "openai/gpt-5-mini", "openai/gpt-5.4-nano", "openai/gpt-5.6-luna",
    "openai/gpt-6-luna",
    "google/gemini-2.5-flash", "google/gemini-3.5-flash-lite", "google/gemini-3.6-flash",
    "deepseek/deepseek-v4", "deepseek/deepseek-v3.2",
    "qwen/qwen3.8-flash", "qwen/qwen3.6-flash", "qwen/qwen3-235b-a22b-2507", "qwen/qwen3.5-35b-a3b",
    "mistralai/mistral-small",
)
MODEL_DENY = (
    "image", "audio", "embed", "guard", "batch", "codex", "free", "vision", "tts",
    "transcribe", "realtime", "search", "moderation", "rerank", "preview", "coder",
    "omni", "-vl", "reasoning", "thinking", "-pro", "exp", "terminus",
)


def _blended(model):
    p = model.get("pricing") or {}
    try:
        return (float(p["prompt"]) + float(p["completion"])) / 2.0 * 1000000.0
    except Exception:
        return None


def select_models(catalog):
    """Geeft (opties gesorteerd op prijs, haiku-prijs per miljoen) uit de OpenRouter-catalogus."""
    base = None
    for m in catalog:
        if m.get("id") == MODEL_DEFAULT:
            base = _blended(m)
    if base is None or base <= 0:
        base = 0.3
    low = MODEL_BAND_LOW * base
    high = MODEL_BAND_HIGH * base
    found = []
    for m in catalog:
        mid = str(m.get("id") or "")
        if mid.startswith("~") or ":" in mid:
            continue
        if not mid.startswith(MODEL_ALLOW) and mid != MODEL_DEFAULT:
            continue
        denied = False
        for d in MODEL_DENY:
            if d in mid:
                denied = True
        if denied:
            continue
        sp = m.get("supported_parameters") or []
        if "response_format" not in sp and "structured_outputs" not in sp:
            continue
        outs = (m.get("architecture") or {}).get("output_modalities") or ["text"]
        if "text" not in outs:
            continue
        if (m.get("context_length") or 0) < MODEL_MIN_CONTEXT:
            continue
        if (m.get("created") or 0) < MODEL_CREATED_AFTER and mid != MODEL_DEFAULT:
            continue
        price = _blended(m)
        if price is None:
            continue
        if mid == MODEL_DEFAULT or low <= price <= high:
            found.append((price, mid))
    found.sort()
    options = []
    for item in found:
        options.append(item[1])
    return options, base
