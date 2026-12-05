"""HEMS laag 2: lokale real-time uitvoerder en nul-op-de-meter regelaar.

Draait elke 10 s (de DSMR 4.2-meter ververst ook elke ~10 s), volledig lokaal en
onafhankelijk van OpenRouter. Schrijft het dispatch-blok 0x0880-0x088A via de
bestaande Hillview-hub (modbus.write_register) en gebruikt Dispatch Time
(0x0887) als hardware dead-man's switch van 120 s.
"""
from homeassistant.util import dt as dt_util

import hems_lib as H
import hems_io as IO

SEL_ENTITY = "input_select.hems_systeemmodus"
RUN_ENTITY = "input_select.hems_bedrijfsmodus"
RUN_PRODUCTION = "Productie"
OPT_AUTO = "Auto (HEMS)"
OPT_NOM = "Forceer Nul-op-de-Meter"
OPT_CHARGE = "Forceer Laden"
OPT_HOLD = "Hold / Pauze"
OPT_MANUAL = "Handmatig laden"
OPT_OFF = "Uit (AlphaESS Default)"

STATUS_ENTITY = "sensor.hems_status"
REASON_ENTITY = "sensor.hems_ai_redenering"
PLAN_ENTITY = "sensor.hems_plan"

P1_ENTITY = "sensor.p1_netto"
SOC_ENTITY = "sensor.alphaess_soc_battery"
BATT_ENTITY = "sensor.alphaess_power_battery"
BATT_FAULT_ENTITY = "sensor.alphaess_battery_fault"
SYS_FAULT_ENTITY = "sensor.alphaess_system_fault"
BMS_CHARGE_ENTITY = "sensor.alphaess_battery_max_charge_power"
BMS_DISCHARGE_ENTITY = "sensor.alphaess_battery_max_discharge_power"
DISPATCH_START_ENTITY = "sensor.alphaess_dispatch_start"
WORK_MODE_ENTITY = "sensor.alphaess_inverter_work_mode"
SOLAR_REST_ENTITY = "sensor.solcast_pv_forecast_resterende_voorspelling_vandaag"

LEGACY_FLAGS = [
    "input_boolean.alphaess_helper_force_charging",
    "input_boolean.alphaess_helper_force_discharging",
    "input_boolean.alphaess_helper_force_export",
    "input_boolean.alphaess_helper_force_import",
    "input_boolean.alphaess_helper_dispatch",
    "input_boolean.alphaess_helper_excess_export",
    "input_boolean.alphaess_helper_peak_shaving",
]

LABELS = {
    "nom": "Nul-op-de-meter",
    "hold": "Hold",
    "charge_grid": "Laden uit net",
    "discharge_grid": "Ontladen naar net",
    "force_charge": "Forceer laden",
    "uit": "Uit (AlphaESS standaard)",
    "veilig": "Veilige ruststand",
    "legacy": "Wijkt voor legacy-dispatch",
    "monitoring": "Monitoring (geen aansturing)",
}

RT = {
    "active": False,
    "power": None,
    "cutoff": None,
    "label": None,
    "last_write": 0.0,
    "last_exit": 0.0,
    "fail": 0,
    "healthy_since": None,
    "p1_key": 0.0,
    "change_ts": 0.0,
    "manual_since": None,
    "unconfirmed": 0,
    "retry_after": 0.0,
    "status_key": None,
    "status_ts": 0.0,
    "slot_ts": None,
}


def _publish(now_s, label, power, cutoff, extra):
    key = "%s|%s|%s" % (label, int(round((power or 0) / 20.0)), extra.get("reason"))
    if key == RT["status_key"] and now_s - RT["status_ts"] < 60:
        return
    RT["status_key"] = key
    RT["status_ts"] = now_s
    attributes = {
        "friendly_name": "HEMS status",
        "icon": "mdi:home-battery",
        "setpoint_w": power,
        "cutoff_soc": cutoff,
        "dead_man_s": H.DEADMAN_S,
        "modbus_fouten": RT["fail"],
    }
    attributes.update(extra)
    state.set(STATUS_ENTITY, LABELS.get(label, label), new_attributes=attributes)


