# HEMS — Home Energy Management System voor de AlphaESS VitaPower 3600 AC

Dit repository bevat de Home Assistant-configuratie en Pyscript-code van het HEMS rond een **AlphaESS VitaPower 3600 AC** thuisbatterij (12 kWh bruto, maximaal 3600 W) in Nederland, met onder andere:

- **nul-op-de-meter** als basisregeling;
- een **tactische dagplanning** per uur op basis van dynamische uurtarieven en PV-voorspellingen, optioneel gegenereerd door een LLM via OpenRouter en anders door een deterministische fallback-planner;
- een **lokale real-time regelaar** die elke 10 seconden de batterij aanstuurt via Modbus;
- **weers- en stookinvloeden** (Buienradar) en een uit historische statistieken gekalibreerd verwarmingsmodel;
- **uitleg** van wat het systeem doet, **netto kosten** vandaag en het **rendement (RTE)** van de accu;
- **twee dashboards**: de klassieke versie met ApexCharts en `hems_v2` met Plotly;
- de volledige **AlphaESS Modbus-integratie** met handmatige force-functies, dispatch, peak shaving en noodresets.

De actuele versie staat in [`VERSION`](VERSION) en de wijzigingsgeschiedenis in [`CHANGELOG.md`](CHANGELOG.md).

---

## Architectuur

HEMS is opgebouwd in twee regel-lagen bovenop Home Assistant, met gedeelde logica in een aparte module.

```mermaid
flowchart TB
    subgraph invoer["Invoer en voorspellingen"]
        ZP["Zonneplan uurtarieven"]
        PV["Solcast + Forecast.Solar PV"]
        BR["Buienradar weer"]
        STAT["Recorder-statistieken\n(verbruik, temperatuur, meters)"]
        MODBUS["AlphaESS omvormer via Modbus TCP"]
        P1["DSMR P1-meter"]
    end

    subgraph planning["Laag 1 — dagplanning (hems_planner.py)"]
        AI["OpenRouter LLM\n(optioneel)"]
        VAL["Validatie tegen veiligheidsregels"]
        FB["Deterministische fallback-planner"]
        PLAN["sensor.hems_plan\n+ /config/hems_plan.json"]
    end

    subgraph realtime["Laag 2 — real-time regelaar (hems_realtime.py)"]
        SEL["Systeemmodus\n(Uit / Auto / NOM / Laden / Hold / Handmatig)"]
        SAFE["Veiligheidscontroles\n(SoC, BMS, fouten, stale data, legacy)"]
        DEC["Beslissing per 10 s\n(hems_lib.decide)"]
        WRITE["Modbus dispatch-blok\n0x0880–0x088A"]
        STATUS["sensor.hems_status\n+ sensor.hems_ai_redenering"]
    end

    subgraph uitleg["Terugblik (hems_uitleg.py)"]
        KOST["sensor.hems_kosten_vandaag"]
        UIT["sensor.hems_uitleg"]
    end

    ZP --> planning
    PV --> planning
    BR --> planning
    STAT --> planning
    planning --> AI --> VAL --> PLAN
    planning --> FB --> PLAN
    PLAN --> realtime
    SEL --> realtime
    MODBUS --> SAFE
    P1 --> DEC
    SAFE --> DEC --> WRITE --> MODBUS
    DEC --> STATUS
    STAT --> uitleg
    ZP --> uitleg
    PLAN --> uitleg
    MODBUS --> uitleg
```

**Tekenconventies in de hele codebase**

| Grootheid | Teken |
|---|---|
| Batterijvermogen / setpoint | `+` = ontladen, `-` = laden |
| Netvermogen (`sensor.p1_netto`) | `+` = import, `-` = export |

---

## Repository-indeling

| Pad | Inhoud |
|---|---|
| `VERSION` | Actuele SemVer-versie van het HEMS |
| `CHANGELOG.md` | Wijzigingen per versie |
| `packages/hems_vita_power.yaml` | HEMS-helpers, template-sensoren, hulpscripts, utility meters en de dagplanningsautomatisering |
| `packages/integration_alpha_ess.yaml` | Volledige AlphaESS Modbus-integratie: sensoren, helpers en automatiseringen |
| `packages/alphaess_harde_ontladingsgrens.yaml` | Noodrem die de ontladingsgrens van 10 % afdwingt |
| `pyscript/hems_planner.py` | Laag 1: dagplanning via OpenRouter met fallback |
| `pyscript/hems_realtime.py` | Laag 2: 10-seconden regelaar en nul-op-de-meter |
| `pyscript/hems_uitleg.py` | Uurlijkse uitleg, netto kosten en terugblik tegen het plan |
| `pyscript/modules/hems_lib.py` | Pure logica: Modbus-codering, validatie, simulatie, fallback-planner, beslissing, modelkeuze |
| `pyscript/modules/hems_io.py` | I/O-helpers: states lezen, Modbus schrijven, recorder-statistieken en kalibratie |
| `dashboards/hems.yaml` | Dashboard met ApexCharts-kaarten (vereist Mushroom + ApexCharts) |
| `dashboards/hems_v2.yaml` | Zelfde dashboard, met drie Plotly-grafieken in plaats van ApexCharts |

---

## 1. Tactische dagplanning — `pyscript/hems_planner.py`

De planner maakt per uur een plan voor de komende uren (tot 48 uur, zolang er prijsdata is) en publiceert dat in `sensor.hems_plan`. Het plan overleeft een herstart doordat het wordt opgeslagen in `/config/hems_plan.json`.

### Wanneer draait de planner?

- Automatisering **HEMS dagplanning herberekenen** (`packages/hems_vita_power.yaml`) om **06:30, 14:15 en 22:30**.
- Handmatig via de knop **"Herbereken dagplanning nu (OpenRouter)"** op het dashboard of de service `pyscript.hems_replan`.
- Bij het opstarten van Home Assistant: eerst wordt het opgeslagen plan hersteld als dat nog geldig is; anders wordt direct een fallback-plan gemaakt (zonder AI-kosten).
- De service `pyscript.hems_replan` heeft de optionele parameter `use_ai` (standaard `true`; `false` gebruikt alleen de fallback-planner).

### Invoer

