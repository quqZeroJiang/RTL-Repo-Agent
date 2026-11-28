#!/usr/bin/env python3
"""Launch a hash-checked frozen runtime with the batch's original nonsecret config."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--batch', type=Path, required=True)
    parser.add_argument('--credentials-config', type=Path)
    args, rest = parser.parse_known_args()
    root, batch = args.runtime.resolve(), args.batch.resolve()
    manifest = json.loads((root / 'manifest.json').read_text())
    for entry in manifest['files']:
        path = root / entry['path']
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != entry['sha256']:
            raise ValueError(f'Frozen runtime file changed: {entry["path"]}')
    batch_manifest = json.loads((batch / 'manifest.json').read_text())
    from zerorepo.experiments.config import load_config
    from zerorepo.experiments.common import protect_config
    current = load_config(args.credentials_config or Path(batch_manifest['config_source']))
    _, secrets = protect_config(current)
    env = {**os.environ, **secrets, 'PYTHONPATH': str(root)}
    # Public configuration is the frozen batch file. Only credentials are read
    # from today's YAML, never printed or saved in the runtime snapshot.
    command = [sys.executable, str(root / 'scripts/run_rtl_experiments.py'), 'resume',
               '--batch', str(batch), '--config', batch_manifest['config'], *rest]
    os.execve(sys.executable, command, env)


if __name__ == '__main__':
    main()
