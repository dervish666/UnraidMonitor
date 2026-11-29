"""The setup wizard's AI classifier gets a model id the provider accepts.

main.py used to build AnthropicProvider(model="haiku"). The Messages API
rejects a bare family name, so every wizard run fell back to name patterns.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.container_classifier import ContainerClassification, ContainerClassifier


def _settings(anthropic_key=None, openai_key=None):
    return SimpleNamespace(anthropic_api_key=anthropic_key, openai_api_key=openai_key)


def _anthropic_reply(text: str) -> MagicMock:
    block = MagicMock()
    block.type = "text"
    block.text = text
    reply = MagicMock()
    reply.content = [block]
    reply.stop_reason = "end_turn"
    reply.usage = MagicMock(input_tokens=1, output_tokens=1,
                            cache_read_input_tokens=0, cache_creation_input_tokens=0)
    return reply


@pytest.mark.asyncio
async def test_wizard_classifier_sends_a_resolved_model_id(tmp_path):
    from src.main import build_wizard_provider

    client = MagicMock()
    client.messages.create = AsyncMock(return_value=_anthropic_reply(
        '[{"name": "mystery", "categories": ["watched"], "description": "x"}]'
    ))
    with patch("src.main.anthropic.AsyncAnthropic", return_value=client):
        provider = build_wizard_provider(_settings(anthropic_key="sk-ant-test"), data_dir=str(tmp_path))

    assert provider is not None
    classifier = ContainerClassifier(provider=provider)
    unclassified = [ContainerClassification(name="mystery", image="acme/mystery:1")]
    result = await classifier.classify_batch_with_ai(unclassified)

    model = client.messages.create.await_args.kwargs["model"]
    assert model != "haiku"
    assert model.startswith("claude-haiku-")
    assert result[0].ai_suggested is True


def test_wizard_uses_openai_when_it_is_the_only_key(tmp_path):
    from src.main import build_wizard_provider

    provider = build_wizard_provider(_settings(openai_key="sk-test"), data_dir=str(tmp_path))

    assert provider is not None
    assert provider.provider_name == "openai"


def test_wizard_has_no_provider_without_keys(tmp_path):
    from src.main import build_wizard_provider

    assert build_wizard_provider(_settings(), data_dir=str(tmp_path)) is None
