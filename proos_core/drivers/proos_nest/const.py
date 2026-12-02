"""ProOS Nest — names in one place."""
DOMAIN = "proos_nest"
SCAN_S = 60                      # plumbing: how often the thermostats are read (Google allows 5 lists a minute)
MIN_C, MAX_C = 9.0, 32.0         # the range a Nest thermostat accepts
