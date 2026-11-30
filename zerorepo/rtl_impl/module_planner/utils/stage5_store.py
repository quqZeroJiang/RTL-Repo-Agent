"""Immutable checkpoint bundles with separate candidate and active markers."""
from __future__ import annotations
from zerorepo.rtl_impl.compact_artifacts import read_artifact

from zerorepo.rtl_impl.artifact_layout import ArtifactLayout, artifact_dir

import json
from pathlib import Path

from .artifact_store import atomic_write_json, atomic_write_text
from .local_repair import fingerprint


class Stage5Store:
    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve()

    def candidate_file(self, module, key):
        return artifact_dir(self.workspace, ".stage5_candidates") / module / key / "checkpoint.json"

    def bundle(self, checkpoint, fragments, contracts):
        checkpoint = {key: value for key, value in checkpoint.items() if key != "bundle_path"}
        module = checkpoint["module"]
        if not module or Path(module).name != module or module in {".", ".."}:
            raise ValueError("Invalid checkpoint module")
        identity = fingerprint({"checkpoint": checkpoint, "fragments": fragments, "contracts": contracts})
        directory = artifact_dir(self.workspace, ".stage5_generations") / module / identity / "fragments"
        if not directory.resolve().is_relative_to(self.workspace):
            raise ValueError("Generation storage escapes case directory")
        marker = directory / f"{module}_checkpoint.json"
        if not marker.exists():
            atomic_write_text(directory / f"{module}_fragments.v", fragments)
            from zerorepo.rtl_impl.compact_artifacts import write_artifact
            write_artifact(directory / f"{module}_contracts.json", contracts)
            write_artifact(marker, checkpoint)
        self.validate({**checkpoint, "bundle_path": str(directory.relative_to(self.workspace))})
        return {**checkpoint, "bundle_path": str(directory.relative_to(self.workspace))}

    def validate(self, checkpoint):
        directory = (self.workspace / checkpoint["bundle_path"]).resolve()
        if not directory.is_relative_to(artifact_dir(self.workspace, ".stage5_generations")):
            raise ValueError("Checkpoint bundle is outside generation storage")
        module = checkpoint["module"]
        if not module or Path(module).name != module or module in {".", ".."}:
            raise ValueError("Invalid checkpoint module")
        for suffix in ("checkpoint.json", "fragments.v", "contracts.json"):
            if not (directory / f"{module}_{suffix}").resolve().is_relative_to(directory):
                raise ValueError("Checkpoint member escapes immutable bundle")
        saved = read_artifact(directory / f"{module}_checkpoint.json")
        if saved != {k: v for k, v in checkpoint.items() if k != "bundle_path"}:
            raise ValueError("Checkpoint marker does not match immutable bundle")
        fragments = (directory / f"{module}_fragments.v").read_text()
        contracts = read_artifact(directory / f"{module}_contracts.json")
        if fingerprint(fragments) != checkpoint["fragment_fingerprint"] or fingerprint(contracts) != checkpoint["contracts_fingerprint"]:
            raise ValueError("Checkpoint bundle content checksum mismatch")
        return fragments, contracts

    def restore_aliases(self, checkpoint):
        fragments, contracts = self.validate(checkpoint)
        directory = artifact_dir(self.workspace, "fragments")
        module = checkpoint["module"]
        for path, value in [(directory / f"{module}_fragments.v", fragments)]:
            if not path.parent.resolve().is_relative_to(self.workspace):
                raise ValueError("Fragment alias directory escapes case")
            if path.is_symlink() or not path.exists() or path.read_text() != value:
                atomic_write_text(path, value)
        path = ArtifactLayout(self.workspace).stage5_contracts(module)
        from zerorepo.rtl_impl.compact_artifacts import write_artifact
        if not path.parent.resolve().is_relative_to(self.workspace):
            raise ValueError("Contract alias directory escapes case")
        try:
            unchanged = not path.is_symlink() and read_artifact(path) == contracts
        except (OSError, ValueError):
            unchanged = False  # Restore disposable aliases only from the validated bundle.
        if not unchanged:
            write_artifact(path, contracts)

    def write_marker(self, path, checkpoint, *, writer=None):
        from zerorepo.rtl_impl.compact_artifacts import checksum, storage_enabled
        self.validate(checkpoint)
        value = checkpoint
        if storage_enabled(path):
            value = {"schema_version": "stage5_checkpoint_ref_v1", "module": checkpoint["module"],
                     "bundle_path": checkpoint["bundle_path"], "logical_checksum": checksum(checkpoint)}
        (writer or atomic_write_json)(path, value)
