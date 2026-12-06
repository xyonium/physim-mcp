# Reference: reaction–diffusion & surface-kinetics patterns for PhySim-MCP sensor models

This reference is for the `physim-modeling` skill. It gives the governing
equations, the kinetic laws, the characteristic numbers and the optimization
levers for the four canonical sensor families that PhySim-MCP v1 targets. Use
it to *propose* a model during the interview — and always label every value you
take from it as a literature default awaiting user confirmation.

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

## 4. Catalytic / adsorption surface-coverage sensors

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

## 5. Dimensionless-number quick guide (all families)

| Number | Formula | Small value means | Large value means |
| --- | --- | --- | --- |
| Damköhler $Da$ | $kL^2/D$ (or $V_{\max}L^2/(K_MD)$) | reaction-limited, near-uniform $c$ | diffusion-limited, steep boundary layer |
| Péclet $Pe$ | $uL/D$ | diffusion dominates, well-mixed | convection dominates, thin layer |
| Fourier $Fo$ | $\alpha t/L^2$ (thermal) / $Dt/L^2$ (mass) | early transient | near steady state |
| Biot $Bi_T$ | $hL/k$ | uniform $T$ ($T$ is a lumped unknown) | internal gradients matter |
| Biot $Bi_m$ | $h_mL/D$ | external mass-transfer (surface-film) limited | internal-diffusion limited |
| Thiele $\phi$ | $L\sqrt{V_{\max}/(K_MD)}$ | enzyme fully used | enzyme under-used (outer shell only) |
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

## 6. Material & geometry optimization levers (sweep design)

When the user asks "how do I make this sensor better", propose a
`sweep_envelope` over the levers that the model actually resolves:

| Lever | Spec parameter | Typical range | Expected effect |
| --- | --- | --- | --- |
| Sensing-film thickness | geometry `film_h` / `gmsh_native` region bound | 0.2–5 µm | thinner → faster $t_{90}$, lower signal |
| Electrode radius / area | geometry `elec_r` | 10 µm–2 mm | linear in current / signal |
| Diffusivity (porosity) | `D_A` | 1e-11–1e-8 m²/s | sets $\tau_{\text{diff}}$ and $Da$ |
| Enzyme loading | `V_max` | 1e-3–1e3 mol/(m³·s) | raises signal until $\phi\gg1$ |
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
