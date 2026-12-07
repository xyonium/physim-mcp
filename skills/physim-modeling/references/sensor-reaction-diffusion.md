# Reference: reaction–diffusion & surface-kinetics patterns for PhySim-MCP sensor models

This reference is for the `physim-modeling` skill. It gives the governing
equations, the kinetic laws, the characteristic numbers and the optimization
levers for the four canonical sensor families that PhySim-MCP v1 targets, plus
one fully worked second/third-generation CGM case study (§4) that combines all
of the machinery at once. Use it to *propose* a model during the interview — and
always label every value you take from it as a literature default awaiting user
confirmation.

Everything is written in SI. Ion concentrations are $c_i$ in mol/m³, surface
coverage is dimensionless ($0 \le \theta_k \le 1$), and surface inventory is
$\Gamma_{\max}\theta_k$ in mol/m².

---

## 0. The shared model skeleton

Over a multi-region domain $\Omega = \bigcup_m \Omega_m$ and active surfaces
$\Gamma_s \subset \partial\Omega \cup \bigcup_{m\ne n}\overline{\Omega}_m \cap \overline{\Omega}_n$:

**Bulk species** ($c_i$ on its own active subdomain union $\Omega_{c_i}$):

$$\frac{\partial c_i}{\partial t} - \nabla\cdot\big(D_i(T,\mathbf c,\mathbf x)\nabla c_i\big) = R_i(\mathbf c,T,\mathbf x)
\qquad \text{in } \Omega_{c_i}$$

**Thermal field** (usually whole-domain $\Omega_T$):

$$\rho c_p\frac{\partial T}{\partial t} - \nabla\cdot\big(k\nabla T\big) = Q_{\text{rxn}}+Q_{\text{ext}}(\mathbf x,t)
\qquad \text{in } \Omega_T$$

**Surface-bound species** ($\theta_k$ on a codim-1 manifold $\Gamma_{\theta_k}$;
$D_{s,k}=0$ means a per-surface-DOF ODE, $D_{s,k}>0$ a surface PDE):

$$\frac{\partial \theta_k}{\partial t} - \nabla_\Gamma\cdot\big(D_{s,k}(T)\nabla_\Gamma\theta_k\big) = S_k(\mathbf c|_\Gamma,\boldsymbol\theta,T|_\Gamma)
\qquad \text{on }\Gamma_{\theta_k}$$

**Heterogeneous interface flux** (the bulk–surface coupling):

$$-D_i\nabla c_i\cdot\mathbf n = J_i(\mathbf c,\boldsymbol\theta,T,\mathbf x,t)
\qquad \text{on }\Gamma_s$$

> **Unit convention used by the solver.** For a `coverage` surface field the
> storage term is $\Gamma_{\max}\,\partial\theta_k/\partial t$ and the coupled
> `boundary_flux` law is the **molar** flux $J_i$ in mol/(m²·s). A Langmuir law
> therefore has to carry $\Gamma_{\max}$:
> `J = Gamma_max * (k_ads*c_A*(1 - theta) - k_des*theta)`.
> A `surface_source` law for coverage is a *rate* $S_k$ in 1/s and is
> multiplied by $\Gamma_{\max}$ internally. Never mix the two conventions — an
> accidentally dimensionless $J$ silently scales the whole surface response by
> $1/\Gamma_{\max}$.

**Sensor readouts.** Boundary/interface flux integral
$I(t)=nF\int_{\Gamma_{\text{elec}}}J_{\text{elec}}\,dS$, volume average
$\bar c_i(t)=\frac1{|\Omega_{\text{send}}|}\int c_i\,dV$, and surface average
$\bar\theta_k(t)=\frac1{|\Gamma_s|}\int\theta_k\,dS$.

In PhySim-MCP these map to `observables`:
`boundary_flux` (flux integral over a boundary/interface),
`volume_average` (subdomain average), `surface_average`,
`point_value`, and `expression`.

---

## 1. Electrochemical amperometric sensors

**Physics.** A redox analyte diffuses through a film/electrolyte to an
electrode; the electrode either maintains a diffusion-limited concentration
($c=0$ at the surface, "Cottrell" regime) or follows Butler–Volmer kinetics.
The measured current is the electrode flux integral.

**Governing equations.**

$$\frac{\partial c}{\partial t}=D\nabla^2 c,\qquad
J_{\text{elec}} = k_f c_{\text{surf}} - k_b c_{\text{prod}}$$

**Butler–Volmer** (with overpotential $\eta = E - E^\circ$):

$$J_{\text{BV}} = k^0\left[c_R\,e^{\alpha_a nF\eta/RT} - c_O\,e^{-\alpha_c nF\eta/RT}\right]$$

with $k^0$ in m/s, $\alpha_a+\alpha_c = 1$ (transfer coefficients),
$n$ electrons, $F=96485.332\ \text{C/mol}$, $R=8.314462618\ \text{J/(mol·K)}$.

**Cottrell (semi-infinite, diffusion-limited) limiting current:**

$$I(t)=\frac{nFA\,c_\infty\sqrt{D}}{\sqrt{\pi t}},\qquad
I_{\text{steady}}= nF A \frac{D c_\infty}{L}\ \ (\text{finite film of thickness }L)$$

**Finite-film transient** (exact series; this is what the Task 11 benchmark
compares against — it reduces to Cottrell for $t\ll L^2/D$).

With **no bulk reaction** ($k_{\text{rxn}}=0$):

$$c(x,t)=c_\infty\left[\left(1-\frac xL\right)
-\frac{2}{\pi}\sum_{n\ge1}\frac{1}{n}\sin\!\left(\frac{n\pi x}{L}\right)
e^{-n^2\pi^2 Dt/L^2}\right]$$

so the electrode flux at $x=0$ is
$J(t)=\dfrac{Dc_\infty}{L}\left[1+2\sum_{n\ge1}e^{-n^2\pi^2Dt/L^2}\right]$
and keeping only the transient terms gives
$I(t)\approx nFAc_\infty\sqrt{D/(\pi t)}$ (Cottrell).

With a **first-order bulk sink** $-k_{\text{rxn}}c$ the same expansion holds with
reaction-shifted eigenvalues $\lambda_n = D(n\pi/L)^2 + k_{\text{rxn}}$ (the
version the benchmark integrates). Writing
$\lambda = L\sqrt{k_{\text{rxn}}/D}$:

$$c_{\text{ss}}(x)=c_\infty\,\frac{\sinh\!\big(\lambda(1-x/L)\big)}{\sinh\lambda},\qquad
c(x,t)=c_{\text{ss}}(x)+c_\infty\sum_{n\ge1} b_n\sin\!\left(\frac{n\pi x}{L}\right)
e^{-\lambda_n t},$$

