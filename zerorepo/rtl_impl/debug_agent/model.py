from __future__ import annotations

import json
import time
from uuid import uuid4
from contextvars import ContextVar
import logging
from typing import Any

from agentscope.formatter import OpenAIChatFormatter
from agentscope.formatter._truncated_formatter_base import TruncatedFormatterBase
from agentscope.message import (
    Msg,
    TextBlock,
    ThinkingBlock,
    ImageBlock,
    AudioBlock,
    ToolUseBlock,
    ToolResultBlock,
)
from agentscope.model import ChatModelBase, OpenAIChatModel

from .config import OpenAIConfig
from .completed_tool_stream import CompletedToolStream


class CompletedToolOpenAIChatModel(OpenAIChatModel):
    async def _parse_openai_stream_response(self, start_datetime, response, structured_model=None):
        stream = response if structured_model else CompletedToolStream(response)
        async for item in super()._parse_openai_stream_response(start_datetime, stream, structured_model):
            yield item


def _tool_result_text(formatter: TruncatedFormatterBase, output: Any) -> str:
    converted = formatter.convert_tool_result_to_string(output)  # type: ignore[arg-type]
    if isinstance(converted, tuple):
        return str(converted[0])
    return str(converted)


class Llama4ChatFormatter(TruncatedFormatterBase):
    """Formatter for Llama-4 models that converts tool results to user messages.
    
    Llama-4 (via OpenAI-compatible APIs) does not support the "tool" role.
    This formatter converts tool_result blocks into user messages with formatted
    content instead of using the "tool" role.
    """

    support_tools_api: bool = True
    support_multiagent: bool = True
    support_vision: bool = True

    supported_blocks: list[type] = [
        TextBlock,
        ImageBlock,
        AudioBlock,
        ToolUseBlock,
        ToolResultBlock,
    ]

    async def _format(
        self,
        msgs: list[Msg],
    ) -> list[dict[str, Any]]:
        """Format message objects into Llama-4 compatible format.
        
        Tool results are converted to user messages instead of using "tool" role.
        """
        self.assert_list_of_msgs(msgs)

        messages: list[dict] = []
        for msg in msgs:
            content_blocks = []
            tool_calls = []
            tool_results = []

            for block in msg.get_content_blocks():
                typ = block.get("type")
                if typ == "text":
                    content_blocks.append({**block})

                elif typ == "tool_use":
                    tool_calls.append(
                        {
                            "id": block.get("id"),
                            "type": "function",
                            "function": {
                                "name": block.get("name"),
                                "arguments": json.dumps(
                                    block.get("input", {}),
                                    ensure_ascii=False,
                                ),
                            },
                        },
                    )

                elif typ == "tool_result":
                    tool_output = _tool_result_text(self, block.get("output"))
                    # Collect tool results to convert to user message format
                    tool_name = block.get("name", "tool")
                    tool_id = block.get("id", "")
                    tool_results.append({
                        "name": tool_name,
                        "id": tool_id,
                        "output": tool_output,
                    })

                elif typ == "image":
                    source_type = block["source"]["type"]
                    if source_type == "url":
                        url = block["source"]["url"]
                    elif source_type == "base64":
                        data = block["source"]["data"]
                        media_type = block["source"]["media_type"]
                        url = f"data:{media_type};base64,{data}"
                    else:
                        raise ValueError(
                            f"Unsupported image source type: {source_type}",
                        )

                    content_blocks.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": url},
                        },
                    )

                elif typ == "audio":
                    # Llama-4 may not support audio; skip or handle gracefully
                    pass

            # Build the message
            msg_dict = {
                "role": msg.role,
                "name": msg.name,
                "content": content_blocks or None,
            }

            if tool_calls:
                msg_dict["tool_calls"] = tool_calls

            # Add regular message if it has content or tool_calls
            if msg_dict["content"] or msg_dict.get("tool_calls"):
                messages.append(msg_dict)

            # Convert tool results to user messages (Llama-4 compatible format)
            for tr in tool_results:
                tool_result_text = (
                    f"[Tool Result: {tr['name']}]\n"
                    f"{tr['output']}"
                )
                messages.append({
                    "role": "user",
                    "content": [{"type": "text", "text": tool_result_text}],
                })

        return messages


