import datetime
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gateway


class TestConfig:
    host = "127.0.0.1"
    port = 0
    gateway_api_key = "test-gateway-key"
    ollama_api_key = "test-ollama-key"
    ollama_base_url = "https://example.invalid"
    request_timeout = 1
    model_cache_seconds = 300
    exhausted_statuses = {402, 429}
    exhausted_patterns = ["quota", "usage limit", "insufficient", "exhausted"]
    quota_cooldown_seconds = 300
    usage_poll_seconds = 60
    max_daily_usage_fraction = 0.14
    reset_file = ""  # tests that need files pass a temp path per test
    baseline_file = ""
    daily_reset_tz = "UTC"
    dynamic_cap_min = 0.02
    dynamic_cap_max = 0.5
    reset_auto_advance = True
    route_overrides = {
        "claude-sonnet-4-6": "kimi-k2.7-code",
        "claude-opus-4-8": "deepseek-v4-pro",
        "claude-haiku-4-5-20251001": "gpt-oss:20b",
    }


class FakeClient:
    def __init__(self):
        self.last_body = None

    def list_models(self, force=False):
        return [
            {"model": "kimi-k2.7-code", "modified_at": "2026-07-01T00:00:00Z"},
            {"model": "deepseek-v4-pro", "modified_at": "2026-07-01T00:00:00Z"},
            {"model": "gpt-oss:20b", "modified_at": "2026-07-01T00:00:00Z"},
        ]

    def chat(self, body):
        self.last_body = body
        return {
            "message": {"role": "assistant", "content": "hello from Ollama"},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 11,
            "eval_count": 4,
        }

    def chat_stream(self, body):
        self.last_body = body
        return iter(
            [
                {"message": {"role": "assistant", "content": "", "thinking": "hidden"}, "done": False},
                {"message": {"role": "assistant", "content": "hello "}, "done": False},
                {"message": {"role": "assistant", "content": "stream"}, "done": False},
                {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop", "prompt_eval_count": 7, "eval_count": 2},
            ]
        )


class GatewayHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = FakeClient()
        app = gateway.GatewayApp(TestConfig(), client=cls.client)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(app))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def request(self, method, path, payload=None, key="test-gateway-key"):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = {"Authorization": "Bearer " + key}
        body = None
        if payload is not None:
            body = json.dumps(payload)
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, response.getheader("content-type"), data

    def test_health_does_not_require_auth(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request("GET", "/health")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.read())["status"], "ok")
        connection.close()

    def test_models_are_anthropic_shaped_and_include_all_cloud_models(self):
        status, _, data = self.request("GET", "/v1/models")
        payload = json.loads(data)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"][0]["id"], "claude-sonnet-4-6")
        self.assertTrue(all(item["type"] == "model" for item in payload["data"]))
        self.assertTrue(all(item["anthropic_family_tier"] in ("haiku", "sonnet", "opus") for item in payload["data"]))
        self.assertTrue(all("anthropic_family_tier" in item for item in payload["data"][3:]))
        self.assertEqual(len(payload["data"]), 6)

    def test_invalid_gateway_key_is_rejected(self):
        status, _, data = self.request("GET", "/v1/models", key="wrong")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(data)["error"]["type"], "authentication_error")

    def test_nonstream_message_translation(self):
        status, _, data = self.request(
            "POST",
            "/v1/messages",
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 32,
                "system": [{"type": "text", "text": "Be concise"}],
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}],
            },
        )
        payload = json.loads(data)
        self.assertEqual(status, 200)
        self.assertEqual(payload["type"], "message")
        self.assertEqual(payload["content"][0]["text"], "hello from Ollama")
        self.assertEqual(self.client.last_body["model"], "kimi-k2.7-code")
        self.assertEqual(self.client.last_body["messages"][0], {"role": "system", "content": "Be concise"})
        self.assertEqual(self.client.last_body["options"]["num_predict"], 32)

    def test_stream_is_anthropic_sse(self):
        status, content_type, data = self.request(
            "POST",
            "/v1/messages",
            {
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 16,
                "stream": True,
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )
        text = data.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/event-stream")
        self.assertIn("event: message_start", text)
        self.assertIn("event: ping", text)
        self.assertIn('"type":"text_delta","text":"hello "', text)
        self.assertIn("event: message_stop", text)
        # The final message_delta usage must include input_tokens (from
        # prompt_eval_count), not just output_tokens.
        self.assertIn('"input_tokens":7', text)
        self.assertIn('"output_tokens":2', text)


class TranslationTests(unittest.TestCase):
    def test_model_family_tier_does_not_misclassify_120b_as_20b(self):
        self.assertEqual(gateway.anthropic_family_tier("gpt-oss:120b"), "opus")
        self.assertEqual(gateway.anthropic_family_tier("gpt-oss:20b"), "haiku")

    def test_claude_desktop_internal_roles_are_supported(self):
        messages = [
            {"role": "system", "content": "System context"},
            {"role": "developer", "content": [{"type": "text", "text": "Developer context"}]},
            {"role": "human", "content": "Hello"},
            {"role": "ai", "content": "Hi"},
            {"role": "tool", "name": "read_file", "content": "file contents"},
        ]
        translated = gateway.translate_messages(messages)
        self.assertEqual(translated[0], {"role": "system", "content": "System context"})
        self.assertEqual(translated[1], {"role": "system", "content": "Developer context"})
        self.assertEqual(translated[2], {"role": "user", "content": "Hello"})
        self.assertEqual(translated[3], {"role": "assistant", "content": "Hi"})
        self.assertEqual(translated[4], {"role": "tool", "content": "file contents", "tool_name": "read_file"})

    def test_tool_use_and_result_round_trip_to_ollama_shape(self):
        messages = [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Checking"},
                    {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Berlin"}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "24 C"}],
            },
        ]
        translated = gateway.translate_messages(messages)
        self.assertEqual(translated[0]["tool_calls"][0]["function"]["name"], "weather")
        self.assertEqual(translated[1], {"role": "tool", "content": "24 C", "tool_name": "weather"})

    def test_tool_response_becomes_anthropic_tool_use(self):
        response = gateway.anthropic_response(
            {
                "message": {"content": "", "tool_calls": [{"function": {"name": "weather", "arguments": {"city": "Berlin"}}}]},
                "done_reason": "stop",
            },
            "claude-sonnet-4-6",
        )
        self.assertEqual(response["stop_reason"], "tool_use")
        self.assertEqual(response["content"][0]["type"], "tool_use")
        self.assertEqual(response["content"][0]["input"], {"city": "Berlin"})


class FakeUsage:
    """Stands in for UsageClient: returns whatever weekly usage the test sets."""

    def __init__(self, usage=None):
        self.usage = usage

    def get(self):
        return self.usage


def iso_ahead(now, **delta):
    """ISO-8601 UTC timestamp `delta` from epoch `now`."""
    target = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    return (target + datetime.timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


class BudgetTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.now = 1786363200.0  # 2026-08-10 12:00 UTC, so "today" has room
        self.config = TestConfig()
        self.config.reset_file = os.path.join(self.dir, "reset.json")
        self.config.baseline_file = os.path.join(self.dir, "daily-usage.json")
        self.usage = FakeUsage()

    def seed_reset(self, **delta):
        iso = iso_ahead(self.now, **delta)
        with open(self.config.reset_file, "w") as handle:
            json.dump({"reset_at": iso}, handle)
        return iso

    def make_budget(self):
        clock = lambda: self.now
        anchor = gateway.ResetAnchor(self.config, clock=clock)
        return gateway.UsageBudget(
            self.config, usage_client=self.usage, reset_anchor=anchor, wall_clock=clock)

    def spend(self, budget, usage, **later):
        self.usage.usage = usage
        self.now += datetime.timedelta(**later).total_seconds()
        budget.refresh()
        return budget.snapshot()


class DailyCapTests(BudgetTestCase):
    def test_no_anchor_uses_fixed_cap(self):
        self.assertEqual(self.spend(self.make_budget(), 0.50)["daily_cap"], 0.14)

    def test_fresh_week(self):
        self.seed_reset(days=6)
        self.assertAlmostEqual(self.spend(self.make_budget(), 0.0)["daily_cap"], 1 / 6)

    def test_90_percent_left_with_2_days(self):
        self.seed_reset(days=2)
        self.assertAlmostEqual(self.spend(self.make_budget(), 0.10)["daily_cap"], 0.45)

    def test_clamps_to_min(self):
        self.seed_reset(days=6)
        self.assertEqual(self.spend(self.make_budget(), 0.95)["daily_cap"], 0.02)

    def test_clamps_to_max(self):
        self.seed_reset(hours=3)
        self.assertEqual(self.spend(self.make_budget(), 0.0)["daily_cap"], 0.5)

    def test_final_hours_open_up_the_rest(self):
        self.seed_reset(hours=3)
        self.assertAlmostEqual(self.spend(self.make_budget(), 0.60)["daily_cap"], 0.40)

    def test_days_left_rounds_up_to_match_ollama(self):
        self.seed_reset(days=5, hours=5)
        self.assertEqual(self.spend(self.make_budget(), 0.20)["days_left"], 6)

    def test_cap_blocks_and_midnight_unblocks(self):
        budget = self.make_budget()
        self.spend(budget, 0.10)
        budget.check()
        self.assertTrue(self.spend(budget, 0.25, minutes=5)["daily_capped"])
        with self.assertRaises(gateway.GatewayError) as caught:
            budget.check()
        self.assertEqual(caught.exception.error_type, "daily_budget_reached")
        snap = self.spend(budget, 0.25, hours=12)  # past midnight UTC
        self.assertFalse(snap["daily_capped"])
        self.assertEqual(snap["daily_usage"], 0.0)
        budget.check()

    def test_below_cap_is_not_blocked(self):
        budget = self.make_budget()
        self.spend(budget, 0.10)
        snap = self.spend(budget, 0.20, minutes=5)
        self.assertAlmostEqual(snap["daily_usage"], 0.10)
        self.assertFalse(snap["daily_capped"])
        budget.check()

    def test_rolloff_never_gives_negative_usage(self):
        budget = self.make_budget()
        self.spend(budget, 0.40)
        self.spend(budget, 0.50, minutes=5)
        self.assertEqual(self.spend(budget, 0.10, minutes=5)["daily_usage"], 0.0)

    def test_restart_keeps_todays_usage(self):
        self.spend(self.make_budget(), 0.10)
        snap = self.spend(self.make_budget(), 0.18, hours=1)
        self.assertAlmostEqual(snap["daily_usage"], 0.08)

    def test_restart_on_another_day_starts_fresh(self):
        self.spend(self.make_budget(), 0.10)
        self.assertEqual(self.spend(self.make_budget(), 0.18, days=1)["daily_usage"], 0.0)

    def test_corrupt_files_are_ignored(self):
        for path in (self.config.reset_file, self.config.baseline_file):
            for content in ("not json", "[1, 2]", '{"date": 5, "usage": "x", "reset_at": 3}'):
                with open(path, "w") as handle:
                    handle.write(content)
                self.assertEqual(self.spend(self.make_budget(), 0.10)["daily_cap"], 0.14)

    def test_unknown_usage_does_not_block(self):
        budget = self.make_budget()
        budget.refresh()
        budget.check()
        self.assertIsNone(budget.snapshot()["weekly_usage"])

    def test_snapshot_fields(self):
        reset = self.seed_reset(days=6)
        snap = self.spend(self.make_budget(), 0.20)
        self.assertEqual(snap["status"], "active")
        self.assertEqual(snap["reset_at"], reset)
        self.assertAlmostEqual(snap["remaining"], 0.80)
        self.assertEqual(snap["hours_until_weekly_reset"], 144.0)
        self.assertEqual(snap["hours_until_daily_reset"], 12.0)
        self.assertNotIn(self.config.ollama_api_key, json.dumps(snap))


class ResetAnchorTests(BudgetTestCase):
    def saved(self):
        with open(self.config.reset_file) as handle:
            return json.load(handle)["reset_at"]

    def test_early_rolloff_pulls_anchor_forward(self):
        self.seed_reset(days=6)
        budget = self.make_budget()
        self.spend(budget, 0.50)
        self.spend(budget, 0.20)
        self.assertEqual(self.saved(), iso_ahead(self.now, days=7))

    def test_missed_reset_moves_one_day(self):
        self.seed_reset(days=-1, hours=-1)
        self.spend(self.make_budget(), 0.50)
        self.assertEqual(self.saved(), iso_ahead(self.now, hours=-1))

    def test_rolloff_at_anchor_advances_a_week(self):
        self.seed_reset(hours=1)
        budget = self.make_budget()
        self.spend(budget, 0.50)
        self.spend(budget, 0.10, hours=1)
        self.assertEqual(self.saved(), iso_ahead(self.now, days=7))


class QuotaCooldownTests(BudgetTestCase):
    def test_pauses_until_cooldown_is_over(self):
        budget = self.make_budget()
        budget.mark_exhausted(429, "quota exceeded")
        snap = budget.snapshot()
        self.assertEqual(snap["status"], "exhausted")
        self.assertEqual(snap["cooldown_until"], self.now + 300)
        self.assertEqual(snap["last_error"], {"status": 429, "snippet": "quota exceeded"})
        with self.assertRaises(gateway.GatewayError) as caught:
            budget.check()
        self.assertEqual(caught.exception.error_type, "quota_exhausted")
        self.now += 301
        budget.check()
        self.assertEqual(budget.snapshot()["status"], "active")
        self.assertIsNone(budget.snapshot()["last_error"])


class ConfigTests(unittest.TestCase):
    def test_requires_an_ollama_key(self):
        with mock.patch.dict(os.environ, {"OLLAMA_API_KEY": ""}):
            with self.assertRaises(gateway.GatewayError) as caught:
                gateway.Config()
        self.assertEqual(caught.exception.error_type, "configuration_error")


class SingleKeyTests(unittest.TestCase):
    """Every upstream request must use the one configured key."""

    def test_all_upstream_calls_use_the_configured_key(self):
        seen = []

        def fake_urlopen(request, timeout=None):
            seen.append((request.full_url.rsplit("/api/", 1)[1], request.get_header("Authorization")))
            return io.BytesIO(json.dumps(
                {"models": [], "limits": {"weekly": {"usage": 0.3}}}).encode() + b"\n")

        config = TestConfig()
        with mock.patch.object(gateway, "urlopen", fake_urlopen):
            client = gateway.OllamaClient(config)
            client.list_models()
            client.chat({})
            list(client.chat_stream({}))
            self.assertEqual(gateway.UsageClient(config, opener=fake_urlopen).get(), 0.3)
        self.assertEqual([path for path, _ in seen], ["tags", "chat", "chat", "usage"])
        self.assertEqual({auth for _, auth in seen}, {"Bearer test-ollama-key"})


class UsageClientTests(unittest.TestCase):
    def test_caches_and_keeps_last_value_on_error(self):
        now = [0.0]
        replies = [0.3, OSError("down"), 0.4]

        def opener(request, timeout=None):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return io.BytesIO(json.dumps({"limits": {"weekly": {"usage": reply}}}).encode())

        client = gateway.UsageClient(TestConfig(), clock=lambda: now[0], opener=opener)
        self.assertEqual(client.get(), 0.3)
        self.assertEqual(client.get(), 0.3)  # cached, no second request
        self.assertEqual(len(replies), 2)
        now[0] += 61
        self.assertEqual(client.get(), 0.3)  # upstream down -> last value
        now[0] += 61
        self.assertEqual(client.get(), 0.4)

    def test_failing_endpoint_is_not_asked_on_every_poll(self):
        now = [0.0]
        timeouts = []

        def opener(request, timeout=None):
            timeouts.append(timeout)
            raise OSError("down")

        client = gateway.UsageClient(TestConfig(), clock=lambda: now[0], opener=opener)
        for _ in range(10):  # the menu-bar app polls every 5 s
            self.assertIsNone(client.get())
            now[0] += 5
        self.assertEqual(len(timeouts), 1)
        self.assertLess(timeouts[0], 4)  # the app gives up after 4 s


class FailingClient(FakeClient):
    """FakeClient that raises the given upstream error until it is cleared."""

    def __init__(self, status, message):
        super().__init__()
        self.error = gateway.GatewayError(status, message, "upstream_api_error")
        self.calls = 0

    def chat(self, body):
        self.calls += 1
        if self.error:
            raise self.error
        return super().chat(body)

    def chat_stream(self, body):
        self.calls += 1
        if self.error:
            raise self.error
        return super().chat_stream(body)


class BudgetHTTPTests(unittest.TestCase):
    def serve(self, client, usage=None):
        app = gateway.GatewayApp(TestConfig(), client=client, usage_client=FakeUsage(usage))
        server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(app))
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.addCleanup(stop)
        self.port = server.server_address[1]
        return app

    def request(self, method, path, payload=None, key="test-gateway-key"):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        body = json.dumps(payload) if payload is not None else None
        connection.request(method, path, body=body, headers={
            "Authorization": "Bearer " + key, "Content-Type": "application/json"})
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, data

    def message(self, stream=False):
        return self.request("POST", "/v1/messages", {
            "model": "claude-sonnet-4-6", "max_tokens": 8, "stream": stream,
            "messages": [{"role": "user", "content": "hi"}]})

    def test_quota_error_pauses_requests(self):
        for stream in (False, True):
            client = FailingClient(429, "too many requests")
            self.serve(client)
            for _ in range(2):
                status, data = self.message(stream)
                self.assertEqual(status, 503)
                self.assertEqual(data["error"]["type"], "quota_exhausted")
            self.assertEqual(client.calls, 1)  # second request never reached Ollama

    def test_quota_text_in_4xx_pauses_requests(self):
        client = FailingClient(403, "weekly usage limit reached")
        self.serve(client)
        self.assertEqual(self.message()[1]["error"]["type"], "quota_exhausted")

    def test_other_errors_pass_through_without_a_pause(self):
        client = FailingClient(400, "context length limit exceeded")
        self.serve(client)
        self.assertEqual(self.message()[0], 400)
        client.error = None
        self.assertEqual(self.message()[0], 200)

    def test_daily_cap_blocks_before_reaching_ollama(self):
        client = FailingClient(500, "unused")
        client.error = None
        app = self.serve(client, usage=0.10)
        self.assertEqual(self.message()[0], 200)
        app.budget.usage_client.usage = 0.30
        status, data = self.message()
        self.assertEqual(status, 503)
        self.assertEqual(data["error"]["type"], "daily_budget_reached")
        self.assertEqual(client.calls, 1)

    def test_unknown_usage_still_serves_requests(self):
        self.serve(FakeClient(), usage=None)
        self.assertEqual(self.message()[0], 200)

    def test_usage_endpoint(self):
        self.serve(FakeClient(), usage=0.17)
        status, data = self.request("GET", "/usage")
        self.assertEqual(status, 200)
        self.assertEqual(data["weekly_usage"], 0.17)
        self.assertEqual(data["status"], "active")
        self.assertNotIn("keys", data)
        self.assertEqual(self.request("GET", "/usage", key="wrong")[0], 401)

    def test_old_key_endpoints_are_gone(self):
        self.serve(FakeClient())
        self.assertEqual(self.request("GET", "/keys")[0], 404)
        self.assertEqual(self.request("POST", "/keys/reload", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
