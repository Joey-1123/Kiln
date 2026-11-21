"""Tests for engine.engine — engine loop and dispatch."""


import pytest

from kiln.engine.engine import Engine
from kiln.engine.messages import (
    GenerateError,
    GenerateRequest,
    HealthCheck,
    HealthResponse,
    QueueTransport,
)


@pytest.fixture
def transports():
    """Create a gateway→engine and engine→gateway transport pair."""
    gw_to_eng = QueueTransport(maxsize=8)
    eng_to_gw = QueueTransport(maxsize=8)
    return gw_to_eng, eng_to_gw


@pytest.fixture
def engine(transports):
    gw_to_eng, eng_to_gw = transports
    return Engine(gateway_transport=gw_to_eng, engine_transport=eng_to_gw)


class TestEngineHealthCheck:
    @pytest.mark.asyncio
    async def test_health_check_response(self, engine: Engine, transports):
        """Engine should respond to HealthCheck with HealthResponse."""
        gw_to_eng, eng_to_gw = transports
        req = HealthCheck(request_id="h1")
        await gw_to_eng.put(req)
        # Stop after one message
        engine._running = True
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        resp = await eng_to_gw.get()
        assert isinstance(resp, HealthResponse)
        assert resp.request_id == "h1"
        assert resp.status == "ok"
        assert resp.model_loaded is False


class TestEngineGenerateNoModel:
    @pytest.mark.asyncio
    async def test_generate_without_model_returns_error(self, engine: Engine, transports):
        """Should return error when no model is loaded."""
        gw_to_eng, eng_to_gw = transports
        req = GenerateRequest(request_id="g1", model="test")
        await gw_to_eng.put(req)
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        resp = await eng_to_gw.get()
        assert isinstance(resp, GenerateError)
        assert resp.error_code == "model_not_loaded"


class TestEngineMessagesToPrompt:
    def test_basic_prompt(self):
        """Should convert messages to a prompt string."""
        from kiln.engine.messages import ChatMessage

        req = GenerateRequest(
            messages=(
                ChatMessage(role="system", content="You are helpful."),
                ChatMessage(role="user", content="Hello!"),
            ),
        )
        prompt = Engine._messages_to_prompt(req)
        assert "<|system|>" in prompt
        assert "You are helpful." in prompt
        assert "<|user|>" in prompt
        assert "Hello!" in prompt
        assert prompt.endswith("<|assistant|>\n")

    def test_assistant_message(self):
        """Should include assistant messages."""
        from kiln.engine.messages import ChatMessage

        req = GenerateRequest(
            messages=(
                ChatMessage(role="user", content="Hi"),
                ChatMessage(role="assistant", content="Hello!"),
                ChatMessage(role="user", content="Bye"),
            ),
        )
        prompt = Engine._messages_to_prompt(req)
        assert "<|assistant|>" in prompt
        assert "Hello!" in prompt
        assert prompt.count("<|assistant|>") == 2  # one from assistant msg, one at end

    def test_tools_block_appended(self):
        """Tool definitions should be appended to the chat prompt."""
        from kiln.engine.messages import ChatMessage, ToolDefinition

        req = GenerateRequest(
            messages=(ChatMessage(role="user", content="weather?"),),
            tools=(ToolDefinition(function={"name": "get_weather"}),),
        )
        prompt = Engine._messages_to_prompt(req)
        assert "<|available_functions|>" in prompt
        assert "get_weather" in prompt
        # tool block comes after the conversation, before the assistant marker
        assert prompt.index("<|available_functions|>") > prompt.index("weather?")
        assert prompt.endswith("<|assistant|>\n")

    def test_tool_role_renders_content(self):
        """Tool results should render under the <|tool|> marker."""
        from kiln.engine.messages import ChatMessage

        req = GenerateRequest(
            messages=(
                ChatMessage(role="user", content="weather in Paris?"),
                ChatMessage(role="assistant", content="", tool_calls=(
                    {"id": "c1", "function": {"name": "get_weather", "arguments": "{}"}},
                )),
                ChatMessage(role="tool", content='{"temp": 18}', tool_call_id="c1"),
            ),
        )
        prompt = Engine._messages_to_prompt(req)
        assert "<|function_call|>" in prompt
        assert "get_weather" in prompt
        assert "<|tool|>" in prompt
        assert '{"temp": 18}' in prompt


