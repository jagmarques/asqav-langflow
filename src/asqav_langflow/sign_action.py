"""Request Asqav signing for configured action data and return selected response fields.

The SDK controls context serialization. Signing failures become Data(error).
Only a receipt whose policy decision is ``permit`` is returned as a successful
receipt; any other decision is blocked locally and returned as Data(error) so
downstream nodes do not act on a denied action.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from typing import Any

from asqav_langflow._compat import (
    Component,
    Data,
    MessageTextInput,
    MultilineInput,
    Output,
    SecretStrInput,
)

# The SDK keeps its client process-global (``asqav.init``), so init, agent
# creation, and signing run under one lock: a concurrent request with a
# different API key cannot swap the global key between init and sign, and a
# cached agent is never signed under another key's client. Agents are cached
# by (hash of API key, agent name); the raw key is never used as a cache key
# or logged. The cache is bounded and evicts least-recently-used entries.
_AGENT_CACHE: OrderedDict[tuple[str, str], Any] = OrderedDict()
_AGENT_CACHE_MAX = 128
_AGENT_CACHE_LOCK = threading.Lock()
_ACTIVE_KEY_HASH: str | None = None


def _get_or_create_agent(asqav: Any, api_key: str, agent_name: str) -> Any:
    """Return the cached agent for this key/name, creating it on a miss.

    Caller must hold ``_AGENT_CACHE_LOCK``. Re-initialises the SDK when the
    cached agent belongs to a different key than the currently active one.
    """
    global _ACTIVE_KEY_HASH
    key_hash = hashlib.sha256(api_key.encode()).hexdigest()
    cache_key = (key_hash, agent_name)
    agent = _AGENT_CACHE.get(cache_key)
    if agent is not None:
        _AGENT_CACHE.move_to_end(cache_key)
        if _ACTIVE_KEY_HASH != key_hash:
            asqav.init(api_key=api_key)
            _ACTIVE_KEY_HASH = key_hash
        return agent
    asqav.init(api_key=api_key)
    _ACTIVE_KEY_HASH = key_hash
    agent = asqav.Agent.create(agent_name)
    _AGENT_CACHE[cache_key] = agent
    while len(_AGENT_CACHE) > _AGENT_CACHE_MAX:
        _AGENT_CACHE.popitem(last=False)
    return agent


def _receipt_policy_decision(receipt: Any) -> str:
    """Normalised policy decision from a receipt, or "" when absent."""
    for attr in ("policy_decision", "policyDecision"):
        value = getattr(receipt, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


class AsqavSignActionComponent(Component):
    """Submit action data to Asqav and return response fields or an error."""

    display_name: str = "Asqav Sign Action"
    description: str = (
        "Request Asqav signing for the configured action and context. "
        "Returns selected response fields only when the receipt policy "
        "decision is permit; otherwise returns error data."
    )
    documentation: str = "https://asqav.com/docs"
    icon: str = "shield-check"
    name: str = "AsqavSignAction"

    inputs = [
        SecretStrInput(
            name="api_key",
            display_name="Asqav API Key",
            info="Your Asqav API key (sk_...). Create one at asqav.com.",
            required=True,
        ),
        MessageTextInput(
            name="agent_name",
            display_name="Agent Name",
            info="Human-readable name for the signing agent.",
            value="langflow",
            required=False,
        ),
        MessageTextInput(
            name="action_type",
            display_name="Action Type",
            info='The action being signed, for example "api:call" or "tool:invoke".',
            required=True,
        ),
        MultilineInput(
            name="context",
            display_name="Context (JSON)",
            info=(
                "Optional JSON object describing the action. The SDK's mode controls "
                "whether the request carries a context hash or the full context."
            ),
            required=False,
        ),
    ]

    outputs = [
        Output(
            display_name="Receipt",
            name="receipt",
            method="build_receipt",
        ),
    ]

    def _parse_context(self) -> dict[str, Any]:
        raw = getattr(self, "context", None)
        if raw is None:
            return {}
        if isinstance(raw, dict):
            return raw
        text = str(raw).strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                'Asqav Sign Action: "Context" must be valid JSON.'
            ) from exc
        if not isinstance(parsed, dict):
            raise ValueError(
                'Asqav Sign Action: "Context" must be a JSON object.'
            )
        return parsed

    def build_receipt(self) -> Data:
        """Initialise the SDK, create an agent, sign, return the receipt.

        Errors are surfaced as a Data payload with an ``error`` key and the
        component ``status`` text rather than propagating as an unhandled
        exception, so a failed signing does not abort the whole flow. A
        receipt whose policy decision is not ``permit`` is likewise blocked
        and surfaced as an error payload instead of a successful receipt.
        """
        import asqav

        api_key = getattr(self, "api_key", None)
        if not api_key:
            return self._error("Asqav Sign Action: an API key is required.")

        action_type = getattr(self, "action_type", None)
        if not action_type:
            return self._error('Asqav Sign Action: "Action Type" is required.')

        agent_name = getattr(self, "agent_name", None) or "langflow"

        try:
            context = self._parse_context()
        except ValueError as exc:
            return self._error(str(exc))

        try:
            with _AGENT_CACHE_LOCK:
                agent = _get_or_create_agent(asqav, api_key, agent_name)
                receipt = agent.sign(action_type=action_type, context=context)
        except Exception as exc:  # noqa: BLE001 - report, do not abort the flow
            return self._error(f"Asqav Sign Action failed: {exc}")

        decision = _receipt_policy_decision(receipt)
        if decision != "permit":
            message = (
                "Asqav Sign Action blocked: policy decision "
                f"{decision or 'missing'} is not permit; action not released."
            )
            self.status = message
            return Data(
                data={
                    "error": message,
                    "policy_decision": decision or None,
                    "signature_id": getattr(receipt, "signature_id", None),
                }
            )

        payload = {
            "signature_id": getattr(receipt, "signature_id", None),
            "action_id": getattr(receipt, "action_id", None),
            "verification_url": getattr(receipt, "verification_url", None),
            "timestamp": getattr(receipt, "timestamp", None),
            "algorithm": getattr(receipt, "algorithm", None),
            "policy_decision": decision,
        }
        self.status = f"Signed: {payload['signature_id']}"
        return Data(data=payload)

    def _error(self, message: str) -> Data:
        self.status = message
        return Data(data={"error": message})