- **Actuele SoC**, `input_number.hems_min_soc`, `input_number.hems_max_soc`, `input_number.hems_max_vermogen` (begrensd op 3600 W) en `input_number.hems_terugleverfactor`.
- **Uurtarieven** uit het attribuut `forecast` van `sensor.zonneplan_current_electricity_tariff` (all-in prijs in EUR/kWh; de grondwaarde wordt door 10^7 gedeeld).
- **PV-voorspelling per uur** uit `detailedHourly` van beide Solcast-sensoren en totalen van Solcast en Forecast.Solar.
- **Verbruiksprofiel** nacht/dag: gemiddelde van de laatste 14 dagen uit de recorder-statistieken van `sensor.hems_huisverbruik`, met terugval op `input_number.hems_verbruik_nacht` en `input_number.hems_verbruik_dag`.
- **Weer** (als `input_boolean.hems_weer_gebruiken` aan staat): dagverwachting van `weather.buienradar`, omgezet naar uurtemperaturen (minimum rond 07:00, maximum rond 15:00, cosinusinterpolatie).
- **Stookmodel**: dagverbruik uit de laatste 21 dagen wordt via lineaire regressie gefit tegen de buitentemperatuur onder `input_number.hems_stookgrens`. Dagverbruik = import − export + PV − batterij laden + batterij ontladen. Bij te weinig bruikbare dagen (minimum 7) wordt de terugvalwaarde `input_number.hems_verwarming_w_per_graad` gebruikt.
- **Beperking netontlading**: `input_boolean.hems_net_ontladen_toestaan` bepaalt of de modus `discharge_grid` mag worden gebruikt.

### Planmodi per uur

| Modus | Betekenis |
|---|---|
| `nom` | Nul-op-de-meter: PV-overschot laadt de accu, verbruikstekort komt uit de accu |
| `hold` | Nooit ontladen, maar PV-overschot mag nog wel laden (energie bewaren voor duurdere uren) |
| `charge_grid` | Geforceerd laden uit het net tot `target_soc` met maximaal `max_power_w` |
| `discharge_grid` | Geforceerd ontladen naar het net tot `target_soc` (alleen bij extreme prijspieken en alleen als netontlading is toegestaan) |

Elk planitem bevat naast de modus ook `target_soc`, `max_power_w` en een Nederlandse `reasoning`-tekst. Na validatie worden de slots uitgebreid met `planned_soc` (gesimuleerd verloop), `price`, `temp_c` en `load_w`.

### AI-plan via OpenRouter

- Modellenlijst: `input_select.hems_openrouter_model` (standaard `anthropic/claude-haiku-5.5`).
- De lijst kan worden bijgewerkt met de service `pyscript.hems_refresh_models` of automatisch 90 seconden na het opstarten. Alleen kleine, tekstuele modellen met structured-output-ondersteuning, voldoende context (≥ 128k) en een prijs binnen 0,5×–2,5× de prijs van Haiku 5.5 worden aangeboden, gesorteerd van goedkoop naar duur.
- De API-sleutel staat in de `pyscript`-configuratie als `openrouter_api_key` (niet in dit repository).
- Het model krijgt een systeemprompt met batterijgegevens, huishoudprofiel, terugleverfactor, PV-totalen, weer en de uurlijst (prijs, PV, verbruik, temperatuur). Het antwoord moet één JSON-object zijn met `plan` en `summary`.
- Deplanner gebruikt temperatuur 0,2, JSON-responsmodus en maximaal 10000 tokens.

### Validatie en veiligheidsregels

Een AI-plan wordt alleen gebruikt als het aan alle regels voldoet:

- elk planitem heeft `hour`, `mode`, `target_soc`, `max_power_w` en `reasoning`;
- `mode` is een van de vier toegestane modi;
- `target_soc` ligt tussen 0 en 100 en wordt begrensd op min/max SoC;
- `max_power_w` wordt begrensd op het ingestelde maximum;
- minstens 80 % van de uren in de horizon is gevuld (anders wordt het plan afgekeurd);
- `charge_grid` is verboden in de duurste 30 % van de uren;
- `charge_grid` vereist een latere duurdere uur binnen 24 uur (prijs > laadprijs × 1,15 + € 0,04/kWh);
- `charge_grid` is tussen 08:00 en 16:59 verboden als de verwachte zon het overschot de batterij vult;
- `discharge_grid` is alleen toegestaan als netontlading aan staat en het uur in de top 10 % van de prijzen valt;
- te veel regelovertredingen (meer dan 25 % of meer dan 3) keurt het hele plan af.

Daarnaast wordt de gesimuleerde kostprijs van het AI-plan vergeleken met de fallback-planner. Is het AI-plan meer dan 15 % duurder, dan wordt het afgekeurd en gebruikt HEMS de fallback.

### Herhaalde AI-pogingen en fallback

Als een AI-poging mislukt (OpenRouter-fout, ongeldig JSON-antwoord, afgekeurd plan of een plan dat meer dan 15 % duurder is), probeert de planner het opnieuw met de afkeurreden als extra feedback aan het model. Dat gebeurt tot **maximaal 3 pogingen in totaal**. Daarna schakelt HEMS over op de deterministische fallback-planner. Het aantal gebruikte AI-pogingen staat in `ai_pogingen`; de tokenkosten van alle pogingen worden in `usage` opgeteld.

Tijdens de berekening staat `input_text.hems_planning_status` op `Bezig: planning voorbereiden` of `Bezig: AI-poging x/3`. De herberekenknop op beide dashboards toont die status met een oranje `mdi:loading`-icoon. Een nieuwe herberekening wordt genegeerd zolang er al één bezig is, zodat dubbel tikken geen extra OpenRouter-calls kost.

### Deterministische fallback-planner

De fallback-planner werkt zonder AI en zoekt een plan dat aantoonbaar goedkoper is dan puur nul-op-de-meter:

1. Start met `nom` voor elk uur.
2. Probeert per uur (van goedkoop naar duur) `hold` en daarna `charge_grid` (alleen in goedkope uren met voldoende prijsspread) en houdt een wijziging alleen als de gesimuleerde totale kosten dalen.
3. Verwijdert achteraf wijzigingen die geen voordeel opleveren.
4. Genereert per slot een Nederlandse uitleg (goedkoop uur, energie bewaren, duur uur, nul-op-de-meter).

De fallback plant nooit `discharge_grid`. De simulatie rekent met 12 kWh bruto capaciteit, 85 % round-trip rendement (η = √0,85), 0,8 veiligheidsfactor op PV, 0,04 €/kWh slijtage en een eindwaarde voor resterende lading.

### Uitvoer

- **`sensor.hems_plan`**: state is de bron (`openrouter`, `fallback`, `geen data` of `hersteld`). Attributen: `slots`, `summary`, `error`, `warnings`, `cost_eur`, `baseline_cost_eur`, `ai_kosten_eur`, `horizon_hours`, `weer`, `usage`, `ai_pogingen`, `model`, `generated`, `profile_source`, `night_load_w`, `day_load_w`, `min_soc`, `max_soc`.
- **`sensor.hems_ai_redenering`**: de redenering van het huidige uur, met `summary`, `source`, `generated` en `slot_start`.
- Bij ontbrekende prijzen: plan leeg verklaard met "geen data".

