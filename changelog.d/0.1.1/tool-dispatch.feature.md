Tool dispatch is now real end-to-end, not just metadata. The engine builds a
function-calling prompt block from `tools`, gates requests against
`BackendInfo.supports_tools` (fail closed like grammar, no silent drops), and
parses the assistant output into OpenAI-shaped `tool_calls`. Response shape:
non-streaming returns `message.tool_calls` with `content: null` and
`finish_reason: "tool_calls"`; SSE streams emit a `delta.tool_calls` chunk.

Conversation round-trip is complete too: assistant tool-call turns in the
request history are captured into the prompt (`<|function_call|>` marker), and
`role: tool` results with `tool_call_id` already round-tripped. Both backends
now claim `supports_tools=True` honestly — dispatch runs on the prompt/parse
layer, so plain-text backends inherit it — and the protocol is covered by 25
new tests (protocol parsing, engine dispatch sync+stream, gateway rendering,
request capture).