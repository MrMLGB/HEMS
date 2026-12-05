# Changelog

## 0.1.0 - 2026-12-05
Eerste back-up van het HEMS-systeem voor de AlphaESS VitaPower 3600 AC.

- Pyscript-planner (`pyscript/hems_planner.py`): dagplanning via OpenRouter met deterministische fallback, weersvoorspelling (Buienradar) en temperatuurafhankelijk verbruik.
- Real-time regelaar (`pyscript/hems_realtime.py`): nul-op-de-meter, Modbus-dispatch via de bestaande hub, veiligheidscontroles (BMS-fouten, werkmodus, verouderde sensoren).
- Gedeelde logica (`pyscript/modules/`): simulatie, plan-validatie, Modbus-blokken, modelkeuze.
- Helpers, template-sensoren en planning-automation (`packages/hems_vita_power.yaml`).
- Dashboard (`dashboards/hems.yaml`).