---

## 2. Real-time regelaar — `pyscript/hems_realtime.py`

Deze taak draait **elke 10 seconden** (en bij opstarten), volledig lokaal en onafhankelijk van OpenRouter. Hij vertaalt het plan en de systeemmodus naar een concreet batterijsetpoint en schrijft dat via Modbus naar de omvormer.

### Systeemmodus (`input_select.hems_systeemmodus`)

| Modus | Werking |
|---|---|
| **Uit (AlphaESS Default)** | HEMS stopt dispatch en geeft de omvormer terug aan zijn eigen standaardmodus |
| **Auto (HEMS)** | Volgt het uurplan uit `sensor.hems_plan`; zonder actueel plan valt het terug op nul-op-de-meter |
| **Forceer Nul-op-de-Meter** | Negeert het plan en regelt continu nul-op-de-meter |
| **Forceer Laden** | Laadt uit het net tot maximaal SoC met het ingestelde maximumvermogen |
| **Hold / Pauze** | Laadt alleen nog PV-overschot, ontlaadt nooit |
| **Handmatig laden** | Laadt met `hems_handmatig_vermogen` tot maximaal SoC; stopt automatisch na `hems_handmatig_duur` minuten en keert terug naar Auto |

### Bedrijfsmodus (`input_select.hems_bedrijfsmodus`)

- **Monitoring**: HEMS rekent en publiceert wat het zou doen (`zou_doen`), maar schrijft **niets** naar de batterij. Een eventuele actieve dispatch wordt gestopt.
- **Productie**: HEMS schrijft daadwerkelijk naar de omvormer. De dashboardkaart vraagt om bevestiging bij het wisselen.

### Volgorde van controles per cyclus

1. **Legacy-dispatch**: als een van de bestaande AlphaESS-hulpschakelaars aan staat (`force_charging`, `force_discharging`, `force_export`, `force_import`, `dispatch`, `excess_export`, `peak_shaving`), wijkt HEMS en meldt "Wijkt voor legacy-dispatch".
2. **Systeemmodus Uit**: dispatch wordt gestopt en HEMS meldt "Uit (AlphaESS standaard)".
3. **Handmatig laden**: afhandeling van de timer en automatische terugkeer naar Auto.
4. **Plan/keuze modus**: bepaalt `nom`, `hold`, `charge_grid`, `discharge_grid` of `force_charge`.
5. **Veiligheidscontroles**:
   - SoC en batterijvermogen moeten bekend zijn;
   - SoC, batterijvermogen en dispatch-status mogen niet ouder zijn dan 90 seconden;
   - batterij- en systeemfoutregisters moeten 0 zijn (anders worden de foutbits gedecodeerd en getoond);
   - de omvormer moet in werkmodus 0 (Wait) of 1 (Online) staan;
   - voor `nom`, `hold` en `discharge_grid` is een P1-meting jonger dan 180 seconden vereist;
   - bij problemen gaat HEMS naar **Veilige ruststand** en stopt de dispatch.
6. **Dagbewaking netladen**: tussen 08:00 en 16:59 wordt `charge_grid` omgezet naar `nom` als de resterende Solcast-voorspelling (× 0,8) het huisverbruik plus de laadruimte ruimschoots dekt.
7. **Netontlading**: `discharge_grid` wordt `nom` als `input_boolean.hems_net_ontladen_toestaan` uit staat.
8. **Herstelwacht**: na een storing moet het systeem 30 seconden stabiel gezond zijn voordat opnieuw wordt geschreven.

### Regeling en grenzen

- **Nul-op-de-meter**: `setpoint = batterijvermogen + 0,5 × P1` (proportionele bijsturing). Kleine vermogens worden niet telkens opnieuw geschreven (dode zone 40 W). P1-waarden worden pas gebruikt als ze 12 seconden stabiel zijn; een te oude meting wordt als 0 behandeld.
- **Hold**: setpoint wordt begrensd op maximaal 0 W (nooit ontladen, PV mag laden).
- **Laden**: `-min(maximale laadkracht, slotvermogen)`; stopt bij doel-SoC − 0,3 % en gaat dan naar hold/nom.
- **Ontladen naar net**: `+min(maximale ontlaadkracht, slotvermogen)`; stopt bij doel-SoC + 0,3 % en gaat naar nom.
- **Min/max SoC**: onder `hems_min_soc` wordt niet verder ontladen, boven `hems_max_soc` niet verder geladen.
- **Vermogenslimieten**: het minimum van `hems_max_vermogen`, de BMS-limieten (`sensor.alphaess_battery_max_charge_power` / `max_discharge_power`) en de harde grens van 3600 W.
- **Handmatig/forceer laden**: tot maximaal SoC of tot de ingestelde duur.

### Modbus-dispatch

HEMS gebruikt de bestaande Modbus-hub `modbuspvsystem` (slave 85) en schrijft het **dispatch-blok van 11 registers `0x0880`–`0x088A`**:

