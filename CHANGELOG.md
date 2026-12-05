# Changelog

## 0.2.0 - 2026-12-05
Nieuwe functies: rendement, uitleg en een Plotly-versie van het dashboard.

- Rendement (RTE) van de accu: totaal, deze maand en het verschil met de fabrieksopgave van 85 %. Maandtellers voor laden en ontladen (`packages/hems_vita_power.yaml`).
- Uurlijkse uitleg en netto kosten (`pyscript/hems_uitleg.py`): werkelijke SoC tegenover het plan, netto kosten vandaag uit de DSMR-uurstatistiek en de Zonneplan-prijzen, en het verwachte plankosten. Sensoren `sensor.hems_uitleg` en `sensor.hems_kosten_vandaag`.
- Dashboard HEMS (`dashboards/hems.yaml`): kaart "Werkelijk tegenover plan" bovenaan, de 48-uurskaart is vergroot.
- Nieuw dashboard HEMS v2 (`dashboards/hems_v2.yaml`): dezelfde kaarten als HEMS, maar de drie ApexCharts-grafieken zijn vervangen door `custom:plotly-graph` (HACS). Het oorspronkelijke dashboard is niet gewijzigd.

## 0.1.0 - 2026-12-05
Eerste back-up van het HEMS-systeem voor de AlphaESS VitaPower 3600 AC.

- Pyscript-planner (`pyscript/hems_planner.py`): dagplanning via OpenRouter met deterministische fallback, weersvoorspelling (Buienradar) en temperatuurafhankelijk verbruik.
- Real-time regelaar (`pyscript/hems_realtime.py`): nul-op-de-meter, Modbus-dispatch via de bestaande hub, veiligheidscontroles (BMS-fouten, werkmodus, verouderde sensoren).
- Gedeelde logica (`pyscript/modules/`): simulatie, plan-validatie, Modbus-blokken, modelkeuze.
- Helpers, template-sensoren en planning-automation (`packages/hems_vita_power.yaml`).
- Dashboard (`dashboards/hems.yaml`).
