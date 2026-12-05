"""HEMS: uurlijkse terugblik (werkelijk tegenover voorspelling) en netto kosten.

Draait elk uur op minuut 5 en eenmaal na het opstarten. Leest de DSMR-meters
(uurlijkse statistiek) en de Zonneplan-prijzen, en schrijft:
  sensor.hems_kosten_vandaag  netto kosten vandaag tot nu (EUR)
  sensor.hems_uitleg          korte tekst: werkelijk tegenover plan
"""
from datetime import datetime
from homeassistant.util import dt as dt_util

import hems_lib as H
import hems_io as IO

IMPORT_IDS = ["sensor.verbruik_net_daltarief", "sensor.verbruik_net_piektarief"]
EXPORT_IDS = ["sensor.teruglevering_net_dal", "sensor.teruglevering_net_piek"]
PRICE_ENTITY = "sensor.zonneplan_current_electricity_tariff"
EXPORT_PRICE_ENTITY = "sensor.zonneplan_teruglevertarief_voor_energie_dashboard"
PLAN_ENTITY = "sensor.hems_plan"
STATUS_ENTITY = "sensor.hems_status"
SOC_ENTITY = "sensor.alphaess_soc_battery"


def _nl(value, decimals=2):
    return ("%." + str(decimals) + "f") % float(value)


def _hourly_changes(stats, ids):
    """Som van de uurlijkse verschillen per uur (ts -> kWh) over alle ids."""
    out = {}
    for sid in ids:
        for item in stats.get(sid, []):
            when = dt_util.parse_datetime(str(item.get("start")))
            if when is None:
                continue
            ts = H.ts_of(when)
            out[ts] = out.get(ts, 0.0) + float(item.get("change") or 0.0)
    return out


def _update():
    now = dt_util.now()
    local_midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        result = service.call(
            "recorder",
            "get_statistics",
            start_time=local_midnight.isoformat(),
            end_time=now.isoformat(),
            statistic_ids=IMPORT_IDS + EXPORT_IDS,
            period="hour",
            types=["change"],
            return_response=True,
        )
        stats = result["statistics"]
    except Exception as exc:
        log.warning("hems: uitleg: statistieken niet beschikbaar: %s" % exc)
        return

    prices = H.parse_prices(IO.attrs(PRICE_ENTITY).get("forecast"))
    export_price = IO.num(EXPORT_PRICE_ENTITY, 0.0)
    imp = _hourly_changes(stats, IMPORT_IDS)
    exp = _hourly_changes(stats, EXPORT_IDS)

    import_eur = 0.0
    export_eur = 0.0
    missing = 0
    for ts in imp:
        price = prices.get(ts)
        if price is None:
            missing += 1
            continue
        import_eur += imp[ts] * price
    for ts in exp:
        export_eur += exp[ts] * export_price
    net = import_eur - export_eur

    plan_attrs = IO.attrs(PLAN_ENTITY)
    slots = plan_attrs.get("slots") or []
    now_ts = int(now.timestamp())
    slot = H.find_slot(slots, now_ts)
    soc = IO.num(SOC_ENTITY)
    status = IO.text(STATUS_ENTITY, "onbekend")
    plan_cost = float(plan_attrs.get("cost_eur") or 0.0)
    plan_gen = str(plan_attrs.get("generated") or "")

    if slot is not None and soc is not None:
        planned = float(slot.get("planned_soc") or 0.0)
        soc_zin = "werkelijk %s %%, plan %s %% (verschil %s %%-punt)" % (
            _nl(soc, 1), _nl(planned, 1), _nl(soc - planned, 1))
        plan_mode = slot.get("mode", "onbekend")
    else:
        soc_zin = "geen actueel plan beschikbaar"
        plan_mode = "onbekend"

    tekst = "SoC: %s. Modus nu: %s (plan: %s). " % (soc_zin, status, plan_mode)
    tekst += "Netto kosten vandaag tot nu: EUR %s (import EUR %s, export-opbrengst EUR %s). " % (
        _nl(net), _nl(import_eur), _nl(export_eur))
    if plan_cost > 0:
        tekst += "Plan (simulatie, van %s) verwachtte EUR %s voor de komende uren." % (
            plan_gen[11:16], _nl(plan_cost))
    if missing > 0:
        tekst += " Let op: %d uur zonder prijs, die telt niet mee." % missing

    state.set(
        "sensor.hems_kosten_vandaag",
        round(net, 2),
        new_attributes={
            "friendly_name": "HEMS kosten vandaag",
            "icon": "mdi:cash-clock",
            "unit_of_measurement": "EUR",
            "device_class": "monetary",
            "state_class": "total",
            "import_eur": round(import_eur, 2),
            "export_eur": round(export_eur, 2),
            "uren_zonder_prijs": missing,
            "export_tarief_gebruikt": export_price,
            "bijgewerkt": now.isoformat(),
        },
    )
    state.set(
        "sensor.hems_uitleg",
        "bijgewerkt %s" % now.strftime("%H:%M"),
        new_attributes={
            "friendly_name": "HEMS uitleg",
            "icon": "mdi:text-box-check",
            "tekst": tekst,
            "bijgewerkt": now.isoformat(),
        },
    )
    log.info("hems: uitleg bijgewerkt, netto kosten vandaag EUR %s" % _nl(net))


@time_trigger("cron(5 * * * *)")
def hems_uitleg_uur(**kwargs):
    _update()


@time_trigger("startup")
def hems_uitleg_startup(**kwargs):
    task.sleep(150)
    _update()
