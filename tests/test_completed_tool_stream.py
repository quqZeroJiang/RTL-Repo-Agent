import asyncio
from datetime import datetime
import json

import pytest
from openai.types.chat import ChatCompletionChunk

from zerorepo.rpg_gen.base.llm_client.errors import IncompleteLLMResponseError
from zerorepo.rtl_impl.debug_agent.completed_tool_stream import CompletedToolStream
from zerorepo.rtl_impl.debug_agent.model import CompletedToolOpenAIChatModel


def chunk(delta=None, finish=None, usage=None):
    return ChatCompletionChunk.model_validate({'id': 'r', 'object': 'chat.completion.chunk', 'created': 0,
        'model': 'mock', 'choices': [{'index': 0, 'delta': delta or {}, 'finish_reason': finish}], 'usage': usage})


class Stream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def __aiter__(self):
        for item in self.chunks:
            yield item


def call(arguments, *, index=0, name=None, id=None):
    return {'index': index, 'id': id, 'type': 'function', 'function': {'name': name, 'arguments': arguments}}


def test_large_streamed_patch_decoded_only_after_completion(monkeypatch):
    # Exercise AgentScope's real decoder, so a future SDK change cannot quietly
    # restore per-prefix repair of thousands of partial RTL argument strings.
    import agentscope.model._openai_model as sdk
    decoded = []
    def decode(raw):
        decoded.append(raw)
        return json.loads(raw)
    monkeypatch.setattr(sdk, '_json_loads_with_repair', decode)
    payload = {'patches': [{'new_text': 'assign y = a;\n' * 2000}]}
    raw = json.dumps(payload)
    chunks = [chunk({'content': 'Preparing patch'})]
    chunks += [chunk({'tool_calls': [call(raw[i:i+17], name='apply_patch' if i == 0 else None,
        id='c' if i == 0 else None)]}) for i in range(0, len(raw), 17)]
    chunks.append(chunk(finish='tool_calls'))
    source = Stream(chunks)
    async def collect():
        model = CompletedToolOpenAIChatModel(model_name='mock', api_key='test', stream=True)
        try:
            return [item async for item in model._parse_openai_stream_response(datetime.now(), source)]
        finally:
            await model.client.close()
    responses = asyncio.run(collect())
    assert source.closed and decoded == [raw]
    tools = [b for b in responses[-1].content if b['type'] == 'tool_use']
    assert tools[0]['id'] == 'c' and tools[0]['name'] == 'apply_patch' and tools[0]['input'] == payload
    assert any(b['type'] == 'text' and b['text'] == 'Preparing patch' for b in responses[-1].content)


def test_interleaved_tool_calls_keep_identity_and_arguments():
    source = Stream([chunk({'tool_calls': [call('{"a":', name='first', id='one'),
        call('{"b":', index=1, name='second', id='two')]}),
        chunk({'tool_calls': [call('1}'), call('2}', index=1)]}), chunk(finish='tool_calls')])
    async def collect():
        async with CompletedToolStream(source) as stream:
            return [c async for c in stream]
    received = asyncio.run(collect())
    assert not received[0].choices[0].delta.tool_calls
    calls = received[-1].choices[0].delta.tool_calls
    assert [(c.id, c.function.name, json.loads(c.function.arguments)) for c in calls] == [
        ('one', 'first', {'a': 1}), ('two', 'second', {'b': 2})]


@pytest.mark.parametrize('raw,finish', [('{"code":', None), ('{"code":', 'tool_calls'),
                                      ('["response"]', 'tool_calls'), ('{}', 'length')])
def test_incomplete_or_non_object_arguments_are_never_executed(raw, finish):
    source = Stream([chunk({'tool_calls': [call(raw, name='apply_patch', id='c')]}), chunk(finish=finish)])
    async def collect():
        async with CompletedToolStream(source) as stream:
            return [c async for c in stream]
    with pytest.raises(IncompleteLLMResponseError):
        asyncio.run(collect())
    assert source.closed


def test_verified_goal_stops_further_actions_without_a_model_verdict(monkeypatch):
    from types import SimpleNamespace
    from agentscope.agent import ReActAgent
    from agentscope.agent._react_agent_base import ReActAgentBase
    from zerorepo.rtl_impl.debug_agent.agents import SafeReActAgent
    calls, verified = [], [False]
    async def act(self, call):
        calls.append(call)
        verified[0] = True
        return None
    monkeypatch.setattr(ReActAgent, '_acting', act)
    agent = SimpleNamespace(name='syntax', verified_goal_reached=lambda: verified[0])
    # The method uses super(), so construct the concrete instance without
    # initializing any network client; these are its only required fields.
    concrete = object.__new__(SafeReActAgent)
    ReActAgentBase.__init__(concrete)
    concrete.name = agent.name
    concrete.verified_goal_reached = agent.verified_goal_reached
    async def run():
        first = await concrete._acting({'name': 'apply_patch'})
        second = await concrete._acting({'name': 'functional_probe'})
        return first, second
    first, second = asyncio.run(run())
    assert len(calls) == 1 and first.role == second.role == 'assistant'


def test_functional_mode_keeps_its_original_termination_policy(monkeypatch):
    from agentscope.agent import ReActAgent
    from agentscope.agent._react_agent_base import ReActAgentBase
    from zerorepo.rtl_impl.debug_agent.agents import SafeReActAgent
    calls = []
    async def act(self, call):
        calls.append(call)
        return None
    monkeypatch.setattr(ReActAgent, '_acting', act)
    concrete = object.__new__(SafeReActAgent)
    ReActAgentBase.__init__(concrete)
    concrete.name = 'functional'
    concrete.verified_goal_reached = lambda: False
    assert asyncio.run(concrete._acting({'name': 'apply_patch'})) is None
    assert len(calls) == 1
