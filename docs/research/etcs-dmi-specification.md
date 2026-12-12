# Official ETCS Driver Machine Interface (DMI) Specification: ERA_ERTMS_015560, UK mph Adaptations & ATO over ETCS (GoA2)

This document synthesizes primary European and British railway signalling specifications—primarily **ERA_ERTMS_015560** (*ETCS Driver Machine Interface*, v3.6.0 / Baseline 3 R2 and v4.0.0 / Baseline 4 / CCS TSI 2023), **UNISIG SUBSET-026** (*ETCS System Requirements Specification*), **UNISIG SUBSET-125 / SUBSET-130** (*ERTMS/ATO over ETCS*), and **RSSB GERT8402** (*ERTMS/ETCS DMI National Requirements for Great Britain*)—as a complete engineering reference for implementing an authentic ETCS DMI.

---

## 1. Official 24-Bit RGB Colour Palette (ERA_ERTMS_015560, Table 4)

All visual elements on an ETCS DMI are strictly restricted to the 12 harmonized 24-bit RGB colours defined in **ERA_ERTMS_015560** (Section 5.1.2 / Table 4). No arbitrary hues or gradients are permitted on the default driving window so that safety-critical colour coding (Yellow = Indication, Orange = Overspeed/Warning, Red = Intervention) remains unambiguous across cab lighting conditions.

| Nr | Official Colour Name | RGB `(R, G, B)` | Hex Code | Primary DMI Usage |
| :-: | :--- | :--- | :--- | :--- |
| **1** | **White** | `(255, 255, 255)` | `#FFFFFF` | Active speed dial ticks/numerals, TSM Normal CSG (`V_target` → `V_perm`), high-contrast digital text, intervention digital speed |
| **2** | **Black** | `(0, 0, 0)` | `#000000` | Digital speed numerals inside Grey/Yellow/Orange pointer hub, borders, dark text on light fills |
| **3** | **Grey** | `(195, 195, 195)` | `#C3C3C3` | Normal speed pointer/hub, A2 digital distance, A3 distance bar, G13 local time, standard labels & static icons |
| **4** | **Medium Grey** | `(150, 150, 150)` | `#969696` | RSM Release Speed (`0` → `V_release`) CSG ring segment, major Planning Area scale lines (0 m, 500 m, 1000 m), secondary lines |
| **5** | **Dark Grey** | `(85, 85, 85)` | `#555555` | Baseline CSG outer ring (`0` → `V_perm` in CSM, `0` → `V_target` in TSM), inactive/disabled buttons, borders |
| **6** | **Dark Blue** | `(3, 17, 34)` | `#031122` | Primary screen background across all default driving areas |
| **7** | **Shadow** | `(8, 24, 57)` | `#081839` | 3D button bevels, soft-key shadows, recessed area separators |
| **8** | **Yellow** | `(223, 223, 0)` | `#DFDF00` | **Indication Status (`IndS`)**: TSM/RSM speed pointer, `V_target` → `V_perm` CSG arc, PASP horizontal Indication Marker, yellow acknowledgement frames |
| **9** | **Orange** | `(234, 145, 0)` | `#EA9100` | **Overspeed (`OvS`) & Warning (`WaS`)**: speed pointer, `V_perm` → `V_SBI` CSG arc |
| **10** | **Red** | `(191, 0, 2)` | `#BF0002` | **Intervention (`IntS`)**: speed pointer (with white digits), `V_perm` → `V_SBI` CSG arc, brake intervention (`ST01`) / Trip alerts |
| **11** | **PASP Dark** | `(33, 49, 74)` | `#21314A` | Background fill of the Planning Area Speed Profile (Area D7) |
| **12** | **PASP Light** | `(41, 74, 107)` | `#294A6B` | Foreground stepped speed-profile bars inside the Planning Area (Area D7) |

---

## 2. Screen Layout & 640×480 Reference Grid (ERA_ERTMS_015560, Section 5.1)