class _FakeBackend:
    """Minimal backend double recording generated calls."""

    def __init__(self, supports_grammar: bool = False, supports_tools: bool = True):
        self.supports_grammar = supports_grammar
        self.supports_tools = supports_tools
        self.calls: list[dict] = []
        self.text = "fake response"
        self.stream_tokens = [("tok", None), ("", "length")]

    def generate(self, prompt, *, max_tokens=512, temperature=0.7, top_p=1.0,
                 stop=(), grammar=""):
        self.calls.append({"mode": "sync", "grammar": grammar})
        return self.text

    def generate_stream(self, prompt, *, max_tokens=512, temperature=0.7,
                        top_p=1.0, stop=(), grammar=""):
        self.calls.append({"mode": "stream", "grammar": grammar})
        yield from self.stream_tokens

    def is_loaded(self):
        return True


class TestEngineGrammar:
    @pytest.mark.asyncio
    async def test_grammar_rejected_when_backend_unsupported(
        self, engine: Engine, transports
    ):
        """Non-empty grammar + backend without supports_grammar -> error."""
        gw_to_eng, eng_to_gw = transports
        from kiln.engine.backends import BackendInfo

        engine._backend = _FakeBackend(supports_grammar=False)
        engine._backend_info = BackendInfo(name="cpu", supports_grammar=False)

        req = GenerateRequest(request_id="g", grammar="^[a-z]+$", stream=True)
        await gw_to_eng.put(req)
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        resp = await eng_to_gw.get()
        assert isinstance(resp, GenerateError)
        assert resp.error_code == "grammar_unsupported"
        assert engine._backend.calls == []  # backend never invoked

    @pytest.mark.asyncio
    async def test_grammar_forwarded_to_supporting_backend(
        self, engine: Engine, transports
    ):
        """Grammar is forwarded when the backend claims support."""
        gw_to_eng, eng_to_gw = transports
        from kiln.engine.backends import BackendInfo

        fb = _FakeBackend(supports_grammar=True)
        engine._backend = fb
        engine._backend_info = BackendInfo(name="cuda", supports_grammar=True)

        req = GenerateRequest(request_id="g2", grammar="^[0-9]+$", stream=False)
        await gw_to_eng.put(req)
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        resp = await eng_to_gw.get()
        from kiln.engine.messages import GenerateComplete
        assert isinstance(resp, GenerateComplete)
        assert fb.calls and fb.calls[0]["grammar"] == "^[0-9]+$"

    @pytest.mark.asyncio
    async def test_usage_from_generate_with_usage_is_forwarded(
        self, engine: Engine, transports
    ):
        gw_to_eng, eng_to_gw = transports
        from kiln.engine.backends import BackendInfo
        from kiln.engine.messages import GenerateComplete

        class _UsageBackend(_FakeBackend):
            def generate_with_usage(self, prompt, **kwargs):
                self.calls.append({"mode": "sync-with-usage"})
                return {
                    "choices": [{"text": "hello", "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 7},
                }

        backend = _UsageBackend()
        engine._backend = backend
        engine._backend_info = BackendInfo(name="cuda")

        req = GenerateRequest(request_id="usage-1")
        await gw_to_eng.put(req)
        await engine._dispatch(await gw_to_eng.get())
        resp = await eng_to_gw.get()
        assert isinstance(resp, GenerateComplete)
        assert resp.usage_completion_tokens == 7
        assert resp.usage_prompt_tokens == 3
        assert backend.calls == [{"mode": "sync-with-usage"}]

    @pytest.mark.asyncio
    async def test_empty_grammar_still_generates(self, engine: Engine, transports):
        """Empty grammar flows to a non-supporting backend unchanged."""
        gw_to_eng, eng_to_gw = transports
        from kiln.engine.backends import BackendInfo

        fb = _FakeBackend(supports_grammar=False)
        engine._backend = fb
        engine._backend_info = BackendInfo(name="cpu", supports_grammar=False)

        req = GenerateRequest(request_id="g3", grammar="", stream=False)
        await gw_to_eng.put(req)
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        resp = await eng_to_gw.get()
        from kiln.engine.messages import GenerateComplete
        assert isinstance(resp, GenerateComplete)
        assert fb.calls and fb.calls[0]["grammar"] == ""


class TestEngineTools:
    @pytest.mark.asyncio
    async def test_tools_rejected_when_backend_unsupported(self, engine: Engine, transports):
        """Tools + backend without supports_tools -> error, backend never invoked."""
        gw_to_eng, eng_to_gw = transports
        from kiln.engine.backends import BackendInfo

        fb = _FakeBackend(supports_tools=False)
        engine._backend = fb
        engine._backend_info = BackendInfo(name="cpu", supports_tools=False)

        req = GenerateRequest(request_id="t0", tools=({"function": {"name": "f"}},))
        await gw_to_eng.put(req)
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        resp = await eng_to_gw.get()
        assert isinstance(resp, GenerateError)
        assert resp.error_code == "tools_unsupported"
        assert engine._backend.calls == []

    @pytest.mark.asyncio
    async def test_no_tools_no_gate(self, engine: Engine, transports):
        """Empty tools tuple flows to an unsupporting backend unchanged."""
        gw_to_eng, eng_to_gw = transports
        from kiln.engine.backends import BackendInfo

        fb = _FakeBackend(supports_tools=False)
        engine._backend = fb
        engine._backend_info = BackendInfo(name="cpu", supports_tools=False)

        req = GenerateRequest(request_id="t00", tools=(), stream=False)
        await gw_to_eng.put(req)
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        resp = await eng_to_gw.get()
        from kiln.engine.messages import GenerateComplete
        assert isinstance(resp, GenerateComplete)
        assert fb.calls and fb.calls[0]["mode"] == "sync"

    @pytest.mark.asyncio
    async def test_sync_parses_tool_calls(self, engine: Engine, transports):
        """Sync generation with a tool-call output yields structured tool_calls."""
        gw_to_eng, eng_to_gw = transports
        from kiln.engine.backends import BackendInfo
        from kiln.engine.messages import ChatMessage, GenerateComplete, ToolDefinition

        fb = _FakeBackend(supports_tools=True)
        fb.text = (
            '<|function_call|>\n{"name": "get_weather", '
            '"arguments": {"city": "Paris"}}'
        )
        engine._backend = fb
        engine._backend_info = BackendInfo(name="cuda", supports_tools=True)

        req = GenerateRequest(
            request_id="t1",
            stream=False,
            messages=(ChatMessage(role="user", content="weather in Paris?"),),
            tools=(ToolDefinition(function={"name": "get_weather"}),),
        )
        await gw_to_eng.put(req)
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        resp = await eng_to_gw.get()
        assert isinstance(resp, GenerateComplete)
        assert resp.finish_reason == "tool_calls"
        assert len(resp.tool_calls) == 1
        assert resp.tool_calls[0]["function"]["name"] == "get_weather"
        import json
        args = json.loads(resp.tool_calls[0]["function"]["arguments"])
        assert args == {"city": "Paris"}

    @pytest.mark.asyncio
    async def test_sync_prose_is_not_a_tool_call(self, engine: Engine, transports):
        """Ordinary prose with tools available stays a normal completion."""
        gw_to_eng, eng_to_gw = transports
        from kiln.engine.backends import BackendInfo
        from kiln.engine.messages import ChatMessage, GenerateComplete, ToolDefinition

        fb = _FakeBackend(supports_tools=True)
        fb.text = "I cannot look that up right now."
        engine._backend = fb
        engine._backend_info = BackendInfo(name="cuda", supports_tools=True)

        req = GenerateRequest(
            request_id="t2",
            stream=False,
            messages=(ChatMessage(role="user", content="weather?"),),
            tools=(ToolDefinition(function={"name": "get_weather"}),),
        )
        await gw_to_eng.put(req)
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        resp = await eng_to_gw.get()
        assert isinstance(resp, GenerateComplete)
        assert resp.finish_reason == "stop"
        assert resp.tool_calls == ()

    @pytest.mark.asyncio
    async def test_stream_emits_tool_calls_delta(self, engine: Engine, transports):
        """Streaming with a tool-call output emits a terminal tool_calls delta."""
        gw_to_eng, eng_to_gw = transports
        from kiln.engine.backends import BackendInfo
        from kiln.engine.messages import ChatMessage, GenerateComplete, TokenDelta, ToolDefinition

        fb = _FakeBackend(supports_tools=True)
        marker = '<|function_call|>\n{"name": "get_time"}'
        fb.stream_tokens = [(ch, None) for ch in (marker[:17], marker[17:])]
        engine._backend = fb
        engine._backend_info = BackendInfo(name="cuda", supports_tools=True)

        req = GenerateRequest(
            request_id="t3",
            stream=True,
            messages=(ChatMessage(role="user", content="time?"),),
            tools=(ToolDefinition(function={"name": "get_time"}),),
        )
        await gw_to_eng.put(req)
        msg = await gw_to_eng.get()
        await engine._dispatch(msg)
        msgs = []
        while True:
            m = await eng_to_gw.get()
            msgs.append(m)
            if isinstance(m, GenerateComplete):
                break
        deltas = [m for m in msgs if isinstance(m, TokenDelta)]
        final = msgs[-1]
        assert final.finish_reason == "tool_calls"
        assert final.tool_calls and final.tool_calls[0]["function"]["name"] == "get_time"
        # the parsed tool_calls ride on the terminal TokenDelta
        assert deltas[-1].token == ""
        assert deltas[-1].tool_calls and deltas[-1].tool_calls[0]["function"]["name"] == "get_time"
