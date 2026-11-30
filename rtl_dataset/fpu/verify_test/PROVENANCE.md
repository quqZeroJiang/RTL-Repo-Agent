# Testbench provenance

Baseline: `official_adapted`. Patch version: `official-tb-restore-v2`.

Official files are preserved byte-for-byte under `originals/`; `manifest.json` records their hashes. No reference DUT RTL is included.

- Rename the testbench/DUT instance; retain the original 1ps timescale, all delays, input assignments and 50 comparisons.
- Replace result printing with zero-delay records; do not wait for ready. Replace the final finish with a checked summary.
