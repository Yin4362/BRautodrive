# How Train Manufacturers Implement ATO: Architecture, Physics & Control Calculations

This report synthesizes primary railway standards (ERA/UNISIG, IEC, IEEE, UIC), peer-reviewed optimal-control literature, and OEM technical publications (Siemens Mobility, Alstom, Hitachi Rail, Mitsubishi Electric, JR East / RTRI) to explain how production Automatic Train Operation (ATO) systems are architected and how their physics and control calculations work.

---

## 1. System Architecture & Safety Separation (ATP / ATO / ATS)

Production railway automation separates **safety** from **driving optimization** under a strict three-layer hierarchy defined by **IEC 62290** (*Urban Guided Transport Management and Command/Control Systems — UGTMS*) and **IEEE 1474.1** (*Communications-Based Train Control — CBTC*):

```
[ ATS / TMS ]  Central timetable regulation, headway control, route requests
      │
      ├────────► [ ATO ]  Automated driving: speed profile, traction/coasting/braking, berthing
      │             │
      └────────► [ ATP ]  Vital SIL 4 safety envelope: collision, overspeed & MA enforcement
```

1. **ATP (Automatic Train Protection — Vital, SIL 4 per EN 50126/50128/50129):**
   - Holds **absolute precedence** over ATO and ATS.
   - Runs on fail-safe redundant hardware (e.g., 2oo2 or 2oo3) and continuously enforces Movement Authority (MA) limits, civil/temporary speed restrictions, safe separation, and standstill/door-enable interlocks. Any violation triggers an immediate Service Brake (SB) or Emergency Brake (EB) intervention.
2. **ATO (Automatic Train Operation — Non-Vital / Lower SIL):**
   - Automates acceleration, speed holding, coasting, energy optimization, jerk-limited ride comfort, and precision station berthing (e.g., for Platform Screen Doors).
   - Operates **strictly inside the dynamic ATP envelope** and can never relax an ATP limit. Because ATP is an independent SIL 4 safety net, ATO driving logic is typically SIL 0 (or partitioned lower SIL, with higher SIL reserved only for GoA3/GoA4 functions like safe door-alignment verification or obstacle-detection braking).
3. **ATS / TMS (Automatic Train Supervision / Traffic Management System):**
   - Supervises fleet headways, dispatches timetable targets / Journey Profiles, and adjusts dwell or run times to recover delays.

### Grades of Automation (IEC 62290-1)

| Grade | Name | Start / Drive / Stop | Door Closure & Platform Safety | Disruption Handling | Onboard Staff |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **GoA1** | Non-Automated (NTO) with ATP | Driver (ATP-supervised) | Driver | Driver | Driver in cab |
| **GoA2** | Semi-Automatic (STO) | **ATO** | Driver | Driver | Driver in cab |
| **GoA3** | Driverless (DTO) | **ATO** | Attendant (or automated) | Attendant | Onboard attendant |
| **GoA4** | Unattended (UTO) | **ATO** (incl. turnback/depot) | **Automated** (typically PSDs) | **Automated / Remote OCC** | None |

---

## 2. Mainline Standard: ERA / UNISIG ATO over ETCS (TSI CCS 2023)

**Commission Implementing Regulation (EU) 2023/1695** (*TSI CCS 2023*) incorporates **ETCS Baseline 4** and **ERTMS/ATO Baseline 1** (GoA1/GoA2) into European rail interoperability law across four core UNISIG specifications:

| Specification | Title | Role |
| :--- | :--- | :--- |
| **SUBSET-125** | *ERTMS/ATO System Requirements Specification (SRS)* | System architecture, GoA1/GoA2 functions, and the ATO-OB finite state machine (`NP`, `CO`, `NA`, `AV`, `RE`, `EG`, `DE`, `FA`). |
| **SUBSET-126** | *ATO-OB / ATO-TS FFFIS (Application Layer)* | Wireless protocol (GSM-R / GPRS / FRMCS / cellular) carrying **Journey Profiles (JP)** and **Segment Profiles (SP)**. |
| **SUBSET-130** | *ATO-OB / ETCS-OB FFFIS (Application Layer)* | On-board interface between **ATO-OB** and the SIL 4 ETCS **European Vital Computer (EVC)**. |
| **SUBSET-139** | *ATO-OB / Rolling Stock (RST) FFFIS* | Standardized traction/braking demand and train-status interface to rolling stock. |

### Data Exchange Between Trackside, ETCS, and ATO

- **Segment Profile (`SP`, indexed by `NID_SP`, SUBSET-126)** — *Static physical infrastructure data*:
  - Static Speed Profile (`V_STATIC`), **Gradient Profile**, **Curvature Profile**, **Tunnel Data** (aerodynamic drag/locations), permitted braking zones, axle-load categories (`M_AXLELOADCAT`), and exact geographical coordinates of Timing/Stopping Points.
- **Journey Profile (`JP`, SUBSET-126)** — *Dynamic mission data from ATO-TS / TMS*:
  - Ordered sequence of `NID_SP` segments, **Timing Points (TPs)** with target arrival/departure times and dwell durations, stop/skip/pass directives (`Q_Stop_Skip_Pass`), platform door side (`Q_Opening_Door_Side`), and temporary operational/adhesion constraints.
- **ETCS EVC ↔ ATO-OB (`SUBSET-130`)**:
  - EVC sends validated train parameters (`Packet 5: ETCS_ATO_Static`), real-time odometry, Movement Authority, permitted speed, and vital braking supervision limits (`Packet 6: ETCS_ATO_Dynamic`), plus driver DMI inputs (`Packet 7`).
  - ATO-OB returns operational state (`Packet 0: ATO_ETCS_Status`) and unified DMI display advice such as distance to next stopping/advice point (`Packet 1: ATO_ETCS_DMI`).

---

## 3. Longitudinal Train Physics Model

ATO onboard computers model the train's longitudinal dynamics using Newton's second law augmented by a **rotating mass factor** $\rho$ (also written $\gamma$ or $\lambda$) to represent the rotational inertia of wheelsets, gears, and traction motor rotors:

$$m_{\text{eff}} \frac{dv}{dt} = m(1 + \rho)\frac{dv}{dt} = F_t(v) - F_b(v) - R_{\text{total}}(v, s)$$

where $m$ is static mass (tare + passenger/cargo load), $F_t(v)$ is tractive effort, $F_b(v)$ is braking force, and $R_{\text{total}}(v, s) = R_b(v) + R_g(s) + R_c(s) + R_{\text{tun}}(v, s)$.

### 3.1 Rotating Mass Factor ($\rho$, UIC 544-1 & ERA SUBSET-026)
- Unpowered coaches / freight wagons: $\rho \approx 0.01\text{–}0.06$ (coaches typically $0.04\text{–}0.06$).
- EMUs / urban metro trains: $\rho \approx 0.06\text{–}0.10$ ($m_{\text{eff}} = 1.06m\text{–}1.10m$).
- Locomotives / geared power cars: $\rho \approx 0.10\text{–}0.15$ (up to $0.20$ for older DC nose-suspended drives).

### 3.2 Running Resistance (Davis Equation) & Tunnel Drag
Open-air running resistance is modeled by the **Davis equation** (1926; reviewed in Rochard & Schmid, 2000):

$$R_b(v) = A + Bv + Cv^2$$

