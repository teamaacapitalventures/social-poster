"""Claude calls with JSON-schema structured output."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import anthropic

from .settings import PROMPTS_DIR


class LLMError(RuntimeError):
    pass


_client = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(max_retries=4)
    return _client


def prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text()


def image_block(path: Path) -> dict:
    media = "image/jpeg" if path.suffix.lower() in (".jpg", ".jpeg") else "image/png"
    return {"type": "image", "source": {"type": "base64", "media_type": media,
                                        "data": base64.standard_b64encode(path.read_bytes()).decode()}}


def structured(s, *, system: str, content: list | str, schema: dict, effort: str = "high",
               max_tokens: int = 16000) -> dict:
    """One request; returns the parsed JSON object. Raises LLMError on refusal, truncation or bad JSON."""
    kwargs = dict(
        model=s.c("llm.model", "claude-opus-5-5"),
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": content}],
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
    )
    try:
        # Server-side fallback: if the model declines (e.g. a false positive on violent game footage),
        # the API retries on a fallback model inside the same call.
        resp = client().beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
    except anthropic.BadRequestError as e:
        if "fallback" not in str(e).lower():
            raise
        resp = client().messages.create(**kwargs)
    if resp.stop_reason == "refusal":
        raise LLMError(f"model declined: {getattr(resp.stop_details, 'category', None)}")
    if resp.stop_reason == "max_tokens":
        raise LLMError("response hit max_tokens")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise LLMError(f"invalid JSON from model: {e}") from e