ERA_ERTMS_015560 defines the DMI layout on a logical reference grid of **640 × 480 cells** (1:1 pixels at standard 4:3 VGA resolution, scaled proportionally on higher-resolution displays). Every area and sub-area sums cleanly to `640 × 480`:

```
  0      54                          334                     580     640
0 +-------------------------------------------------------------------+
  |                          Top Margin Z (640 × 15)                  |
15+------+---------------------------+-----------------------+--------+
  |  A1  |                           | D9(40)| D10(166)|D11  |   F1   |
  | 54×54|                           +---+---+--+--+---+-----+  60×50 |
  +------+                           |   |   |  |  |   |  |  +--------+
  |  A2  |                           |   |D2 |D5|D6|   |D8|  |   F2   |
  | 54×30|          Area B           |D1 |D3 |  |  |D7 |  |  |  60×50 |
  +------+       (280 × 300)         |40 |D4 |18|14|93 |6 |  +--------+
  |      |      Circular Speed       |   |75 |  |  |   |  |  |   F3   |
  |  A3  |      Gauge & Modes        |   |   |  |  |   |  |  |  60×50 |
  |54×191|                           |   |   |  |  |   |  |  +--------+
  |      |   [B6]              [B7]  +---+---+--+--+---+-----+   F4   |
  +------+  36×36              36×36 |D12(40)| D13(166)|D14  |  60×50 |
  |  A4  |                           +----+----+----+----+---+--------+
  | 54×25|                           | G1 | G2 | G3 | G4 |G5 |   F5   |
315+-----+---------------------------+----+----+----+----+---+  60×50 |
  |          Area C (334 × 50)       | G6 | G7 | G8 | G9 |G10+--------+
  |    [C8/C9] [C1] [C2..C7]         |49×50 each        |50 |   F6   |
365+------+-----------------+--------+----+---------+----+---+  60×50 |
  | E1-E4 |   E5..E9 Text   |  E10   | G11|   G12   |  G13   +--------+
  |54×25×4|    Messages     | 46×50  |63× | 120×50  | 63×50  |   F7   |
  |       |   (234 × 20×5)  +--------+ 50 |         |        +--------+
  |       |                 |  E11   |    |         |        |  F8/F9 |
465+------+-----------------+--------+----+---------+--------+--------+
  |                        Bottom Margin Y (640 × 15)                 |
480+------------------------------------------------------------------+
```

### Top-Level Area Dimensions

| Area | Origin `(x, y)` | Size `(W × H)` | Role |
| :---: | :--- | :--- | :--- |
| **Z** | `(0, 0)` | `640 × 15` | Top screen margin (Dark Blue `#031122`) |
| **A** | `(0, 15)` | `54 × 300` | Braking / Target Distance & LSSMA supervision |
| **B** | `(54, 15)` | `280 × 300` | Circular Speed Gauge (CSG), Speed Dial, Release Speed, ETCS Mode |
| **C** | `(0, 315)` | `334 × 50` | Supplementary driving info: Mode/Level ack, Track Conditions, ETCS Level, Brake Intervention |
| **D** | `(334, 15)` | `246 × 300` | Planning Area: Distance Scale, Track Conditions, Gradient, PASP, Scale Controls |
| **E** | `(0, 365)` | `334 × 100` | Monitoring info: Safe Radio Status (`E1`), Text Messages (`E5–E9`), Scroll (`E10–E11`) |
| **F** | `(580, 15)` | `60 × 450` | Main Menu & Function Soft-Key column (`F1–F9`, `60 × 50` each) |
| **G** | `(334, 315)` | `246 × 150` | Supplementary train/system status (`G1–G10`), Geographical Position (`G12`), Local Time (`G13`) |
| **Y** | `(0, 465)` | `640 × 15` | Bottom screen margin (Dark Blue `#031122`) |

*Checksums:* Width `54 + 280 + 246 + 60 = 640`; Height `15 + 300 + 50 + 100 + 15 = 480` (right side: `15 + 300 + 150 + 15 = 480`; Area F: `15 + 450 + 15 = 480`).

---

