# Changelog

## 0.7.0 - 2026-12-31
Laadindicator op de herberekenknop in beide dashboards.

- `packages/hems_vita_power.yaml`: nieuwe helper `input_text.hems_planning_status` (standaard `Gereed`).
- `pyscript/hems_planner.py`: zet de planningsstatus op `Bezig: planning voorbereiden` en per AI-poging op `Bezig: AI-poging x/3`, en na afloop altijd terug op `Gereed`. Een nieuwe herberekening wordt genegeerd zolang er al één bezig is.
- `dashboards/hems.yaml` en `dashboards/hems_v2.yaml`: de knop "Herbereken dagplanning nu (OpenRouter)" toont tijdens de berekening de status met een oranje `mdi:loading`-icoon en de tekst "De planner is bezig, even geduld...".
- `README.md`: werking van de laadindicator en nieuwe helper beschreven.

## 0.6.0 - 2026-12-31
Maximaal 3 AI-pogingen voordat de fallback-planner wordt gebruikt, met foutfeedback en hogere tokenlimiet.

- `pyscript/hems_planner.py`: de AI-planning probeert maximaal 3 keer per herberekening. Een OpenRouter-fout, ongeldig JSON-antwoord, afgekeurd plan of een plan dat meer dan 15 % duurder is dan de fallback telt als mislukte poging; het model krijgt de afkeurreden mee voor de volgende poging. Na 3 mislukte pogingen schakelt HEMS over op de fallback-planner. `max_tokens` verhoogd van 8000 naar 10000. Nieuwe sensorattributen `ai_pogingen` en opgetelde `usage` over alle pogingen.
- `pyscript/modules/hems_lib.py`: constante `AI_MAX_ATTEMPTS = 3`.
- `README.md`: werking van herhaalde AI-pogingen, `max_tokens` 10000 en `ai_pogingen` beschreven.

## 0.5.0 - 2026-12-29
Beveiliging onder de ingestelde minimum-SoC, met tijdelijke HEMS-pauze en automatisch herstel.

- `packages/integration_alpha_ess.yaml`: de 0 %-automatisering vervangen door `HEMS_Dispatch_Reset_Onder_Min_SoC` en `HEMS_Herstel_Na_Min_SoC`. Staat de SoC 30 seconden onder `input_number.hems_min_soc` of daalt hij verder terwijl hij al onder de grens staat, dan wordt de volledige dispatch gereset, HEMS op "Uit (AlphaESS Default)" gezet (de vorige modus wordt onthouden) en bij elke verdere daling opnieuw gereset. Komt de SoC weer boven de grens, dan keert de onthouden modus terug. Werkt ook als HEMS op Hold staat.
- `packages/hems_vita_power.yaml`: nieuwe helper `input_text.hems_systeemmodus_voor_pauze` om de modus vóór de pauze te onthouden.
- `README.md`: beschrijving van de nieuwe beveiliging en entiteiten bijgewerkt.

## 0.4.0 - 2026-12-29
Uitgebreide README met alle functies.

- `README.md`: architectuur, werking van de dagplanner, real-time regelaar, uitleg en kosten, gedeelde bibliotheek, HEMS-package, AlphaESS-integratie, harde ontladingsgrens, dashboards, veiligheidsmaatregelen, installatie, entiteiten en versiebeheer.

## 0.3.0 - 2026-12-29
Aanvulling van de ontbrekende AlphaESS-packages uit de installatie.

- `packages/integration_alpha_ess.yaml`: de AlphaESS-integratie met force- en dispatch-automatiseringen, helperschakelaars en de nieuwe automatisering "HEMS dispatch reset bij 0 procent" (`HEMS_Dispatch_Reset_Bij_0_Procent`). Alle geheimen lopen via `!secret`.
- `packages/alphaess_harde_ontladingsgrens.yaml`: de automatisering "AlphaESS harde ontladingsgrens 10%", die elke 5 minuten register 2128 op 10 % zet zolang de SoC op of onder 10 % staat.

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