$$b_n=-\frac{2}{L c_\infty}\int_0^L\! c_{\text{ss}}(x)\sin\!\left(\frac{n\pi x}{L}\right)dx
=-2\!\int_0^1\!\frac{\sinh\!\big(\lambda(1-\xi)\big)}{\sinh\lambda}\sin(n\pi\xi)\,d\xi,$$

$$J(0,t)=\frac{Dc_\infty}{L}\left[\lambda\coth\lambda
-\sum_{n\ge1} b_n\,n\pi\,e^{-\lambda_n t}\right].$$

The modal coefficients $b_n$ are **dimensionless** (they are the sine
coefficients of $-c_{\text{ss}}/c_\infty$): the factor $c_\infty$ appears once,
outside the transient sum, so the flux is exactly linear in the imposed
concentration. Multiplying the $b_n$ sum by $c_\infty$ again would silently
scale the transient part by $c_\infty^2$.

For $t\ll L^2/D$ this again collapses to the Cottrell flux; for
$t\gg L^2/D$ it collapses to the steady
$J_{\text{steady}}=\dfrac{Dc_\infty}{L}\,\lambda\coth\lambda$.

**PhySim-MCP mapping.** A Dirichlet concentration and a Butler–Volmer
`boundary_flux` are **alternative** boundary conditions on the same electrode —
choose one regime per species and boundary, never both (a Dirichlet condition
overrides a flux law there, so the kinetics would be silently ignored):

**Option A — mass-transport-limited** (impose the electrode concentration):

```json
{
  "bulk_fields": [{"name": "c_A", "domains": ["SensingFilm"], "unit": "mol/m^3",
                   "diffusivity": "D_A", "initial_value": "0"}],
  "bcs": [{"field": "c_A", "boundary": "Electrode", "kind": "dirichlet", "expr": "0.0"},
          {"field": "c_A", "boundary": "Bulk", "kind": "dirichlet", "expr": "c_bulk"}],
  "observables": [{"name": "I_sensor", "kind": "boundary_flux", "field": "c_A",
                   "region": "Electrode", "unit": "mol/s", "scale": 96485.332}]
}
```

**Option B — finite electrode kinetics** (no Dirichlet on `Electrode`; the
Butler–Volmer law supplies the flux):

```json
{
  "bulk_fields": [{"name": "c_A", "domains": ["SensingFilm"], "unit": "mol/m^3",
                   "diffusivity": "D_A", "initial_value": "0"}],
  "bcs": [{"field": "c_A", "boundary": "Bulk", "kind": "dirichlet", "expr": "c_bulk"}],
  "rate_laws": [{"kind": "boundary_flux", "target_field": "c_A",
                 "domain_or_interface": "Electrode",
                 "expr": "k_0 * (c_R * exp(alpha_a * n * F * eta / (R * T)) - c_O * exp(-alpha_c * n * F * eta / (R * T)))",
                 "unit": "mol/(m^2*s)"}],
  "observables": [{"name": "I_sensor", "kind": "boundary_flux", "field": "c_A",
                   "region": "Electrode", "unit": "mol/s", "scale": 96485.332}]
}
```


The `scale` multiplies the raw flux integral; set it to $nF$ to report current
in amperes (per unit depth/area of the model — check the model's
`characteristic_scales`).

**Numbers to present.**

| Number | Definition | Meaning |
| --- | --- | --- |
| $Da = kL^2/D$ | reaction / diffusion | $Da\ll1$ reaction-limited, $Da\gg1$ diffusion-limited |
| $Pe = uL/D$ | convection / diffusion | $Pe\ll1$ well-mixed, $Pe\gg1$ boundary layer |
| $\tau_{\text{diff}}=L^2/D$ | diffusion time | response-time lower bound; compare with $t_{90}$ |
| $Fo = Dt/L^2$ | dimensionless time | transient regime indicator |
| $Bi_m = h_mL/D$ | external wall mass transfer / internal diffusion | $Bi_m\gg1$ internal-diffusion-limited ($c_s\approx c_\infty$); $Bi_m\ll1$ external mass-transfer (surface-film) limited |

**Optimization levers.** Film thickness $L$ (thinner → faster, smaller signal),
electrode area $A$ (linear in $I$), porosity/tortuosity ($D$), temperature
($D$ and $k^0$ via Arrhenius), electrode material/overpotential (exchange
current), reference-electrode potential, flow rate ($Pe$).

---

## 2. Chemiresistive MOX / polymer film sensors

**Physics.** A Joule-heated micro-hotplate sets the film temperature; the
analyte adsorbs on the metal-oxide (MOX) or polymer surface and/or diffuses into
the film, changing the carrier concentration and therefore the resistance. Two
coupled domains are typical: a **whole-domain thermal field $T$** (heater +
substrate + film) and a **subdomain-restricted analyte field $c_A$** (the
sensing film), with Langmuir coverage $\theta$ on the film surface.

**Governing equations.**

$$\rho c_p\frac{\partial T}{\partial t}-\nabla\cdot(k\nabla T)
= Q_{\text{Joule}}(\mathbf x,t)+(-q_{\text{ads}})\,J_{\text{ads}}$$

$$\frac{\partial c_A}{\partial t}-\nabla\cdot(D_A(T)\nabla c_A)=0
\qquad \text{in }\Omega_{\text{film}}$$

$$\frac{\partial\theta}{\partial t}
= \underbrace{k_{\text{ads}}(T)\,c_A(1-\theta)-k_{\text{des}}(T)\,\theta}_{\text{Langmuir}}
\;-\,k_{\text{cat}}(T)\,\theta \qquad \left[\tfrac{1}{\text{s}}\right]$$

$$\Gamma_{\max}\frac{\partial\theta}{\partial t}
= \Gamma_{\max}\Big(k_{\text{ads}}(T)\,c_A(1-\theta)-k_{\text{des}}(T)\,\theta\Big)
-\Gamma_{\max}k_{\text{cat}}(T)\,\theta
= J_{\text{uptake}} \qquad \left[\tfrac{\text{mol}}{\text{m}^2\cdot\text{s}}\right]$$

(the two forms are term-for-term identical: the dimensionless equation above
lists the same three terms in $1/\text{s}$, the molar equation multiplies each
of them — including the surface reaction $-k_{\text{cat}}\theta$ — by
$\Gamma_{\max}$).

**Arrhenius temperature dependence** (Kelvin only — PhySim-MCP rejects
Celsius in `exp` arguments):

$$D(T)=D_0e^{-E_a/(RT)},\qquad
k_{\text{ads}}(T)=k_{\text{ads},0}e^{-E_{\text{ads}}/(RT)},\qquad
k_{\text{des}}(T)=k_{\text{des},0}e^{-E_{\text{des}}/(RT)}$$

