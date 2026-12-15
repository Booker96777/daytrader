"""LLM provider switch for the stock decision agent.

The agent talks to its model through one small interface, the Anthropic shape:

    client.messages.create(model=..., max_tokens=..., system=..., tools=..., messages=...)

which returns an object with .content (blocks with .type "text" or "tool_use") and
.stop_reason. LLM_PROVIDER=anthropic (the default) hands back the real Anthropic SDK
client, so behavior is unchanged. LLM_PROVIDER=xai returns XAIClient, which keeps the
same interface but sends the conversation to xAI's Grok API (https://api.x.ai/v1),
translating the tools, the assistant tool calls and the tool results both ways. The
agent's prompt, tools, risk checks and decision handling do not know the difference.
"""
import json
import time

import requests

import config

PROVIDERS = ("anthropic", "xai")


class Block:
    """A content block shaped like the Anthropic SDK's text / tool_use blocks."""

    def __init__(self, type, text="", id="", name="", input=None):
        self.type = type
        self.text = text
        self.id = id
        self.name = name
        self.input = input if input is not None else {}

    def __repr__(self):
        return f"Block({self.type!r}, name={self.name!r})"


class Reply:
    def __init__(self, content, stop_reason):
        self.content = content
        self.stop_reason = stop_reason


def _get(obj, key, default=None):
    """Read a field from a dict or an SDK object."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _parse_args(raw):
    """Tool arguments arrive as a JSON string. Bad or empty JSON becomes {} so the
    agent's own validation reports the missing fields back to the model."""
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _text_of(content):
    """Tool results are strings. Anything else is serialized."""
    return content if isinstance(content, str) else json.dumps(content, default=str)


def normalize_provider(value):
    value = (value or "anthropic").strip().lower()
    if value in ("grok", "x.ai"):
        value = "xai"
    if value not in PROVIDERS:
        raise ValueError(f"Unknown LLM_PROVIDER {value!r}. Use 'anthropic' or 'xai'.")
    return value


def api_key_for(provider=None):
    provider = normalize_provider(provider if provider is not None else config.LLM_PROVIDER)
    return config.XAI_KEY if provider == "xai" else config.ANTHROPIC_KEY


def key_env_name(provider=None):
    provider = normalize_provider(provider if provider is not None else config.LLM_PROVIDER)
    return "XAI_API_KEY" if provider == "xai" else "ANTHROPIC_API_KEY"


def make_client(provider=None):
    """Client for the configured provider. Anthropic stays the default."""
    provider = normalize_provider(provider if provider is not None else config.LLM_PROVIDER)
    if provider == "xai":
        return XAIClient(api_key=config.XAI_KEY, base_url=config.XAI_BASE_URL,
                         api_mode=config.XAI_API_MODE)
    import anthropic
    return anthropic.Anthropic(api_key=config.ANTHROPIC_KEY)


