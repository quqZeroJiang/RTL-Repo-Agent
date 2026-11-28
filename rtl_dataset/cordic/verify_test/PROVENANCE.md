# Testbench provenance

Baseline: `official_adapted`. Patch version: `official-tb-restore-v2`.

Official files are preserved byte-for-byte under `originals/`; `manifest.json` records their hashes. No reference DUT RTL is included.

- Remove the include of DUT cordic.v; select the existing PIPELINE/ROTATE/RADIAN_16 configuration with compiler defines.
- Rename the testbench/DUT instance for diagnostics; preserve all nonblocking assignments, table entries, sampling positions and the original signed error comparison.
- Replace printing with zero-delay records and append finish/reporting after the original final clock sequence.
