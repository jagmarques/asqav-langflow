"""Unit tests for the Asqav Sign Action Langflow component.

The asqav SDK is mocked so no real API calls are made, mirroring the
mocking style of the asqav-activepieces and asqav-flowise node tests:
stub init / Agent.create / agent.sign, then assert the component wires
them together and returns the receipt fields.
"""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock

import pytest

import asqav_langflow.sign_action as sign_action
from asqav_langflow.sign_action import AsqavSignActionComponent


@pytest.fixture
def mock_asqav(monkeypatch: pytest.MonkeyPatch):
    """Install a fake `asqav` module with init / Agent.create / sign."""
    if hasattr(sign_action, "_AGENT_CACHE"):
        sign_action._AGENT_CACHE.clear()
        sign_action._ACTIVE_KEY_HASH = None
    sign_mock = MagicMock(
        return_value=MagicMock(
            signature_id="sig_test_12345",
            action_id="act_test_67890",
            verification_url="https://asqav.com/verify/sig_test_12345",
            timestamp=1748476800.0,
            algorithm="ml-dsa-65",
            policy_decision="permit",
        )
    )
    agent = MagicMock()
    agent.sign = sign_mock

    create_mock = MagicMock(return_value=agent)
    init_mock = MagicMock()

    fake = types.ModuleType("asqav")
    fake.init = init_mock
    fake.Agent = MagicMock()
    fake.Agent.create = create_mock
    monkeypatch.setitem(sys.modules, "asqav", fake)

    return types.SimpleNamespace(
        init=init_mock,
        create=create_mock,
        sign=sign_mock,
        agent=agent,
    )


def _make(**attrs) -> AsqavSignActionComponent:
    comp = AsqavSignActionComponent()
    for key, value in attrs.items():
        setattr(comp, key, value)
    return comp


def test_signs_and_returns_receipt_fields(mock_asqav):
    comp = _make(
        api_key="sk_live_xxx",
        agent_name="langflow",
        action_type="api:call",
        context='{"model":"gpt-4"}',
    )

    result = comp.build_receipt()

    # SDK was wired correctly: init -> Agent.create -> sign.
    mock_asqav.init.assert_called_once_with(api_key="sk_live_xxx")
    mock_asqav.create.assert_called_once_with("langflow")
    mock_asqav.sign.assert_called_once_with(
        action_type="api:call",
        context={"model": "gpt-4"},
    )

    # Receipt fields are surfaced on the returned Data.
    assert result.data["signature_id"] == "sig_test_12345"
    assert result.data["action_id"] == "act_test_67890"
    assert result.data["verification_url"] == "https://asqav.com/verify/sig_test_12345"
    assert result.data["timestamp"] == 1748476800.0
    assert result.data["algorithm"] == "ml-dsa-65"
    assert result.data["policy_decision"] == "permit"
    assert comp.status == "Signed: sig_test_12345"


def test_accepts_context_dict(mock_asqav):
    comp = _make(
        api_key="sk_live_xxx",
        action_type="tool:invoke",
        context={"foo": "bar"},
    )

    result = comp.build_receipt()

    mock_asqav.sign.assert_called_once_with(
        action_type="tool:invoke",
        context={"foo": "bar"},
    )
    assert result.data["signature_id"] == "sig_test_12345"


def test_empty_context_defaults_to_empty_dict(mock_asqav):
    comp = _make(api_key="sk_live_xxx", action_type="api:call", context="")
    comp.build_receipt()
    mock_asqav.sign.assert_called_once_with(action_type="api:call", context={})


def test_default_agent_name(mock_asqav):
    comp = _make(api_key="sk_live_xxx", action_type="api:call")
    comp.build_receipt()
    mock_asqav.create.assert_called_once_with("langflow")


def test_missing_api_key_returns_error_not_raise(mock_asqav):
    comp = _make(action_type="api:call")
    result = comp.build_receipt()
    assert "API key is required" in result.data["error"]
    mock_asqav.init.assert_not_called()


def test_missing_action_type_returns_error(mock_asqav):
    comp = _make(api_key="sk_live_xxx")
    result = comp.build_receipt()
    assert "Action Type" in result.data["error"]


