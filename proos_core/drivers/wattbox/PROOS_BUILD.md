# ProOS WattBox — a community driver carried by ProOS (not certified)

Register 1185. Dave, 3 Nov 2026: "not every site will have a wattbox thats why we had the recovery section that we can
allocate devices that the room has" — and "yes" to a ProOS WattBox driver, so an outlet (his Family Room TV's) can be
chosen as that device's power device in Pro › room › Device Recovery. Under the 16/20 Oct rulings (ProOS ships its own
drivers inside Core; a non-certified integration is labelled as such) this one rides in Core and is NOT certified.

- Upstream: github.com/eseglem/hass-wattbox, tag v1.3.0 (commit 6c6eaf0). MIT licence, kept as LICENSE.upstream.
- Upstream EXCEPT manifest.json (`codeowners` → `@protech-proos`, `version` → 1.3.0+proos.5) and FOUR changes, checked against Snap One's
  WattBox Integration Protocol v2.4 (rev 20210527). (1) In
  api/ip.py (register 1186, 3 Nov): `?PowerStatus` is asked as optional. Dave's WB-250I (firmware 2.7.0.4) answers it
  `#Error` — the 250 does not measure power — and as a must the driver never connected. Unmeasured power reads unknown. (2) register 1187: `!OutletSet` is sent as the document spells
  it — `!OutletSet=N,ON|OFF|RESET`, no delay; upstream sent `,0` on every action, where the document allows a delay on
  RESET only, 1–600 s. Bench the_wattbox_driver_speaks_the_official_protocol drives the whole driver over a real
  connection to a stand-in WattBox that answers as the document says. (3) register 1188: the driver asks the device
  once at setup whether it reports power (`?PowerStatus`; a 250 answers #Error) and, where it does not, makes no
  power / current / voltage / safe-voltage entity and no Total Energy (removing any left from before) — read on Dave's
  250: Total Energy sat at a made-up 0.0 kWh. Domain stays `wattbox`; name "WattBox".
- What it gives: one switch per outlet (on/off), a reset (power-cycle) button per outlet, unit sensors; per-outlet
  metering on telnet/SSH only. Series: 150/250/300/700 over HTTP (port 80) on old firmware; 800 — and a 250 on firmware 2.x (read on Dave's: HTTP answers 401) — over telnet (port 23).
- Set up in the platform's own UI (Add Integration → WattBox): the WattBox's address, connection type, and its own
  login (default wattbox/wattbox). "Skip outlets matching" keeps an outlet (the router's) from ever getting a switch.
- First load installs its requirements on the box (asyncssh, getmac).
- Nothing is claimed until read on the box: the outlet's switch appearing, and a recovery bound to it reading back.
- (4) register 1617 (Dave, 30 Nov 2026): config_flow.py gains the platform's own "reconfigure" step — a WattBox already set up can be
  given a new address (and connection type / login) without being removed. Nothing is saved unless the WattBox answers at the new
  address AS this WattBox (its serial number); the stored password is never shown and is kept when the field is left blank.
  Bench a_wattbox_can_be_given_a_new_address drives the step against a stand-in platform and WattBox.