class DeepSeekReasoningChatFormatter(TruncatedFormatterBase):
    """DeepSeek formatter that preserves thinking blocks as reasoning_content."""

    support_tools_api: bool = True
    support_multiagent: bool = False
    support_vision: bool = False

    supported_blocks: list[type] = [
        TextBlock,
        ThinkingBlock,
        ToolUseBlock,
        ToolResultBlock,
    ]

    async def _format(
        self,
        msgs: list[Msg],
    ) -> list[dict[str, Any]]:
        """Format message objects into DeepSeek API format.

        AgentScope 1.0.7's built-in DeepSeek formatter skips ThinkingBlock, but
        DeepSeek thinking mode requires previous assistant reasoning_content to
        be passed back in follow-up requests.
        """
        self.assert_list_of_msgs(msgs)

        messages: list[dict] = []
        for msg in msgs:
            content_blocks: list[dict[str, Any]] = []
            thinking_blocks: list[str] = []
            tool_calls = []

            for block in msg.get_content_blocks():
                typ = block.get("type")
                if typ == "text":
                    content_blocks.append({**block})

                elif typ == "thinking":
                    thinking = block.get("thinking", "")
                    if thinking:
                        thinking_blocks.append(str(thinking))

                elif typ == "tool_use":
                    tool_calls.append(
                        {
                            "id": block.get("id"),
                            "type": "function",
                            "function": {
                                "name": block.get("name"),
                                "arguments": json.dumps(
                                    block.get("input", {}),
                                    ensure_ascii=False,
                                ),
                            },
                        },
                    )

                elif typ == "tool_result":
                    tool_output = _tool_result_text(self, block.get("output"))
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": block.get("id"),
                            "content": tool_output,
                            "name": block.get("name"),
                        },
                    )

            content_msg = "\n".join(
                content.get("text", "") for content in content_blocks
            )
            msg_deepseek: dict[str, Any] = {
                "role": msg.role,
                "content": content_msg or None,
            }

            if thinking_blocks and msg.role == "assistant":
                msg_deepseek["reasoning_content"] = "\n".join(thinking_blocks)

            if tool_calls:
                msg_deepseek["tool_calls"] = tool_calls

            if (
                msg_deepseek["content"]
                or msg_deepseek.get("tool_calls")
                or msg_deepseek.get("reasoning_content")
            ):
                messages.append(msg_deepseek)

        return messages


class UsageTrackingModel(ChatModelBase):
    def __init__(self, base_model: ChatModelBase) -> None:
        self._base_model = base_model
        super().__init__(
            model_name=base_model.model_name,
            stream=base_model.stream,
        )
        self._input_tokens = 0
        self._output_tokens = 0
        self.request_recorder = None
        self._transport_context = ContextVar("rtl_model_transport_events", default=None)
        self._transport_observed = False

    @property
    def model_name(self) -> str:  # type: ignore[override]
        return self._base_model.model_name if hasattr(self, "_base_model") else self.__dict__.get("model_name", "")

    @model_name.setter
    def model_name(self, value: str) -> None:  # type: ignore[override]
        self.__dict__["model_name"] = value
        if hasattr(self, "_base_model"):
            self._base_model.model_name = value

    @property
    def stream(self) -> bool:  # type: ignore[override]
        return self._base_model.stream if hasattr(self, "_base_model") else bool(self.__dict__.get("stream", False))

    @stream.setter
    def stream(self, value: bool) -> None:
        self.__dict__["stream"] = value
        if hasattr(self, "_base_model"):
            self._base_model.stream = value

    @property
    def total_input_tokens(self) -> int:
        return self._input_tokens

    @property
    def total_output_tokens(self) -> int:
        return self._output_tokens

    def reset_usage(self) -> None:
        self._input_tokens = 0
        self._output_tokens = 0

    def _accumulate_usage(self, usage: Any) -> None:
        if usage is None:
            return
        self._input_tokens += int(getattr(usage, "input_tokens", 0) or 0)
        self._output_tokens += int(getattr(usage, "output_tokens", 0) or 0)

    def observe_transport_requests(self):
        """Observe SDK retries without changing their policy or request content."""
        if self._transport_observed:
            return
        client = getattr(getattr(self._base_model, "client", None), "_client", None)
        hooks = getattr(client, "event_hooks", None)
        if not isinstance(hooks, dict):
            return
        async def request_hook(request):
            events = self._transport_context.get()
            if events is not None:
                request.extensions["rtl_usage_event"] = len(events)
                events.append({"started": time.monotonic()})
        async def response_hook(response):
            events = self._transport_context.get()
            index = response.request.extensions.get("rtl_usage_event")
            if events is not None and isinstance(index, int) and index < len(events):
                events[index].update(http_status=response.status_code,
                    response_seconds=time.monotonic() - events[index]["started"])
        hooks.setdefault("request", []).append(request_hook)
        hooks.setdefault("response", []).append(response_hook)
        self._transport_observed = True

    async def __call__(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        started = time.monotonic()
        request_id = uuid4().hex
        last, error = None, None
        transport_events = []
        def finish():
            usage = getattr(last, "usage", None)
            self._accumulate_usage(usage)
            if self.request_recorder is None:
                return
            def get(obj, key):
                return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
            normalized = None
            if usage is not None:
                metadata = get(usage, "metadata")
                cached = get(get(metadata, "prompt_tokens_details"), "cached_tokens")
                reasoning = get(get(metadata, "completion_tokens_details"), "reasoning_tokens")
                normalized = {"input_tokens": get(usage, "input_tokens"), "output_tokens": get(usage, "output_tokens"),
                    "cache_read_input_tokens": cached if cached is not None else get(metadata, "prompt_cache_hit_tokens"),
                    "reasoning_tokens": reasoning if reasoning is not None else get(metadata, "reasoning_tokens")}
            messages = kwargs.get("messages", args[0] if args else [])
            serialize = lambda v: json.dumps(v, ensure_ascii=False, default=str, separators=(",", ":"))
            base = {"request_id": request_id,
                "input_chars": len(serialize(messages)) + len(serialize(kwargs.get("tools", []))),
                "usage_scope": "http_attempt" if self._transport_observed else "agentscope_model_call",
                "sdk_transport_retries_observed": self._transport_observed}
            attempts = transport_events if self._transport_observed else [{}]
            if not attempts:
                attempts = [{}]  # Local rejection consumed no HTTP attempt.
            try:
                for i, event in enumerate(attempts):
                    final = i == len(attempts) - 1
                    self.request_recorder({**base,
                        "transport_attempt": i + 1 if transport_events or not self._transport_observed else 0,
                        "status": ("failed" if error else "completed") if final else "retrying",
                        "usage": normalized if final else None,
                        "http_status": event.get("http_status"),
                        "output_chars": len(serialize(getattr(last, "content", []))) if final and last else 0,
                        "elapsed_seconds": (time.monotonic() - event.get("started", started) if final else event.get("response_seconds", 0)),
                        "error_type": type(error).__name__ if final and error else None})
            except Exception:
                logging.getLogger(__name__).exception("Model usage recording failed; generated response is preserved")
        token = self._transport_context.set(transport_events)
        try:
            res = await self._base_model(*args, **kwargs)
        except BaseException as exc:
            error = exc
            finish()
            raise
        finally:
            self._transport_context.reset(token)
        if self._base_model.stream:
            async def _gen():
                nonlocal last, error
                usage_seen = None
                token = self._transport_context.set(transport_events)
                try:
                    async for chunk in res:
                        # Streaming snapshots are cumulative. Record the last
                        # usage-bearing response exactly once per model call.
                        if getattr(chunk, "usage", None):
                            usage_seen = chunk.usage
                        last = chunk
                        yield chunk
                    if last is not None and usage_seen is not None:
                        last.usage = usage_seen
                except BaseException as exc:
                    error = exc
                    raise
                finally:
                    self._transport_context.reset(token)
                    finish()
            return _gen()
        last = res
        finish()
        return res

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base_model, name)


