# Betaflight SITL harvests

One JSON per Betaflight release: what that release's SITL build prints for `version`,
`get` (every setting with its value, range and default), `dump all`, `feature list`
and `help`, captured on a fresh EEPROM. `propwash build` validates the statically
extracted Betaflight defaults against these, so nobody has to compile SITL.

- Produced by `python -m propwash.ingest.bf_sitl [version...]` (macOS or Linux), which
  writes to `$PROPWASH_DATA/downloads/betaflight-sitl/`. A harvest there takes
  precedence over the file here for the same version; copy it here to update the fixture.
- 4.3.2 has no harvest yet, so its defaults are static-only (unvalidated).
- The content is output of Betaflight firmware (GPL-3.0, https://github.com/betaflight/betaflight).
