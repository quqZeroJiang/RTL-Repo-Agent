"""Delay tool argument decoding until a complete streamed turn is available."""
from __future__ import annotations

import json

from zerorepo.rpg_gen.base.llm_client.errors import IncompleteLLMResponseError


class CompletedToolStream:
    """Preserve text/usage streaming without repeatedly repairing partial JSON.

    AgentScope decodes every accumulated argument prefix on every chunk. Large
    RTL patches make that expensive and can produce invented partial arguments.
    Only completed, object-valued arguments reach its tool decoder here.
    """

    def __init__(self, response):
        self.response = response
        self.stream = None
        self.pending = {}

    async def __aenter__(self):
        self.stream = await self.response.__aenter__()
        return self

    async def __aexit__(self, *args):
        return await self.response.__aexit__(*args)

    async def __aiter__(self):
        async for chunk in self.stream:
            if not chunk.choices:
                yield chunk
                continue
            choice = chunk.choices[0]
            for call in choice.delta.tool_calls or []:
                entry = self.pending.setdefault(call.index, {"call": call, "function": None, "parts": []})
                if call.id:
                    entry['call'] = call
                function = call.function
                if function is not None:
                    if function.name or entry['function'] is None:
                        entry['function'] = function
                    if function.arguments:
                        entry['parts'].append(function.arguments)
            completed = []
            if choice.finish_reason is not None and self.pending:
                if choice.finish_reason not in {'stop', 'tool_calls', 'function_call'}:
                    raise IncompleteLLMResponseError(f"Tool arguments ended with {choice.finish_reason}")
                for entry in self.pending.values():
                    raw = ''.join(entry['parts']) or '{}'
                    try:
                        parsed = json.loads(raw)
                    except ValueError as exc:
                        raise IncompleteLLMResponseError('Completed tool arguments are invalid JSON') from exc
                    function = entry['function']
                    if not isinstance(parsed, dict) or function is None or not function.name:
                        raise IncompleteLLMResponseError('Tool arguments must be a JSON object with an explicit tool name')
                    completed.append(entry['call'].model_copy(update={
                        'function': function.model_copy(update={'arguments': raw})}))
                self.pending.clear()
            delta = choice.delta.model_copy(update={'tool_calls': completed or None})
            yield chunk.model_copy(update={'choices': [choice.model_copy(update={'delta': delta}), *chunk.choices[1:]]})
        if self.pending:
            raise IncompleteLLMResponseError('Tool argument stream ended without a completion marker')