**Langmuir steady coverage** (the benchmark target, with catalytic consumption
when $k_{\text{cat}}>0$):

$$\theta_\infty=\frac{k_{\text{ads}}c_A}{k_{\text{ads}}c_A+k_{\text{des}}+k_{\text{cat}}}$$

With $k_{\text{cat}}=0$ this reduces to the classic
$k_{\text{ads}}c_A/(k_{\text{ads}}c_A+k_{\text{des}})$; leaving the catalytic
term out understates the steady response whenever the surface reaction is
active.

**Readout proxy.** Chemiresistive response is usually modelled as
$S = \Delta R/R_0 = \beta\,\bar\theta$ (or $\beta\theta^{1/2}$ for
grain-boundary-limited MOX conduction), reported via a `surface_average`
observable times a sensitivity scale.

**PhySim-MCP mapping.**

```json
{
  "thermal": {"enabled": true, "domains": [], "rho": "rho_solid", "cp": "cp_solid",
              "k": "k_solid", "q_ext": 0.0, "initial_value": "T_amb"},
  "bulk_fields": [{"name": "c_A", "domains": ["SensingFilm"], "diffusivity": "D_A(T)"}],
  "surface_fields": [{"name": "theta", "interface": "FilmSurface", "representation": "coverage",
                      "gamma_max": {"name": "Gamma_max", "value": 1e-6, "unit": "mol/m^2"},
                      "surface_diffusivity": 0.0, "initial_value": 0.0}],
  "rate_laws": [
    {"kind": "bulk_source", "target_field": "T", "domain_or_interface": "Heater",
     "expr": "q_joule", "unit": "W/m^3"},
    {"kind": "boundary_flux", "target_field": "c_A", "domain_or_interface": "FilmSurface",
     "expr": "Gamma_max * (k_ads(T) * c_A * (1 - theta) - k_des(T) * theta)",
     "unit": "mol/(m^2*s)"}]
}
```

**Numbers to present.**

| Number | Definition | Meaning |
| --- | --- | --- |
| $Fo = \alpha t/L^2$, $\alpha=k/(\rho c_p)$ | thermal Fourier | thermal response time $\tau_{\text{th}}=L^2/\alpha$ |
| $Bi_T = hL/k$ | convective / conductive | $Bi_T\ll1$ uniform temperature |
| $\tau_{\text{ads}}=1/(k_{\text{ads}}c_A+k_{\text{des}})$ | adsorption time | sets the sensor's rise time |
| $\Gamma_{\max}/(c_A L)$ | surface capacity / bulk capacity | $\gg1$ surface-dominated, $\ll1$ bulk-limited |
| $Da_{\text{ads}} = k_{\text{ads}}c_A L^2/D_A$ | adsorption / diffusion supply | $\gg1$ supply-limited transient |

**Optimization levers.** Heater power and operating temperature (Arrhenius
window: sensitivity vs desorption/recovery), film thickness (thin → fast, low
signal), grain size / dopant (baseline $R_0$, sensitivity $\beta$, selectivity),
catalyst loading on the surface ($k_{\text{ads}}$, $k_{\text{cat}}$),
$\Gamma_{\max}$ (available sites), humidity/aging as extra species.

---

## 3. Immobilized enzyme biosensors

**Physics.** Analyte diffuses into a hydrogel/enzyme layer where it is consumed
by an immobilized enzyme. The reaction is Michaelis–Menten and therefore
nonlinear-saturating; at high substrate concentration the response flattens.
The measured signal is the substrate flux to the electrode (or the product
flux), often read amperometrically.

**Governing equations.**

$$\frac{\partial c}{\partial t}=D\nabla^2c-\frac{V_{\max}c}{K_M+c}
\qquad\text{in }\Omega_{\text{enzyme layer}}$$

with $V_{\max}$ in mol/(m³·s) (per reactor volume) and $K_M$ in mol/m³.
Boundary: $c=c_\infty$ at the membrane, $c=0$ (or $-D\partial_n c = k_s c$) at the
electrode. The product $p$ can be modelled by a stoichiometric source
$R_p=+V_{\max}c/(K_M+c)$.

**Thiele modulus and effectiveness factor.**

$$\phi = L\sqrt{\frac{V_{\max}}{K_M D}},\qquad
\eta_{\text{eff}} = \frac{\text{actual uptake}}{\text{uptake if }c=K_M\text{ everywhere}}
\approx\begin{cases}1, & \phi\ll1\\ 1/\phi, & \phi\gg1\end{cases}$$

The flux to the electrode is
$J \approx \eta_{\text{eff}}\,V_{\max}L\,c_\infty/(K_M+c_\infty)$ in the
zero-order limit and $J\approx c_\infty\sqrt{D V_{\max}/K_M}$ in the
diffusion-limited ($\phi\gg1$) limit.

**PhySim-MCP mapping.**

```json
{
  "bulk_fields": [{"name": "c_S", "domains": ["EnzymeLayer"], "diffusivity": "D_S",
                   "initial_value": "c_bulk"}],
  "rate_laws": [{"kind": "bulk_source", "target_field": "c_S",
                 "domain_or_interface": "EnzymeLayer",
                 "expr": "-V_max * c_S / (K_M + c_S)", "unit": "mol/(m^3*s)"}],
  "observables": [{"name": "J_electrode", "kind": "boundary_flux", "field": "c_S",
                   "region": "Electrode"}]
}
```

A `weak_form_override` is only needed if the reaction must be regularized
(e.g. $c/(K_M+\max(c,0))$); the generated form already accepts arbitrary
smooth nonlinear rate laws.

**Numbers to present.**

| Number | Definition | Meaning |
| --- | --- | --- |
| $\phi = L\sqrt{V_{\max}/(K_MD)}$ | Thiele modulus | $\phi\ll1$ reaction-limited, $\phi\gg1$ diffusion-limited |
| $\eta_{\text{eff}}$ | effectiveness factor | fraction of enzyme actually used |
| $Da_R = V_{\max}L^2/(K_MD)=\phi^2$ | Damköhler | alternative form of the same ratio |
| $c_\infty/K_M$ | saturation | $\ll1$ first-order, $\gg1$ zero-order |
| $t_{90}$ | response time | supplied by `sim_results` |

**Optimization levers.** Enzyme loading $V_{\max}$ (more enzyme → higher signal
until $\phi$ makes it diffusion-limited), layer thickness $L$ (thin layers use
the enzyme efficiently, $\eta_{\text{eff}}\to1$), $K_M$ via enzyme engineering,
diffusivity via hydrogel cross-linking/porosity, membrane permselectivity
(interferent rejection), operating pH/temperature (activity envelope).

---