## 3. Area A: Target Distance & Braking Supervision (Section 8.2.2)

Area A (`54 × 300`) sits immediately left of the speed dial and displays braking target distance information when operating in **TSM** or **RSM** (or LSSMA in Limited Supervision mode).

### Sub-Area Breakdown

| Sub-Area | Size `(W × H)` | Function & Rules |
| :---: | :--- | :--- |
| **A1** | `54 × 54` | **Lowest Supervised Speed within the Movement Authority (LSSMA)** in Limited Supervision (`LS`) mode, or supervision status/heading. *(Note: On a standard ETCS DMI, there is **no standalone digital box for Target Speed**—`V_target` is indicated graphically on the Circular Speed Gauge in Area B2.)* |
| **A2** | `54 × 30` | **Distance to Target (Digital):** Displayed in **Grey (`#C3C3C3`)**, rounded to the **nearest 10 m** (ERA_ERTMS_015560 Section 8.2.2.2.6). Only visible when a braking target is active (e.g., TSM/RSM or EoA approach). |
| **A3** | `54 × 191` | **Distance to Target Bar & Scale:** Vertical **Grey (`#C3C3C3`)** bar of width **10 cells** (anchored on the right of A3 with bottom-left at `(29, 186)` relative to A3) paired with a 0–1000 m tick scale on its left. |
| **A4** | `54 × 25` | **Slippery Rail / Auxiliary Text Heading:** Displays adhesion/slippery-rail status or contextual descriptor. |

### Area A3 Distance Scale Formula & Official Table 12 Coordinates

Per **ERA_ERTMS_015560 Section 8.2.2.1.4**, the distance-to-target bar spans **0 to 1000 m** using a **piecewise linear-logarithmic scale**:
- **0 m to 100 m (Linear):** Spans `33` cells (`y = 185` down to `y = 152`):
  $$y(d) = 185 - 0.33\,d \qquad (0 \le d \le 100\text{ m})$$
- **100 m to 1000 m (Logarithmic):** Spans `153` cells (`y = 152` down to `y = -1`):
  $$y(d) = 152 - 153 \log_{10}\!\left(\frac{d}{100}\right) \qquad (100 < d \le 1000\text{ m})$$
- Distances above `1000 m` clamp the bar at full height (`1000 m`) while `A2` continues showing the digital distance rounded to the nearest `10 m`.

| Distance | Table 12 `(X, Y)` (A3-local) | Formula `y(d)` | Tick Style |
| :---: | :---: | :---: | :--- |
| **1000 m** | `(12, -1)` | `-1.0` | Major (long tick from `x = 12`) |
| **900 m** | `(16, 6)` | `6.0` | Minor (short tick from `x = 16`) |
| **800 m** | `(16, 13)` | `13.8` | Minor |
| **700 m** | `(16, 22)` | `22.7` | Minor |
| **600 m** | `(16, 32)` | `32.9` | Minor |
| **500 m** | `(12, 45)` | `45.1` | Major (long tick from `x = 12`) |
| **400 m** | `(16, 59)` | `59.9` | Minor |
| **300 m** | `(16, 79)` | `79.0` | Minor |
| **200 m** | `(16, 105)` | `105.9` | Minor |
| **100 m** | `(16, 152)` | `152.0` | Minor (linear/log knee) |
| **0 m** | `(12, 185)` | `185.0` | Major (long baseline tick from `x = 12`) |

---

## 4. Area B: Circular Speed Gauge (CSG), Speed Dial & Modes (Section 8.2.1)

Area B (`280 × 300`) is the primary driving instrument.

### Sub-Area Breakdown

