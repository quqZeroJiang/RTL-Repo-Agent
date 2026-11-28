# Vendored RealBench inputs

This directory contains the locally used RealBench specifications, diagrams,
reference RTL, testbenches, stimuli, headers and Makefiles for 60 module tasks
and system verification. The upstream MIT license is retained in LICENSE.
SOURCE_MANIFEST.json records the source checkout commit and the original SHA-256
of every copied file. Local modifications present in that checkout are captured
by those hashes; the commit alone does not identify their contents.

Only the verifier paths listed in adapted_verifiers are adapted: dataset and
Verilator defaults use zerorepo.config.paths. Comparison logic is unchanged.

Model samples, experimental solutions, measured reports, simulation output,
coverage, caches, compiled programs and nested Git metadata are excluded.
Original encrypted documents are retained alongside the local decrypted inputs.
The upstream conda_env.yml describes its standalone tools (Python 3.10); use
requirements-rtl.txt and Python 3.11+ for the ZeroRepo application.

Do not expose reference RTL to generation agents. The experiment launcher
separates public specifications and private oracle resources at runtime.
