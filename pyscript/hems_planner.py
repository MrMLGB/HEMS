"""HEMS laag 1: tactische dagplanning via OpenRouter, met deterministische fallback.

Service: pyscript.hems_replan (aangeroepen door automations op 06:30, 14:15 en 22:30
en door de dashboardknop). Het plan wordt gepubliceerd in sensor.hems_plan en
bewaard in /config/hems_plan.json zodat het een herstart overleeft.
"""
import json
import requests
from pathlib import Path
from homeassistant.util import dt as dt_util

import hems_lib as H
import hems_io as IO

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "anthropic/claude-haiku-5.5"
PLAN_FILE = "/config/hems_plan.json"
PRICE_ENTITY = "sensor.zonneplan_current_electricity_tariff"
PV_ENTITIES = [
    "sensor.solcast_pv_forecast_voorspelling_vandaag",
    "sensor.solcast_pv_forecast_voorspelling_morgen",
]
WEATHER_ENTITY = "weather.buienradar"
PLAN_ENTITY = "sensor.hems_plan"
REASON_ENTITY = "sensor.hems_ai_redenering"
PLANNING_STATUS_ENTITY = "input_text.hems_planning_status"
PLANNING_IDLE_TEXT = "Gereed"


def _publish(attributes, state_text):
    attributes["friendly_name"] = "HEMS plan"
    attributes["icon"] = "mdi:calendar-clock"
    state.set(PLAN_ENTITY, state_text, new_attributes=attributes)
    slots = attributes.get("slots") or []
    now_ts = int(dt_util.now().timestamp())
    current = H.find_slot(slots, now_ts)
    summary = attributes.get("summary") or ""
    reason = summary
    if current is not None:
        reason = current["reasoning"]
    state.set(
        REASON_ENTITY,
        str(reason)[:250],
        new_attributes={
            "friendly_name": "HEMS AI-redenering",
            "icon": "mdi:robot-outline",
            "summary": summary,
            "source": attributes.get("source"),
            "generated": attributes.get("generated"),
            "slot_start": current["start"] if current is not None else None,
        },
    )


def _save(attributes):
    try:
        task.executor(Path(PLAN_FILE).write_text, json.dumps(attributes))
    except Exception as exc:
        log.warning("hems: plan niet opgeslagen: %s" % exc)


def _set_planning_status(text):
    try:
        service.call("input_text", "set_value", entity_id=PLANNING_STATUS_ENTITY, value=str(text)[:100])
    except Exception as exc:
        log.warning("hems: planningsstatus niet bijgewerkt: %s" % exc)


def _add_usage(total, new):
    out = dict(total)
    for key in new:
        value = new[key]
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, (int, float)):
            out[key] = out.get(key, 0) + value
        elif isinstance(value, dict):
            prev = out.get(key)
            if isinstance(prev, dict):
                out[key] = _add_usage(prev, value)
            else:
                out[key] = value
        else:
            out[key] = value
    return out


def _call_openrouter(model, context, feedback=""):
    key = pyscript.config.get("openrouter_api_key")
    if not key:
        raise ValueError("geen openrouter_api_key in de pyscript-configuratie")
    messages = H.build_messages(context)
    if feedback:
        messages.append({
            "role": "user",
            "content": (
                "Je vorige antwoord is afgekeurd: %s. Geef nu een volledig geldig JSON-object "
                "met een veld plan (één item per uur in de horizon, elk met hour, mode, "
                "target_soc, max_power_w en reasoning) en een veld summary." % feedback
            ),
        })
    body = {
        "model": model,
        "messages": messages,
        "response_format": {"type": "json_object"},
        "temperature": 0.2,
        "max_tokens": 10000,
    }
    headers = {
        "Authorization": "Bearer " + str(key),
        "Content-Type": "application/json",
        "HTTP-Referer": "https://www.home-assistant.io",
        "X-Title": "HA HEMS VitaPower",
    }
    resp = task.executor(requests.post, OPENROUTER_URL, headers=headers, json=body, timeout=90)
    if resp.status_code != 200:
        raise ValueError("OpenRouter HTTP %s: %s" % (resp.status_code, str(resp.text)[:200]))
    data = resp.json()
    content = data["choices"][0]["message"]["content"]
    usage = data.get("usage") or {}
    return H.extract_json(content), usage


