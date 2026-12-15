"""The LLM provider switch and the Anthropic -> xAI translation. No network: every HTTP call is mocked."""
import json
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import requests

import config
import llm
from agent import SYSTEM_PROMPT, TOOLS, Trader
from llm import Block, XAIClient, make_client, normalize_provider
from test_session import FakeBroker, _Book


class FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class Recorder:
    """Stand-in for requests.post that replays scripted responses and records calls."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def responses_body(*items):
    return {"status": "completed", "output": list(items)}


def fn_call(call_id, name, args):
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": json.dumps(args)}


def text_msg(text):
    return {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": text}]}


def chat_body(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg, "finish_reason": "tool_calls" if tool_calls else "stop"}]}


def create(client, messages, **kw):
    return client.messages.create(model="grok-4.7", max_tokens=100, system="SYS", tools=TOOLS,
                                  messages=messages, **kw)


class ProviderSwitchTests(unittest.TestCase):
    def test_defaults_are_anthropic_and_grok_4_7(self):
        self.assertEqual(normalize_provider(None), "anthropic")
        self.assertEqual(normalize_provider(""), "anthropic")
        self.assertEqual(normalize_provider(" XAI "), "xai")
        self.assertEqual(normalize_provider("grok"), "xai")
        with self.assertRaises(ValueError):
            normalize_provider("openai")

    def test_config_defaults_with_env_unset(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("LLM_PROVIDER", "XAI_MODEL", "XAI_API_KEY", "CLAUDE_MODEL", "MAX_OUTPUT_TOKENS",
                            "XAI_API_MODE", "XAI_BASE_URL")}
        code = ("import config;print(config.LLM_PROVIDER, config.MODEL, config.MAX_OUTPUT_TOKENS, "
                "config.XAI_MODEL, config.XAI_BASE_URL, config.XAI_API_MODE)")
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                             cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))).stdout.split()
        self.assertEqual(out, ["anthropic", "claude-sonnet-5-5", "2000", "grok-4.7",
                               "https://api.x.ai/v1", "responses"])

    def test_config_with_xai_selected(self):
        env = dict(os.environ, LLM_PROVIDER="xai")
        env.pop("XAI_MODEL", None)
        env.pop("MAX_OUTPUT_TOKENS", None)
        code = "import config;print(config.LLM_PROVIDER, config.MODEL, config.MAX_OUTPUT_TOKENS)"
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                             cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))).stdout.split()
        self.assertEqual(out, ["xai", "grok-4.7", "8000"])

    def test_make_client_anthropic_is_the_sdk_client(self):
        with patch("config.LLM_PROVIDER", "anthropic"), patch("config.ANTHROPIC_KEY", "k"), \
                patch("anthropic.Anthropic") as sdk:
            client = make_client()
        sdk.assert_called_once_with(api_key="k")
        self.assertIs(client, sdk.return_value)

    def test_make_client_xai(self):
        with patch("config.LLM_PROVIDER", "xai"), patch("config.XAI_KEY", "k"), \
                patch("config.XAI_BASE_URL", "https://api.x.ai/v1"), patch("config.XAI_API_MODE", "chat"):
            client = make_client()
        self.assertIsInstance(client, XAIClient)
        self.assertEqual((client.api_key, client.base_url, client.api_mode),
                         ("k", "https://api.x.ai/v1", "chat"))

    def test_required_key_follows_provider(self):
        with patch("config.ANTHROPIC_KEY", "a"), patch("config.XAI_KEY", ""):
            with patch("config.LLM_PROVIDER", "anthropic"):
                self.assertEqual((llm.api_key_for(), llm.key_env_name()), ("a", "ANTHROPIC_API_KEY"))
            with patch("config.LLM_PROVIDER", "xai"):
                self.assertEqual((llm.api_key_for(), llm.key_env_name()), ("", "XAI_API_KEY"))

    def test_trader_builds_its_client_from_the_provider(self):
        with patch("config.LLM_PROVIDER", "xai"), patch("config.XAI_KEY", "k"):
            trader = Trader(broker=FakeBroker([]))
        self.assertIsInstance(trader.client, XAIClient)

    def test_bad_api_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            XAIClient(api_key="k", api_mode="nope")


class ResponsesTranslationTests(unittest.TestCase):
    def test_request_shape(self):
        post = Recorder(FakeResp(200, responses_body(text_msg("ok"))))
        client = XAIClient("secret", post=post)
        create(client, [{"role": "user", "content": "hello"}])
        call = post.calls[0]
        self.assertEqual(call["url"], "https://api.x.ai/v1/responses")
        self.assertEqual(call["headers"]["Authorization"], "Bearer secret")
        body = call["json"]
        self.assertEqual(body["model"], "grok-4.7")
        self.assertEqual(body["instructions"], "SYS")
        self.assertEqual(body["max_output_tokens"], 100)
        self.assertEqual(body["input"], [{"role": "user", "content": "hello"}])
        self.assertFalse(body["store"])
        self.assertEqual([t["name"] for t in body["tools"]], [t["name"] for t in TOOLS])
        first = body["tools"][0]
        self.assertEqual(first["type"], "function")
        self.assertEqual(first["parameters"], TOOLS[0]["input_schema"])
        self.assertEqual(first["description"], TOOLS[0]["description"])

    def test_every_real_tool_is_translated_with_its_schema(self):
        post = Recorder(FakeResp(200, responses_body(text_msg("ok"))))
        create(XAIClient("k", post=post), [{"role": "user", "content": "x"}])
        sent = {t["name"]: t for t in post.calls[0]["json"]["tools"]}
        for tool in TOOLS:
            self.assertEqual(sent[tool["name"]]["parameters"], tool["input_schema"])

    def test_function_call_reply_becomes_tool_use_blocks(self):
        post = Recorder(FakeResp(200, responses_body(
            text_msg("Taking SPY."),
            fn_call("call_1", "place_order", {"symbol": "SPY", "qty": 5, "side": "buy", "stop": 99.0,
                                              "reason": "ORB"}))))
        reply = create(XAIClient("k", post=post), [{"role": "user", "content": "go"}])
        self.assertEqual(reply.stop_reason, "tool_use")
        self.assertEqual([b.type for b in reply.content], ["text", "tool_use"])
        self.assertEqual(reply.content[0].text, "Taking SPY.")
        block = reply.content[1]
        self.assertEqual((block.id, block.name), ("call_1", "place_order"))
        self.assertEqual(block.input, {"symbol": "SPY", "qty": 5, "side": "buy", "stop": 99.0, "reason": "ORB"})

    def test_text_only_reply_ends_the_turn(self):
        post = Recorder(FakeResp(200, responses_body(text_msg("Nothing to do."))))
        reply = create(XAIClient("k", post=post), [{"role": "user", "content": "go"}])
        self.assertEqual(reply.stop_reason, "end_turn")
        self.assertEqual(reply.content[0].text, "Nothing to do.")

    def test_history_with_tool_use_and_results_is_translated(self):
        post = Recorder(FakeResp(200, responses_body(text_msg("done"))))
        sdk_style_assistant = [SimpleNamespace(type="text", text="Checking."),
                               SimpleNamespace(type="tool_use", id="c1", name="get_quote", input={"symbol": "SPY"})]
        messages = [
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": sdk_style_assistant},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1",
                                          "content": '{"bid": 1}'}]},
        ]
        create(XAIClient("k", post=post), messages)
        self.assertEqual(post.calls[0]["json"]["input"], [
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": "Checking."},
            {"type": "function_call", "call_id": "c1", "name": "get_quote", "arguments": '{"symbol": "SPY"}'},
            {"type": "function_call_output", "call_id": "c1", "output": '{"bid": 1}'},
        ])

    def test_parallel_calls_and_bad_arguments(self):
        post = Recorder(FakeResp(200, responses_body(
            fn_call("a", "get_quote", {"symbol": "SPY"}),
            {"type": "function_call", "call_id": "b", "name": "get_news", "arguments": "{not json"},
            {"type": "function_call", "call_id": "c", "name": "get_account", "arguments": ""})))
        reply = create(XAIClient("k", post=post), [{"role": "user", "content": "go"}])
        self.assertEqual([(b.id, b.input) for b in reply.content],
                         [("a", {"symbol": "SPY"}), ("b", {}), ("c", {})])


class ChatTranslationTests(unittest.TestCase):
    def test_request_and_reply(self):
        call = {"id": "t1", "type": "function",
                "function": {"name": "get_quote", "arguments": '{"symbol": "QQQ"}'}}
        post = Recorder(FakeResp(200, chat_body("Looking.", [call])))
        client = XAIClient("k", api_mode="chat", post=post)
        reply = create(client, [{"role": "user", "content": "go"}])
        sent = post.calls[0]
        self.assertEqual(sent["url"], "https://api.x.ai/v1/chat/completions")
        self.assertEqual(sent["json"]["messages"], [{"role": "system", "content": "SYS"},
                                                    {"role": "user", "content": "go"}])
        self.assertEqual(sent["json"]["max_completion_tokens"], 100)
        self.assertEqual(sent["json"]["tools"][0]["function"]["parameters"], TOOLS[0]["input_schema"])
        self.assertEqual(reply.stop_reason, "tool_use")
        self.assertEqual([b.type for b in reply.content], ["text", "tool_use"])
        self.assertEqual((reply.content[1].id, reply.content[1].name, reply.content[1].input),
                         ("t1", "get_quote", {"symbol": "QQQ"}))

    def test_history_round_trip(self):
        post = Recorder(FakeResp(200, chat_body("fine")))
        messages = [
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": [Block("tool_use", id="t1", name="get_quote", input={"symbol": "QQQ"})]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "{}"}]},
        ]
        reply = create(XAIClient("k", api_mode="chat", post=post), messages)
        out = post.calls[0]["json"]["messages"]
        self.assertEqual(out[2], {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "get_quote", "arguments": '{"symbol": "QQQ"}'}}]})
        self.assertEqual(out[3], {"role": "tool", "tool_call_id": "t1", "content": "{}"})
        self.assertEqual(reply.stop_reason, "end_turn")


class ErrorTests(unittest.TestCase):
    def test_http_error_raises_with_status_and_message_but_never_the_key(self):
        post = Recorder(FakeResp(401, {"error": {"message": "Incorrect API key provided"}}))
        client = XAIClient("sk-super-secret", post=post)
        with self.assertRaises(RuntimeError) as ctx:
            create(client, [{"role": "user", "content": "go"}])
        self.assertIn("401", str(ctx.exception))
        self.assertIn("Incorrect API key", str(ctx.exception))
        self.assertNotIn("sk-super-secret", str(ctx.exception))
        self.assertEqual(len(post.calls), 1)  # a 401 is not retried

    def test_retries_transient_errors_then_succeeds(self):
        post = Recorder(FakeResp(429, {"error": "slow down"}), requests.ConnectionError("boom"),
                        FakeResp(200, responses_body(text_msg("ok"))))
        sleeps = []
        client = XAIClient("k", post=post, sleep=sleeps.append)
        reply = create(client, [{"role": "user", "content": "go"}])
        self.assertEqual(reply.content[0].text, "ok")
        self.assertEqual(len(post.calls), 3)
        self.assertEqual(sleeps, [1, 2])

    def test_gives_up_after_the_retries(self):
        post = Recorder(*[FakeResp(503, {"error": {"message": "overloaded"}}) for _ in range(3)])
        client = XAIClient("k", post=post, sleep=lambda s: None)
        with self.assertRaisesRegex(RuntimeError, "503"):
            create(client, [{"role": "user", "content": "go"}])
        self.assertEqual(len(post.calls), 3)

    def test_body_level_error_raises(self):
        post = Recorder(FakeResp(200, {"error": {"message": "model not found"}, "output": []}))
        with self.assertRaisesRegex(RuntimeError, "model not found"):
            create(XAIClient("k", post=post), [{"role": "user", "content": "go"}])


class TraderOnGrokTests(_Book):
    """The real agent loop, run against a mocked xAI endpoint."""

    CLOCK = {"now": "2026-12-10T14:00:00+00:00", "next_close": "2026-12-10T21:00:00+00:00"}

    def test_tool_round_trip_and_finish_cycle(self):
        post = Recorder(
            FakeResp(200, responses_body(text_msg("Check SPY first."),
                                         fn_call("c1", "get_quote", {"symbol": "SPY"}))),
            FakeResp(200, responses_body(fn_call("c2", "finish_cycle", {
                "summary": "sat out", "notes": "watch SPY", "declined": "book is full"}))),
        )
        logs = []
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            trader = Trader(broker=FakeBroker([]), client=XAIClient("k", post=post))
            messages = [{"role": "user", "content": "go"}]
            trader._converse(self.CLOCK, messages)
        self.assertEqual(len(post.calls), 2)
        first, second = (c["json"] for c in post.calls)
        self.assertEqual(first["instructions"], SYSTEM_PROMPT)
        self.assertEqual(len(first["tools"]), len(TOOLS))
        outputs = [i for i in second["input"] if i.get("type") == "function_call_output"]
        self.assertEqual(outputs[0]["call_id"], "c1")
        self.assertEqual(json.loads(outputs[0]["output"])["symbol"], "SPY")
        self.assertEqual(trader.notes, "watch SPY")
        self.assertEqual(trader._last_decline, "book is full")
        kinds = [k for k, _ in logs]
        self.assertIn("thought", kinds)
        self.assertIn("summary", kinds)

    def test_cycle_logs_an_error_event_when_xai_fails(self):
        post = Recorder(FakeResp(400, {"error": {"message": "Your credit balance is too low"}}))
        logs = []
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            trader = Trader(broker=FakeBroker([]), client=XAIClient("k", post=post))
            trader.cycle(self.CLOCK)
        errors = [d for k, d in logs if k == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("400", errors[0]["error"])
        self.assertIn("credit balance is too low", errors[0]["error"])
        self.assertTrue(any(k == "declined" for k, _ in logs))


if __name__ == "__main__":
    unittest.main()