| Sub-Area | Size / Position (B-local) | Function |
| :---: | :--- | :--- |
| **B0** | `280 × 300` | Main speed dial container |
| **B1** | `50 × 50` (centered in dial) | **Speed Pointer Hub & Digital Current Speed** (up to 3 digits; hub shares the pointer needle colour) |
| **B2** | Circular ring around dial | **Circular Speed Gauge (CSG):** Dynamic coloured speed arcs and permitted/target speed hooks |
| **B3 / B4 / B5** | Below dial hub (horizontal row) | **Track Condition Orders & Announcements** (excluding tunnel stopping areas), filled left-to-right (e.g., lower/raise pantograph, open/close main circuit breaker, sound horn) |
| **B6** | `36 × 36`, center `(26, 274)` | **Release Speed (Digital):** Displays `V_release` numerically when Release Speed Monitoring is active |
| **B7** | `36 × 36`, center `(254, 274)` | **ETCS Mode Symbol:** Displays the active ETCS mode icon (`FS`, `OS`, `SR`, `SH`, `UN`, `SL`, `SB`, `TR`, `PT`, `SF`, `IS`, `NL`, `LS`, `RV`, and in Baseline 4 `AD` — Automatic Driving) |

### 4.1 Speed Dial Geometry & Standard Scales

