# Testbench provenance

Baseline: `mips16_external_adapter`. Patch version: `official-tb-restore-v2`.

Official files are preserved byte-for-byte under `originals/`; `manifest.json` records their hashes. No reference DUT RTL is included.

- Exception: retain the existing external-PC-cycle and corresponding software-result checks, not the original hierarchical state-printing bench.
- Keep both original instruction images; retain the existing checking derivatives. No new extended programs are enabled.
