"""Chat model providers behind one interface.

Tests and the sandbox-without-a-key path inject FakeChatProvider; the
real OpenAI provider is constructed only when a key is configured. The
model NEVER gets tools (SPEC invariant: no data/file/network access).
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from app.config import Settings

logger = structlog.get_logger(__name__)

# HTTP statuses worth retrying: rate limit and server-side failures.
_RETRYABLE_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})


@dataclass(frozen=True)
class ChatUsage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0


class ChatError(Exception):
    """Provider failure; `retryable` drives the pipeline's backoff.

    `usage` is set when the request REACHED the model and was billed but
    produced nothing usable (an empty completion). Callers must still
    record and settle that spend — money left unaccounted is money the
    limits cannot see.
    """

    def __init__(self, message: str, *, retryable: bool, usage: ChatUsage | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.usage = usage


def billing_ambiguous(exc: ChatError) -> bool:
    """Could this failed request have reached the model and been billed?

    A timeout or a dropped connection: yes — the answer may have been
    generated and lost on the wire. An HTTP status from the provider: no,
    the request was rejected before any generation.
    """
    text = str(exc).lower()
    return "timeout" in text or "connection" in text


@dataclass(frozen=True)
class ChatRequest:
    """system + alternating history; content only, no tools ever."""

    system: str
    messages: list[dict[str, str]]  # {"role": "user"|"assistant", "content": ...}
    model: str
    max_output_tokens: int
    reasoning_effort: str


@dataclass(frozen=True)
class VisionRequest:
    """One image + one instruction, kept apart from ChatRequest on
    purpose: the chat path's system prefix must stay byte-stable for
    prompt caching, and an image must never slip into it."""

    system: str
    instruction: str
    image_data_url: str  # data:image/jpeg;base64,...
    model: str
    max_output_tokens: int


@dataclass(frozen=True)
class ChatResult:
    text: str
    usage: ChatUsage
    model: str
    latency_ms: int


class ChatProvider(ABC):
    @abstractmethod
    async def complete(self, request: ChatRequest) -> ChatResult: ...

    async def describe_image(self, request: VisionRequest) -> ChatResult:
        """Optional capability; a provider without it says so and the
        pipeline hands the image to a human instead of faking a caption."""
        msg = "vision_not_supported"
        raise ChatError(msg, retryable=False)

    async def aclose(self) -> None:  # pragma: no cover - default no-op
        return


class OpenAIChatProvider(ChatProvider):
    def __init__(self, settings: Settings) -> None:
        if not settings.openai_api_key:
            msg = "openai_api_key_missing"
            raise ChatError(msg, retryable=False)
        # Lazy import: processes that never chat skip the SDK import cost.
        from openai import AsyncOpenAI  # noqa: PLC0415

        self._client = AsyncOpenAI(
            api_key=settings.openai_api_key, timeout=settings.openai_request_timeout
        )

    async def complete(self, request: ChatRequest) -> ChatResult:
        return await self._invoke(
            model=request.model,
            messages=[
                {"role": "system", "content": request.system},
                *request.messages,
            ],
            max_output_tokens=request.max_output_tokens,
            reasoning_effort=request.reasoning_effort,
        )

    async def describe_image(self, request: VisionRequest) -> ChatResult:
        """Vision runs on the same chat model, so it is billed with the
        same token prices — the image simply arrives as input tokens."""
        return await self._invoke(
            model=request.model,
            messages=[
                {"role": "system", "content": request.system},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": request.instruction},
                        {"type": "image_url", "image_url": {"url": request.image_data_url}},
                    ],
                },
            ],
            max_output_tokens=request.max_output_tokens,
            reasoning_effort=None,  # a caption needs no reasoning budget
        )

    async def _invoke(
        self,
        *,
        model: str,
        messages: list[Any],
        max_output_tokens: int,
        reasoning_effort: str | None,
    ) -> ChatResult:
        import openai  # noqa: PLC0415

        started = time.monotonic()
        extra: dict[str, Any] = {}
        if reasoning_effort is not None:
            extra["reasoning_effort"] = reasoning_effort
        try:
            response = await self._client.chat.completions.create(
                model=model,
                messages=messages,
                max_completion_tokens=max_output_tokens,
                **extra,
            )
        except openai.APIStatusError as exc:
            retryable = exc.status_code in _RETRYABLE_STATUSES
            logger.error("chat_request_failed", status=exc.status_code, retryable=retryable)
            msg = f"chat_failed:http_{exc.status_code}"
            raise ChatError(msg, retryable=retryable) from exc
        except openai.APIConnectionError as exc:  # includes timeouts
            logger.error("chat_request_failed", error=type(exc).__name__, retryable=True)
            msg = f"chat_failed:{type(exc).__name__}"
            raise ChatError(msg, retryable=True) from exc
        except Exception as exc:
            logger.error("chat_request_failed", error=type(exc).__name__, retryable=False)
            msg = f"chat_failed:{type(exc).__name__}"
            raise ChatError(msg, retryable=False) from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        choice = response.choices[0] if response.choices else None
        text = (choice.message.content or "") if choice else ""
        usage = response.usage
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        completion_details = getattr(usage, "completion_tokens_details", None)
        # completion_tokens ALREADY includes the reasoning tokens. Storing
        # it whole and then pricing (output + reasoning) charged reasoning
        # twice, so every answer looked more expensive than it was and the
        # ledger drifted from reality. Keep the visible output apart from
        # the reasoning so the two still sum to what was billed, exactly
        # as SPEC §9.1 describes ("reasoning is billed as output and
        # tracked in its own field").
        completion_tokens = getattr(usage, "completion_tokens", 0) or 0
        reasoning_tokens = getattr(completion_details, "reasoning_tokens", 0) or 0
        billed = ChatUsage(
            input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            cached_input_tokens=getattr(prompt_details, "cached_tokens", 0) or 0,
            output_tokens=max(completion_tokens - reasoning_tokens, 0),
            reasoning_tokens=reasoning_tokens,
        )
        if not text.strip():
            # HTTP 200 with no content still costs money (a reasoning
            # model can spend the whole output budget thinking), so the
            # usage travels with the error instead of being lost.
            msg = "chat_failed:empty_response"
            raise ChatError(msg, retryable=True, usage=billed)
        return ChatResult(
            text=text,
            usage=billed,
            model=response.model or model,
            latency_ms=latency_ms,
        )

    async def aclose(self) -> None:
        await self._client.close()


@dataclass
class FakeChatProvider(ChatProvider):
    """Scripted responses for tests: records every request, replays the
    given results in order (or raises the given errors)."""

    script: list[ChatResult | ChatError] = field(default_factory=list)
    requests: list[ChatRequest] = field(default_factory=list)
    # Vision is scripted separately so a test can prove an image never
    # reached the model (empty list = the call was never made).
    vision_script: list[ChatResult | ChatError] = field(default_factory=list)
    vision_requests: list[VisionRequest] = field(default_factory=list)
    # Section routing is scripted separately for the same reason, and
    # because sharing `script` with the answer call would make the
    # router silently eat the answer a test wrote. Empty = answer «НЕТ»
    # at zero cost, i.e. "no section matched" — the pipeline then falls
    # through to vector search, which is what tests written before the
    # catalogue existed are exercising.
    routing_script: list[ChatResult | ChatError] = field(default_factory=list)
    routing_requests: list[ChatRequest] = field(default_factory=list)

    async def complete(self, request: ChatRequest) -> ChatResult:
        if _is_routing(request):
            self.routing_requests.append(request)
            if not self.routing_script:
                return ChatResult(
                    text="НЕТ", usage=ChatUsage(), model="fake-chat-model", latency_ms=1
                )
            picked = self.routing_script.pop(0)
            if isinstance(picked, ChatError):
                raise picked
            return picked
        self.requests.append(request)
        if not self.script:
            msg = "chat_failed:fake_script_exhausted"
            raise ChatError(msg, retryable=False)
        item = self.script.pop(0)
        if isinstance(item, ChatError):
            raise item
        return item

    async def describe_image(self, request: VisionRequest) -> ChatResult:
        self.vision_requests.append(request)
        if not self.vision_script:
            msg = "chat_failed:fake_vision_script_exhausted"
            raise ChatError(msg, retryable=False)
        item = self.vision_script.pop(0)
        if isinstance(item, ChatError):
            raise item
        return item


#: Recognises the section-routing call by its system prompt. A marker
#: rather than a flag on ChatRequest: the request type is exactly what
#: the provider sees in production too, so a fake that keys on it
#: cannot drift from the real one.
ROUTING_MARKER = "Ты маршрутизатор справочника организации"


def _is_routing(request: ChatRequest) -> bool:
    return request.system.startswith(ROUTING_MARKER)


def make_result(text: str, *, input_tokens: int = 100, output_tokens: int = 50) -> ChatResult:
    """Test helper: a plausible ChatResult without ceremony."""
    return ChatResult(
        text=text,
        usage=ChatUsage(input_tokens=input_tokens, output_tokens=output_tokens),
        model="fake-chat-model",
        latency_ms=5,
    )
