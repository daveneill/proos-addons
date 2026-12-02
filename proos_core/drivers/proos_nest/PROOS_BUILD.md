# ProOS Nest — ProOS's own driver for Google Nest thermostats

Register 1627 (the box) and 1626 (ProOS Connect). Dave, 2 Dec 2026: "build and integration for Nest Thermostats that connects
like the Control4 integration does where it just has account linking … the native nest integration is shocking with the way
it integrates"; to ProOS's own Google project with one sign-in, through ProOS Connect: "yes go with 1."

- Written by ProOS; no upstream. Domain `proos_nest`, name "ProOS Nest". No outside modules.
- No Google key and no lasting sign-in is in this driver or on the box's platform side. ProOS Connect holds ProOS's Google
  client and secret; ProOS Core holds the home's lasting sign-in and writes an hour's pass to the platform's own store
  (`.storage/proos_nest.token`); this driver reads that file.
- Added with nothing to fill in (ProOS Core adds it when the account is linked in Pro).
- Reads every thermostat in the linked Google home once a minute (Google allows five lists a minute). Events are not used.
- Gives, per thermostat: the thermostat (Heat / Cool / Heat and Cool / Off, target, Eco, fan, what it is doing, humidity) and
  two readings (temperature, humidity).
- Google's rules, kept in sdm.py and held by the bench: a target changes only in Heat, Cool or Heat and Cool; never while Off
  or in Eco; Eco's own targets cannot be changed.
- ProOS's Google project is unapproved (Sandbox): 25 people across 5 homes, for evaluation and personal use, until Google
  approves ProOS as a commercial partner.
- Nothing is claimed until read on the box: the account linking, a thermostat appearing, a change reaching it.