class XAIClient:
    """Anthropic-shaped client over xAI's Grok API.

    api_mode "responses" (default) uses POST /v1/responses, xAI's primary API.
    api_mode "chat" uses POST /v1/chat/completions, which xAI marks deprecated but
    still serves. Both use function tools.
    """

    RETRY_STATUSES = (408, 409, 429, 500, 502, 503, 504)

    def __init__(self, api_key, base_url="https://api.x.ai/v1", api_mode="responses",
                 post=None, timeout=120, retries=2, sleep=time.sleep):
        if api_mode not in ("responses", "chat"):
            raise ValueError(f"Unknown XAI_API_MODE {api_mode!r}. Use 'responses' or 'chat'.")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.api_mode = api_mode
        self.timeout = timeout
        self.retries = retries
        self._sleep = sleep
        self._post = post or requests.post
        self.messages = self  # client.messages.create(...)

    # ---- public, Anthropic-shaped ---------------------------------------
    def create(self, model, max_tokens, system, tools, messages, **_ignored):
        if self.api_mode == "chat":
            path, payload = "/chat/completions", self._chat_payload(model, max_tokens, system, tools, messages)
        else:
            path, payload = "/responses", self._responses_payload(model, max_tokens, system, tools, messages)
        body = self._request(path, payload)
        return self._parse_chat(body) if self.api_mode == "chat" else self._parse_responses(body)

    # ---- transport ------------------------------------------------------
    def _request(self, path, payload):
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        url = self.base_url + path
        last = None
        for attempt in range(self.retries + 1):
            try:
                resp = self._post(url, headers=headers, json=payload, timeout=self.timeout)
            except requests.RequestException as e:
                last = RuntimeError(f"xAI API connection error: {type(e).__name__}")
            else:
                if resp.status_code < 400:
                    try:
                        return resp.json()
                    except ValueError:
                        raise RuntimeError("xAI API returned a non-JSON response")
                last = RuntimeError(f"xAI API error {resp.status_code}: {self._error_text(resp)}")
                if resp.status_code not in self.RETRY_STATUSES:
                    raise last
            if attempt < self.retries:
                self._sleep(2 ** attempt)
        raise last

    @staticmethod
    def _error_text(resp):
        try:
            body = resp.json()
        except ValueError:
            return (getattr(resp, "text", "") or "")[:300]
        err = body.get("error", body) if isinstance(body, dict) else body
        if isinstance(err, dict):
            err = err.get("message") or json.dumps(err)
        return str(err)[:300]

    # ---- translation: Anthropic conversation -> xAI ----------------------
    @staticmethod
    def _walk(messages):
        """Yield ("user", text) | ("assistant", text, [calls]) | ("results", [(id, text)])
        from the agent's Anthropic-style history."""
        for m in messages:
            role, content = _get(m, "role"), _get(m, "content")
            if isinstance(content, str):
                yield (role, content, []) if role == "assistant" else ("user", content)
                continue
            blocks = list(content or [])
            if role == "assistant":
                text = "\n".join(_get(b, "text", "") for b in blocks
                                 if _get(b, "type") == "text" and (_get(b, "text", "") or "").strip())
                calls = [(_get(b, "id"), _get(b, "name"), _get(b, "input") or {})
                         for b in blocks if _get(b, "type") == "tool_use"]
                yield ("assistant", text, calls)
            else:
                results = [(_get(b, "tool_use_id"), _text_of(_get(b, "content", "")))
                           for b in blocks if _get(b, "type") == "tool_result"]
                text = "\n".join(_get(b, "text", "") for b in blocks if _get(b, "type") == "text")
                if results:
                    yield ("results", results)
                if text.strip():
                    yield ("user", text)

    def _chat_payload(self, model, max_tokens, system, tools, messages):
        out = [{"role": "system", "content": system}]
        for item in self._walk(messages):
            if item[0] == "user":
                out.append({"role": "user", "content": item[1]})
            elif item[0] == "assistant":
                _, text, calls = item
                msg = {"role": "assistant", "content": text or None}
                if calls:
                    msg["tool_calls"] = [{"id": cid, "type": "function",
                                          "function": {"name": name, "arguments": json.dumps(args)}}
                                         for cid, name, args in calls]
                out.append(msg)
            else:
                out.extend({"role": "tool", "tool_call_id": cid, "content": text}
                           for cid, text in item[1])
        return {"model": model, "max_completion_tokens": max_tokens, "messages": out,
                "tools": [{"type": "function",
                           "function": {"name": t["name"], "description": t.get("description", ""),
                                        "parameters": t["input_schema"]}} for t in tools]}

    def _responses_payload(self, model, max_tokens, system, tools, messages):
        out = []
        for item in self._walk(messages):
            if item[0] == "user":
                out.append({"role": "user", "content": item[1]})
            elif item[0] == "assistant":
                _, text, calls = item
                if text:
                    out.append({"role": "assistant", "content": text})
                out.extend({"type": "function_call", "call_id": cid, "name": name,
                            "arguments": json.dumps(args)} for cid, name, args in calls)
            else:
                out.extend({"type": "function_call_output", "call_id": cid, "output": text}
                           for cid, text in item[1])
        return {"model": model, "max_output_tokens": max_tokens, "instructions": system,
                "input": out, "store": False,
                "tools": [{"type": "function", "name": t["name"],
                           "description": t.get("description", ""),
                           "parameters": t["input_schema"]} for t in tools]}

    # ---- translation: xAI reply -> Anthropic-shaped ----------------------
    @staticmethod
    def _parse_chat(body):
        choices = body.get("choices") or []
        if not choices:
            raise RuntimeError("xAI API returned no choices")
        msg = choices[0].get("message") or {}
        blocks = []
        if (msg.get("content") or "").strip():
            blocks.append(Block("text", text=msg["content"]))
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") or {}
            blocks.append(Block("tool_use", id=call.get("id", ""), name=fn.get("name", ""),
                                input=_parse_args(fn.get("arguments"))))
        has_calls = any(b.type == "tool_use" for b in blocks)
        return Reply(blocks, "tool_use" if has_calls else "end_turn")

    @staticmethod
    def _parse_responses(body):
        if body.get("error"):
            err = body["error"]
            raise RuntimeError(f"xAI API error: {err.get('message') if isinstance(err, dict) else err}")
        if body.get("status") == "failed":
            raise RuntimeError("xAI API error: response failed")
        blocks = []
        for item in body.get("output") or []:
            kind = item.get("type")
            if kind == "message":
                for part in item.get("content") or []:
                    if part.get("type") == "output_text" and (part.get("text") or "").strip():
                        blocks.append(Block("text", text=part["text"]))
            elif kind == "function_call":
                blocks.append(Block("tool_use", id=item.get("call_id") or item.get("id", ""),
                                    name=item.get("name", ""), input=_parse_args(item.get("arguments"))))
        has_calls = any(b.type == "tool_use" for b in blocks)
        return Reply(blocks, "tool_use" if has_calls else "end_turn")