## 4. Case Study: Second/Third-Generation "Wired-Enzyme" CGM Sensor — P4VP Diffusion-Limiting Membrane + GOx + Os Redox Polymer Mediator at +40 mV on Carbon Electrode

**Physics.** A continuous glucose monitor (CGM) filament is a *two-region*
enzyme electrode. The inner region is a cross-linked **glucose oxidase (GOx) +
osmium redox-polymer** hydrogel ("wired enzyme") in direct contact with the
**carbon electrode**; the outer region is a cross-linked **poly(4-vinylpyridine)
(P4VP)** membrane that faces the interstitial fluid (ISF). Glucose and oxygen
diffuse in from the ISF, GOx oxidizes glucose and its reduced flavin
$\text{FADH}_2$ is re-oxidized by *two competing electron acceptors*: the
osmium centres ($\text{Os}^{3+}$) of the redox polymer and dissolved
$\text{O}_2$. Only the osmium route reaches the electrode; the oxygen route
makes $\text{H}_2\text{O}_2$ that the low operating potential cannot recover.
This is the family that exercises *simultaneous* subdomain-restricted bulk
fields, a codim-0 submesh for the mediator, and a codim-1 submesh for the
electrode coverage.

### 4.1 Multi-region subdomains

| Subdomain | Thickness (typical) | Role |
| --- | --- | --- |
| `P4VPMembrane` (outer) | 5–40 µm | cross-linked P4VP: **limits glucose permeability** $D_{G,\text{p4vp}}\ll D_{G,\text{enz}}$, keeps **high oxygen permeability** $D_{O_2,\text{p4vp}}\simeq D_{O_2,\text{enz}}$, retains the Os polymer/GOx and Donnan-excludes anionic interferents |
| `EnzymeOsLayer` (inner) | 5–20 µm | cross-linked GOx + Os(bpy)$_2$(vinylimidazole) redox polymer on `CarbonElectrode`; where the enzymatic and electron-transfer kinetics live |
| `CarbonElectrode` | substrate | inert electron sink (no species); its top face $y=0$ is the codim-1 `EnzymeElectrodeInterface` |

The membrane is not cosmetic: it is the **design variable that buys linearity**.
At 5–30 mM physiological glucose and $K_{M,G}\approx2$–5 mM the bare enzyme
layer would be 90–100 % saturated (zero-order, response flattens). Lowering
$D_{G,\text{p4vp}}$ by 1–3 orders of magnitude drops the glucose concentration
that actually reaches the GOx into the $K_{M,G}$ window, so the sensor stays
approximately first-order over the whole clinical range — at the price of a
slower $t_{90}$ and a smaller signal.

### 4.2 Subdomain-restricted fields and submeshes

| Field | Support | Kind | Boundary data |
| --- | --- | --- | --- |
| $c_G$ | `EnzymeOsLayer` ∪ `P4VPMembrane` | codim-0 submesh (the union) | Dirichlet $c_{G,\text{isf}}$ on `Top`, zero flux elsewhere |
| $c_{O_2}$ | `EnzymeOsLayer` ∪ `P4VPMembrane` | codim-0 submesh (the union) | Dirichlet $c_{O_2,\text{isf}}$ on `Top` |
| $c_{\text{Os,red}}$ | `EnzymeOsLayer` **only** | codim-0 submesh (**strictly** the enzyme layer) | electrode flux at `EnzymeElectrodeInterface` |
| $\theta_{\text{Os}}$ | `EnzymeElectrodeInterface` ($y=0$) | codim-1 facet submesh | surface kinetics + surface diffusion $D_s>0$ |

Two implementation points matter:

* the diffusivity of $c_G$ is **piecewise in the subdomain union**, i.e. one field
  with a position-dependent coefficient,
  $D_G(\mathbf x)=D_{G,\text{p4vp}}+\big(D_{G,\text{enz}}-D_{G,\text{p4vp}}\big)\,(1-h(y))$
  with a smooth interphase step $h(y)=1/(1+e^{(y-y_{\text{if}})/\delta})$ of width
  $\delta\approx1$–2 µm (a co-cross-linked interphase is physically realistic and
  avoids a discontinuous coefficient that no conformal mesh resolves). Do **not**
  split $c_G$ into two fields with manual interface flux laws: the single-field
  form keeps continuity and flux conservation exact by construction;
* $c_{\text{Os,red}}$ must **not** be declared on the union: the Os polymer is
  covalently cross-linked into the enzyme layer, so a field that spans the P4VP
  membrane would invent mediator transport through a phase where it does not
  exist. PhySim-MCP builds exactly one codim-0 submesh per distinct subdomain
  union, so this restriction is free.

### 4.3 Enzyme kinetics with two competing electron acceptors

Michaelis–Menten glucose turnover, with the fraction of reduced
$\text{GOx(FADH}_2)$ that is re-oxidized by osmium ($f_{\text{Os}}$) or by
oxygen ($f_{O_2}$) set by competitive second-order rates:

$$R_{\text{GOx}} = \frac{V_{\max}\,c_G}{K_{M,G}+c_G},\qquad
f_{\text{Os}} = \frac{k_{\text{Os}}\big(c_{\text{Os,tot}}-c_{\text{Os,red}}\big)}{k_{\text{Os}}\big(c_{\text{Os,tot}}-c_{\text{Os,red}}\big)+k_{O_2}c_{O_2}},\qquad
f_{O_2} = 1-f_{\text{Os}}$$

$$\frac{\partial c_G}{\partial t}=\nabla\!\cdot\!\big(D_G\nabla c_G\big)-R_{\text{GOx}}
\qquad\text{in } \texttt{EnzymeOsLayer}$$

$$\frac{\partial c_{O_2}}{\partial t}=\nabla\!\cdot\!\big(D_{O_2}\nabla c_{O_2}\big)-f_{O_2}R_{\text{GOx}}$$

$$\frac{\partial c_{\text{Os,red}}}{\partial t}=\nabla\!\cdot\!\big(D_{\text{Os}}\nabla c_{\text{Os,red}}\big)+2\,f_{\text{Os}}R_{\text{GOx}}
\qquad\text{in } \texttt{EnzymeOsLayer}$$

(two electrons per glucose: FADH$_2$→FAD delivers one electron per Os centre, and
$\text{Os}^{2+}$ is regenerated at the electrode; the factor 2 is the
`stoichiometry` of the mediator source law).

**Electrode at $+40$ mV.** The Os$^{3+}$/Os$^{2+}$ couple of a low-potential
wired polymer has $E^{\circ}_{\text{Os}}\approx-0.1$ V vs Ag/AgCl, so
$E_{\text{app}}=+40$ mV gives an overpotential $\eta_{\text{Os}}=E_{\text{app}}-E^{\circ}_{\text{Os}}\approx+140$ mV
and the heterogeneous oxidation of arriving mediator is driven hard:

$$J_{\text{elec}}=k_{\text{ex}}\,c_{\text{Os,red}}\big|_{\Gamma}\,(1-\theta_{\text{Os}})
\quad\Big[\tfrac{\text{mol}}{\text{m}^2\cdot\text{s}}\Big],\qquad
k_{\text{ET}}(E)=k_{\text{ET}}^{0}\exp\!\Big(\frac{\alpha nF\,(E_{\text{app}}-E^{\circ}_{\text{Os}})}{RT}\Big)$$

$$\Gamma_{\text{elec}}\frac{\partial\theta_{\text{Os}}}{\partial t}
-\nabla_\Gamma\!\cdot\!\big(\Gamma_{\text{elec}}D_s\nabla_\Gamma\theta_{\text{Os}}\big)
= J_{\text{elec}}-\Gamma_{\text{elec}}\,k_{\text{ET}}(E)\,\theta_{\text{Os}}$$

$$i_{40\,\text{mV}} = nF\,\Gamma_{\text{elec}}k_{\text{ET}}(E)\,\theta_{\text{Os}}
\qquad\Big[\tfrac{\text{A}}{\text{m}^2}\Big],
\qquad I(t)=nF\!\int_{\Gamma_{\text{elec}}}\!J_{\text{elec}}\,dS$$

with $\theta_{\text{Os}}$ the fraction of electrode-proximal redox sites holding
an electron (reduced); $\theta_{\text{Os}}\to0$ means every site is available
and the electrode reaction is *not* site-limited. Note the two consistent flux
conventions: the bulk `boundary_flux` law $J_{\text{elec}}$ is **molar**
(mol/(m²·s)) and carries no $\Gamma_{\max}$, while the coverage
`surface_source` is a **rate** (1/s) that PhySim-MCP multiplies by
$\Gamma_{\text{elec}}$ internally.

**Why $+40$ mV cannot oxidize $\text{H}_2\text{O}_2$ — and why that loses
electrons.** On carbon, $\text{H}_2\text{O}_2$ is oxidized only at
$\approx+0.6$…$+0.7$ V vs Ag/AgCl (the 2e⁻ $\text{O}_2/\text{H}_2\text{O}_2$
couple needs a large overpotential on an unactivated surface). Holding the
electrode at $+40$ mV — deliberately below the $+0.2$…$+0.4$ V onset of
ascorbic acid, uric acid and acetaminophen, so that they contribute no faradaic
current — therefore makes $\text{H}_2\text{O}_2$ **electro-inactive**: it
diffuses away and is never re-oxidized. $\text{H}_2\text{O}_2$ is also not a
mediator of the Os couple, so it cannot hand its electrons to the Os polymer
either. Consequences:

* the measured current is carried by **only** the osmium-mediated fraction,
  $I = 2F\!\int f_{\text{Os}}R_{\text{GOx}}\,dV$ (per unit depth/area), because
  every $\text{Os}^{2+}$ created in the layer must eventually deliver its
  electron to the carbon;
* every electron that reaches $\text{O}_2$, $f_{O_2}R_{\text{GOx}}$, is
  **permanently lost** from the $+40$ mV faradaic current — it is not a delay,
  it is a bias, and because $c_{O_2}$ in ISF varies (2–10 % of $c_G$, and
  subject to perfusion/vasoconstriction), it is also a **drift** mechanism and
  an apparent oxygen "interference";
* consequently the design rule is not "operate in O$_2$ limitation" (a CGM
  cannot control tissue pO$_2$) but $\gamma_{O_2}\ll1$ via a high Os loading,
  see §4.4.

### 4.4 Dimensionless numbers

| Number | Definition | Design reading |
| --- | --- | --- |
| $Da_G=\phi_G^2$ | $\dfrac{V_{\max}L_{\text{enz}}^2}{K_{M,G}D_{G,\text{enz}}}$ | enzyme layer only: $\phi_G\lesssim1$ means glucose is consumed *uniformly*, no wasted outer shell; $\phi_G\gg1$ would mean the enzyme is starved at the electrode side |
| $\phi_G$ | $L_{\text{enz}}\sqrt{V_{\max}/(K_{M,G}D_{G,\text{enz}})}$ | same, Thiele form |
| $Bi_m$ | $\dfrac{D_{G,\text{p4vp}}\,L_{\text{enz}}}{D_{G,\text{enz}}\,L_{\text{p4vp}}}$ | **membrane Biot number** = membrane permeance / enzyme-layer permeance. $Bi_m\ll1$: the membrane owns the mass-transfer resistance (linear, glucose-limited sensor); $Bi_m\gg1$: the enzyme layer is the bottleneck and saturates at high $c_G$ |
| $Da_{\text{Os}}$ | $\dfrac{2f_{\text{Os}}R_{\text{GOx,max}}L_{\text{enz}}^2}{c_{\text{Os,tot}}D_{\text{Os}}}$ | mediator generation / electron-hopping capability. $\gtrsim1$ lets $c_{\text{Os,red}}$ build to a sizeable fraction of $c_{\text{Os,tot}}$, which *feeds back* into $f_{\text{Os}}$ and can throttle the current |
| $\gamma_{O_2}$ | $\dfrac{k_{O_2}c_{O_2}}{k_{\text{Os}}c_{\text{Os,tot}}}$ | oxygen competition. $\gamma_{O_2}\ll1$ → the parasitic branch is negligible; $\gamma_{O_2}\gtrsim0.1$ → measurable pO$_2$ sensitivity and lost signal. Note it is *proportional* to $c_{O_2}$, so an O$_2$-permeable membrane slightly **hurts** here even though it helps enzyme kinetics elsewhere |
| $\theta_{\text{ss}}=\dfrac{J_{\text{elec}}}{\Gamma_{\text{elec}}k_{\text{ET}}(E)}$ | site occupancy | site turnover number; $\theta_{\text{ss}}\ll1$ → the electrode extracts every arriving electron (transport-limited), $\theta_{\text{ss}}\to1$ → the electrode kinetics limit the current and $\partial i/\partial E$ matters |
| $t_{90}$ | — | dominated by the **membrane** diffusion time $\approx L_{\text{p4vp}}^2/D_{G,\text{p4vp}}$, not by the enzyme layer |

**Worked numbers** for the shipped demo (`cgm_p4vp_os_sensor`, 15 µm enzyme
layer, 25 µm P4VP, $c_{G,\text{isf}}=10$ mM, $c_{O_2,\text{isf}}=0.2$ mM):

* $D_{G,\text{enz}}=2.5\times10^{-10}$, $D_{G,\text{p4vp}}=5\times10^{-12}$ m²/s →
  $Bi_m=1.2\times10^{-2}$: 99 % of the glucose drop is across the P4VP;