def run_plan(use_ai):
    current = IO.text(PLANNING_STATUS_ENTITY, PLANNING_IDLE_TEXT)
    if current.startswith("Bezig"):
        log.warning("hems: herberekening al bezig (%s); aanvraag genegeerd" % current)
        return
    _set_planning_status("Bezig: planning voorbereiden")
    try:
        _run_plan(use_ai)
    finally:
        _set_planning_status(PLANNING_IDLE_TEXT)


def _run_plan(use_ai):
    now = dt_util.now()
    soc = IO.num("sensor.alphaess_soc_battery")
    warnings = []
    if soc is None:
        soc = 50.0
        warnings.append("SoC onbekend, 50% aangenomen")
    min_soc = IO.num("input_number.hems_min_soc", 15.0)
    max_soc = IO.num("input_number.hems_max_soc", 95.0)
    max_power = min(IO.num("input_number.hems_max_vermogen", 1000.0), float(H.HARD_MAX_POWER_W))
    factor = IO.num("input_number.hems_terugleverfactor", 0.6)
    allow_discharge = IO.text("input_boolean.hems_net_ontladen_toestaan", "off") == "on"
    night_default = IO.num("input_number.hems_verbruik_nacht", 450.0)
    day_default = IO.num("input_number.hems_verbruik_dag", 700.0)

    prices = H.parse_prices(IO.attrs(PRICE_ENTITY).get("forecast"))
    pv = {}
    totals = {}
    for entity in PV_ENTITIES:
        found = IO.attrs(entity)
        pv.update(H.parse_pv_hourly(found.get("detailedHourly")))
        totals[entity.split(".")[1].replace("solcast_pv_forecast_voorspelling_", "kwh_")] = IO.num(entity)
    totals["forecast_solar_vandaag_kwh"] = IO.num("sensor.energy_production_today")
    totals["forecast_solar_morgen_kwh"] = IO.num("sensor.energy_production_tomorrow")

    night_w, day_w, profile_source = IO.stats_profile(now, night_default, day_default)

    weather_info = {"gebruikt": False}
    temps = None
    heat = None
    daily = []
    if IO.text("input_boolean.hems_weer_gebruiken", "on") == "on":
        daily = IO.daily_forecast(WEATHER_ENTITY)
        temps = H.hourly_temps(now, daily)
        if len(temps) == 0:
            temps = None
            warnings.append("geen weersvoorspelling beschikbaar, verbruik zonder temperatuureffect")
    if temps is not None:
        ref_c = IO.num("input_number.hems_stookgrens", H.HEAT_REF_C)
        cal = IO.calibrate_heating(now, ref_c)
        if cal is not None:
            heat = cal
            heat_source = "gekalibreerd op %d dagen (r2 %.2f)" % (cal["days"], cal["r2"])
        else:
            slope = IO.num("input_number.hems_verwarming_w_per_graad", H.HEAT_SLOPE_DEFAULT_W)
            heat = {
                "base_w": round((8.0 * night_w + 16.0 * day_w) / 24.0),
                "slope_w": slope,
                "ref_c": ref_c,
                "r2": None,
                "days": 0,
            }
            heat_source = "helperwaarden (te weinig statistiek)"
        night_temps = []
        for ts in temps:
            local_h = H.hour_of(ts, now.tzinfo)
            if (local_h >= 22 or local_h < 8) and ts < H.ts_of(now) + 36 * 3600:
                night_temps.append(temps[ts])
        weather_info = {
            "gebruikt": True,
            "bron": WEATHER_ENTITY,
            "stookmodel": heat_source,
            "base_w": heat["base_w"],
            "w_per_graad": heat["slope_w"],
            "stookgrens_c": heat["ref_c"],
            "koudste_nacht_c": round(min(night_temps), 1) if len(night_temps) > 0 else None,
            "dagen": [{"datum": str(d.get("datetime"))[:10], "min": d.get("templow"), "max": d.get("temperature")}
                      for d in daily[:4]],
        }

    rows = H.build_rows(now, prices, pv, night_w, day_w, 48, temps, heat)

    attributes = {
        "generated": now.isoformat(),
        "profile_source": profile_source,
        "night_load_w": night_w,
        "day_load_w": day_w,
        "min_soc": min_soc,
        "max_soc": max_soc,
    }
    if len(rows) < 6:
        attributes.update({"slots": [], "source": "geen data", "error": "te weinig prijsuren (%d)" % len(rows),
                           "warnings": warnings, "summary": "Geen planning mogelijk: prijzen ontbreken."})
        _publish(attributes, "geen data")
        log.warning("hems: te weinig prijsuren voor planning")
        return

    plan_items = None
    source = "fallback"
    ai_error = ""
    summary = ""
    model = IO.text("input_select.hems_openrouter_model", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    usage = {}
    ai_attempts = 0
    if use_ai and IO.text("input_boolean.hems_ai_planner_actief", "on") == "on":
        context = H.build_context(now, rows, soc, min_soc, max_soc, max_power, night_w, day_w, factor, totals,
                                  weather_info if weather_info.get("gebruikt") else None)
        feedback = ""
        for attempt in range(1, H.AI_MAX_ATTEMPTS + 1):
            ai_attempts = attempt
            attempt_error = ""
            _set_planning_status("Bezig: AI-poging %d/%d" % (attempt, H.AI_MAX_ATTEMPTS))
            try:
                raw, attempt_usage = _call_openrouter(model, context, feedback)
                usage = _add_usage(usage, attempt_usage)
                result = H.validate_plan(raw, rows, soc, min_soc, max_soc, max_power, allow_discharge)
                if result["ok"]:
                    ai_cost, ai_socs = H.plan_cost(rows, result["plan"], soc, min_soc, max_soc, factor)
                    base_items, base_socs, base_cost = H.fallback_plan(rows, soc, min_soc, max_soc, max_power, factor)
                    attributes["baseline_cost_eur"] = round(base_cost, 3)
                    attributes["ai_kosten_eur"] = round(ai_cost, 3)
                    max_cost = base_cost * (1.0 + H.AI_MAX_EXTRA_COST_RATIO)
                    if ai_cost > max_cost:
                        attempt_error = "AI-plan %.2f EUR duurder dan baseline-simulatie (max %.0f%%)" % (
                            ai_cost - base_cost, H.AI_MAX_EXTRA_COST_RATIO * 100)
                    else:
                        plan_items = result["plan"]
                        source = "openrouter"
                        summary = str(raw.get("summary") or "")[:300]
                        warnings += result["warnings"]
                else:
                    attempt_error = "ongeldig plan: " + result["error"]
            except Exception as exc:
                attempt_error = "OpenRouter-fout: %s" % exc
            if plan_items is not None:
                ai_error = ""
                break
            ai_error = attempt_error
            log.warning("hems: AI-poging %d/%d afgewezen: %s" % (attempt, H.AI_MAX_ATTEMPTS, attempt_error))
            feedback = attempt_error
        if plan_items is None and ai_error:
            ai_error = "na %d AI-pogingen: %s" % (ai_attempts, ai_error)
        if ai_error:
            log.warning("hems: %s; fallback-planner actief" % ai_error)

    if plan_items is None:
        plan_items, socs, fallback_cost = H.fallback_plan(rows, soc, min_soc, max_soc, max_power, factor)
        if not summary:
            n_charge = len([p for p in plan_items if p["mode"] == "charge_grid"])
            n_hold = len([p for p in plan_items if p["mode"] == "hold"])
            summary = "Fallback-planner: %d uur netladen, %d uur hold, verder nul-op-de-meter." % (n_charge, n_hold)
            if ai_error:
                summary += " (%s)" % ai_error[:120]

    slots, cost = H.finalize_slots(rows, plan_items, soc, min_soc, max_soc, factor)
    attributes.update({
        "slots": slots,
        "source": source,
        "model": model if source == "openrouter" else "",
        "error": ai_error,
        "warnings": warnings[:12],
        "summary": summary,
        "cost_eur": round(cost, 3),
        "horizon_hours": len(slots),
        "weer": weather_info,
        "usage": usage,
        "ai_pogingen": ai_attempts,
    })
    _publish(attributes, source)
    _save(attributes)
    log.info("hems: plan %s met %d uren (%s)" % (source, len(slots), ai_error or "ok"))


@service
def hems_replan(use_ai=True, **kwargs):
    """yaml
    name: HEMS herbereken planning
    description: Herberekent de dagplanning via OpenRouter, met deterministische fallback.
    fields:
      use_ai:
        description: Gebruik OpenRouter (false = alleen fallback-planner).
        default: true
        selector:
          boolean:
    """
    run_plan(bool(use_ai))


MODEL_CATALOG_URL = "https://openrouter.ai/api/v1/models"
MODEL_SELECT = "input_select.hems_openrouter_model"


def _refresh_models():
    resp = task.executor(requests.get, MODEL_CATALOG_URL, timeout=30)
    if resp.status_code != 200:
        raise ValueError("OpenRouter catalogus HTTP %s" % resp.status_code)
    catalog = resp.json().get("data") or []
    options, base = H.select_models(catalog)
    if len(options) < 3:
        raise ValueError("te weinig modellen na filtering (%d)" % len(options))
    service.call("input_select", "set_options", entity_id=MODEL_SELECT, options=options)
    current = IO.text(MODEL_SELECT, H.MODEL_DEFAULT)
    if current not in options:
        service.call("input_select", "select_option", entity_id=MODEL_SELECT, option=H.MODEL_DEFAULT)
    log.info("hems: %d modellen ververst (haiku-prijs %.3f $/M)" % (len(options), base))
    return options


@service
def hems_refresh_models(**kwargs):
    """yaml
    name: HEMS ververs modellenlijst
    description: Haalt de modellen van OpenRouter op en vult de keuzelijst met kleine, capabele modellen binnen de prijsband rond Haiku 5.5.
    """
    try:
        _refresh_models()
    except Exception as exc:
        log.warning("hems: modellen verversen mislukt, huidige lijst behouden: %s" % exc)


@time_trigger("startup")
def hems_models_startup(**kwargs):
    task.sleep(90)
    try:
        _refresh_models()
    except Exception as exc:
        log.warning("hems: modellen bij opstarten niet ververst: %s" % exc)


@time_trigger("startup")
def hems_planner_startup(**kwargs):
    """Herstelt het opgeslagen plan, of maakt een fallback-plan (zonder AI-kosten)."""
    task.sleep(60)
    restored = False
    try:
        exists = task.executor(Path(PLAN_FILE).exists)
        if exists:
            attributes = json.loads(task.executor(Path(PLAN_FILE).read_text))
            slots = attributes.get("slots") or []
            now_ts = int(dt_util.now().timestamp())
            if len(slots) > 0 and slots[-1]["ts"] + 3600 > now_ts:
                _publish(attributes, attributes.get("source", "hersteld"))
                restored = True
                log.info("hems: opgeslagen plan hersteld (%d uren)" % len(slots))
    except Exception as exc:
        log.warning("hems: plan herstellen mislukt: %s" % exc)
    if not restored:
        run_plan(False)