def test_invalid_json_context_returns_error(mock_asqav):
    comp = _make(api_key="sk_live_xxx", action_type="api:call", context="{not json")
    result = comp.build_receipt()
    assert "valid JSON" in result.data["error"]
    mock_asqav.sign.assert_not_called()


def test_sdk_failure_is_reported_not_raised(mock_asqav):
    mock_asqav.sign.side_effect = RuntimeError("network down")
    comp = _make(api_key="sk_live_xxx", action_type="api:call")
    result = comp.build_receipt()
    assert "Asqav Sign Action failed" in result.data["error"]
    assert "network down" in result.data["error"]


def _receipt(**overrides):
    fields = {
        "signature_id": "sig_test_12345",
        "action_id": "act_test_67890",
        "verification_url": "https://asqav.com/verify/sig_test_12345",
        "timestamp": 1748476800.0,
        "algorithm": "ml-dsa-65",
        "policy_decision": "permit",
    }
    fields.update(overrides)
    return MagicMock(**fields)


def test_deny_receipt_blocks_action(mock_asqav):
    mock_asqav.sign.return_value = _receipt(policy_decision="deny")
    comp = _make(api_key="sk_live_xxx", action_type="api:call")
    result = comp.build_receipt()
    assert "blocked" in result.data["error"]
    assert "deny" in result.data["error"]
    assert result.data["policy_decision"] == "deny"
    assert result.data["signature_id"] == "sig_test_12345"
    assert "action_id" not in result.data


def test_missing_policy_decision_blocks_action(mock_asqav):
    mock_asqav.sign.return_value = _receipt(policy_decision="")
    comp = _make(api_key="sk_live_xxx", action_type="api:call")
    result = comp.build_receipt()
    assert "blocked" in result.data["error"]
    assert "action_id" not in result.data


def test_camelcase_policy_decision_permit_passes(mock_asqav):
    receipt = _receipt(policy_decision=None, policyDecision="Permit")
    mock_asqav.sign.return_value = receipt
    comp = _make(api_key="sk_live_xxx", action_type="api:call")
    result = comp.build_receipt()
    assert "error" not in result.data
    assert result.data["policy_decision"] == "permit"


def test_different_key_does_not_reuse_cached_agent(mock_asqav):
    _make(api_key="sk_live_aaa", action_type="api:call").build_receipt()
    _make(api_key="sk_live_bbb", action_type="api:call").build_receipt()
    assert mock_asqav.create.call_count == 2
    assert [c.kwargs["api_key"] for c in mock_asqav.init.call_args_list] == [
        "sk_live_aaa",
        "sk_live_bbb",
    ]
    # First key again: cached agent reused, but SDK re-initialised for it.
    _make(api_key="sk_live_aaa", action_type="api:call").build_receipt()
    assert mock_asqav.create.call_count == 2
    assert mock_asqav.sign.call_count == 3
    assert mock_asqav.init.call_args_list[-1].kwargs["api_key"] == "sk_live_aaa"
    assert all("sk_live" not in str(k) for k in sign_action._AGENT_CACHE)


def test_agent_cache_is_bounded(mock_asqav, monkeypatch):
    monkeypatch.setattr(sign_action, "_AGENT_CACHE_MAX", 2)
    for name in ("agent-a", "agent-b", "agent-c"):
        _make(api_key="sk_live_xxx", agent_name=name, action_type="api:call").build_receipt()
    assert len(sign_action._AGENT_CACHE) == 2
    # Least-recently-used entry was evicted, so it is created again.
    _make(api_key="sk_live_xxx", agent_name="agent-a", action_type="api:call").build_receipt()
    assert mock_asqav.create.call_count == 4


def test_component_metadata():
    comp = AsqavSignActionComponent()
    assert comp.display_name == "Asqav Sign Action"
    input_names = [getattr(i, "name", None) for i in comp.inputs]
    assert input_names == ["api_key", "agent_name", "action_type", "context"]
    output_methods = [getattr(o, "method", None) for o in comp.outputs]
    assert output_methods == ["build_receipt"]