* $V_{\max}=0.6$ mol/(m³·s), $K_{M,G}=4$ mM → $\phi_G=0.37$: the enzyme layer is
  reaction-limited, so glucose is eaten evenly and $c_G$ falls 10 → 1.5 mM;
* $c_{G,\text{enz}}\approx1.5$ mM vs $K_{M,G}=4$ mM → 37 % saturation: the
  calibration curve is nearly linear over 5–30 mM instead of flattening;
* $c_{\text{Os,tot}}=20$ mM, $k_{\text{Os}}=10^4$, $k_{O_2}=2\times10^3$
  m³/(mol·s) → $\gamma_{O_2}=4\times10^{-3}$: only ~0.1 % of the electrons are
  lost to $\text{H}_2\text{O}_2$ and $c_{O_2}$ drops by 0.1 % across the stack;
* $D_{\text{Os}}=10^{-11}$ m²/s → $Da_{\text{Os}}\approx0.4$, so
  $c_{\text{Os,red}}$ reaches ~20 % of $c_{\text{Os,tot}}$ before the electrode;
* $\theta_{\text{ss}}\sim10^{-4}$: the electrode sites turn over fast and the
  $+40$ mV current is glucose-supply limited.

### 4.5 PhySim-MCP mapping

```json
{
  "subdomains": [{"name": "CarbonElectrode"}, {"name": "EnzymeOsLayer"},
                 {"name": "P4VPMembrane"}],
  "interfaces": [
    {"name": "P4VPEnzymeInterface", "plus_domain": "P4VPMembrane",
     "minus_domain": "EnzymeOsLayer", "species_sides": {"c_G": "both", "c_O2": "both"}},
    {"name": "EnzymeElectrodeInterface", "plus_domain": "EnzymeOsLayer",
     "minus_domain": "CarbonElectrode", "coupling": "one_sided_exchange",
     "species_sides": {"c_Os_red": "plus"}}
  ],
  "bulk_fields": [
    {"name": "c_G", "domains": ["EnzymeOsLayer", "P4VPMembrane"],
     "unit": "mol/m^3",
     "diffusivity": "D_G_p4vp + (D_G_enz - D_G_p4vp) * (1/(1 + exp((y - L_enz_if)/delta_p4vp)))",
     "initial_value": 0.0},
    {"name": "c_O2", "domains": ["EnzymeOsLayer", "P4VPMembrane"],
     "unit": "mol/m^3", "diffusivity": "D_O2", "initial_value": "c_O2_isf"},
    {"name": "c_Os_red", "domains": ["EnzymeOsLayer"],
     "unit": "mol/m^3", "diffusivity": "D_Os", "initial_value": 0.0}
  ],
  "surface_fields": [
    {"name": "theta_Os", "interface": "EnzymeElectrodeInterface",
     "representation": "coverage",
     "gamma_max": {"name": "Gamma_elec", "value": 2.0e-6, "unit": "mol/m^2"},
     "surface_diffusivity": "D_s", "initial_value": 0.0}
  ],
  "rate_laws": [
    {"kind": "bulk_source", "target_field": "c_G", "domain_or_interface": "EnzymeOsLayer",
     "expr": "-V_max * c_G / (K_M_G + c_G)", "unit": "mol/(m^3*s)"},
    {"kind": "bulk_source", "target_field": "c_O2", "domain_or_interface": "EnzymeOsLayer",
     "expr": "-(V_max * c_G / (K_M_G + c_G)) * k_O2 * c_O2 / (k_Os * (c_Os_tot - c_Os_red) + k_O2 * c_O2)",
     "unit": "mol/(m^3*s)"},
    {"kind": "bulk_source", "target_field": "c_Os_red", "domain_or_interface": "EnzymeOsLayer",
     "stoichiometry": 2.0,
     "expr": "(V_max * c_G / (K_M_G + c_G)) * k_Os * (c_Os_tot - c_Os_red) / (k_Os * (c_Os_tot - c_Os_red) + k_O2 * c_O2)",
     "unit": "mol/(m^3*s)"},
    {"kind": "boundary_flux", "target_field": "c_Os_red",
     "domain_or_interface": "EnzymeElectrodeInterface", "side": "plus",
     "expr": "k_ex * c_Os_red * (1 - theta_Os)", "unit": "mol/(m^2*s)"},
    {"kind": "surface_source", "target_field": "theta_Os",
     "domain_or_interface": "EnzymeElectrodeInterface",
     "expr": "-k_ET0 * exp(alpha_a * n_e * F_const * (E_app - E0_Os) / (R_gas * T_op)) * theta_Os",
     "unit": "1/s"}
  ],
  "bcs": [{"field": "c_G", "boundary": "Top", "kind": "dirichlet", "expr": "c_G_isf"},
          {"field": "c_O2", "boundary": "Top", "kind": "dirichlet", "expr": "c_O2_isf"}],
  "observables": [
    {"name": "I_electrode_40mV", "kind": "boundary_flux", "field": "c_Os_red",
     "region": "EnzymeElectrodeInterface", "unit": "A", "scale": 9.6485332},
    {"name": "theta_Os_bar", "kind": "surface_average", "field": "theta_Os",
     "region": "EnzymeElectrodeInterface", "unit": "1"},
    {"name": "c_G_enz_avg", "kind": "volume_average", "field": "c_G",
     "region": "EnzymeOsLayer", "unit": "mol/m^3"}
  ]
}
```

(`scale = nF·W_x·\text{depth}` converts the per-unit-depth flux integral into
amperes for one $100\times100$ µm electrode patch; the flux law and the
`surface_source` deliberately use the two different unit conventions of §0.)

### 4.6 Optimization levers

| Lever | Spec / geometry | Typical range | Effect |
| --- | --- | --- | --- |
| P4VP thickness | geometry `l_p4vp` (geometry sweep) | 5–40 µm | thicker → linear over a wider $c_G$ range, lower signal, **slower $t_{90}$** (sweep it as a geometry lever) |
| P4VP cross-linking | `D_G_p4vp` | $10^{-13}$–$10^{-10}$ m²/s | the linearity/speed knob: $Bi_m$ scales with it |
| Os loading | `c_Os_tot` | 1–100 mol/m³ | raises $f_{\text{Os}}$ (kills the O$_2$ branch) and $D_{\text{Os}}$ (self-exchange hopping), but leaching/plasticising above ~0.1 M |
| Enzyme layer thickness | geometry `l_enz` | 2–20 µm | thinner → faster and better $\phi_G$, fewer wired enzymes → lower signal |
| Enzyme loading | `V_max` | 0.05–10 mol/(m³·s) | raises signal until $\phi_G>1$ wastes the inner enzyme |
| Operating potential | `E_app` | −50…+100 mV | $+40$ mV is the interferent floor; lower it further only while $\theta_{\text{ss}}\ll1$ |
| O$_2$ competition | `k_O2`/`k_Os`, `c_O2_isf` | — | the pO$_2$ drift lever; $\gamma_{O_2}\ll1$ is the design target |
| Electrode sites | `Gamma_elec`, `D_s` | $10^{-7}$–$10^{-5}$ mol/m² | sets $\theta_{\text{ss}}$ and how fast the coverage redistributes along the electrode |