- **$A$**: Rolling contact deformation and axle-bearing friction.
- **$B$**: Flange/hunting friction and cooling/HVAC intake momentum drag.
- **$C$**: Aerodynamic pressure drag, skin friction, and bogie/inter-car turbulence ($C \propto \tfrac{1}{2}\rho_{\text{air}} C_d A_{\text{front}}$).
- **Typical modern EMU / metro specific resistance** ($r_b = R_b / (mg)$ in $\text{N/kN}$, $v$ in $\text{km/h}$): $A \approx 1.0\text{–}2.0\text{ N/kN}$, $B \approx 0.005\text{–}0.02\text{ N/(kN}\cdot\text{km/h)}$, $C \approx 1.5\times 10^{-4}\text{–}3.5\times 10^{-4}\text{ N/(kN}\cdot(\text{km/h})^2)$ (high-speed trains down to $\sim 1.0\times 10^{-4}$).
- **Tunnel Drag**: Confined tunnel cross-sections create a piston effect governed by blockage ratio $\beta = A_{\text{train}} / A_{\text{tunnel}}$. The aerodynamic coefficient $C$ is scaled by a tunnel factor $k_{\text{tun}} \approx 1.5\text{–}2.5$ (often $\approx 2.0$ for single-track metro tunnels), or an explicit $R_{\text{tun}} = c_{\text{tun}} L_{\text{tun}} v^2$ term is added.

### 3.3 Track Resistance: Gradient & Curve Resistance
- **Gradient Force**:
  $$R_g(s) = m g \sin\theta(s) \approx m g \frac{g_{\permil}(s)}{1000}$$
  where $g_{\permil}(s)$ is the track gradient in per-mille ($\text{mm/m}$, positive uphill), averaged over the train length $L_{\text{train}}$ for long consists.
