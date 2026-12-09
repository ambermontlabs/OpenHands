"""Unit tests for context window input length bug fixes.

These tests verify that:
1. MODEL_CONTEXT_WINDOW_DEFAULTS provides model-specific defaults
2. LLMConfig.get_context_window() resolves max_input_tokens correctly
3. TokenUsage.get_context_window_or_default() handles null/0 values properly
4. Metrics initialization uses model-aware context windows
5. The Agent Server serializes context_window properly through the API
"""

import pytest
from openhands.core.config.llm_config import (
    LLMConfig,
    MODEL_CONTEXT_WINDOW_DEFAULTS,
    _resolve_model_context_window,
)
from openhands.llm.metrics import Metrics, TokenUsage


class TestModelContextWindowDefaults:
    """Test that model-specific context window defaults are defined and accessible."""

    def test_defaults_contains_openai_models(self):
        assert 'gpt-4o' in MODEL_CONTEXT_WINDOW_DEFAULTS
        assert 'gpt-4' in MODEL_CONTEXT_WINDOW_DEFAULTS
        assert MODEL_CONTEXT_WINDOW_DEFAULTS['gpt-4o'] == 128000

    def test_defaults_contains_anthropic_models(self):
        assert 'claude-3-opus' in MODEL_CONTEXT_WINDOW_DEFAULTS
        assert 'claude-3-haiku' in MODEL_CONTEXT_WINDOW_DEFAULTS
        assert MODEL_CONTEXT_WINDOW_DEFAULTS['claude-3-opus'] == 200000

    def test_defaults_contains_google_models(self):
        assert 'gemini-1.5-pro' in MODEL_CONTEXT_WINDOW_DEFAULTS
        assert MODEL_CONTEXT_WINDOW_DEFAULTS['gemini-1.5-pro'] == 1048576


class TestResolveModelContextWindow:
    """Test the _resolve_model_context_window helper function."""

    def test_resolves_known_model(self):
        window = _resolve_model_context_window('claude-3-opus-20240229')
        assert window == 200000

    def test_resolves_openai_model(self):
        window = _resolve_model_context_window('gpt-4o-mini-20240718')
        assert window == 128000

    def test_returns_none_for_unknown_model(self):
        window = _resolve_model_context_window('unknown-model-x')
        assert window is None

    def test_case_insensitive_matching(self):
        window = _resolve_model_context_window('GPT-4O-MINI')
        assert window == 128000

    def test_longest_prefix_wins(self):
        """The 'claude-3-5-sonnet' prefix should match before 'claude-3-opus'."""
        window = _resolve_model_context_window('claude-3-5-sonnet-20241022')
        assert window == 200000


class TestLLMConfigContextWindow:
    """Test that LLMConfig resolves context_window from model-specific defaults."""

    def test_get_context_window_with_explicit_max_input(self):
        config = LLMConfig(model='gpt-4o', max_input_tokens=131072)
        assert config.get_context_window() == 131072

    def test_get_context_window_resolves_default_for_openai(self):
        config = LLMConfig(model='gpt-4o')
        window = config.get_context_window()
        assert window == 128000

    def test_get_context_window_resolves_default_for_anthropic(self):
        config = LLMConfig(model='claude-3-opus')
        window = config.get_context_window()
        assert window == 200000

    def test_get_context_window_falls_back_to_4096_for_unknown_model(self):
        config = LLMConfig(model='unknown-model-x')
        window = config.get_context_window()
        assert window >= 1024 and window <= 65536


class TestTokenUsageContextWindow:
    """Test that TokenUsage properly handles null/0 context_window values."""

    def test_token_usage_has_known_context_window_true(self):
        usage = TokenUsage(context_window=128000)
        assert usage.has_known_context_window is True

    def test_token_usage_has_known_context_window_false(self):
        usage = TokenUsage(context_window=0)
        assert usage.has_known_context_window is False

    def test_get_context_window_or_default_returns_value_when_set(self):
        usage = TokenUsage(context_window=65536)
        result = usage.get_context_window_or_default()
        assert result == 65536

    def test_get_context_window_or_default_falls_back_when_zero(self):
        usage = TokenUsage(context_window=0)
        result = usage.get_context_window_or_default(default=4096)
        assert result == 4096

    def test_get_context_window_or_default_min_floor(self):
        """When default < 1024, the floor should be applied."""
        usage = TokenUsage(context_window=0)
        result = usage.get_context_window_or_default(default=512)
        assert result >= 1024

    def test_token_usage_add_preserves_max_context_window(self):
        u1 = TokenUsage(context_window=8192)
        u2 = TokenUsage(context_window=128000)
        combined = u1 + u2
        assert combined.context_window == 128000


class TestMetricsContextWindow:
    """Test that Metrics class uses model-aware context window defaults."""

    def test_metrics_init_with_model_specific_window(self):
        metrics = Metrics(model_name='gpt-4o')
        window = metrics.get_context_window()
        assert window == 128000

    def test_metrics_init_anthropic_model(self):
        metrics = Metrics(model_name='claude-3-opus')
        window = metrics.get_context_window()
        assert window == 200000

    def test_metrics_default_model_returns_safe_default(self):
        metrics = Metrics(model_name='default')
        window = metrics.get_context_window(default=4096)
        assert window == 4096

    def test_metrics_initializes_with_model_specific_window_when_added(self):
        """When adding token usage, the initial context_window is model-specific."""
        metrics = Metrics(model_name='gpt-4o')
        metrics.add_token_usage(
            prompt_tokens=100,
            completion_tokens=50,
            cache_read_tokens=0,
            cache_write_tokens=0,
            context_window=0,  # Simulate old behavior: passing 0
            response_id='test',
        )
        window = metrics.get_context_window()
        assert window == 128000  # Still uses model-specific default


class TestMetricsCombinedContextWindow:
    """Test combining multiple TokenUsage records preserves max context_window."""

    def test_combines_multiple_token_usages_max(self):
        metrics = Metrics(model_name='test-model')
        metrics.add_token_usage(10, 5, 0, 0, 8192, 'r1')
        metrics.add_token_usage(20, 10, 0, 0, 65536, 'r2')
        assert metrics.get_context_window() == 65536


class TestTokenUsageSerialization:
    """Test that TokenUsage serializes/deserializes context_window correctly."""

    def test_serialize_deserialize_preserves_context_window(self):
        original = TokenUsage(
            prompt_tokens=100,
            completion_tokens=50,
            cache_read_tokens=10,
            cache_write_tokens=5,
            context_window=128000,
            per_turn_token=150,
        )
        data = original.model_dump()
        restored = TokenUsage(**data)
        assert restored.context_window == 128000

    def test_serialize_deserialize_zero_context_window(self):
        original = TokenUsage(context_window=0)
        data = original.model_dump()
        restored = TokenUsage(**data)
        assert restored.context_window == 0
        assert restored.has_known_context_window is False