**Validation habits for this family.** (1) Confirm $\theta_{\text{Os}}\in[0,1]$
and that increasing $c_{\text{Os,tot}}$ does not push $c_{\text{Os,red}}$ above
it. (2) Confirm the current is *linear* in $c_{G,\text{isf}}$ over 5–30 mM
before promising a calibration. (3) Check that the O$_2$ loss $f_{O_2}$ stays
below the accuracy budget — and report it, since it is invisible in the
measured current by construction at $+40$ mV.

---

## 5. Catalytic / adsorption surface-coverage sensors

**Physics.** The sensing surface is a catalytic or adsorptive interface: analyte
adsorbs, may competitively displace a second species, may diffuse along the
surface, and reacts (Langmuir–Hinshelwood). This is the family that exercises
PhySim-MCP's surface-species machinery: **codim-1 facet submeshes** in 2D/3D and
a **0D point variable** in 1D, both driven by the same `ProjectSpec`.

**Governing equations.**

Single-site Langmuir–Hinshelwood with surface reaction. The **dimensionless
coverage** equation (all terms in $1/\text{s}$):

$$\frac{\partial\theta}{\partial t}
- \nabla_\Gamma\cdot\big(D_s\nabla_\Gamma\theta\big)
= S_k(\mathbf c|_\Gamma,\boldsymbol\theta,T)
= \underbrace{k_{\text{ads}}c(1-\theta)-k_{\text{des}}\theta}_{\text{adsorption/desorption}}
-\underbrace{k_{\text{cat}}\theta}_{\text{surface reaction}}$$

and the **molar surface inventory** equation it represents, with
$\Gamma_{\max}$ on *both* sides (all terms in $\text{mol}/(\text{m}^2\cdot\text{s})$):

$$\Gamma_{\max}\frac{\partial\theta}{\partial t}
- \Gamma_{\max}\nabla_\Gamma\cdot\big(D_s\nabla_\Gamma\theta\big)
= \Gamma_{\max}S_k(\mathbf c|_\Gamma,\boldsymbol\theta,T)
= J_{\text{uptake}}$$

A `boundary_flux` rate law carries $J_{\text{uptake}}$ (molar flux), while a
`surface_source` rate law carries $S_k$ (a rate, $1/\text{s}$); PhySim-MCP
multiplies the latter by $\Gamma_{\max}$ internally.  Never write
$\Gamma_{\max}\partial_t\theta = k_{\text{ads}}c(1-\theta)-k_{\text{des}}\theta$:
the two sides differ by $\Gamma_{\max}$.

Competitive adsorption of two species ($\theta_1+\theta_2\le1$), dimensionless
form:

$$\frac{\partial\theta_1}{\partial t}
= k_{\text{ads},1}c_1(1-\theta_1-\theta_2)-k_{\text{des},1}\theta_1$$
$$\frac{\partial\theta_2}{\partial t}
= k_{\text{ads},2}c_2(1-\theta_1-\theta_2)-k_{\text{des},2}\theta_2$$

(the molar form multiplies each row by its own $\Gamma_{\max,i}$).

Surface diffusion ($D_s>0$) adds
$-\nabla_\Gamma\cdot(D_s\nabla_\Gamma\theta)$ on the codim-1 manifold. In 1D the
surface is a single point, so $D_s$ is irrelevant and the species is a coupled
scalar ODE; in 2D/3D it is a real surface PDE assembled with an
`entity_map`-mapped submesh.

**Steady competitive coverage** ($\theta_i$ from
$k_{\text{ads},i}c_i(1-\theta_1-\theta_2)=k_{\text{des},i}\theta_i$):

$$\theta_i=\frac{K_ic_i}{1+K_1c_1+K_2c_2},\qquad K_i=\frac{k_{\text{ads},i}}{k_{\text{des},i}}
\quad\Rightarrow\quad \text{selectivity } \frac{\theta_1}{\theta_2}=\frac{K_1c_1}{K_2c_2}$$

**PhySim-MCP mapping.**

```json
{
  "interfaces": [{"name": "CatalyticInterface", "plus_domain": "SensingFilm",
                  "minus_domain": "Substrate",
                  "species_sides": {"c_A": "plus", "theta_A": "plus"},
                  "coupling": "one_sided_exchange"}],
  "surface_fields": [
    {"name": "theta_A", "interface": "CatalyticInterface", "representation": "coverage",
     "gamma_max": {"name": "Gamma_max", "value": 1e-8, "unit": "mol/m^2"},
     "surface_diffusivity": "D_s", "initial_value": 0.0},
    {"name": "theta_B", "interface": "CatalyticInterface", "representation": "coverage",
     "gamma_max": {"name": "Gamma_max", "value": 1e-8, "unit": "mol/m^2"},
     "surface_diffusivity": 0.0, "initial_value": 0.0}],
  "rate_laws": [
    {"kind": "boundary_flux", "target_field": "c_A",
     "domain_or_interface": "CatalyticInterface", "side": "plus",
     "expr": "Gamma_max * (k_ads * c_A * (1 - theta_A - theta_B) - k_des * theta_A)",
     "unit": "mol/(m^2*s)"},
    {"kind": "surface_source", "target_field": "theta_A",
     "domain_or_interface": "CatalyticInterface",
     "expr": "-k_cat * theta_A", "unit": "1/s"}]
}
```

In 1D, put the surface field on a point boundary (a `plane` predicate that also
carries `"point": <x>`); PhySim-MCP then solves a scalar ODE coupled to the
point value of the bulk field, and reports the combined bulk + surface
inventory conservation error.

**Numbers to present.**

| Number | Definition | Meaning |
| --- | --- | --- |
| $K_i=k_{\text{ads},i}/k_{\text{des},i}$ | adsorption equilibrium constant (m³/mol) | surface affinity / selectivity |
| $\tau_{\text{surf},k}=1/(k_{\text{ads}}c+k_{\text{des}}+k_{\text{cat}})$ | surface time | surface response time |
| $Da_{\text{surf}}=k_{\text{cat}}L/\upsilon$ | surface reaction / exchange | surface-reaction limitation |
| $D_s/(k_{\text{des}}L_\Gamma^2)$ | surface diffusion / desorption | $\gg1$ surface well-mixed |
| $\Gamma_{\max}/(cL)$ | site capacity / bulk capacity | whether the surface can deplete the bulk |