- **Curve Resistance (Roeckl's Formula, 1435 mm standard gauge)**:
  Expressed as specific resistance $r_c$ in $\text{N/kN}$ (equivalent to $\permil$ grade, so $R_c = m g \cdot r_c / 1000$) for curve radius $r$ in meters:
  $$r_c = \begin{cases} \dfrac{650}{r - 55}\;\text{N/kN} & r \ge 300\text{ m} \\[8pt] \dfrac{500}{r - 30}\;\text{N/kN} & r < 300\text{ m} \end{cases}$$

### 3.4 Adhesion & Tractive Effort Envelope
- **Wheel-Rail Adhesion (Curtius & Kniffler, 1944)**, with $v$ in $\text{km/h}$:
  $$\mu_{\text{dry}}(v) = 0.161 + \frac{7.5}{v + 44}, \qquad \mu_{\text{wet}}(v) = 0.130 + \frac{7.5}{v + 44}$$
  Maximum adhesion-limited tractive force is $F_{\text{adh}}(v) = \mu(v)\, m_{\text{adh}}\, g$ on powered axles.
- **Tractive Effort Curve $F_t(v)$**:
  1. **Constant-Torque / Adhesion-Limited ($0 \le v \le v_b$)**: $F_t(v) = \min(F_{\max}, \mu(v) m_{\text{adh}} g)$ (metro acceleration typically $0.8\text{–}1.3\text{ m/s}^2$).
  2. **Constant-Power / Hyperbolic ($v_b < v \le v_c$)**: $F_t(v) = \eta P_{\max} / v$, where $v_b = \eta P_{\max} / F_{\max}$.
  3. **High-Speed Roll-Off ($v > v_c$)**: $F_t(v) \propto 1 / v^2$ in deep field weakening for AC traction motors.

---

## 4. ATP Braking Curves & ATO Safety Margin (ERA SUBSET-026 §3.13)

To guarantee the train never overshoots a target (End of Authority `EOA`, Danger Point `DP`, or speed reduction), the ATP computer (e.g., ETCS EVC under **SUBSET-026 §3.13**) integrates braking curves backwards from the target and shifts them upstream for system delays and odometry errors:

1. **EBD (Emergency Brake Deceleration)**: Physical stopping curve using guaranteed safe deceleration:
   $$A_{\text{safe}}(V, d) = K_{\text{dry\_rst}}(V)\, K_{\text{wet\_rst}}(V)\, A_{\text{brake\_emergency}}(V) + A_{\text{gradient}}(d)$$
   where $A_{\text{gradient}}(d) = \dfrac{g \cdot g_{\permil}(d)}{1000(1 + \rho_{\text{worst}})}$ (negative downhill).
2. **EBI (Emergency Brake Intervention)**: Shifted upstream from EBD to cover traction cut-off delay ($T_{\text{traction}} \approx 0.5\text{–}1.5\text{ s}$), remaining emergency brake build-up ($T_{\text{berem}} = \max(0, T_{be} - T_{\text{traction}})$, where $T_{be} \approx 2\text{–}4\text{ s}$ for modern EP-braked EMUs), and worst-case speed/position uncertainty:
   $$d_{\text{EBI}}(V) = d_{\text{EBD}}(V_{\text{bec}}) + D_{\text{bec}}$$
   with $V_{\text{bec}} = V_{\text{est}} + V_{\Delta 0} + a_{\text{est}} T_{\text{traction}}$ and $D_{\text{bec}} = V_{\text{bec}} T_{\text{traction}} + V_{\text{est}} T_{\text{berem}}$ (plus calculation latency).
3. **SBD / SBI / Warning / Permitted / Indication Curves**:
   Using expected service deceleration $A_{\text{expected}}(V, d) = A_{\text{brake\_service}}(V) + A_{\text{gradient}}(d)$ and service brake build-up time $T_{bs}$:
   $$d_{\text{SBI1}}(V_{\text{est}}) = d_{\text{SBD}}(V_{\text{est}}) + V_{\text{est}} T_{bs1}$$
   $$d_{\text{W}}(V_{\text{est}}) = d_{\text{SBI}}(V_{\text{est}}) + V_{\text{est}} T_{\text{warning}} \quad (T_{\text{warning}} \approx 2\text{ s})$$
   $$d_{\text{P}}(V_{\text{est}}) = d_{\text{SBI}}(V_{\text{est}}) + V_{\text{est}} T_{\text{driver}} \quad (T_{\text{driver}} \approx 4\text{ s})$$
   $$d_{\text{I}}(V_{\text{est}}) = d_{\text{P}}(V_{\text{est}}) + V_{\text{est}} T_{\text{indication}} \quad (T_{\text{indication}} \ge 5\text{ s})$$
4. **Odometry Confidence Interval**: ETCS tracks $[d_{\text{minsafe}}, d_{\text{maxsafe}}]$ around $d_{\text{est}}$ (error growing with distance since the last Eurobalise, typically $\pm(5\text{ m} + 5\%\text{ of distance})$ per SUBSET-041). Safety supervision (`EBI`, `SBI2`) checks against $d_{\text{maxsafe}}$.

### How ATO Stays Beneath ATP (SUBSET-125)
Under **SUBSET-125**, `ATO-OB` runs three coordinated layers:
- **Supervised Speed Envelope Management (SSEM)**: Subtracts a speed buffer ($\Delta v_{\text{ATO}} \approx 2\text{–}5\text{ km/h}$) and spatial/time margin ($1\text{–}3\text{ s}$ or $10\text{–}30\text{ m}$, using conservative deceleration $a_{\text{ATO}} < A_{\text{expected}}$) below the ETCS Permitted (`P`) and `SBI` curves.
- **Time Table Speed Management (TTSM)**: Plans the energy-optimal speed profile strictly inside the SSEM ceiling.
- **Automatic Train Stopping Management (ATSM)**: Executes precision stopping at the Stopping Point (`SP`), placed upstream of the `EOA` so normal berthing never trips `SBI`/`EBI`.

---

## 5. Speed Profile Generation & Energy-Optimal Control

In the **distance domain** ($s$ as independent variable), the optimal train control problem (Liu & Golovitcher, 2003; Albrecht, Howlett, Pudney & Vu, 2016) minimizes traction energy:

$$J = \int_0^S \big(u_t(s) - \eta_{\text{reg}} u_b(s)\big)\,ds \qquad \text{subject to} \quad \frac{dv}{ds} = \frac{u_t - u_b - r(v) - g(s)}{v}, \quad \int_0^S \frac{ds}{v(s)} = T$$

Applying **Pontryagin's Maximum Principle (PMP)** yields a constant time-cost adjoint $\lambda_t$ and a modified speed adjoint $\psi(s) = \lambda_v(s)/v(s)$ that proves the energy-optimal trajectory consists of **at most four regimes**:

1. **Maximum Acceleration (Full Power)**: $\psi > 1 \implies u_t = u_{t,\max}(v),\, u_b = 0$.
2. **Speed Holding / Cruising (Singular Control)**: $\psi \equiv 1 \implies$ partial traction $u_t = r(V) + g(s)$ at optimal cruise speed $V$ where $V^2 r'(V) = \lambda_t$.
3. **Coasting**: $\eta_{\text{reg}} < \psi < 1 \implies u_t = 0,\, u_b = 0$ (rolling on inertia and gravity).
4. **Maximum Service Braking**: $\psi < \eta_{\text{reg}} \implies u_t = 0,\, u_b = u_{b,\max}(v)$.

On undulating track, steep uphill gradients interrupt cruising with a pre-climb Full Power phase, and steep downhill gradients interrupt cruising with a pre-descent Coasting phase (*Local Energy Minimization Principle*).

### Timetable & Dwell-Time Recovery
On flat or moderately graded inter-station runs, ATO follows **Accelerate → Cruise ($V$) → Coast ($s_{\text{coast}}$) → Brake ($s_{\text{brake}}$)**. To match a target run time $T_{\text{target}}$ (including schedule slack of $5\text{–}10\%$ or recovery after a late dwell), ATO adjusts $\lambda_t$ (or directly searches $V$ and $s_{\text{coast}}$ via 1-D bisection/Newton iteration) so $\int_0^S \frac{ds}{v(s)} = T_{\text{target}}$, tightening down to the minimum-time flat-out profile $T_{\min}$ when delayed.

---

## 6. Closed-Loop Speed Tracking & Precision Stopping (TASC)

### 6.1 Control Laws in Production
1. **PID + Physics Feedforward (Industrial Baseline)**:
   $$u_{\text{cmd}}(t) = \underbrace{m_{\text{eff}} a_{\text{ref}}(s) + R_b(v) + R_g(s) + R_c(s)}_{\text{Feedforward}} + K_p e_v(t) + K_i \int e_v(\tau)\,d\tau + K_d \dot{e}_v(t)$$
   Feedforward cancels known gradients and drag proactively; gain scheduling and online mass/deceleration estimation (RLS or Kalman filter) adapt to passenger load variations (up to $+40\%$ crush load) and wet-rail friction changes.
2. **Model Predictive Control (MPC)**:
   Receding-horizon optimization ($\Delta t \approx 50\text{–}200\text{ ms}$) minimizing speed/position tracking error, jerk ($\Delta a / \Delta t$), and energy while explicitly enforcing actuator saturation, jerk bounds, brake dead-time states, and the ATP SSEM envelope.
3. **Predictive Fuzzy Control (Hitachi — Sendai Subway Nanboku Line, 1987)**:
   Pioneered by Yasunobu & Miyamoto (1985), the controller simulates candidate discrete traction/brake notches forward over a short horizon and scores each against fuzzy membership functions for safety, ride comfort (jerk & notch switching), energy, punctuality, and stop accuracy. In commercial operation it reduced traction energy by **~10%**, cut notch switching by **>50%**, and achieved stopping standard deviations of **~7–10 cm**.

### 6.2 Distance-Based Target Braking & Jerk-Limited Flare-Out
A naive constant-deceleration curve $v_{\text{target}}(s_{\text{rem}}) = \sqrt{2 a_0 s_{\text{rem}}}$ (with $a_0 \approx 0.7\text{–}1.0\text{ m/s}^2$) has infinite jerk at brake onset and standstill, producing an uncomfortable "stopping lurch." Production TASC/ATO uses **jerk-limited S-curves** ($j_{\max} \approx 0.5\text{–}1.0\text{ m/s}^3$; typically $\le 0.75\text{–}0.8\text{ m/s}^3$ in service braking and $\le 0.5\text{ m/s}^3$ at flare-out):

- During the final **flare-out** phase (ramping deceleration linearly to zero at standstill over $T_j = a_0 / j_{\max}$):
  $$v_{\text{target}}(s_{\text{rem}}) = \left(\frac{9}{2} j_{\max} s_{\text{rem}}^2\right)^{1/3} \qquad \text{for } s_{\text{rem}} \le \frac{a_0^3}{6 j_{\max}^2}$$

### 6.3 Brake Blending, Actuator Lag & Balise Odometry Reset
- **Regenerative / Electro-Pneumatic Blending**: TCMS maximizes electric regenerative/dynamic braking ($F_{\text{regen}}$) and fills the remainder with electro-pneumatic (EP) friction brakes ($F_{\text{pneu}} = F_{\text{cmd}} - F_{\text{regen}}$). Below $v_{\text{fade}} \approx 5\text{–}15\text{ km/h}$ (or near $0\text{ km/h}$ with modern pure-electric stop control), friction brakes cross-fade in to hold standstill.
- **Actuator Lag Compensation**: Pneumatic EP valves have dead-time $\tau_d \approx 0.15\text{–}0.4\text{ s}$ and pressure build-up lag $\tau_p \approx 0.4\text{–}1.0\text{ s}$, compensated via Smith predictors, lead-lag filters, or internal delay states in MPC/fuzzy lookahead.
- **Balise / Transponder Spot Correction & PSD Accuracy**: Wheel-tachometer odometry drifts from wheel wear and slip/slide. Trackside **TASC transponders / Eurobalises** on station approaches (e.g., at $400\text{ m}, 150\text{ m}, 50\text{ m}, 15\text{ m}$) reset distance-to-go $s_{\text{rem}}$ to centimeter accuracy before final flare-out, enabling **$\pm 5\text{–}35\text{ cm}$** stopping accuracy (up to $\pm 45\text{ cm}$ on JR East Yamanote Line PSDs).

---

## 7. Major OEM Implementations

| Manufacturer | Urban CBTC / Metro | Mainline / High-Speed ATO | Key Technical Characteristics |
| :--- | :--- | :--- | :--- |
| **Siemens Mobility** | **Trainguard MT** (GoA1–GoA4) | **ATO over ETCS** (Thameslink Class 700, 24 tph; Digitale S-Bahn Hamburg 23 km GoA2 + GoA4 shunting) | Dual redundant OBCUs with partitioned SIL 4 ATP (`WCU_ATP` / `OBCU`) and ATO; odometry fuses OPGs + Doppler radar + Eurobalises; UNISIG SUBSET-125/126/130/139 compliant. |
| **Alstom** | **Urbalis 400** & **Urbalis Fluence** (GoA1–GoA4) + **Urbalis Vision** ATS | **Atlas** ETCS + ATO (Betuweroute freight & SNCF regional trials) | Urbalis Fluence shifts core control onto the train (train-centric CBTC) to reduce wayside Zone Controllers; Atlas integrates interoperable Shift2Rail / Europe's Rail ATO over ETCS. |
| **Hitachi Rail** | **SelTrac™ CBTC** (ex-Thales, GoA1–GoA4); **Hitachi Predictive Fuzzy ATO** (Sendai Subway) | Shinkansen digital ATC / emerging high-speed ATO | SelTrac uses vital **VOBC** + wayside **VCC** (issuing continuous LOMA) + **SMC**, achieving $\pm 30\text{ cm}$ berthing via tachometers, accelerometers, and transponders. |
| **Mitsubishi Electric / JR East & RTRI** | **TASC / Smart TASC** (Yamanote, Keihin-Tohoku), CBTC/ATC | **ATACS** + **i-ATO** (Yamanote & Joetsu Shinkansen GoA3/GoA4 roadmap) | Approach position-correction & stop-position balises + high-response all-electric/EP braking for $\pm 10\text{–}30\text{ cm}$ PSD alignment; JR East roadmap adds stereo-camera obstacle detection for GoA3/GoA4. |

---

## 8. Primary Sources & References

1. **ERA / UNISIG ERTMS & ATO Specifications**:
   - Commission Implementing Regulation (EU) 2023/1695 (*TSI CCS 2023*): https://eur-lex.europa.eu/eli/reg_impl/2023/1695/oj
   - **SUBSET-026** (*ETCS System Requirements Specification*, Chapter 3.13 — Speed and Distance Monitoring), **SUBSET-041** (Odometry), **SUBSET-125** (ATO SRS), **SUBSET-126** (ATO-OB/ATO-TS FFFIS), **SUBSET-130** (ATO-OB/ETCS-OB FFFIS), **SUBSET-139** (ATO-OB/RST FFFIS): https://www.era.europa.eu/domains/infrastructure/european-rail-traffic-management-system-ertms_en
2. **International Transit & Railway Standards**:
   - **IEC 62290-1 / -2 / -3 / -4** (*Urban guided transport management and command/control systems — UGTMS*): https://webstore.iec.ch
   - **IEEE Std 1474.1-2004 / 1474.1-2025** (*Communications-Based Train Control (CBTC) Performance and Functional Requirements*): https://ieeexplore.ieee.org
   - **UIC Leaflet 544-1** (*Brakes – Braking Power*).
3. **Train Dynamics, Adhesion & Optimal Control Literature**:
   - Rochard, B. P., & Schmid, F. (2000). *"A review of methods to measure and calculate train resistances."* *Proc. IMechE Part F: Journal of Rail and Rapid Transit*, 214(4), 185–199.
   - Curtius, E. W., & Kniffler, A. (1944). *"Neue Erkenntnisse über die Haftung zwischen Treibrad und Schiene."* *Elektrische Bahnen*, 20(1), 25–32.
   - Liu, R. R., & Golovitcher, I. M. (2003). *"Energy-efficient operation of rail vehicles."* *Transportation Research Part A*, 37(10), 917–932.
   - Albrecht, A., Howlett, P., Pudney, P., Vu, X., & Zhou, P. (2016). *"The key principles of optimal train control — Parts 1 & 2."* *Transportation Research Part B*, 94, 482–538.
   - Yin, J., Tang, T., Yang, L., Xun, J., Huang, Y., & Gao, Z. (2017). *"Research and development of automatic train operation for railway transportation systems: A survey."* *Transportation Research Part C*, 85, 548–572.
4. **OEM & Operator Technical Publications**:
   - Yasunobu, S., & Miyamoto, S. (1985). *"Automatic train operation system by predictive fuzzy control."* In M. Sugeno (Ed.), *Industrial Applications of Fuzzy Control*, North-Holland, pp. 1–18.
   - Siemens Mobility (*Trainguard MT*, Thameslink, Digitale S-Bahn Hamburg): https://www.mobility.siemens.com and https://digitale-schiene-deutschland.de
   - Alstom (*Urbalis 400 / Fluence*, *Atlas* ETCS + ATO): https://www.alstom.com
   - Hitachi Rail (*SelTrac™ CBTC*) & *Hitachi Review*: https://www.hitachirail.com and https://www.hitachi.com
   - Mitsubishi Electric (*Smart TASC*), *JR East Technical Review* (TASC, ATACS, Shinkansen/Yamanote GoA3/GoA4), and RTRI: https://www.mitsubishielectric.com, https://www.jreast.co.jp, https://www.rtri.or.jp
