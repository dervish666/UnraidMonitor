"""Tests for /model command."""

import pytest
from unittest.mock import MagicMock, AsyncMock

from aiogram.types import Message
from src.services.llm.provider import ModelInfo
from src.services.llm.registry import ProviderInfo


class TestModelCommand:
    @pytest.fixture
    def mock_registry(self):
        registry = MagicMock()
        registry.get_current_model.return_value = ("anthropic", "claude-haiku-4-5-20251001")
        registry.get_available_providers.return_value = [
            ProviderInfo(
                name="anthropic",
                display_name="Anthropic",
                available_models=[
                    ModelInfo(id="claude-haiku-4-5-20251001", name="Claude Haiku 4.5", provider="anthropic"),
                    ModelInfo(id="claude-sonnet-4-5-20250929", name="Claude Sonnet 4.5", provider="anthropic"),
                ],
            ),
            ProviderInfo(
                name="openai",
                display_name="OpenAI",
                available_models=[
                    ModelInfo(id="gpt-4o", name="GPT-4o", provider="openai"),
                ],
            ),
        ]
        return registry

    @pytest.mark.asyncio
    async def test_model_command_shows_current_and_providers(self, mock_registry):
        from src.bot.model_command import model_command

        message = MagicMock()
        message.answer = AsyncMock()

        handler = model_command(mock_registry)
        await handler(message)

        message.answer.assert_called_once()
        call_text = message.answer.call_args[0][0]
        assert "claude-haiku" in call_text.lower()

    @pytest.mark.asyncio
    async def test_model_command_no_providers(self, mock_registry):
        from src.bot.model_command import model_command

        mock_registry.get_available_providers.return_value = []
        message = MagicMock()
        message.answer = AsyncMock()

        handler = model_command(mock_registry)
        await handler(message)

        call_text = message.answer.call_args[0][0]
        assert "no ai providers" in call_text.lower()

    @pytest.mark.asyncio
    async def test_model_provider_callback_shows_models(self, mock_registry):
        from src.bot.model_command import model_provider_callback

        callback = MagicMock()
        callback.data = "model:anthropic"
        callback.message = MagicMock(spec=Message)
        callback.message.edit_text = AsyncMock()
        callback.answer = AsyncMock()

        handler = model_provider_callback(mock_registry)
        await handler(callback)

        callback.message.edit_text.assert_called_once()
        call_text = callback.message.edit_text.call_args[0][0]
        assert "Anthropic" in call_text

    @pytest.mark.asyncio
    async def test_model_provider_callback_marks_current(self, mock_registry):
        from src.bot.model_command import model_provider_callback

        callback = MagicMock()
        callback.data = "model:anthropic"
        callback.message = MagicMock(spec=Message)
        callback.message.edit_text = AsyncMock()
        callback.answer = AsyncMock()

        handler = model_provider_callback(mock_registry)
        await handler(callback)

        # Check keyboard buttons for ✓ marker
        call_kwargs = callback.message.edit_text.call_args
        keyboard = call_kwargs[1]["reply_markup"] if "reply_markup" in call_kwargs[1] else call_kwargs.kwargs["reply_markup"]
        button_texts = [row[0].text for row in keyboard.inline_keyboard]
        assert any("✓" in t for t in button_texts)

    @pytest.mark.asyncio
    async def test_model_provider_callback_not_found(self, mock_registry):
        from src.bot.model_command import model_provider_callback

        callback = MagicMock()
        callback.data = "model:nonexistent"
        callback.answer = AsyncMock()

        handler = model_provider_callback(mock_registry)
        await handler(callback)

        callback.answer.assert_called_once_with("Provider not found")

    @pytest.mark.asyncio
    async def test_model_select_callback_switches_model(self, mock_registry):
        from src.bot.model_command import model_select_callback

        callback = MagicMock()
        callback.data = "model_select:openai:gpt-4o"
        callback.message = MagicMock(spec=Message)
        callback.message.edit_text = AsyncMock()
        callback.answer = AsyncMock()

        handler = model_select_callback(mock_registry)
        await handler(callback)

        mock_registry.set_model.assert_called_once_with("openai", "gpt-4o")
        callback.message.edit_text.assert_called_once()

    @pytest.mark.asyncio
    async def test_model_back_callback_shows_providers(self, mock_registry):
        from src.bot.model_command import model_back_callback

        callback = MagicMock()
        callback.message = MagicMock(spec=Message)
        callback.message.edit_text = AsyncMock()
        callback.answer = AsyncMock()

        handler = model_back_callback(mock_registry)
        await handler(callback)

        callback.message.edit_text.assert_called_once()
        call_text = callback.message.edit_text.call_args[0][0]
        assert "claude-haiku" in call_text.lower()

    @pytest.mark.asyncio
    async def test_model_select_invalid_data(self, mock_registry):
        from src.bot.model_command import model_select_callback

        callback = MagicMock()
        callback.data = "model_select:bad"
        callback.answer = AsyncMock()

        handler = model_select_callback(mock_registry)
        await handler(callback)

        callback.answer.assert_called_once_with("Invalid selection")

    @pytest.mark.asyncio
    async def test_model_select_rejects_unknown_provider(self, mock_registry):
        """Spoofed callback with a provider not in the registry must not persist."""
        from src.bot.model_command import model_select_callback

        callback = MagicMock()
        callback.data = "model_select:evil_provider:some-model"
        callback.answer = AsyncMock()

        handler = model_select_callback(mock_registry)
        await handler(callback)

        mock_registry.set_model.assert_not_called()
        callback.answer.assert_called_once_with("Invalid selection")

    @pytest.mark.asyncio
    async def test_model_select_rejects_unknown_model(self, mock_registry):
        """Spoofed callback with a model the provider doesn't offer must not persist."""
        from src.bot.model_command import model_select_callback

        callback = MagicMock()
        callback.data = "model_select:anthropic:not-a-real-model"
        callback.answer = AsyncMock()

        handler = model_select_callback(mock_registry)
        await handler(callback)

        mock_registry.set_model.assert_not_called()
        callback.answer.assert_called_once_with("Invalid selection")

    @pytest.mark.asyncio
    async def test_model_provider_shows_no_tools_marker(self):
        from src.bot.model_command import model_provider_callback

        registry = MagicMock()
        registry.get_current_model.return_value = ("ollama", "llama3:latest")
        registry.get_available_providers.return_value = [
            ProviderInfo(
                name="ollama",
                display_name="Ollama",
                available_models=[
                    ModelInfo(id="llama3:latest", name="Llama 3", provider="ollama", supports_tools=False),
                ],
            ),
        ]

        callback = MagicMock()
        callback.data = "model:ollama"
        callback.message = MagicMock(spec=Message)
        callback.message.edit_text = AsyncMock()
        callback.answer = AsyncMock()

        handler = model_provider_callback(registry)
        await handler(callback)

        call_kwargs = callback.message.edit_text.call_args
        keyboard = call_kwargs[1]["reply_markup"] if "reply_markup" in call_kwargs[1] else call_kwargs.kwargs["reply_markup"]
        button_texts = [row[0].text for row in keyboard.inline_keyboard if row[0].callback_data != "model:back"]
        assert any("no tools" in t for t in button_texts)


