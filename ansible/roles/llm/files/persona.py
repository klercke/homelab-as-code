# Managed by Ansible. Local changes will be overwritten.
#
# LiteLLM hook that gives every client the same persona (Huginn).
# Prompts are assembled by the llm role from prompts/ in hlac into
# persona.json next to this file.
# The calling key's alias picks the surface; keys with no surface pass through untouched.
#
# Context comes in two tiers.
# Shareable context goes to every model, cloud included.
# Private context and the user's name go only to deployments whose model_info
# sets private_ok, which litellm.yaml does for local models only.
# The hook runs once per attempt, after the router has picked a deployment,
# so a request that falls back from a local model to a cloud one loses the
# private tier on the way.
# Anything without the flag counts as cloud.
import json
import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from litellm.integrations.custom_logger import CustomLogger

# LiteLLM leaves third-party loggers unconfigured, so give this one a handler
# to make the tier decisions show up in the container log.
log = logging.getLogger("persona")
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False

CONFIG = json.loads((Path(__file__).parent / "persona.json").read_text())
TZ = ZoneInfo(CONFIG["timezone"])

# Sent by Open WebUI with ENABLE_FORWARD_USER_INFO_HEADERS=true
USER_NAME_HEADER = "x-openwebui-user-name"

CHAT_CALL_TYPES = ("completion", "acompletion")


def _metadata(kwargs):
    """The router's metadata dict, wherever this call type keeps it."""
    for key in ("metadata", "litellm_metadata"):
        if isinstance(kwargs.get(key), dict):
            return kwargs[key]
    return {}


def _headers(kwargs):
    """Request headers, lower-cased, wherever this LiteLLM version keeps them."""
    for container in (kwargs.get("proxy_server_request"), kwargs.get("metadata"), kwargs.get("litellm_metadata")):
        if isinstance(container, dict) and isinstance(container.get("headers"), dict):
            return {str(k).lower(): v for k, v in container["headers"].items()}
    return {}


def _prepend(messages, text):
    """Put text at the start of the first system message, adding one if needed.

    Merging instead of adding a second system message matters: several local
    chat templates reject or mangle more than one.
    Builds new objects rather than editing the caller's, because the router
    reuses the original messages for the next fallback attempt.
    """
    if messages and messages[0].get("role") in ("system", "developer"):
        first = dict(messages[0])
        content = first.get("content")
        if isinstance(content, list):
            first["content"] = [{"type": "text", "text": text}] + content
        elif content:
            first["content"] = f"{text}\n\n{content}"
        else:
            first["content"] = text
        return [first] + messages[1:]
    return [{"role": "system", "content": text}] + messages


class Persona(CustomLogger):
    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        if getattr(call_type, "value", call_type) not in CHAT_CALL_TYPES:
            return None
        messages = kwargs.get("messages")
        metadata = _metadata(kwargs)
        # Set by the proxy from the authenticated key; clients can't forge it.
        alias = metadata.get("user_api_key_alias") or ""
        surface = CONFIG["surfaces"].get(alias)
        if not surface or not isinstance(messages, list):
            return None

        model_info = metadata.get("model_info") or {}
        private_ok = model_info.get("private_ok") is True
        name = _headers(kwargs).get(USER_NAME_HEADER) if private_ok else None

        parts = [surface["system"], surface["shareable"]]
        if private_ok:
            parts.append(surface["private"])
        text = "\n\n".join(p for p in parts if p)
        text = text.replace("{{USER_NAME}}", name or "the user")
        # Only the date by default, so the prompt stays the same all day and
        # prompt caches, both cloud and local, can reuse it.
        # Surfaces with clock set also get the time, at the cost of the cache.
        now = datetime.now(TZ)
        text += f"\n\nCurrent date: {now:%A, %B} {now.day}, {now:%Y}"
        if surface.get("clock"):
            hour = now.hour % 12 or 12
            text += f"\nCurrent time: {hour}:{now:%M %p %Z}"

        log.info(
            "persona applied surface=%s model=%s private=%s",
            alias,
            kwargs.get("model"),
            private_ok,
        )
        return {**kwargs, "messages": _prepend(messages, text)}


proxy_handler_instance = Persona()
