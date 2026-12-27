# Managed by Ansible. Local changes will be overwritten.
#
# LiteLLM hook that picks another model when a local one can't take a request.
# It acts on two problems only: the worker doesn't answer, or the prompt and reply do not fit.
# Errors from a worker that is up go back to the client unchanged.
#
# LiteLLM's own fallbacks are not used.
# They fire on almost any error and ignore which models the key may use.
# This hook runs before routing and checks every candidate against the key.
import json
import logging
import re
from pathlib import Path

import httpx
import litellm
from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy.auth.auth_checks import can_key_call_model

log = logging.getLogger("persona.fallback")

# LiteLLM loads hooks by file path, so persona.py may not be importable as a module.
CONFIG = json.loads((Path(__file__).parent / "persona.json").read_text())

FOOTER = "\n\n_Answered by {}: {}._"
FOOTER_RE = re.compile(r"\n\n_Answered by [a-z0-9-]+: [^\n]*\._\s*$")

# llama-swap answers /health even while a model loads, so a swap never looks like a dead worker.
PROBE = httpx.AsyncClient(timeout=2, limits=httpx.Limits(max_keepalive_connections=0))

# shortcut: LiteLLM only estimates tokens for local models, so leave 10% spare.
# Use llama-server's /tokenize if prompts still overflow.
CONTEXT_SHARE = 0.9


async def _online(api_base):
    try:
        return (await PROBE.get(api_base.removesuffix("/v1") + "/health")).is_success
    except httpx.HTTPError:
        return False


def _tokens(data, alias):
    """Estimate the prompt size, including tools and the persona added later."""
    surface = CONFIG["surfaces"].get(alias) or {}
    persona = "\n\n".join(surface.get(tier) or "" for tier in ("system", "shareable", "private"))
    return litellm.token_counter(
        messages=data["messages"], tools=data.get("tools"), use_default_image_token_count=True
    ) + litellm.token_counter(text=persona)


def _strip_footer(message):
    """Remove an earlier footer, so models don't see it and copy it."""
    if message.get("role") == "assistant" and isinstance(message.get("content"), str):
        return {**message, "content": FOOTER_RE.sub("", message["content"])}
    return message


def _footer(data):
    # A footer would break a reply that has to be valid JSON
    return None if data.get("response_format") else (data.get("metadata") or {}).get("fallback_footer")


class Fallback(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        from litellm.proxy.proxy_server import llm_router

        if call_type != "acompletion" or not isinstance(data.get("messages"), list):
            return None
        data["messages"] = [_strip_footer(m) for m in data["messages"]]

        def deployment(name):
            return next(iter(llm_router.get_model_list(model_name=name) or []), None)

        online = {}
        tokens = _tokens(data, user_api_key_dict.key_alias)
        # The context window holds the reply as well as the prompt
        reply = data.get("max_completion_tokens") or data.get("max_tokens") or 0

        async def problem(name):
            target = deployment(name)
            info = target.get("model_info") or {}
            if not info.get("private_ok"):
                return None  # cloud
            base = target["litellm_params"]["api_base"]
            if base not in online:
                online[base] = await _online(base)
            if not online[base]:
                return f"{name} is offline"
            if tokens + reply > info["max_input_tokens"] * CONTEXT_SHARE:
                return f"the prompt and reply do not fit in {name}"
            return None

        requested = data.get("model")
        if deployment(requested) is None:
            return data
        reason = await problem(requested)
        if reason is None:
            return data

        for name in (deployment(requested).get("model_info") or {}).get("fallbacks") or []:
            try:
                await can_key_call_model(name, None, user_api_key_dict, llm_router)
            except Exception:
                continue  # this key may not use it
            if await problem(name) is None:
                alias = user_api_key_dict.key_alias
                log.info("fallback key=%s from=%s to=%s reason=%s", alias, requested, name, reason)
                data["model"] = name
                if (CONFIG["surfaces"].get(alias) or {}).get("footer", True):
                    data.setdefault("metadata", {})["fallback_footer"] = FOOTER.format(name, reason)
                return data

        code = 503 if reason.endswith("is offline") else 400
        raise HTTPException(code, f"{reason}, and no fallback can take this request")

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        footer = _footer(data)
        for choice in getattr(response, "choices", []) if footer else []:
            if choice.finish_reason != "tool_calls" and choice.message.content:
                choice.message.content += footer
        return response

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
        footer = _footer(request_data)
        async for chunk in response:
            choices = getattr(chunk, "choices", None)
            if footer and choices and choices[0].finish_reason:
                # Clients stop reading text at finish_reason, so the footer goes just before it
                if choices[0].finish_reason != "tool_calls":
                    extra = chunk.model_copy(deep=True)
                    extra.choices[0].finish_reason = None
                    extra.choices[0].delta.content = footer
                    # A copy would send the final chunk's tool calls and usage a second time
                    extra.choices[0].delta.tool_calls = None
                    extra.usage = None
                    yield extra
                footer = None
            yield chunk


proxy_handler_instance = Fallback()
