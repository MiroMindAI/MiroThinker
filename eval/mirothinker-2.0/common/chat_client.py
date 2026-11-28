"""OpenAI-compatible Chat Completions client for single-turn evaluation and LLM judges."""

from __future__ import annotations

import dataclasses
import http.client
import json
import time
import urllib.error
import urllib.request

from .stats import safe_name

RESERVED_FIELDS = ("model", "messages", "n", "stream")


@dataclasses.dataclass(frozen=True)
class ModelEndpoint:
    name: str
    api_base: str
    api_key: str | None = None
    label: str | None = None

    @property
    def slug(self) -> str:
        return safe_name(self.label or self.name)


class ChatError(RuntimeError):
    def __init__(self, message: str, category: str):
        super().__init__(message)
        self.category = category


class JudgeError(RuntimeError):
    """Judge call failed or returned an empty/truncated reply; task stays ungraded for resume."""


def post_chat(endpoint: ModelEndpoint, payload: dict, timeout: float = 7200.0) -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": "openai-python/1.0"}
    if endpoint.api_key:
        headers["Authorization"] = "Bearer " + endpoint.api_key
    request = urllib.request.Request(
        endpoint.api_base.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        category = "model_service" if exc.code in (408, 429) or exc.code >= 500 else "harness"
        raise ChatError(f"HTTP {exc.code} from {endpoint.api_base}: {exc.read()[:300]!r}", category) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise ChatError(f"cannot reach {endpoint.api_base}: {type(exc).__name__}: {exc}", "model_service") from exc
    try:
        data = json.loads(body)
        message = data["choices"][0]["message"]
        if not isinstance(message, dict):
            raise TypeError("message is not an object")
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ChatError(f"unreadable reply from {endpoint.api_base}: {body[:300]!r}", "model_service") from exc
    finish = data["choices"][0].get("finish_reason")
    if not (message.get("content") or message.get("reasoning_content") or message.get("reasoning")) and finish not in (
        "stop",
        "length",
        "content_filter",
    ):
        raise ChatError(f"empty reply with finish_reason={finish!r} from {endpoint.api_base}", "model_service")
    return data


def preflight_endpoint(endpoint: ModelEndpoint, sampling: dict) -> dict:
    """Verify the served model exists, max_model_len >= max_tokens, and reasoning parser status."""
    reserved = sorted(set(sampling) & set(RESERVED_FIELDS))
    if reserved:
        raise ValueError(f"sampling must not override reserved request fields: {reserved}")
    report: dict = {}
    headers = {"Authorization": "Bearer " + endpoint.api_key} if endpoint.api_key else {}
    try:
        req = urllib.request.Request(endpoint.api_base.rstrip("/") + "/models", headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            served = {m.get("id"): m for m in json.load(resp).get("data") or []}
    except (OSError, ValueError, http.client.HTTPException) as exc:
        served = {}
        report["models_error"] = f"{type(exc).__name__}: {exc}"
    limit = (served.get(endpoint.name) or {}).get("max_model_len")
    want = sampling.get("max_tokens")
    report["max_model_len"] = limit
    if isinstance(limit, int) and isinstance(want, int) and want >= limit:
        raise ValueError(
            f"{endpoint.name} serves max_model_len={limit}, below max_tokens={want}; "
            "serve with a larger --max-model-len / --context-length"
        )
    probe_sampling = {k: v for k, v in sampling.items() if k != "max_tokens"}
    reply = post_chat(
        endpoint,
        {
            "model": endpoint.name,
            "max_tokens": 256,
            "messages": [{"role": "user", "content": "Reply with the single word OK."}],
            **probe_sampling,
        },
        timeout=120,
    )
    message = reply["choices"][0]["message"]
    return {
        **report,
        "model": reply.get("model"),
        "content": message.get("content"),
        "reasoning_split": bool(message.get("reasoning_content") or message.get("reasoning")),
    }


def judge_chat(judge: dict, messages: list[dict]) -> dict:
    """Single LLM-judge chat completion with exponential backoff retries.

    Empty or length-truncated replies are treated as judge failures (never converted into a 0 score).
    """
    api_base = str(judge.get("api_base") or "").rstrip("/")
    if not api_base:
        raise JudgeError("judge.api_base is required")
    payload = {
        "model": judge.get("model"),
        "messages": messages,
        "temperature": float(judge.get("temperature", 0.0)),
        "max_tokens": int(judge.get("max_tokens", 16)),
        **(judge.get("extra_body") or {}),
    }
    headers = {"Content-Type": "application/json", "User-Agent": "openai-python/1.0"}
    if judge.get("api_key"):
        headers["Authorization"] = "Bearer " + str(judge["api_key"])
    attempts, last = int(judge.get("attempts", 3)), None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            api_base + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=float(judge.get("timeout_s", 300))) as resp:
                data = json.loads(resp.read())
            choice = data["choices"][0]
            text = (choice.get("message") or {}).get("content")
            if not (text or "").strip() or choice.get("finish_reason") == "length":
                raise ValueError(
                    f"judge reply empty or truncated (finish_reason={choice.get('finish_reason')!r}): "
                    f"{json.dumps(data)[:300]}"
                )
            return {
                "text": text,
                "model": data.get("model") or payload["model"],
                "usage": data.get("usage"),
                "attempt": attempt,
            }
        except urllib.error.HTTPError as exc:
            last = f"judge HTTP {exc.code}: {exc.read()[:300]!r}"
        except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            last = f"judge call failed: {type(exc).__name__}: {exc}"
        if attempt < attempts:
            time.sleep(min(60.0, 5.0 * 2 ** (attempt - 1)))
    raise JudgeError(last or "judge call failed")
