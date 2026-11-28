# Testbench provenance

Baseline: `official_adapted`. Patch version: `official-tb-restore-v2`.

Official files are preserved byte-for-byte under `originals/`; `manifest.json` records their hashes. No reference DUT RTL is included.

- Fix missing parentheses, malformed replication, and duplicate task argument declarations.
- Replace the two conflicting Wishbone ACK drivers with an address-selected ACK mux; leave all 61 bus accesses unchanged.
- Retain resolved open-drain nets, pullups, force/release stretch, 600ns path delays and the four-byte slave array.
- Record the original five functional comparisons without advancing simulation time.
- Mirror the six existing slave specify checks procedurally because Icarus ignores timing checks. Preserve original event order, including the STA-to-STO order of the rule commented as tbuf.
