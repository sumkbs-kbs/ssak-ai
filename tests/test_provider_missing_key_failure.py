"""키가 없는 공급자는 본문 조각이 아니라 구조화된 실패로 끝나야 한다.

배경: 콤보의 한 모델이 키 없는 공급자일 때 공급자가 "API Key not found" 문구를 본문 조각으로 내보내면,
모델 관리자는 그것을 성공한 스트림으로 받아들이고 채팅 라우트는 그 문구를 그 턴의 답변으로 저장한다.
여기서는 네트워크·실제 키·실제 모델을 쓰지 않는다. 모델 경계는 대역이다.
"""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from antigravity_k.engine.model_manager import LoadedModel, ModelManager
from antigravity_k.engine.model_registry import ModelProfile, ModelRegistry
from antigravity_k.engine.model_router import AllModelsUnavailableError, ModelCombo, ModelRouter, RouteStrategy
from antigravity_k.engine.provider_adapters import inference_providers
from antigravity_k.engine.provider_adapters.inference_providers import (
    AnthropicProvider,
    BaseInferenceProvider,
    NimProvider,
    OpenAIDirectProvider,
    OpenRouterProvider,
)
from antigravity_k.engine.provider_adapters.transport_errors import NativeTransportError, TransportFailure
from antigravity_k.engine.usage_tracker import UsageTracker

NO_KEY_ENDPOINT = ("http://127.0.0.1:9", "")


def _keyless_loaded() -> SimpleNamespace:
    return SimpleNamespace(
        profile=SimpleNamespace(name="keyless-model", provider="openai", api_base="", api_key_env="")
    )


def _drain(stream: Iterator[str]) -> tuple[list[str], Exception | None]:
    """스트림을 끝까지 읽어 (본문 조각들, 끝난 이유) 를 돌려준다."""
    chunks: list[str] = []
    try:
        for chunk in stream:
            chunks.append(chunk)
    except Exception as exc:  # noqa: BLE001 - 끝난 이유 자체가 검증 대상이다
        return chunks, exc
    return chunks, None


def _assert_unavailable_without_text(chunks: list[str], failure: Exception | None) -> None:
    assert chunks == []
    assert isinstance(failure, NativeTransportError)
    assert failure.failure is TransportFailure.UNAVAILABLE


@pytest.mark.parametrize("provider_class", [OpenRouterProvider, OpenAIDirectProvider, NimProvider])
def test_provider_without_a_key_fails_instead_of_yielding_text(provider_class: type[BaseInferenceProvider]) -> None:
    # Given
    provider = provider_class()

    # When
    with patch.object(provider, "_resolve_endpoint", return_value=NO_KEY_ENDPOINT):
        chunks, failure = _drain(provider.stream_generate(_keyless_loaded(), "Hello"))

    # Then
    _assert_unavailable_without_text(chunks, failure)


def test_anthropic_provider_without_a_key_fails_instead_of_yielding_text() -> None:
    # Given
    provider = AnthropicProvider()

    # When
    with (
        patch.object(inference_providers, "import_module", return_value=MagicMock()),
        patch("antigravity_k.engine.secure_key.get_api_key", return_value=None),
    ):
        chunks, failure = _drain(provider.stream_generate(_keyless_loaded(), "Hello"))

    # Then
    _assert_unavailable_without_text(chunks, failure)


@pytest.fixture
def manager() -> ModelManager:
    registry = MagicMock(spec=ModelRegistry)
    memory_config = MagicMock()
    memory_config.max_loaded_gb = 1000
    memory_config.auto_unload = False
    setattr(registry, "memory_config", memory_config)
    profiles = {
        name: ModelProfile(name=name, repo=f"test/{name}", role="reasoning", estimated_memory_gb=1)
        for name in ("model-a", "model-b")
    }
    cast(MagicMock, getattr(registry, "get_model")).side_effect = lambda name: profiles.get(cast(str, name))
    cast(MagicMock, getattr(registry, "list_models")).return_value = list(profiles.values())
    setattr(registry, "_raw", {})
    mgr = ModelManager(registry=registry, router=ModelRouter(registry), tracker=UsageTracker(db_path=None))
    setattr(mgr, "_load_mlx_model", MagicMock(return_value=(MagicMock(), None)))
    mgr.router.register_combo(
        ModelCombo(name="fb-combo", models=["model-a", "model-b"], strategy=RouteStrategy.FALLBACK)
    )
    return mgr


def _keyless_stream(loaded: LoadedModel, prompt: str) -> Iterator[str]:
    provider = OpenRouterProvider()
    with patch.object(provider, "_resolve_endpoint", return_value=NO_KEY_ENDPOINT):
        yield from provider.stream_generate(loaded, prompt)


def test_combo_whose_last_route_has_no_key_ends_as_a_failure_without_answer_text(manager: ModelManager) -> None:
    # Given: 첫 모델은 모델 경계에서 실패하고, 다음 모델은 키 없는 공급자다
    calls: list[str] = []

    def model_boundary(loaded: LoadedModel, prompt: str, **_kwargs: object) -> Iterator[str]:
        calls.append(loaded.profile.name)
        if loaded.profile.name == "model-a":
            raise NativeTransportError(TransportFailure.HTTP, 404)
        yield from _keyless_stream(loaded, prompt)

    setattr(manager, "_do_stream_generate", model_boundary)

    # When
    chunks, failure = _drain(manager.stream_generate("Hello", "fb-combo"))

    # Then: 답변으로 저장될 본문이 하나도 나오지 않고, 실패로 끝난다
    assert chunks == []
    assert isinstance(failure, (AllModelsUnavailableError, NativeTransportError))
    assert calls == ["model-a", "model-b"]


def test_combo_falls_back_past_a_keyless_provider_to_a_working_model(manager: ModelManager) -> None:
    # Given: 첫 모델이 키 없는 공급자이고, 다음 모델은 정상 답변을 낸다
    calls: list[str] = []

    def model_boundary(loaded: LoadedModel, prompt: str, **_kwargs: object) -> Iterator[str]:
        calls.append(loaded.profile.name)
        if loaded.profile.name == "model-a":
            yield from _keyless_stream(loaded, prompt)
            return
        yield "정상 답변"

    setattr(manager, "_do_stream_generate", model_boundary)

    # When
    chunks, failure = _drain(manager.stream_generate("Hello", "fb-combo"))

    # Then: 키 누락 문구가 아니라 다음 모델의 답변만 나온다
    assert failure is None
    assert chunks == ["정상 답변"]
    assert calls == ["model-a", "model-b"]