def _real_registry(tmp_path):
    from src.services.llm.registry import ProviderRegistry

    return ProviderRegistry(
        anthropic_client=MagicMock(),
        ollama_client=MagicMock(),
        ollama_models=[ModelInfo(
            id="hf.co/Org/Model-GGUF:Q4_K_M", name="Model Q4", provider="ollama",
            supports_tools=True,
        )],
        data_dir=str(tmp_path),
    )


def _msg(text):
    message = MagicMock()
    message.text = text
    message.answer = AsyncMock()
    return message


async def test_feature_model_keeps_an_ollama_tag_case(tmp_path):
    """args[1].lower() turned :Q4_K_M into :q4_k_m, which matches no
    discovered model, so the tool-support lookup said no tools."""
    from src.bot.model_command import model_command

    registry = _real_registry(tmp_path)
    await model_command(registry)(_msg("/model chat hf.co/Org/Model-GGUF:Q4_K_M"))

    provider = registry.get_provider("nl_processor")
    assert provider.model_name == "hf.co/Org/Model-GGUF:Q4_K_M"
    assert provider.supports_tools is True


async def test_feature_model_family_name_is_case_insensitive(tmp_path):
    from src.bot.model_command import model_command

    registry = _real_registry(tmp_path)
    await model_command(registry)(_msg("/model diagnose Sonnet"))
    await model_command(registry)(_msg("/model Haiku"))

    assert registry.get_feature_models()["diagnostic"] == "sonnet"
    assert registry.get_current_model()[1].startswith("claude-haiku-")


async def test_unknown_model_reply_survives_markdown_characters(tmp_path):
    from src.bot.model_command import model_command

    from src.services.llm.registry import ProviderRegistry
    registry = ProviderRegistry(anthropic_client=MagicMock(), data_dir=str(tmp_path))
    message = _msg("/model my_model-v1.2`x")
    await model_command(registry)(message)

    message.answer.assert_awaited_once()
    text = message.answer.await_args.args[0]
    assert message.answer.await_args.kwargs.get("parse_mode") == "Markdown"
    assert "my\\_model-v1.2\\`x" in text