def _write_exit(now_s, why):
    """Stopt dispatch en geeft de omvormer terug aan zijn eigen modus."""
    if now_s - RT["last_exit"] < 30:
        return
    RT["last_exit"] = now_s
    try:
        IO.write_block(H.build_exit_block())
        RT["active"] = False
        RT["power"] = None
        RT["cutoff"] = None
        RT["label"] = None
        RT["fail"] = 0
        log.info("hems: dispatch gestopt (%s)" % why)
    except Exception as exc:
        RT["fail"] += 1
        log.warning("hems: exit-write mislukt: %s" % exc)


def _update_reason(slot):
    ts = slot["ts"] if slot is not None else None
    if ts == RT["slot_ts"]:
        return
    RT["slot_ts"] = ts
    if slot is None:
        return
    plan_attrs = IO.attrs(PLAN_ENTITY)
    state.set(
        REASON_ENTITY,
        str(slot["reasoning"])[:250],
        new_attributes={
            "friendly_name": "HEMS AI-redenering",
            "icon": "mdi:robot-outline",
            "summary": plan_attrs.get("summary"),
            "source": plan_attrs.get("source"),
            "generated": plan_attrs.get("generated"),
            "slot_start": slot["start"],
        },
    )


@time_trigger("startup", "period(now, 10s)")
@task_unique("hems_realtime_loop", kill_me=True)
def hems_realtime_loop(**kwargs):
    now = dt_util.now()
    now_s = now.timestamp()
    selection = IO.text(SEL_ENTITY, OPT_AUTO)
    production = IO.text(RUN_ENTITY, "Monitoring") == RUN_PRODUCTION

    legacy_on = [flag for flag in LEGACY_FLAGS if IO.text(flag) == "on"]
    if len(legacy_on) > 0:
        RT["active"] = False
        RT["power"] = None
        _publish(now_s, "legacy", 0, None, {"reason": "legacy-dispatch actief: %s" % ", ".join(legacy_on),
                                            "selection": selection})
        return

    soc = IO.num(SOC_ENTITY)
    batt = IO.num(BATT_ENTITY)
    p1 = IO.num(P1_ENTITY)
    p1_age = IO.age_s(P1_ENTITY)
    battery_fault = IO.num(BATT_FAULT_ENTITY)
    system_fault = IO.num(SYS_FAULT_ENTITY)
    dispatch_start = IO.num(DISPATCH_START_ENTITY, 0.0)

    if selection == OPT_OFF:
        if RT["active"] or (production and dispatch_start == 1):
            _write_exit(now_s, "systeemmodus uit")
        _publish(now_s, "uit", 0, None, {"reason": "systeemmodus staat op Uit", "selection": selection})
        return

    min_soc = IO.num("input_number.hems_min_soc", 15.0)
    max_soc = IO.num("input_number.hems_max_soc", 95.0)
    user_max = min(IO.num("input_number.hems_max_vermogen", 1000.0), float(H.HARD_MAX_POWER_W))
    bms_charge = IO.num(BMS_CHARGE_ENTITY)
    bms_discharge = IO.num(BMS_DISCHARGE_ENTITY)
    max_charge = user_max
    max_discharge = user_max
    if bms_charge is not None:
        max_charge = min(max_charge, bms_charge)
    if bms_discharge is not None:
        max_discharge = min(max_discharge, bms_discharge)

    manual_w = 0.0
    if selection == OPT_MANUAL:
        if RT["manual_since"] is None:
            RT["manual_since"] = now_s
        manual_min = IO.num("input_number.hems_handmatig_duur", 15.0)
        manual_w = min(IO.num("input_number.hems_handmatig_vermogen", 0.0), float(H.MANUAL_MAX_W))
        if now_s - RT["manual_since"] > manual_min * 60.0:
            service.call("input_select", "select_option", entity_id=SEL_ENTITY, option=OPT_AUTO)
            log.info("hems: handmatig laden beeindigd na %d min" % manual_min)
            selection = OPT_AUTO
            RT["manual_since"] = None
    else:
        RT["manual_since"] = None

    plan_attrs = IO.attrs(PLAN_ENTITY)
    slot = H.find_slot(plan_attrs.get("slots"), int(now_s))
    guard = ""
    if selection == OPT_NOM:
        mode = "nom"
    elif selection == OPT_MANUAL:
        mode = "force_charge"
    elif selection == OPT_CHARGE:
        mode = "force_charge"
    elif selection == OPT_HOLD:
        mode = "hold"
    else:
        if slot is None:
            mode = "nom"
            guard = "geen actueel plan, nul-op-de-meter"
        else:
            mode = slot["mode"]
            _update_reason(slot)

    problems = []
    if soc is None:
        problems.append("SoC onbekend")
    if batt is None:
        problems.append("batterijvermogen onbekend")
    for stale_entity in [SOC_ENTITY, BATT_ENTITY, DISPATCH_START_ENTITY]:
        age = IO.age_s(stale_entity)
        if age is None or age > H.SENSOR_STALE_S:
            problems.append("omvormerdata verouderd (%s)" % stale_entity.split(".")[1])
            break
    if battery_fault is None or system_fault is None:
        problems.append("foutregisters onbekend")
    else:
        if battery_fault != 0:
            problems.append("batterijfout: %s" % H.decode_fault(battery_fault, H.BATTERY_FAULT_BITS))
        if system_fault != 0:
            problems.append("systeemfout: %s" % H.decode_fault(system_fault, H.SYSTEM_FAULT_BITS))
    work_mode = IO.num(WORK_MODE_ENTITY)
    if work_mode is not None and int(work_mode) not in H.WORK_MODES_OK:
        problems.append("omvormer in werkmodus %s" % H.WORK_MODE_NAMES.get(int(work_mode), int(work_mode)))
    needs_p1 = mode in ("nom", "hold", "discharge_grid")
    if needs_p1 and (p1 is None or p1_age is None or p1_age > H.P1_STALE_S):
        problems.append("P1-meting ontbreekt of is verouderd")
    if len(problems) > 0:
        RT["healthy_since"] = None
        if RT["active"] or (production and dispatch_start == 1):
            _write_exit(now_s, "; ".join(problems))
        _publish(now_s, "veilig", 0, None, {"reason": "; ".join(problems), "selection": selection})
        return
    if RT["healthy_since"] is None:
        RT["healthy_since"] = now_s

    if mode == "charge_grid" and H.DAY_SOLAR_START_H <= now.hour <= H.DAY_SOLAR_END_H:
        rest_kwh = IO.num(SOLAR_REST_ENTITY, 0.0)
        day_w = IO.num("input_number.hems_verbruik_dag", 700.0)
        hours_left = max(0, H.DAY_SOLAR_END_H + 1 - now.hour)
        surplus = rest_kwh * H.SOLAR_SAFETY - hours_left * day_w / 1000.0
        room = max(0.0, max_soc - soc) / 100.0 * H.CAPACITY_KWH
        if surplus >= room / H.ETA * 1.1:
            mode = "nom"
            guard = "netladen overdag geblokkeerd: zon vult de batterij"
    if mode == "discharge_grid" and IO.text("input_boolean.hems_net_ontladen_toestaan", "off") != "on":
        mode = "nom"
        guard = "ontladen naar net niet toegestaan"

    slot_power = user_max
    slot_target = max_soc
    if selection == OPT_MANUAL:
        slot_power = min(manual_w, float(H.MANUAL_MAX_W))
    if slot is not None and selection == OPT_AUTO:
        slot_power = min(float(slot["max_power_w"]), user_max)
        slot_target = float(slot["target_soc"])
    p1_value = p1 if p1 is not None else 0.0
    if p1_age is not None:
        p1_updated = now_s - p1_age
        is_new = abs(p1_updated - RT["p1_key"]) > 0.5
        settled = p1_updated > RT["change_ts"] + H.HOLDOFF_S
        if is_new:
            RT["p1_key"] = p1_updated
        if not (is_new and settled) and p1_age < H.STALE_REUSE_S:
            p1_value = 0.0

    base_w = batt
    if RT["active"] and RT["power"] is not None:
        # Integreer op het eigen AC-setpoint: batterijvermogen (0x0126) meet aan de DC-kant.
        base_w = float(RT["power"])

    power, cutoff, label = H.decide(mode, soc, base_w, p1_value, max_charge, max_discharge,
                                    min_soc, max_soc, slot_power, slot_target)

    reason = guard
    if slot is not None and selection == OPT_AUTO and not guard:
        reason = slot["reasoning"]
    details = {
        "reason": reason,
        "selection": selection,
        "bedrijfsmodus": "Productie" if production else "Monitoring",
        "plan_mode": slot["mode"] if slot is not None else None,
        "soc": soc,
        "p1_w": p1,
        "batterij_w": batt,
        "handmatig_w": manual_w if selection == OPT_MANUAL else None,
        "max_laden_w": max_charge,
        "max_ontladen_w": max_discharge,
        "bms_laden_w": bms_charge,
        "bms_ontladen_w": bms_discharge,
    }

    if not production:
        if RT["active"]:
            _write_exit(now_s, "bedrijfsmodus monitoring")
        details["zou_doen"] = LABELS.get(label, label)
        details["laatste_write_s"] = None
        _publish(now_s, "monitoring", power, cutoff, details)
        return

    if now_s - RT["healthy_since"] < H.RECOVERY_S:
        details["reason"] = "wachten op stabiele metingen na een storing"
        _publish(now_s, "veilig", 0, None, details)
        return
    if now_s < RT["retry_after"]:
        details["reason"] = "dispatch niet bevestigd door de omvormer, opnieuw proberen om %s" % \
            dt_util.as_local(dt_util.utc_from_timestamp(RT["retry_after"])).strftime("%H:%M")
        _publish(now_s, "veilig", 0, None, details)
        return

    if RT["active"] and now_s - RT["last_write"] > H.ECHO_WAIT_S:
        if dispatch_start == 1:
            RT["unconfirmed"] = 0
        else:
            RT["unconfirmed"] += 1
            RT["active"] = False
            log.warning("hems: dispatch niet bevestigd door de omvormer (%d)" % RT["unconfirmed"])
            if RT["unconfirmed"] >= H.MAX_UNCONFIRMED:
                RT["unconfirmed"] = 0
                RT["retry_after"] = now_s + H.RETRY_S
                details["reason"] = "dispatch niet bevestigd door de omvormer (Modbus-verbinding?)"
                _publish(now_s, "veilig", 0, None, details)
                return

    need_write = False
    power_only = False
    if not RT["active"] or RT["power"] is None:
        need_write = True
    elif abs(cutoff - RT["cutoff"]) >= 0.5 or label != RT["label"]:
        need_write = True
    elif now_s - RT["last_write"] >= H.REFRESH_S:
        need_write = True
    elif abs(power - RT["power"]) >= H.NOM_DEADBAND_W or (power == 0 and RT["power"] != 0):
        need_write = True
        power_only = True

    if need_write:
        try:
            if power_only:
                IO.write_power(power)
            else:
                IO.write_block(H.build_dispatch_block(power, cutoff))
                RT["last_write"] = now_s
            RT["active"] = True
            if RT["power"] is None or power != RT["power"]:
                RT["change_ts"] = now_s
            RT["power"] = power
            RT["cutoff"] = cutoff
            RT["label"] = label
            RT["fail"] = 0
        except Exception as exc:
            RT["fail"] += 1
            log.warning("hems: modbus-write mislukt (%d): %s" % (RT["fail"], exc))

    details["laatste_write_s"] = round(now_s - RT["last_write"])
    _publish(now_s, label, RT["power"] if RT["power"] is not None else power, cutoff, details)
