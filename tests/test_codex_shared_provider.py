from __future__ import annotations

import json
from pathlib import Path
import shutil
import tomllib

import pytest

from zerorepo.rtl_impl.codex_debug.history import tree_manifest
from zerorepo.rtl_impl.codex_debug.provider import API_KEY_ENV, model_catalog, provider_config
from zerorepo.rtl_impl.codex_debug.runner import CodexDebugRunner
from zerorepo.rtl_impl.debug_agent.config import OpenAIConfig
from zerorepo.rtl_impl.debug_agent.debug_runner import RtlDebugConfig
from test_codex_debug_mcp import run_descriptor, FakeReviewer, _write_parent_verifier
from test_codex_debug_resume import create_saved_history


def shared_config(**kwargs):
    return OpenAIConfig(**{
        "model": "deepseek-flash", "base_url": "https://api.deepseek.com",
        "api_key": "test-only-deepseek-key", "reasoning_effort": "high", **kwargs,
    })


def test_managed_profile_is_private_and_contains_no_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "missing-global-home"))
    runner = CodexDebugRunner(llm_config=shared_config())
    private = tmp_path / "private"
    private.mkdir()
    home = runner._prepare_private_codex_home(private)
    settings = tomllib.loads((home / "config.toml").read_text())
    assert settings["model"] == "deepseek-flash"
    assert settings["model_reasoning_effort"] == "high"
    provider = settings["model_providers"][settings["model_provider"]]
    assert provider["base_url"] == "https://api.deepseek.com"
    assert provider["wire_api"] == "responses"
    assert provider["env_key"] == API_KEY_ENV
    assert "test-only-deepseek-key" not in "".join(p.read_text() for p in home.iterdir())
    assert not (tmp_path / "missing-global-home").exists()
    assert tomllib.loads((home / "zerorepo-llm.config.toml").read_text()) == settings
    metadata = json.loads(Path(settings["model_catalog_json"]).read_text())["models"][0]
    assert metadata["slug"] == "deepseek-flash"
    assert metadata["apply_patch_tool_type"] == "freeform"
    assert metadata["prefer_websockets"] is False


def test_shared_credentials_only_enter_child_environment(run_descriptor, monkeypatch):
    from zerorepo.rtl_impl.codex_debug.session import CodexDebugSession
    verifier = run_descriptor.private_root.parent / "verify.py"
    _write_parent_verifier(verifier)
    descriptor = run_descriptor.model_copy(update={"verify_script": verifier})
    runner = CodexDebugRunner(llm_config=shared_config(), timeout=10)
    def process(command, **kwargs):
        assert kwargs["process_env"][API_KEY_ENV] == "test-only-deepseek-key"
        assert "test-only-deepseek-key" not in " ".join(command)
        assert "zerorepo-llm" in command
        session = CodexDebugSession(descriptor, reviewer=FakeReviewer(descriptor.debug_workdir))
        session.close()
        return 1, False, '{"type":"thread.started","thread_id":"shared-session"}\n', ""
    monkeypatch.setattr(runner, "_run_process", process)
    runner.run(descriptor)
    resume = runner.build_resume_command(descriptor, descriptor.private_root / "run_descriptor.json",
                                        descriptor.private_root / "last.txt", "shared-session", "continue")
    assert "--profile" not in resume
    assert "test-only-deepseek-key" not in " ".join(resume)


def test_provider_change_archives_history_but_preserves_current_rtl(run_descriptor, tmp_path):
    history = create_saved_history(run_descriptor)
    home = run_descriptor.private_root / "codex_home"
    (home / "provider_binding.json").write_text('{"fingerprint":"old-proxy"}')
    generated = tmp_path / "generated"
    shutil.copytree(run_descriptor.private_root / "accepted_baseline/merged", generated)
    manifest = tree_manifest(generated)
    runner = CodexDebugRunner(llm_config=shared_config())
    _, _, base, profile = runner.profile_layers()
    binding = runner._provider_binding(runner._merge_config(base, profile))
    assert history.select({"source": "unchanged"}, generated, provider_binding=binding) is None
    archive = next(history.archive_root.iterdir())
    assert "model/provider changed" in json.loads((archive / "archive.json").read_text())["reason"]
    assert tree_manifest(generated) == manifest
    assert (archive / "private/codex_home/sessions/rollout-same-session.jsonl").exists()


def test_same_provider_resumes_history(run_descriptor, tmp_path):
    history = create_saved_history(run_descriptor)
    runner = CodexDebugRunner(llm_config=shared_config())
    home = runner._prepare_private_codex_home(run_descriptor.private_root)
    binding = json.loads((home / "provider_binding.json").read_text())
    generated = tmp_path / "generated"
    shutil.copytree(run_descriptor.private_root / "accepted_baseline/merged", generated)
    assert history.select({"source": "unchanged"}, generated, provider_binding=binding)["runtime"]["session_id"] == "same-session"


def test_missing_shared_credentials_do_not_change_private_history(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    runner = CodexDebugRunner(llm_config=shared_config(api_key=None))
    private = tmp_path / "private"
    private.mkdir()
    (private / "keep").write_text("history")
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        runner._prepare_private_codex_home(private)
    assert list(private.iterdir()) == [private / "keep"]


def test_shared_provider_override_and_config_environment(monkeypatch):
    runner = CodexDebugRunner(llm_config=shared_config(), model="deepseek-v4-pro")
    _, _, _, profile = runner.profile_layers()
    assert model_catalog(profile)["models"][0]["slug"] == "deepseek-v4-pro"
    monkeypatch.setenv("ZEROREPO_CODEX_USE_LLM_CONFIG", "false")
    config = RtlDebugConfig.from_mapping({"codex_use_llm_config": True})
    assert config.codex_use_llm_config is False


@pytest.mark.parametrize("url", ["https://user:secret@api.deepseek.com", "https://api.deepseek.com?api_key=secret"])
def test_shared_endpoint_rejects_embedded_credentials(url):
    with pytest.raises(ValueError, match="embedded credentials"):
        provider_config(shared_config(base_url=url))
