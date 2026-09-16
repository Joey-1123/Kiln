Gateway security + streaming correctness. `kiln serve`
now authenticates with a bearer token resolved from `--token` > `KILN_API_TOKEN`
env > `recipe.serve.token` in `kiln.yaml`; non-loopback binds without a token are
refused (usage error). Token comparison is constant-time (`hmac.compare_digest`)
so a timing probe cannot leak the secret through the public API surface.

Streaming: the engine bridge now feeds the serving loop through a single
unbounded `asyncio.Queue` bridged `call_soon_threadsafe`, and the gateway
registers each request's response queue before dispatch and pops it in a
`finally` on both the OpenAI and Anthropic paths. Long generations no longer
stall at the old 256-item bound (a 300-token stream is exercised by a regression
test) and `_response_queues` no longer leaks an entry per request.