**Optimization levers.** Active site density $\Gamma_{\max}$ (more sites →
larger response), catalyst loading $k_{\text{cat}}$ (turnover), surface
diffusivity $D_s$ (spreads the response along the interface), operating
temperature (Arrhenius on all three rate constants, but desorption usually wins
at high $T$), facet orientation / surface area (2D/3D interface manifold),
promoter or poison species for selectivity ratios.

---

## 6. Dimensionless-number quick guide (all families)

| Number | Formula | Small value means | Large value means |
| --- | --- | --- | --- |
| Damköhler $Da$ | $kL^2/D$ (or $V_{\max}L^2/(K_MD)$) | reaction-limited, near-uniform $c$ | diffusion-limited, steep boundary layer |
| Péclet $Pe$ | $uL/D$ | diffusion dominates, well-mixed | convection dominates, thin layer |
| Fourier $Fo$ | $\alpha t/L^2$ (thermal) / $Dt/L^2$ (mass) | early transient | near steady state |
| Biot $Bi_T$ | $hL/k$ | uniform $T$ ($T$ is a lumped unknown) | internal gradients matter |
| Biot $Bi_m$ | $h_mL/D$ | external mass-transfer (surface-film) limited | internal-diffusion limited |
| Thiele $\phi$ | $L\sqrt{V_{\max}/(K_MD)}$ | enzyme fully used | enzyme under-used (outer shell only) |
| Membrane Biot $Bi_m$ | $D_{G,\text{mem}}L_{\text{enz}}/(D_{G,\text{enz}}L_{\text{mem}})$ | the outer membrane owns the resistance → linear, glucose-limited CGM | enzyme layer is the bottleneck → saturates at high $c_G$ |
| Oxygen competition $\gamma_{O_2}$ | $k_{O_2}c_{O_2}/(k_{\text{Os}}c_{\text{Os,tot}})$ | Os route wins, no pO$_2$ drift, H$_2$O$_2$ loss negligible | O$_2$ steals electrons: lost signal + pO$_2$ sensitivity |
| Mediator Damköhler $Da_{\text{Os}}$ | $2f_{\text{Os}}R_{\text{GOx}}L^2/(c_{\text{Os,tot}}D_{\text{Os}})$ | hopping is fast, $c_{\text{Os,red}}\ll c_{\text{Os,tot}}$ | mediator builds up and throttles $f_{\text{Os}}$ |
| Surface capacity | $\Gamma_{\max}/(cL)$ | surface traces the bulk | surface depletes the bulk (adds a storage time) |
| Time-scale ratio | $\tau_{\text{ads}}/\tau_{\text{diff}}$ | fast surface, diffusion sets $t_{90}$ | slow surface, kinetics set $t_{90}$ |

**How to use them in the interview.** Present the top two or three numbers that
actually matter for the user's sensor, each with the numbers that went into it,
and state the reduction they justify:

- $Bi_T\ll1$ and $Fo\gg1$ over the interesting window → offer
  `accepted_reductions: ["isothermal"]` / `["steady_state"]` (Gate A).
- $Pe\ll1$ and lateral uniformity → offer the 1D layered reduction
  (`suggested_spec_patch`) instead of a 3D CAD model.
- Axisymmetric geometry → offer the 2D axisymmetric reduction
  (`coordinate_system="axisymmetric"`, $2\pi r$ integration).
- $Da\ll1$ and no sharp transients → offer `steady_state` to shrink the run.

Every toggle you propose must be presented as a *recommendation with its
justification*, then confirmed by the user before `symbolic_confirm`.

---

## 7. Material & geometry optimization levers (sweep design)

When the user asks "how do I make this sensor better", propose a
`sweep_envelope` over the levers that the model actually resolves:

| Lever | Spec parameter | Typical range | Expected effect |
| --- | --- | --- | --- |
| Sensing-film thickness | geometry `film_h` / `gmsh_native` region bound | 0.2–5 µm | thinner → faster $t_{90}$, lower signal |
| Electrode radius / area | geometry `elec_r` | 10 µm–2 mm | linear in current / signal |
| Diffusivity (porosity) | `D_A` | 1e-11–1e-8 m²/s | sets $\tau_{\text{diff}}$ and $Da$ |
| Enzyme loading | `V_max` | 1e-3–1e3 mol/(m³·s) | raises signal until $\phi\gg1$ |
| Diffusion-limiting membrane thickness | geometry `l_p4vp` / `l_mem` | 5–40 µm | thicker → linear over a wider range, lower signal, slower $t_{90}$ |
| Membrane permeability | `D_G_p4vp` | 1e-13–1e-10 m²/s | sets $Bi_m$: the linearity-vs-speed knob for a CGM |
| Redox-mediator loading | `c_Os_tot` | 1–100 mol/m³ | raises $f_{\text{Os}}$ (kills the O$_2$ branch) and the hopping $D_{\text{Os}}$ |
| Operating potential | `E_app` | −50…+100 mV | interferent floor vs complete mediator oxidation ($\theta_{\text{ss}}\ll1$) |
| Site density | `Gamma_max` | 1e-9–1e-5 mol/m² | raises $\bar\theta$ and storage time |
| Adsorption affinity | `k_ads`, `k_des` | 1e-2–1e4, 1e-4–1e2 | shifts $K$, selectivity and recovery |
| Operating temperature | `T_amb` / `q_joule` | 250–500 K | Arrhenius: sensitivity vs recovery |
| Heater power | `q_joule` | 1e5–1e9 W/m³ | $\Delta T_{\max}$, thermal $t_{90}$ |

**Sweep guidance.** Use `grid_1d` for one lever, `grid_2d` for a
thickness-vs-temperature map, `lhs` for 3+ parameters (with `samples` and
`max_points`). Choose `kpis: ["S_inf", "t_90"]` and
`pareto_objectives: ["S_inf", "t_90"]` when the user is trading sensitivity
against speed. A geometry lever requires a `.sc` or `gmsh_native` geometry and
`"geometry_parametric": true` in the envelope; a `.step` import rejects it, so
say so up front. Cap `max_points` (default 64) to what the user approved, and
report the failed points of a `PARTIAL` sweep instead of hiding them.

**Model-validation habits.** Before promising optimization numbers:
1. run a single baseline `sim_run` and report convergence + conservation,
2. run the same model with `solver_options={"refinement_check": true}` and
   report `max_relative_change`,
3. only then launch the sweep, and compare Pareto points against the baseline
   with the same diagnostics in hand.
