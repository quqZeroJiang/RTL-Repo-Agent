"""Run-scoped Responses provider using the pipeline's resolved LLM settings."""
from __future__ import annotations

import os
from urllib.parse import urlsplit

from zerorepo.rtl_impl.debug_agent.config import OpenAIConfig


PROFILE = "zerorepo-llm"
API_KEY_ENV = "ZEROREPO_CODEX_LLM_API_KEY"


def provider_config(config: OpenAIConfig, model: str = "") -> dict:
    """Only serialize public connection settings; credentials go through env."""
    selected_model = model or config.model
    if not selected_model:
        raise ValueError("Codex shared LLM configuration requires a model")
    base_url = (config.base_url or "https://api.openai.com/v1").rstrip("/")
    parts = urlsplit(base_url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Codex shared LLM base_url must be an HTTP URL without embedded credentials or query")
    result = {
        "model": selected_model,
        "model_provider": "zerorepo_llm",
        "forced_login_method": "api",
        "web_search": "disabled",
        "model_providers": {"zerorepo_llm": {
            "name": "ZeroRepo shared LLM",
            "base_url": base_url,
            "env_key": API_KEY_ENV,
            "wire_api": "responses",
            "requires_openai_auth": False,
        }},
    }
    if config.reasoning_effort:
        result["model_reasoning_effort"] = config.reasoning_effort
    if parts.hostname == "api.deepseek.com":
        if selected_model not in {"deepseek-flash", "deepseek-v4-pro"}:
            raise ValueError("DeepSeek Codex integration supports deepseek-flash or deepseek-v4-pro")
        result.setdefault("model_reasoning_effort", "high")
        result["model_reasoning_summary"] = "none"
    return result


def provider_environment(config: OpenAIConfig) -> dict[str, str]:
    host = urlsplit(config.base_url or "https://api.openai.com/v1").hostname
    fallback = "DEEPSEEK_API_KEY" if host == "api.deepseek.com" else "OPENAI_API_KEY"
    key = config.api_key or os.environ.get(fallback)
    if not key:
        raise ValueError(f"Codex shared LLM requires llm.api_key or {fallback}")
    return {API_KEY_ENV: key}


def model_catalog(config: dict) -> dict | None:
    """DeepSeek metadata per its official Codex integration, with RTL instructions.

    https://api-docs.deepseek.com/quick_start/agent_integrations/codex/
    Keep this local: do not download or execute a provider's setup script.
    """
    provider = config["model_providers"][config["model_provider"]]
    if urlsplit(provider["base_url"]).hostname != "api.deepseek.com":
        return None
    model = config["model"]
    instructions = (
        "You are Codex, a coding agent using a DeepSeek model. Inspect the task's "
        "specification and repository, investigate failures with available tools, "
        "and implement and verify repairs. Preserve unrelated changes. Follow the "
        "task's edit scope and validation workflow. Continue until the task is "
        "complete or report the concrete blocker. Never claim checks passed "
        "without tool evidence. Use apply_patch for edits and communicate concisely."
    )
    return {"models": [{
        "slug": model,
        "display_name": model,
        "description": "DeepSeek RTL debugging via the native Responses API",
        "prefer_websockets": False,
        "support_verbosity": True,
        "default_verbosity": "low",
        "apply_patch_tool_type": "freeform",
        "web_search_tool_type": "text",
        "input_modalities": ["text", "image"] if model == "deepseek-flash" else ["text"],
        "supports_image_detail_original": model == "deepseek-flash",
        "truncation_policy": {"mode": "tokens", "limit": 10000},
        "supports_parallel_tool_calls": True,
        "experimental_supported_tools": [],
        "tool_mode": None,
        "multi_agent_version": "v2",
        "use_responses_lite": False,
        "include_skills_usage_instructions": False,
        "auto_review_model_override": None,
        "context_window": 1048576,
        "max_context_window": 1048576,
        "effective_context_window_percent": 95,
        "auto_compact_token_limit": None,
        "comp_hash": "3000",
        "reasoning_summary_format": "experimental",
        "default_reasoning_summary": "none",
        "default_reasoning_level": "high",
        "supported_reasoning_levels": [
            {"effort": effort, "description": f"{effort} reasoning effort"}
            for effort in ("low", "high", "max")
        ],
        "shell_type": "shell_command",
        "visibility": "list",
        "minimal_client_version": "0.144.0",
        "supported_in_api": True,
        "availability_nux": None,
        "upgrade": None,
        "priority": 1,
        "model_messages": {"instructions_template": instructions},
    }]}