| Register | Functie |
|---|---|
| `0x0880` | Dispatch start (1 = aan, 0 = uit) |
| `0x0881`–`0x0882` | Actief vermogen, 32-bits met offset 32000 (high word eerst) |
| `0x0883`–`0x0884` | Reactief vermogen, offset 32000 |
| `0x0885` | Dispatchmodus: 2 = SoC-control |
| `0x0886` | Cutoff-SoC, ruwe waarde = percentage × 2,5 (max 250) |
| `0x0887`–`0x0888` | Dispatch Time (dead-man's switch), standaard 120 s |
| `0x0889` | Flow direction (255, zoals deze unit gebruikt) |
| `0x088A` | PV-switch (0) |

Daarnaast zijn er twee snelpaden:

- **Alleen vermogen bijstellen** (`0x0881`–`0x0882`) als tijdens een lopende dispatch alleen het setpoint verandert.
- **Exit-blok**: start 0, vermogen 0, modus 0, tijd 90 s, PV 0 — stopt de dispatch en geeft de omvormer terug aan zijn eigen modus. Dit gebeurt maximaal eens per 30 seconden.

De dead-man van 120 seconden betekent dat de batterij terugvalt als HEMS langer dan 120 seconden niet schrijft; daarom wordt het blok elke 60 seconden opnieuw geschreven (refresh) en eerder bij wijziging van modus, cutoff of vermogen.

### Bevestiging en herstel

- Na een schrijfactie wacht HEMS 20 seconden en controleert of `sensor.alphaess_dispatch_start` op 1 staat.
- Wordt de dispatch niet bevestigd, dan telt HEMS dit; na 3 mislukkingen wacht het 300 seconden alvorens het opnieuw probeert en staat de status op "Veilige ruststand".
- Lukt een Modbus-schrijving niet, dan wordt de fout geteld en gelogd.

### Status `sensor.hems_status`

De state is een van:

`Nul-op-de-meter`, `Hold`, `Laden uit net`, `Ontladen naar net`, `Forceer laden`, `Uit (AlphaESS standaard)`, `Veilige ruststand`, `Wijkt voor legacy-dispatch`, `Monitoring (geen aansturing)`.

Attributen o.a.: `setpoint_w`, `cutoff_soc`, `dead_man_s`, `modbus_fouten`, `reason`, `selection`, `bedrijfsmodus`, `plan_mode`, `soc`, `p1_w`, `batterij_w`, `handmatig_w`, `max_laden_w`, `max_ontladen_w`, `bms_laden_w`, `bms_ontladen_w`, `zou_doen` (in monitoring) en `laatste_write_s`.

---

## 3. Uitleg en kosten — `pyscript/hems_uitleg.py`

Deze taak draait **elk uur op minuut 5** en 150 seconden na het opstarten. Hij vergelijkt de werkelijkheid met het plan en berekent de netto kosten van vandaag.

- Leest de uurlijkse statistieken van vandaag uit de recorder voor import (dal/piek) en export (dal/piek).
- Vermenigvuldigt import per uur met het Zonneplan-uurtarief en export met `sensor.zonneplan_teruglevertarief_voor_energie_dashboard`.
- **`sensor.hems_kosten_vandaag`** (EUR): netto kosten vandaag tot nu, met attributen `import_eur`, `export_eur`, `uren_zonder_prijs`, `export_tarief_gebruikt` en `bijgewerkt`.
- **`sensor.hems_uitleg`**: state "bijgewerkt HH:MM" en attribuut `tekst` met een Nederlandse samenvatting:
  - actuele SoC tegenover de geplande SoC van het huidige uur en het verschil in procentpunt;
  - huidige HEMS-status en de planmodus van dit uur;
  - netto kosten, importkosten en exportopbrengst;
  - de verwachte plankosten uit `sensor.hems_plan` met het tijdstip van de berekening;
  - een waarschuwing als uren zonder prijs niet zijn meegerekend.

Bij ontbrekende recorder-statistieken wordt de update overgeslagen en een waarschuwing gelogd.

---

## 4. Gedeelde bibliotheek — `pyscript/modules/hems_lib.py`

Pure logica zonder Home Assistant-aanroepen, zodat alles ook los getest kan worden. Bewust geschreven zonder generator-expressies, `yield` of star-args vanwege de Pyscript-interpreter.

### Hardware- en Modbuslogica

- Constanten voor hub, slave, registeradressen en dispatchwaarden.
- `split_int32` voor 32-bits waarden in twee 16-bits registers (high word eerst).
- `soc_to_raw` (percentage × 2,5, begrensd 0–250).
- `build_dispatch_block`, `build_power_words` en `build_exit_block`.
- `decode_fault` zet foutregisters om in leesbare bitnamen voor batterij- en systeemfouten.

### Dataparsing en voorspelling

- `parse_prices` voor het Zonneplan-uurprijsattribuut.
- `parse_pv_hourly` voor Solcast `detailedHourly` (sommeert per uur).
- `hourly_temps` van dagverwachting naar 72 uurtemperaturen.
- `heat_deficit` en `fit_heating` voor lineaire regressie van stookvraag tegen temperatuur.
- `build_rows` bouwt uurrijen met prijs, PV, temperatuur en verbruik (temperatuurafhankelijk als weer en stookmodel beschikbaar zijn).

### Simulatie en kosten

- `step`: simuleert één uur voor een modus, inclusief laad-/ontlaadrendement, vermogenslimieten, min/max SoC en netto import/export.
- `plan_cost`: totale kosten van een plan inclusief terugleverfactor, slijtagekosten en eindwaarde van opgeslagen energie.
- `spread_ok`: prijsspread-eis voor netladen.
- `solar_covers`: controle of verwachte zon de batterij vult (voor de dagblokkade).

### Planning en validatie

- `fallback_plan`: de deterministische fallback-planner.
- `extract_json`: haalt een JSON-object uit een LLM-antwoord, ook uit een codeblok.
- `validate_plan`: schema-, waarde- en regelvalidatie van een AI-plan.
- `finalize_slots`: zet een plan om in opgeslagen slots met gesimuleerde SoC en uitleg.
- `find_slot`: zoekt het planuur bij een tijdstempel.
- `build_context`, `build_messages`, `SYSTEM_PROMPT`: opbouw van de LLM-prompt.

### Real-time beslissing

- `clamp_power`: begrenst een setpoint op laad-/ontlaadvermogen en min/max SoC.
- `decide`: bepaalt setpoint, cutoff-SoC en label voor `nom`, `hold`, `charge_grid`, `discharge_grid` en `force_charge`.

### Modelkeuze

- `select_models`: filtert de OpenRouter-catalogus op toegestane modellen, prijsband, contextlengte, structured output en tekstuitvoer, en sorteert op prijs.

---

## 5. HEMS-package — `packages/hems_vita_power.yaml`

### Helpers

| Helper | Functie |
|---|---|
| `input_select.hems_systeemmodus` | Hoofdmodus van HEMS (Uit, Auto, Forceer NOM, Forceer Laden, Hold, Handmatig laden) |
| `input_select.hems_bedrijfsmodus` | Monitoring (alleen rekenen) of Productie (aansturen) |
| `input_select.hems_openrouter_model` | Gekozen LLM voor de planner |
| `input_number.hems_min_soc` | Minimaal SoC-reservaat (5–50 %) |
| `input_number.hems_max_soc` | Maximaal SoC-doel (50–100 %) |
| `input_number.hems_max_vermogen` | Maximaal laad-/ontlaadvermogen (500–3600 W) |
| `input_number.hems_handmatig_vermogen` | Laadvermogen voor handmatig laden |
| `input_number.hems_handmatig_duur` | Maximale duur handmatig laden (minuten) |
| `input_number.hems_verbruik_nacht` / `_dag` | terugvalverbruik als statistiek ontbreekt |
| `input_number.hems_stookgrens` | Buitentemperatuur waaronder de verwarming stookvraag geeft |
| `input_number.hems_verwarming_w_per_graad` | Terugvalwaarde als het stookmodel niet gekalibreerd kan worden |
| `input_number.hems_terugleverfactor` | Fractie van de inkoopprijs die export oplevert |
| `input_boolean.hems_ai_planner_actief` | AI-planner aan/uit |
| `input_boolean.hems_net_ontladen_toestaan` | Ontladen naar het net toestaan |
| `input_boolean.hems_weer_gebruiken` | Weersvoorspelling en stookmodel gebruiken |
| `input_text.hems_systeemmodus_voor_pauze` | Onthoudt de HEMS-modus vóór een automatische pauze onder minimum-SoC (standaard `geen`) |
| `input_text.hems_planning_status` | Voortgang van de dagplanning: `Gereed` of `Bezig: ...` (voor de laadindicator op de dashboards) |

### Scripts

| Script | Functie |
|---|---|
| `script.hems_standaardwaarden` | Zet alle helpers terug naar de standaardwaarden (min SoC 15 %, max 95 %, max 3600 W, nacht 450 W, dag 700 W, terugleverfactor 0,6, stookgrens 15 °C, 30 W/graad, model Haiku 5.5) |
| `script.hems_handmatig_laden` | Start handmatig laden (alleen in Productie; anders verschijnt een melding) |
| `script.hems_handmatig_preset` | Zet een vast laadvermogen (parameter `watt`, 0–3600 W) en start handmatig laden |
| `script.hems_handmatig_stop` | Zet de systeemmodus terug op Auto |

### Template-sensoren

| Sensor | Betekenis |
|---|---|
| `sensor.hems_pv_vermogen` | Actueel PV-vermogen van de Enphase-omvormer |
| `sensor.hems_huisverbruik` | Huisverbruik = PV + netimport + batterijvermogen (laden negatief) |
| `sensor.hems_laadruimte` | Resterende laadruimte in kWh tot `hems_max_soc` (12 kWh) |
| `sensor.hems_bruikbare_energie` | Energie in kWh boven `hems_min_soc` |
| `sensor.hems_rte_totaal` | RTE totaal = totale ontlading / totale lading × 100 % |
| `sensor.hems_rte_deze_maand` | RTE van deze maand uit de maand-tellers |
| `sensor.hems_rte_afwijking_fabriek` | Verschil in procentpunt met de fabrieksopgave van 85 % |
| `binary_sensor.hems_bms_fout` | Aan bij batterij- of systeemfout (of onbekend foutregister) |
| `binary_sensor.hems_legacy_dispatch_actief` | Aan zolang een legacy force-/dispatchfunctie actief is |

### Utility meters

- `sensor.hems_maand_laden` en `sensor.hems_maand_ontladen` (maandelijks, op basis van de levensduurtellers van de omvormer).

### Automatisering

- **HEMS dagplanning herberekenen** (`hems_dagplanning`): roept `pyscript.hems_replan` aan om 06:30, 14:15 en 22:30.

---

## 6. AlphaESS-integratie — `packages/integration_alpha_ess.yaml`

Dit package vormt de volledige koppeling met de AlphaESS-omvormer via **Modbus TCP**. Het is gebaseerd op de AlphaESS-integratie van Hillview Lodge (oorspronkelijk Axel Koegler) en uitgebreid met eigen functies. Alle geheimen (host, poort, slave-ID) lopen via `!secret`.

### Modbus-hub en sensoren

- Hub `modbuspvsystem` (TCP) met polling van onder andere:
  - **Net**: vermogen en spanning per fase, frequentie, import/export, netbewaking en beveiligingsparameters (OvP, UvP, OfP, UfP).
  - **Omvormer**: vermogen per fase en totaal, back-upvermogen, werkmodus, temperatuur, serienummer, firmwareversies, waarschuwingen en fouten.
  - **Batterij**: vermogen, SoC, SoH, spanning, stroom, cel-temperatuur min/max, resterende tijd, BMS max laad-/ontlaadvermogen, status, fouten.
  - **PV**: vier PV-stringspannings/stromen/vermogens, PV-meter, totale PV-productie.
  - **Energietellers**: netimport, netexport, batterijlading/ontlading, lading uit net, PV-energie.
  - **Instellingen en status**: laad-/ontlaadgrens, laad- en ontlaadperiodes, max teruglevering, dispatch-registers (`0x0880` e.v.), dispatchmodus, cutoff-SoC, looptijd en vermogen.

### Helpers

- **16 input_booleans**: force charging/discharging/import/export met bijbehorende hold- en pauzeschakelaars, dispatch, peak shaving, excess export, clipping en PV-switch.
- **22 input_numbers**: cutoff-SoC, duur en vermogen per force-functie, peak shaving, dispatch, max teruglevering, clipping-offset en kalibratie-offset voor PV-energie.
- **3 input_selects**: inverter AC-limiet, laad-/ontlaadinstellingen en dispatchmodus.
- **8 input_datetimes**: twee laadperiodes en twee ontlaadperiodes (start en stop).
- **5 timers**: automatische afloop voor force charging, force discharging, force export, force import en dispatch.
- **3 input_buttons**: datum/tijd synchroniseren, dispatch reset en volledige dispatch reset.

### Automatiseringen (per categorie)

**Laad- en ontlaadgrenzen**

- `AlphaESS Charging Cutoff SoC` en `AlphaESS Discharging Cutoff SoC`: schrijven de ingestelde laad-/ontlaadgrens naar de omvormer.
- `AlphaESS Update Charging/Discharging Cutoff SoC Slider`: houden de schuiven in sync met de omvormerwaarden.
- `AlphaESS Max Feed to Grid` en `AlphaESS Update Max Feed To Grid Slider`: begrenzen en synchroniseren maximale teruglevering (register `0x0800`).
- `AlphaESS Cutoff SoC Hold Monitoring`: bewaakt of de omvormer de cutoff-grens vasthoudt en corrigeert waar nodig.

**Tijd en filtering**

- `AlphaESS Synchronise Date & Time`: zet de klok van de omvormer gelijk met Home Assistant.
- `AlphaESS Filter Clipping`: filtert de ruwe clipping-status met een vertraging van 10 seconden.

**Laad- en ontlaadregeling**

- `AlphaESS Charging Discharging Control` + update-automatisering: schakelt tussen laad-/ontlaadinstellingen.
- `AlphaESS Charging Periods` en `AlphaESS Discharging Periods` + update-automatiseringen: programmeren twee laad- en twee ontlaadvensters per dag in de omvormer.

**Forceerfuncties**

- `AlphaESS Force Charging`, `Force Discharging`, `Force Export` en `Force Import`: starten geforceerd laden, ontladen of handelen met cutoff-SoC, duur en vermogen; stoppen automatisch via timer of bij bereiken van de grens.
- `AlphaESS Force Import Pause/Resume` en `Peak Shaving Pause/Resume`, `Excess Export Pause/Resume`: Pauzeren en hervatten deze functies.
- Bijbehorende update-automatiseringen voor cutoff-SoC, duur en vermogen.

**Peak shaving en excess export**

- `AlphaESS Peak Shaving`: ontlaadt de accu om hoge huisverbruikspieken af te vlakken.
- `AlphaESS Excess Export`: exporteert overtollige PV-productie boven de ingestelde AC-limiet.

**Dispatch**

- `AlphaESS Dispatch`: stuurt een handmatige dispatch met gekozen modus, cutoff-SoC, duur, vermogen en PV-switch.
- Update-automatiseringen voor al deze dispatchparameters.

**Resetten**

- `AlphaESS Dispatch Reset`: stopt de dispatch wanneer een force-schakelaar wordt uitgezet.
- `AlphaESS Dispatch Reset Full`: zet de dispatch volledig uit (start 0, modus 0) bij het opstarten van Home Assistant, bij een onbekende netwaarde, via de knop, en na afloop van force-timers.
- **`HEMS dispatch reset onder minimum SoC`** (`HEMS_Dispatch_Reset_Onder_Min_SoC`): drukt op de knop "AlphaESS Dispatch Reset Full" zodra `sensor.alphaess_soc_battery` 30 seconden onder `input_number.hems_min_soc` staat, of telkens wanneer de SoC verder daalt terwijl hij al onder de grens staat. Werkt in elke systeemmodus, dus ook op Hold. Staat HEMS niet al op "Uit (AlphaESS Default)", dan wordt de huidige modus onthouden in `input_text.hems_systeemmodus_voor_pauze` en zet de automatisering HEMS op "Uit (AlphaESS Default)".
- **`HEMS herstel na minimum SoC`** (`HEMS_Herstel_Na_Min_SoC`): herstelt de onthouden systeemmodus zodra `sensor.alphaess_soc_battery` weer boven `input_number.hems_min_soc` komt en zet de onthouden helper terug op `geen`.

### Template-sensoren

Onder andere:

- `sensor.alphaess_total_house_load` en `sensor.alphaess_today_s_house_load`: huisverbruik totaal en vandaag.
- `sensor.alphaess_current_pv_production` en gefilterde versies.
- `sensor.alphaess_current_house_load`: actueel huisverbruik (bij UPS-modus direct netvermogen).
- Leesbare laad-/ontlaadperiode-teksten.
- Genormaliseerde IP-, subnet-, gateway- en firmwareversies.
- `sensor.alphaess_excess_power`, `sensor.alphaess_battery_full`, `sensor.alphaess_clipping`.
- Hulpsensoren voor de ApexCharts-grafieken (huisverbruik, netvermogen import/export, PV per string, batterijvermogen).
- `sensor.alphaess_total_energy_from_pv_calibrated` met de ingestelde offset.

### Utility meters

Dagtellers voor netimport, netexport, batterijlading, batterijontlading, PV-energie en PV-meter-energie.

> **Let op:** de hold-schakelaars `alphaess_helper_force_charging_hold` en `alphaess_helper_force_import_hold` staan in dit package op `initial: on`. Na een herstart van Home Assistant staan ze dus weer aan en kan HEMS niet aansturen (het wacht dan op legacy-dispatch). Zet ze handmatig uit als HEMS weer moet regelen.

---

## 7. Harde ontladingsgrens — `packages/alphaess_harde_ontladingsgrens.yaml`

Eén automatisering, `AlphaESS_Harde_Ontladingsgrens_10`:

- draait elke 5 minuten (`time_pattern minutes: /5`);
- controleert of `sensor.alphaess_soc_battery` op of onder 10 % staat;
- schrijft in dat geval via Modbus (hub `modbuspvsystem`, slave 85) register `2128` = 10, waarmee de ontladingsgrens van de omvormer op 10 % wordt geforceerd.

Dit is een extra beveiliging naast de min-SoC-instelling van HEMS en de cutoff in het dispatch-blok.

---

## 8. Dashboards

Beide dashboards zijn YAML-dashboards en tonen in grote lijnen dezelfde informatie. `hems.yaml` gebruikt **ApexCharts**, `hems_v2.yaml` gebruikt **Plotly** voor de drie grafieken. Andere kaarten zijn Mushroom-kaarten.

### Kaarten in `dashboards/hems.yaml` en `hems_v2.yaml`

1. **Kop en status** — titel, `sensor.hems_status`, bedrijfsmodus.
2. **Werkelijk tegenover plan** — tekst uit `sensor.hems_uitleg`, netto kosten vandaag, RTE totaal en deze maand.
3. **Bediening bovenaan** — bedrijfsmodus wisselen (met bevestiging), systeemmodus kiezen, chips voor status, BMS-fout, legacy-dispatch en planbron (kleur: paars bij OpenRouter, oranje anders).
4. **Vermogenskaarten** — PV, netto netvermogen, batterijvermogen en SoC.
5. **Setpointkaart** — SoC, actueel setpoint, "zou doen" (in monitoring) en reden.
6. **Drie grafieken**:
   - Vermogensstromen van de laatste 6 uur (PV, net, batterij);
   - HEMS 48 uur: prijs, gepland doel-SoC, verwacht SoC-verloop, actuele SoC, verwacht verbruik en modus (0 NOM, 1 hold, 2 netladen, 3 ontladen), met verticale "Nu"-lijn;
   - Geplande modus per uur (gestapelde balken voor NOM, hold, netladen en ontladen).
   - In `hems_v2.yaml` zijn deze drie kaarten `custom:plotly-graph`.
7. **Laatste AI-redenering** — samenvatting, bron, model, berekentijd, gesimuleerde kosten, fallback-reden, waarschuwingen en het plan-item van nu.
8. **Weer en stookvraag** — of weer wordt gebruikt, bron, stookmodel, basisverbruik, W/graad, stookgrens, koudste nacht en de verwachting.
9. **Handmatig laden (test)** — status, laadvermogen en duur, start/stop en presets van 500, 1000, 2000 en 3600 W. Werkt alleen in Productie.
10. **Bediening** — min/max SoC, max vermogen, knop "Herbereken dagplanning nu (OpenRouter)" (toont tijdens de berekening `Bezig: AI-poging x/3` met een oranje laadicoon), schakelaars voor AI-planner, netontlading en weer, stookgrens, extra W/graad, modelkeuze, knop "Ververs modellenlijst", terugvalverbruik nacht/dag, terugleverfactor en knop "Standaardwaarden instellen".
11. **Batterij- en BMS-status** — SoC, SoH, vermogen, bruikbare energie, laadruimte, batterij- en systeemfout, BMS-limieten, cel-temperaturen, werkmodus, dispatch-status, -modus, -vermogen en -tijd.
12. **Planning komende uren** — tabel van de eerste 24 planuren met tijd, prijs, modus, doel-SoC, verwachte SoC en toelichting.

---

## 9. Gebruik en bediening

### Normaal bedrijf

1. Zet de bedrijfsmodus op **Productie** als HEMS de batterij mag aansturen.
2. Kies **Auto (HEMS)** als systeemmodus.
3. Controleer dat er geen legacy-dispatch actief is (`binary_sensor.hems_legacy_dispatch_actief` uit) en dat de Hold-schakelaars uit staan.
4. Het plan wordt automatisch drie keer per dag herberekend of handmatig via de knop.

### Testen zonder aan te sturen

- Zet de bedrijfsmodus op **Monitoring**. HEMS toont in `sensor.hems_status` wat het zou doen, maar schrijft niets.

### Handmatig laden

- Alleen in **Productie**.
- Stel vermogen en maximale duur in of gebruik een preset.
- HEMS stopt automatisch bij max SoC of na de duur en zet de systeemmodus terug op Auto.
- De knop **Stop** zet de modus direct terug op Auto.

### Nul-op-de-meter forceren

- Kies **Forceer Nul-op-de-Meter**; het actuele plan wordt genegeerd.

### HEMS uitschakelen

- Kies **Uit (AlphaESS Default)**: HEMS stopt de dispatch en de omvormer werkt volgens zijn eigen instellingen.

### Beveiliging onder minimum-SoC

- Zodra de accu 30 seconden onder `input_number.hems_min_soc` staat (bijvoorbeeld ingesteld op 12 % en SoC 10 %), zet HEMS zichzelf op **Uit (AlphaESS Default)** en drukt het op de knop **AlphaESS Dispatch Reset Full**. Dit gebeurt in elke systeemmodus, dus ook als HEMS op **Hold** staat.
- De vorige modus wordt onthouden in `input_text.hems_systeemmodus_voor_pauze`.
- Zakt de SoC terwijl hij al onder de grens staat verder, dan wordt opnieuw een volledige dispatchreset uitgevoerd.
- Komt de SoC weer boven `input_number.hems_min_soc`, dan herstelt HEMS automatisch de onthouden systeemmodus.
- Handmatig kan dezelfde reset altijd via de knop **AlphaESS Dispatch Reset Full** of via de service `input_button.press`.

### Planning en modellen

- **Herbereken dagplanning nu (OpenRouter)**: roept `pyscript.hems_replan` aan. Tijdens de berekening toont de knop `Bezig: planning voorbereiden` of `Bezig: AI-poging x/3` met een oranje `mdi:loading`-icoon. Een tweede tik wordt genegeerd zolang de berekening loopt.
- **Ververs modellenlijst**: roept `pyscript.hems_refresh_models` aan en vult de keuzelijst opnieuw.
- **Standaardwaarden instellen**: zet de belangrijkste helpers terug naar de standaardwaarden.

---

## 10. Veiligheidsmaatregelen op een rij

- **Min/max SoC**: begrenzing van laden en ontladen in de regelaar én in het dispatch-blok.
- **BMS-limieten en 3600 W hardwaregrens**: het effectieve vermogen is altijd het minimum van gebruiker, BMS en 3600 W.
- **Foutregisters**: batterij- en systeemfouten worden gedecodeerd; bij een fout gaat HEMS naar de veilige ruststand.
- **Werkmodusbewaking**: alleen Wait (0) en Online (1) zijn toegestaan.
- **Verouderde data**: SoC, batterijvermogen en dispatch-status ouder dan 90 seconden of P1 ouder dan 180 seconden blokkeren aansturing.
- **Dead-man's switch**: dispatch-time van 120 seconden in de omvormer; HEMS ververst elke 60 seconden.
- **Bevestigingscontrole**: 20 seconden na schrijven controle op `dispatch_start = 1`, met herhaalpogingen en wachttijd van 300 seconden.
- **Herstelwacht**: 30 seconden stabiele metingen na een storing.
- **Dagbewaking netladen**: geen netladen tussen 08:00 en 16:59 als de zon de batterij voldoende kan vullen.
- **Netontlading**: alleen bij expliciete toestemming en alleen in dure piekuren.
- **Legacy-voorrang**: bestaande AlphaESS force-/dispatchfuncties krijgen altijd voorrang; HEMS wijkt dan.
- **AI-kostenbewaking en pogingslimiet**: een AI-plan dat meer dan 15 % duurder is dan de fallback wordt afgekeurd en telt mee als poging; na maximaal 3 AI-pogingen schakelt HEMS over op de fallback-planner.
- **Harde ontladingsgrens**: elke 5 minuten wordt bij SoC ≤ 10 % register 2128 op 10 % gezet.
- **Reset onder minimum-SoC**: staat de SoC 30 seconden onder `input_number.hems_min_soc`, dan wordt de volledige dispatch gereset en HEMS gepauzeerd op "Uit (AlphaESS Default)"; bij elke verdere daling volgt opnieuw een reset en boven de grens hervat HEMS automatisch de onthouden modus. Dit werkt ook op Hold.

---

## 11. Installatie en vereisten

### Home Assistant-onderdelen

- Home Assistant met de **Pyscript**-integratie (HACS) en `allow_all_imports: true`.
- **Modbus**-integratie voor de AlphaESS-omvormer.
- **Recorder** met langetermijnstatistieken (voor verbruiksprofiel, stookmodel en kosten).
- **Template** en **Utility meter** (ingebouwd).
- **HACS-kaarten**:
  - `custom:mushroom-*` (Mushroom Cards);
  - `custom:apexcharts-card` voor `hems.yaml`;
  - `custom:plotly-graph` voor `hems_v2.yaml`.

### Benodigde bronnen en sensoren

| Bron | Gebruikt voor |
|---|---|
| `sensor.alphaess_*` | Omvormer, batterij, PV, fouten, dispatch |
| `sensor.p1_netto` | DSMR P1 netvermogen |
| `sensor.zonneplan_current_electricity_tariff` | Uurtarieven (attribuut `forecast`) |
| `sensor.zonneplan_teruglevertarief_voor_energie_dashboard` | Exporttarief |
| `sensor.solcast_pv_forecast_*` (vandaag/morgen + `detailedHourly` + resterende voorspelling) | PV-voorspelling en dagbewaking |
| `sensor.energy_production_today` / `_tomorrow` (Forecast.Solar) | PV-totalen in de prompt |
| `weather.buienradar` | Weersverwachting |
| `sensor.envoy_*` (Enphase) | Actueel PV-vermogen en levensproductie |
| `sensor.hems_huisverbruik` | Verbruiksprofiel uit recorder |
| DSMR-uurstatistieken (`sensor.verbruik_net_daltarief`, `_piektarief`, `sensor.teruglevering_net_dal`, `_piek`) | Netto kosten en uitleg |
| `sensor.daikinap71457_climatecontrol_outdoor_temperature` | Buitentemperatuur voor stookkalibratie |

### Geheimen en `configuration.yaml`

Deze staan **niet** in het repository:

- `alphaess_modbus_host_ip`, `alphaess_modbus_host_port`, `alphaess_modbus_slaveId` in `secrets.yaml`;
- `openrouter_api_key` in het `pyscript`-blok van `configuration.yaml`.

### Bestanden plaatsen

1. Zet de inhoud van `packages/` in `/config/packages/` (geladen via `homeassistant: packages: !include_dir_named packages`).
2. Zet `pyscript/hems_*.py` en `pyscript/modules/hems_*.py` in `/config/pyscript/` en `/config/pyscript/modules/`.
3. Registreer de dashboards in `configuration.yaml` (YAML-modus), bijvoorbeeld:

```yaml
lovelace:
  dashboards:
    hems-dashboard:
      mode: yaml
      filename: dashboards/hems.yaml
      title: HEMS
      icon: mdi:home-battery
      show_in_sidebar: true
    hems-v2-dashboard:
      mode: yaml
      filename: dashboards/hems_v2.yaml
      title: HEMS v2
      icon: mdi:home-battery-outline
      show_in_sidebar: true
```

4. Herstart Home Assistant of herlaad de relevante onderdelen (Pyscript, automatiseringen, template-sensoren).

---

## 12. Belangrijkste entiteiten

### Sensoren

| Entiteit | Betekenis |
|---|---|
| `sensor.hems_status` | Actuele HEMS-status en setpoint |
| `sensor.hems_plan` | Planning met slots en bron |
| `sensor.hems_ai_redenering` | Uitleg van het model bij het huidige uur |
| `sensor.hems_uitleg` | Uurlijkse tekst: werkelijk tegenover plan en kosten |
| `sensor.hems_kosten_vandaag` | Netto kosten vandaag in EUR |
| `sensor.hems_pv_vermogen` | Actueel PV-vermogen |
| `sensor.hems_huisverbruik` | Berekend huisverbruik |
| `sensor.hems_bruikbare_energie` | Bruikbare energie boven min-SoC |
| `sensor.hems_laadruimte` | Laadruimte tot max-SoC |
| `sensor.hems_rte_totaal` / `_deze_maand` / `_afwijking_fabriek` | Batterijrendement |
| `binary_sensor.hems_bms_fout` | Batterij- of systeemfout |
| `binary_sensor.hems_legacy_dispatch_actief` | Legacy-dispatch actief |

### Services

| Service | Functie |
|---|---|
| `pyscript.hems_replan` | Herberekent de dagplanning (optioneel `use_ai: false`) |
| `pyscript.hems_refresh_models` | Ververs de OpenRouter-modellenlijst |

### Knoppen en schakelaars

| Entiteit | Functie |
|---|---|
| `input_button.alphaess_helper_dispatch_reset_full` | Volledige dispatchreset |
| `automation.hems_dispatch_reset_onder_minimum_soc` | Reset dispatch en pauzeer HEMS wanneer de SoC onder minimum-SoC zakt (ook op Hold) |
| `automation.hems_herstel_na_minimum_soc` | Herstel de onthouden HEMS-modus zodra de SoC weer boven minimum-SoC komt |
| `input_text.hems_systeemmodus_voor_pauze` | Onthouden HEMS-modus voor herstel na pauze |
| `input_text.hems_planning_status` | Voortgangsstatus van de dagplanning (`Gereed` of `Bezig: ...`) |
| `automation.alphaess_harde_ontladingsgrens_10` | Forceert 10 % ontladingsgrens elke 5 minuten |
| `input_select.hems_systeemmodus` | Hoofdmodus HEMS |
| `input_select.hems_bedrijfsmodus` | Monitoring/Productie |

---

## 13. Versiebeheer

- Elke wijziging krijgt een **SemVer-versienummer** in `VERSION`, een vermelding in `CHANGELOG.md`, een commit en een git-tag (`vX.Y.Z`).
- Git-historisch overzicht:

| Versie | Inhoud |
|---|---|
| 0.1.0 | Eerste back-up: planner, real-time regelaar, gedeelde modules, helpers, dashboard |
| 0.2.0 | RTE, uitleg en kosten, vergrote 48-uurskaart, HEMS v2 met Plotly |
| 0.3.0 | AlphaESS-integratie en harde ontladingsgrens toegevoegd |
| 0.4.0 | Uitgebreide README met alle functies |
| 0.5.0 | Beveiliging onder minimum-SoC: dispatchreset, tijdelijke HEMS-pauze en automatisch herstel |
| 0.6.0 | Maximaal 3 AI-pogingen met foutfeedback en 10000 tokens, daarna fallback |
| 0.7.0 | Laadindicator op de herberekenknop in beide dashboards en bescherming tegen dubbel starten |

---

## 14. Wat bewust niet in het repository staat

- `secrets.yaml` (API-sleutels, wachtwoorden, Modbus-adres);
- `configuration.yaml` (bevat Home Assistant-specifieke configuratie en geheimen);
- `.storage/` (Home Assistant-registers, dashboards in storage-modus);
- databases, logbestanden, back-ups en `/config/hems_plan.json` (runtime-plan).

---

## 15. Aandachtspunten en beperkingen

- **Legacy-dispatch heeft voorrang.** Zolang een van de oude AlphaESS force-/dispatchschakelaars aan staat, regelt HEMS niet. De Hold-schakelaars staan na een herstart standaard weer aan (`initial: on`).
- **Fallback-planner plant geen netontlading.** `discharge_grid` komt alleen voor in een goedgekeurd AI-plan en alleen als netontlading is toegestaan.
- **Weer en stookmodel zijn afhankelijk van Buienradar en recorder-statistieken.** Zonder weer valt de planner terug op het vaste nacht-/dagprofiel.
- **AI-plan is afhankelijk van OpenRouter.** Bij een fout, ontbrekende sleutel of ongeldig antwoord probeert de planner het tot maximaal 3 keer en schakelt daarna automatisch over op de fallback.
- **De planner is een dagplanning, geen garantie.** De real-time regelaar voert het plan uit binnen de veiligheidsgrenzen en kan afwijken door actuele metingen (bijv. dagbewaking netladen of min/max SoC).
- **Het AlphaESS-package is oorspronkelijk extern.** De bovenste regels van `packages/integration_alpha_ess.yaml` bevatten de volledige changelog en bronvermelding van de Hillview Lodge-versie.
