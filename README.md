# Ollama Cloud Gateway for Claude

A local Anthropic-compatible gateway for [Ollama Cloud](https://ollama.com) with
**a dynamic daily-usage cap and a macOS menu-bar monitor**. It lets Claude Code /
Claude Desktop drive Ollama Cloud models through the Anthropic Messages API, and
paces your usage so the weekly limit lasts the whole week.

It works with **one Ollama account**. Ollama allows
[one account per person](https://ollama.com/pricing), so the gateway takes a
single API key and does not switch between accounts.

```text
Claude (Anthropic Messages API)
      -> http://127.0.0.1:15721
      -> protocol translation + usage pacing
      -> https://ollama.com/api/chat
```

Ollama is not an Anthropic API endpoint, so `https://ollama.com` cannot be
entered directly as a Claude gateway URL. Claude calls `/v1/messages`; Ollama
expects `/api/chat`. `gateway.py` performs that translation for normal
responses, streaming responses, images, and client-side tool calls — and adds
a usage-pacing layer on top.

## Features

- **Protocol translation** — Anthropic Messages API ↔ Ollama `/api/chat`,
  including streaming, images, and client-side tool calls.
- **Dynamic daily cap** — paces your account across the week:
  `daily_cap = clamp(remaining / days_left, 0.02, 0.5)`, where `days_left` is
  rounded up to match Ollama's "N days remaining" display. Early in the week
  this is ~14 %/day; as the reset approaches the cap rises so leftover budget
  gets spent, and it tightens when the account is running low. Once today's
  usage reaches the cap, requests get a clear 503 error until local midnight.
- **Self-correcting reset anchor** — Ollama exposes no reset timestamp, so the
  weekly reset is seeded in `~/.ollama-gateway/reset.json` and then
  auto-corrected from observed usage drops (early rolloff pulls the anchor
  forward; a missed reset nudges it +1 day; a confirmed reset auto-advances
  +7 days for a fixed weekly cadence).
- **Quota cooldown** — if Ollama itself returns 402/429, the gateway stops
  sending requests for a few minutes instead of hammering a used-up quota.
- **macOS menu-bar monitor** — a Swift app (`statusbar/`) showing weekly usage,
  a today-vs-cap progress bar, reset times, and capped/cooldown state, with a
  "Restart gateway" menu item.
- **Loopback-only, zero secrets exposed** — binds to `127.0.0.1`; the real
  Ollama key is only sent to Ollama and is never logged or returned to
  clients.

## Requirements

- Python 3.9+ (the gateway is zero-dependency — stdlib only).
- An Ollama Cloud API key from <https://ollama.com/settings/keys>.
- macOS 11+ for the menu-bar app (optional).

## Configure

1. **Key, gateway token and model routes** — copy `.env.example` to `.env`,
   make it readable only for you, and edit it (never commit it):

   ```sh
   cp .env.example .env
   chmod 600 .env
   ```

   ```dotenv
   OLLAMA_API_KEY=replace-with-your-ollama-api-key
   GATEWAY_API_KEY=ollama
   OLLAMA_SONNET_MODEL=kimi-k2.7-code
   OLLAMA_OPUS_MODEL=glm-5.2
   OLLAMA_HAIKU_MODEL=gpt-oss:20b
   GATEWAY_HOST=127.0.0.1
   GATEWAY_PORT=15721
   OLLAMA_BASE_URL=https://ollama.com
   ```

   `GATEWAY_API_KEY` is **only a local gateway password**, not an Ollama key.
   The real Ollama key stays in `.env` and is added only to requests the gateway
   sends upstream.

2. **(Optional) Reset anchor** — to enable the dynamic daily cap, seed
   `~/.ollama-gateway/reset.json` with your next weekly-limit reset time
   (ISO-8601 UTC). The gateway self-corrects it from observed usage, so an
   approximate date is fine:

   ```json
   {"reset_at": "2026-08-23T00:00:00Z"}
   ```

   Without `reset.json`, the daily cap falls back to the fixed
   `MAX_DAILY_USAGE_FRACTION` (0.14).

### Upgrading from an older version

Older versions read several keys from `~/.ollama-gateway/keys.txt` and rotated
between them. That is gone: put your one key into `.env` as `OLLAMA_API_KEY`,
then delete `keys.txt`. `resets.json`, `usage-samples.json` and
`daily-baseline.json` are no longer read either, and `GET /keys` and
`POST /keys/reload` were replaced by `GET /usage`.

Changed settings: `KEY_COOLDOWN_SECONDS` is now `QUOTA_COOLDOWN_SECONDS` (default
300 instead of 3600), `OLLAMA_RESETS_FILE` is now `OLLAMA_RESET_FILE`, and the
default `EXHAUSTED_BODY_PATTERNS` is narrower. With no second key to fall back
to, any 402/429 from Ollama pauses all requests until the cooldown is over.

## Run

```sh
python3 gateway.py
```

Confirm it is healthy:

```sh
curl http://127.0.0.1:15721/health
```

List the Claude-compatible model aliases:

```sh
curl http://127.0.0.1:15721/v1/models -H 'Authorization: Bearer ollama'
```

Inspect usage and cap state (no key text):

```sh
curl http://127.0.0.1:15721/usage -H 'Authorization: Bearer ollama'
```

Example `/usage` response:

```json
{
  "status": "active",
  "weekly_usage": 0.156, "remaining": 0.844,
  "daily_usage": 0.014, "daily_cap": 0.1407, "daily_capped": false,
  "days_left": 6, "reset_at": "2026-08-23T00:00:00Z",
  "hours_until_daily_reset": 4.7, "hours_until_weekly_reset": 124.7,
  "cooldown_until": null, "last_error": null
}
```

### Point Claude at it

Set `ANTHROPIC_BASE_URL=http://127.0.0.1:15721` and
`ANTHROPIC_API_KEY=<your GATEWAY_API_KEY>` in your environment, or in Claude
Desktop's **Settings → Developer → Configure third-party inference**:

| Field | Value |
|---|---|
| Gateway base URL | `http://127.0.0.1:15721` |
| Gateway API key | `ollama` (your `GATEWAY_API_KEY`) |
| Gateway auth scheme | `bearer` |

Model discovery exposes three convenience routes first:

| Claude model | Default Ollama Cloud target |
|---|---|
| `claude-sonnet-4-6` | `kimi-k2.7-code` |
| `claude-opus-4-8` | `glm-5.2` |
| `claude-haiku-4-5-20251001` | `gpt-oss:20b` |

Direct Ollama model IDs are also accepted by the messages endpoint. Override
the routes in `.env` (see `OLLAMA_SONNET_MODEL` etc. above).

### Run as a launchd service (macOS)

A sample plist is provided at `statusbar/com.ollama.statusbar.plist` for the
menu-bar app. For the gateway itself, create
`~/Library/LaunchAgents/com.ollama.gateway.plist` pointing at `gateway.py`
with `KeepAlive` so it survives restarts, then load it:

```sh
launchctl load ~/Library/LaunchAgents/com.ollama.gateway.plist
```

Reload after a code/config change:

```sh
launchctl kickstart -k gui/$(id -u)/com.ollama.gateway
```

## Menu-bar monitor (macOS)

The `statusbar/` directory contains a small Swift menu-bar app that polls
`GET /usage` every 5 s and shows weekly usage, a drawn progress bar for today's
usage against the daily cap, the time until each reset, and
active/capped/cooldown state. Build and run:

```sh
cd statusbar
./build.sh                 # runs unit tests, then builds the release binary
```

It reads the same `.env` for `GATEWAY_API_KEY` / host / port. Run it as its
own launchd agent (`com.ollama.statusbar`) so it never touches the gateway
process.

## Configuration reference

All settings are env vars (set in `.env` or the environment).

| Variable | Default | Purpose |
|---|---|---|
| `OLLAMA_API_KEY` | — | Your Ollama Cloud API key (required). |
| `GATEWAY_API_KEY` | `ollama` | Local password Claude sends to the gateway. |
| `OLLAMA_RESET_FILE` | `~/.ollama-gateway/reset.json` | Weekly reset anchor. |
| `OLLAMA_BASELINE_FILE` | `~/.ollama-gateway/daily-usage.json` | Weekly usage at the last midnight, so today's count survives restarts. |
| `USAGE_POLL_SECONDS` | `60` | How often to refresh usage from `/api/usage`. |
| `MAX_DAILY_USAGE_FRACTION` | `0.14` | Fixed daily cap when there is no `reset.json`. |
| `DYNAMIC_CAP_MIN` / `DYNAMIC_CAP_MAX` | `0.02` / `0.5` | Clamp bounds for the dynamic daily cap. |
| `DAILY_RESET_TZ` | system timezone | IANA timezone whose midnight resets the daily cap. |
| `RESET_AUTO_ADVANCE` | `1` | Auto-advance a confirmed reset +7 days (fixed weekly). |
| `QUOTA_COOLDOWN_SECONDS` | `300` | Pause after Ollama reports a quota error. |
| `EXHAUSTED_STATUS` | `402,429` | Upstream statuses treated as a quota error. |
| `EXHAUSTED_BODY_PATTERNS` | `quota,usage limit,insufficient,exhausted` | Error texts treated as a quota error (4xx only). |
| `OLLAMA_BASE_URL` | `https://ollama.com` | Upstream Ollama Cloud base URL. |
| `GATEWAY_HOST` / `GATEWAY_PORT` | `127.0.0.1` / `15721` | Bind address. |
| `OLLAMA_SONNET_MODEL` / `OLLAMA_OPUS_MODEL` / `OLLAMA_HAIKU_MODEL` | see `.env.example` | Model route overrides. |

## Verify

Run the offline suite (no network needed):

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile gateway.py
```

## How the daily cap is computed

Before each request the gateway:

1. Reads `limits.weekly.usage` (a 0.0–1.0 fraction) from
   `GET https://ollama.com/api/usage` (cached for `USAGE_POLL_SECONDS`). If
   Ollama reports no weekly value for your plan, the daily cap is inactive and
   only the quota cooldown applies.
2. Computes `remaining = 1.0 - weekly.usage` and
   `days_left = ceil((reset_at - now) / 86400)` — rounded **up** to match
   Ollama's "N days remaining" display (5 days 5 h shows as "6 days").
3. Sets `daily_cap = clamp(remaining / days_left, DYNAMIC_CAP_MIN,
   DYNAMIC_CAP_MAX)`. Ceil already absorbs the partial-day imprecision, so the
   budget can't run out before the reset (the cap errs conservative: it
   overestimates days, giving a slightly smaller per-day allowance).
4. Compares today's usage (since local midnight) with the cap. Once it reaches
   the cap, requests get a `daily_budget_reached` error until midnight.

Worked example: `remaining = 0.90`, Ollama shows `days_left = 2` →
`cap = 0.90 / 2 = 0.45` per day. Fresh week (`remaining ≈ 1.0`,
`days_left = 7`) → `cap ≈ 0.143`, matching the fixed fallback. Final hours
(`days_left = 1`, the minimum ceil value before reset) → `cap = remaining`,
so leftover budget is spendable before reset.

## Known compatibility limits

- Ollama does not implement Anthropic server-side tools, prompt caching,
  citations, the Files API, or exact Anthropic token counting. Client-side
  function tools are translated.
- The token-count endpoint returns an estimate (Ollama Cloud exposes no
  Anthropic tokenizer).
- Ollama Cloud does not expose a reset timestamp; the reset anchor is seeded
  by you and self-corrected from usage behavior (see above).
- Third-party inference features in Claude Desktop can differ from those
  available with Anthropic-hosted Claude models.

## Project layout

```text
gateway.py                 # the gateway (protocol translation + daily cap)
tests/test_gateway.py      # offline test suite
.env.example               # template for .env (placeholders only)
statusbar/                 # macOS menu-bar monitor (Swift)
  StatusState.swift        #   data model + view data (unit-tested)
  main.swift               #   AppKit app + custom-view menu rendering
  StatusStateTests.swift   #   Swift unit tests
  build.sh                 #   build tests + release binary
Caddyfile, ccrouter.toml   # legacy experiment, not used by the current gateway
```

## License

MIT — see [LICENSE](LICENSE).