Using the ERA convention where **`0°` is vertically upwards (12 o'clock)** and positive angles rotate clockwise:
- **Arc Span:** **`-144°` (`0 km/h`, bottom-left) to `+144°` (`V_max`, bottom-right)** — total sweep **`288°`**.
- **Four Standard Metric Dial Ranges:**

| Dial Max | Mapping Type | Angular Scale | Breakpoint |
| :---: | :--- | :--- | :--- |
| **140 km/h** | Linear | `2.057° / (km/h)` (`20.57°` per 10 km/h) | None |
| **180 km/h** | Linear | `1.600° / (km/h)` (`16.00°` per 10 km/h) | None |
| **250 km/h** | Linear | `1.152° / (km/h)` (`11.52°` per 10 km/h) | None |
| **400 km/h** | **Dual-segment linear (non-linear)** | **0–200 km/h:** `0.960° / (km/h)` (`9.6°` per 10 km/h, `-144°` → `+48°`)<br>**200–400 km/h:** `0.480° / (km/h)` (`4.8°` per 10 km/h, `+48°` → `+144°`) | `200 km/h` at `+48°` |

### 4.2 Speed Pointer & Circular Speed Gauge (CSG) Colour Matrix (Tables 8 & 9)

ETCS supervises speed across three monitoring regimes—**CSM** (Ceiling Speed Monitoring), **TSM** (Target Speed Monitoring), and **RSM** (Release Speed Monitoring)—and five supervision statuses: **NoS** (Normal), **IndS** (Indication), **OvS** (Overspeed), **WaS** (Warning), and **IntS** (Intervention).

| Regime | Supervision Status | Pointer & Hub (`B1`) | Digital Speed Text | CSG: `0` → `V_target` (or `V_release`) | CSG: `V_target` → `V_perm` | Hook at `V_perm` | CSG: `V_perm` → `V_SBI` |
| :---: | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **CSM** | **NoS** (Normal) | **Grey** `#C3C3C3` | Black | Dark Grey (`0` → `V_perm`) | *(none)* | Dark Grey | *(none)* |
| **CSM** | **OvS** (Overspeed) | **Orange** `#EA9100` | Black | Dark Grey (`0` → `V_perm`) | *(none)* | Dark Grey | **Orange** `#EA9100` |
| **CSM** | **WaS** (Warning) | **Orange** `#EA9100` | Black | Dark Grey (`0` → `V_perm`) | *(none)* | Dark Grey | **Orange** `#EA9100` |
| **CSM** | **IntS** (Intervention) | **Red** `#BF0002` | **White** | Dark Grey (`0` → `V_perm`) | *(none)* | Dark Grey | **Red** `#BF0002` |
| **TSM** | **NoS** (Normal) | **Grey** `#C3C3C3` | Black | Dark Grey | **White** `#FFFFFF` | White / Dark Grey | *(none)* |
| **TSM** | **IndS** (Indication) | **Yellow** `#DFDF00` | Black | Dark Grey | **Yellow** `#DFDF00` | **Yellow** | *(none)* |
| **TSM** | **OvS** (Overspeed) | **Orange** `#EA9100` | Black | Dark Grey | **Yellow** (or White) | Yellow / Dark Grey | **Orange** `#EA9100` |
| **TSM** | **WaS** (Warning) | **Orange** `#EA9100` | Black | Dark Grey | **Yellow** (or White) | Yellow / Dark Grey | **Orange** `#EA9100` |
| **TSM** | **IntS** (Intervention) | **Red** `#BF0002` | **White** | Dark Grey | **Yellow** (or White) | Yellow / Dark Grey | **Red** `#BF0002` |
| **RSM** | **IndS** (`v ≤ V_release`) | **Yellow** `#DFDF00` | Black | **Medium Grey** (`0` → `V_release`) | **Yellow** (if `V_perm > V_release`) | Yellow / Dark Grey | *(none)* |
| **RSM** | **OvS / WaS** | **Orange** `#EA9100` | Black | **Medium Grey** (`0` → `V_release`) | **Yellow** | Dark Grey | **Orange** `#EA9100` |
| **RSM** | **IntS** (Intervention) | **Red** `#BF0002` | **White** | **Medium Grey** (`0` → `V_release`) | **Yellow** | Dark Grey | **Red** `#BF0002` |

*Key implementation notes:*
- The **Permitted Speed Hook** extends radially inward from the CSG outer ring at `V_perm` so the driver can immediately distinguish `V_perm` from `V_target` and `V_SBI`.
- In **RSM**, `V_release` is shown both digitally in **B6** and graphically as a **Medium Grey (`#969696`)** ring segment from `0` to `V_release` on the outer circumference of the CSG.
- Audible warnings accompany status transitions (e.g., *Sinfo* chime on Indication, continuous/pulsed warning tone on WaS/IntS per ERA_ERTMS_015560 Section 6).

---

## 5. Area C: Supplementary Driving Information (Section 8.2.3)

Area C (`334 × 50`, positioned directly beneath Areas A and B) displays mode/level acknowledgements, level indicators, override status, adhesion, and brake intervention symbols.

| Sub-Area | Size `(W × H)` | Function & Standard Symbols |
| :---: | :--- | :--- |
| **C1** | `58 × 50` | **Mode / Level Transition Acknowledgement:** Flashing yellow-framed icons requiring driver confirmation (e.g., entering `OS`, `SR`, `SH`, `RV`, or acknowledging an announced level transition). |
| **C2, C3, C4** | `3 × (37 × 50)` | **Tunnel Stopping Area** warnings and supplementary track-condition icons. |
| **C5, C6** | `2 × (37 × 50)` | **Adhesion / Supplementary Driving Icons:** Reduced adhesion / slippery rail, reversal permitted, etc. |
| **C7** | `37 × 50` | **Override Status (`MO03`):** Persistently displayed while *Override EoA* is active. |
| **C8** | `54 × 50` *(or split with C9)* | **ETCS Level Indicator:** `LE01` (Level 0), `LE02` (Level NTC + national system abbreviation), `LE03` (Level 1), `LE04` (Level 2), `LE05` (Level 3). |
| **C9** | Adjacent to C8 | **Brake Intervention (`ST01`):** Displayed whenever ETCS commands a Service Brake or Emergency Brake intervention (e.g., overspeed intervention or unauthorized passing of EoA / Trip). |

---

## 6. Area D: Planning Area (Section 8.3)

Area D (`246 × 300`) presents look-ahead track data in Full Supervision (`FS`) mode, oriented with the **front of the train at the bottom (`0 m`)** and distance increasing upwards.

### 6.1 Sub-Area Dimensions (Exact 246 × 300 Grid)

| Row / Band | Sub-Area | Size `(W × H)` | Function |
| :--- | :---: | :--- | :--- |
| **Top Bar** (`H = 15`) | **D9** | `40 × 15` | **Scale Up (`+`)** control (zoom out to longer horizon) |
| | **D10** | `166 × 15` | Top planning border / header |
| | **D11** | `40 × 15` | Auxiliary top-right planning control |
| **Main Strip** (`H = 270`) | **D1** | `40 × 270` | **Distance Scale Numerals** (right-aligned next to horizontal scale lines) |
| | **D2, D3, D4** | `3 × (25 × 270)` | **Track Condition Orders & Announcements** (e.g., `PL01–PL04` pantograph, neutral section, radio hole, whistle) |
| | **D5** | `18 × 270` | Spacing / supplementary track-condition column |
| | **D6** | `14 × 270` | **Gradient Profile:** Upward (`+`) and downward (`-`) slope bars with per-mille (`‰`) numerals (Grey `#C3C3C3` for uphill, Dark Grey `#555555` for downhill) |
| | **D7** | `93 × 270` | **Planning Area Speed Profile (PASP):** Stepped speed bars (`PASP Light` `#294A6B` over `PASP Dark` `#21314A`), speed discontinuity triangles (`PL21`/`PL22`), and horizontal **Yellow Indication Marker** |
| | **D8** | `6 × 270` | Right margin / border |
| **Bottom Bar** (`H = 15`) | **D12** | `40 × 15` | **Scale Down (`-`)** control (zoom in to shorter horizon) |
| | **D13** | `166 × 15` | Bottom planning border |
| | **D14** | `40 × 15` *(touch: `40 × 30`)* | **Hide / Show Planning Area** toggle button (touch-sensitive zone extended +15 cells downward) |

*Checksum:* Widths `40 + 25 + 25 + 25 + 18 + 14 + 93 + 6 = 246`; Top/Bottom rows `40 + 166 + 40 = 246`; Heights `15 + 270 + 15 = 300`.

### 6.2 Distance Scale Ranges & Logarithmic Layout (Section 8.3.3, Table 17)

- **Six Selectable Horizon Ranges:** `0–1000 m`, `0–2000 m`, `0–4000 m`, `0–8000 m`, `0–16000 m`, `0–32000 m`.
- **Linear-to-Logarithmic Mapping:** **9 horizontal scale lines** span areas `D2–D7`. The segment from the 1st line (`0 m`) to the 2nd line is **linear**, and from the 2nd line to the 9th line (maximum range) is **logarithmic** (e.g., for the `0–4000 m` range, the 9 lines correspond to `0, 100, 200, 300, 400, 500, 1000, 2000, 4000 m`, with major 2-cell Medium Grey lines at `0`, the midpoint, and max range).

### 6.3 PASP Bar Width Discretization & Indication Marker (Section 8.3.4)

Inside **Area D7**, the **Planning Area Speed Profile (PASP)** renders upcoming **Most Restrictive Speed Profile (`V_MRSP`)** steps in **PASP Light (`#294A6B`)** against a **PASP Dark (`#21314A`)** background. Rather than plotting a continuous horizontal speed axis, ERA_ERTMS_015560 quantizes bar width relative to the current ceiling permitted speed (`V_MRSP` at the train's front = `100%` / full PASP width):

| Upcoming Speed Ratio (`V_upcoming / V_MRSP_current`) | PASP Bar Width |
| :--- | :---: |
| **`100%`** (equal to or higher than current `V_MRSP`) | **100%** (`4/4` of PASP width) |
| **`75%` to `99%`** | **75%** (`3/4` of PASP width — shortened by `1/4`) |
| **`50%` to `74%`** | **50%** (`2/4` of PASP width — shortened by `1/2`) |
| **`1%` to `49%`** | **25%** (`1/4` of PASP width — shortened by `3/4`) |
| **`0%`** (`V_target = 0`, End of Authority / Stop) | **0%** (bar terminates cleanly at EoA) |

- **Indication Marker:** A horizontal **Yellow (`#DFDF00`)** line spanning the width of `D7` marks the exact track distance where the braking-curve **Indication Point** begins for the next speed reduction or EoA, scrolling downward toward `0 m` as the train approaches.

---

## 7. Areas E, F & G: Monitoring, Soft Keys & Supplementary Info

### 7.1 Area E — Monitoring & Text Messages (`334 × 100`)

| Sub-Area | Size `(W × H)` | Function |
| :---: | :--- | :--- |
| **E1** | `54 × 25` | **Safe Radio Connection Status:** `ST03` = connection up/established; `ST04` = connection lost / setup failed; blank = no connection. |
| **E2, E3, E4** | `3 × (54 × 25)` | Supplementary status / spare monitoring indicators. |
| **E5 – E9** | `5 × (234 × 20)` | **Text Message List:** Up to 5 visible rows displaying trackside (RBC Packets 72/76) and onboard system text messages prefixed with a `hh:mm` timestamp; unacknowledged messages carry a yellow acknowledgement border. |
| **E10, E11** | `2 × (46 × 50)` | **Scroll Up (`E10`)** and **Scroll Down (`E11`)** buttons for navigating queued text messages. |

### 7.2 Area F — Main Menu & Function Soft Keys (`60 × 450`)

Nine vertical soft-key cells (`F1–F9`, each `60 × 50`) along the right edge of the screen:
- **`F1`:** **Main** (opens Main Menu: Start, Driver ID, Train Data, Level, Train Running Number, Shunting, Non-Leading, Maintain Shunting, Radio Data).
- **`F2`:** **Override** (opens Override menu for Override EoA).
- **`F3`:** **Data View** (read-only view of Driver ID, TRN, Train Data, Radio Network ID, RBC ID/Phone, VBCs).
- **`F4`:** **Spec** (Special functions: Adhesion / Slippery Rail, SR Speed/Distance, Train Integrity).
- **`F5`:** **Settings** (Language, Volume, Brightness, System Version, Set VBC, Remove VBC).
- **`F6 – F9`:** Context-dependent dynamic keys (e.g., navigation, confirmation, or Close).

### 7.3 Area G — Supplementary Train & Time Information (`246 × 150`)

| Sub-Area | Size `(W × H)` | Function |
| :---: | :--- | :--- |
| **G1 – G4, G5** | `4 × (49 × 50)`, `50 × 50` | Row 1: Train/locomotive & national status icons (e.g., train integrity, main circuit breaker, brake isolation, pantograph). |
| **G6 – G9, G10** | `4 × (49 × 50)`, `50 × 50` | Row 2: Auxiliary operational status / national system indicators. |
| **G11** | `63 × 50` | Operational metric / Train Running Number or contextual status field. |
| **G12** | `120 × 50` | **Geographical Position:** Displays track chainage / kilometre-post (or mileage in UK) when enabled by the driver. |
| **G13** | `63 × 50` | **Local Time:** Single-line **Grey (`#C3C3C3`)** text in 24-hour **`hh:mm:ss`** format. |

---

## 8. UK ETCS DMI Adaptations (RSSB GERT8402 & Network Rail)

Standard ERA_ERTMS_015560 mandates **km/h** and strictly numeric Train Running Numbers (TRNs). For Great Britain's mainline network (e.g., Cambrian Line, Thameslink, East Coast Digital Programme / ECDP), **RSSB Railway Group Standard GERT8402** (*ERTMS/ETCS DMI National Requirements*, paired with **RIS-0734-CCS** for permissible speed signing) defines national adaptations:

1. **Speed Units (`mph`):**
   - Speeds on the dial (`B0/B2`), digital speedometer (`B1`), release speed (`B6`), LSSMA (`A1`), and PASP speed labels (`D7`) are displayed in **miles per hour (`mph`)** rather than `km/h`.
   - Speed dial ranges are mapped to equivalent imperial maximums (e.g., `87 mph`, `111 mph`, `155 mph`, `248 mph` — corresponding to 140/180/250/400 km/h — or GB-tailored `100 / 140 / 160 mph` scales) while preserving the exact **`-144°` to `+144°`** angular geometry so pointer positions remain ergonomically identical across metric/imperial transitions.
2. **Alphanumeric Train Running Numbers (TRNs):**
   - GB operational headcodes (e.g., `1A23`, `9S45`) are alphanumeric rather than purely numeric; GERT8402 extends the DMI TRN data-entry keypad and display fields accordingly.
3. **Distance & Geography:**
   - Core ETCS braking curves and Area A3 / Area D distance scales remain internally metric (meters), with GB geographical position (`G12`) adaptable to miles and chains where configured by the infrastructure manager.

---

## 9. ATO over ETCS (GoA2) DMI Indications (ERA_ERTMS_015560 v4.0.0 & SUBSET-125)

Under **CCS TSI 2023** (*Commission Implementing Regulation (EU) 2023/1695*), **ETCS Baseline 4** (`ERA_ERTMS_015560 v4.0.0`) integrates **ERTMS/ATO Baseline 1 (GoA2)** directly into the unified ETCS DMI via the `SUBSET-130` (`ATO-OB ↔ ETCS-OB`) interface (`Packet 0: ATO_ETCS_Status`, `Packet 1: ATO_ETCS_DMI`):

| ATO-OB State / Function (`SUBSET-125`) | DMI Presentation & Driver Interaction (`ERA_ERTMS_015560 v4.0.0`) |
| :--- | :--- |
| **Ready for Engagement (`RE`)** | When all engagement preconditions are met (ETCS in `FS`, valid Journey & Segment Profiles, inside an ATO Area, no ATO Inhibition Zone active), the DMI displays the **ATO Ready for Engagement** icon/prompt so the driver can press **ATO Engage** (on the DMI or cab desk). |
| **Engaged (`EG`) / Automatic Driving (`AD`)** | ETCS transitions from `FS` into **Automatic Driving (`AD`)** mode (only permitted from `FS`). The DMI displays the **ATO Engaged / AD mode** icon while ETCS continues running full SIL 4 overspeed and EoA braking supervision in the background (CSG and braking curves remain active). |
| **Disengaging (`DE`) / Not Available (`NA`)** | Entering an ATO Inhibition Zone, leaving an ATO Area, or driver manual takeover transitions ATO-OB to `DE`/`NA`, updating the DMI status icon and issuing an alert/acknowledgement where required. |
| **Operational Stopping Points & Skip** | The Planning Area (`Area D`) and ATO advisory fields indicate upcoming **Operational Stopping Points** and coasting/target advice. Drivers can command **Skip Stopping Point** via the DMI when authorized by the timetable/signaller. |
| **Post-Stop Position Correction** | At standstill at a platform stopping point, dedicated DMI symbols indicate when **Forward** or **Reverse** manual position correction (re-berthing) is authorized (reverse requires signaller authorization). |

---

## 10. Primary References

1. **ERA_ERTMS_015560 (v3.6.0 & v4.0.0)** — *ETCS Driver Machine Interface*, European Union Agency for Railways (ERA), Sections 5.1 (Screen Layout & Table 4 24-bit RGB Colour Scheme), 6 (Audible Information), 8.2.1 (Speed Information, Tables 8 & 9), 8.2.2 (Brake Information & Table 12 Distance Scale), 8.2.3 (Supplementary Driving Info), and 8.3 (Planning Area, Table 17 & PASP).
2. **UNISIG SUBSET-026** — *ETCS System Requirements Specification (SRS)*, Chapters 3 (Speed & Distance Monitoring: CSM, TSM, RSM, Supervision Statuses) and 4 (Modes & Transitions).
3. **UNISIG SUBSET-125 & SUBSET-130** — *ERTMS/ATO System Requirements Specification* and *ATO-OB / ETCS-OB FFFIS*, Commission Implementing Regulation (EU) 2023/1695 (CCS TSI 2023).
4. **CENELEC CLC/TS 50459-2** — *Railway Applications — Communication, Signalling and Processing Systems — European Rail Traffic Management System — Driver Machine Interface — Ergonomic Arrangements of ERTMS/ETCS Information*.
5. **RSSB GERT8402 & RIS-0734-CCS** — *ERTMS/ETCS DMI National Requirements (Great Britain)* and *Signing of Permissible Speeds*, Rail Safety and Standards Board (UK).
