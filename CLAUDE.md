# Ollama Cloud gateway

## Goal

Provide a local Anthropic Messages API facade for Claude Desktop and translate requests to Ollama
Cloud. The Ollama key must stay server-side and must never be logged or returned to clients.

## Architecture

- `gateway.py`: zero-dependency Python 3.9+ HTTP gateway.
- Downstream API: `GET /v1/models`, `POST /v1/messages`, and
  `POST /v1/messages/count_tokens` on `127.0.0.1:15721`.
- Upstream API: `https://ollama.com/api/tags` and `https://ollama.com/api/chat`.
- `tests/test_gateway.py`: offline protocol and translation tests using a fake Ollama client.
- `.env`: local secrets and optional model routing overrides; never commit it.
- `Caddyfile`, `ccrouter.toml`, and `certs/`: legacy experiment, not used by the current gateway.

## Guardrails

- One Ollama account only: Ollama allows one account per person, so never add a key pool, key
  rotation, or failover to another account.
- Always bind to loopback by default.
- Always authenticate inference/model endpoints with `GATEWAY_API_KEY`.
- Never forward the downstream credential to Ollama; only use `OLLAMA_API_KEY` from the process.
- Never log request bodies, authorization headers, API keys, or image data.
- Ask before binding to a non-loopback address, installing a persistent service, or changing host
  certificates/DNS.

## Verification

Before shipping a multi-step change, run:

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile gateway.py
```

For a live smoke test, start `python3 gateway.py`, then test `/health`, authenticated `/v1/models`,
one non-streaming `/v1/messages` request, and one streaming request containing a final
`message_stop` SSE event.
