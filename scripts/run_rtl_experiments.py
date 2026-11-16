#!/usr/bin/env python3
"""Run, monitor and retry RTL experiments; use --help for examples/options."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from zerorepo.experiments.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