def get_model_usage(model: Any) -> tuple[int, int]:
    input_tokens = getattr(model, "total_input_tokens", None)
    output_tokens = getattr(model, "total_output_tokens", None)
    if input_tokens is None or output_tokens is None:
        return 0, 0
    return int(input_tokens), int(output_tokens)


def _is_llama_model(model_name: str) -> bool:
    """Check if the model name indicates a Llama model."""
    name_lower = model_name.lower()
    return any(k in name_lower for k in ["llama", "meta-llama"])


def _is_deepseek_model(model_name: str | None = None, base_url: str | None = None) -> bool:
    """Check if the model/backend should use DeepSeek message formatting."""
    haystack = " ".join(part.lower() for part in [model_name or "", base_url or ""])
    return "deepseek" in haystack


def make_openai_model(cfg: OpenAIConfig) -> ChatModelBase:
    client_args: dict[str, Any] = {}
    if cfg.base_url:
        client_args["base_url"] = cfg.base_url

    base_model = CompletedToolOpenAIChatModel(
        model_name=cfg.model,
        api_key=cfg.api_key,
        stream=cfg.stream,
        reasoning_effort=cfg.reasoning_effort,  # type: ignore[arg-type]
        organization=cfg.organization,
        client_args=client_args or None,
        generate_kwargs=cfg.generate_kwargs or None,
    )
    return UsageTrackingModel(base_model)


def make_formatter(
    model_name: str | None = None,
    base_url: str | None = None,
) -> OpenAIChatFormatter | DeepSeekReasoningChatFormatter | Llama4ChatFormatter:
    """Create a message formatter appropriate for the model.
    
    Args:
        model_name: The model name to determine formatter type.
        base_url: Optional backend URL used to detect OpenAI-compatible
                  providers such as DeepSeek.
    
    Returns:
        A formatter compatible with the specified model.
    """
    if _is_deepseek_model(model_name, base_url):
        return DeepSeekReasoningChatFormatter()
    if model_name and _is_llama_model(model_name):
        return Llama4ChatFormatter()
    return OpenAIChatFormatter()
