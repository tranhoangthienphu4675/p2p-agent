"""Calls to language models (docs/02-system-rfc.md, Section 4).

Every call goes through ModelProvider.ask, so the call limit, the accounting and the check of the
answer are the same for all providers. A provider only implements _send.
"""

import base64
import hashlib
import json
import os
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from time import perf_counter, sleep
from typing import Any, Literal

from google import genai
from google.genai import types

# The errors of client.interactions have no public name yet.
from google.genai._interactions import (
    APIConnectionError,
    InternalServerError,
    RateLimitError,
)
from google.genai.interactions import Interaction
from pydantic import BaseModel, ValidationError

from agent.models import NonNegative
from shared.types import ContractModel, Money

MAX_LLM_CALLS = 8  # per invoice
API_TIMEOUT = 20  # seconds
RETRY_PAUSES = (1, 3)  # seconds

Task = Literal["extract_structured", "normalize_items", "rewrite_query"]


class ModelError(Exception):
    """The model gave no usable answer, so a human has to decide."""


class ModelUnavailable(ModelError):
    """No answer: a timeout, a rate limit or a network error."""


class InvalidOutput(ModelError):
    """The answer does not have the requested form."""

    def __init__(self, task: Task, answer: str, problems: str) -> None:
        super().__init__(f"{task}: {problems}")
        self.answer = answer
        self.problems = problems


class CallLimitReached(Exception):
    """The run must stop. Not a ModelError, so handling one of those cannot hide it."""


@dataclass(frozen=True)
class Document:
    content: bytes
    mime_type: str


@dataclass(frozen=True)
class ModelRequest:
    """Untrusted text belongs in data, apart from the instructions, which are fixed in code."""

    instructions: str
    data: Mapping[str, object] | None
    document: Document | None
    json_schema: dict[str, Any]


class ModelReply(ContractModel):
    text: str
    tokens_in: int
    tokens_out: int


class Price(ContractModel):
    """USD per million tokens."""

    tokens_in: NonNegative
    tokens_out: NonNegative

    def cost(self, reply: ModelReply) -> Decimal:
        total = reply.tokens_in * self.tokens_in + reply.tokens_out * self.tokens_out
        return total / 1_000_000


class ModelCall(ContractModel):
    """One call, for the audit log and the evaluation."""

    task: Task
    model: str
    status: Literal["OK", "CACHED", "FAILED"]
    tokens_in: int
    tokens_out: int
    latency_ms: int
    cost_usd: Money


class _CacheEntry(ContractModel):
    reply: ModelReply
    latency_ms: int


class ModelProvider(ABC):
    """Serves one invoice: calls and max_calls cover all its tasks together.

    With a cache_dir, the answer to a repeated request is read from disk. This is for development
    only. A cached call counts like the original one, with its tokens, latency and cost.
    """

    def __init__(
        self,
        model: str,
        price: Price,
        *,
        max_calls: int = MAX_LLM_CALLS,
        cache_dir: Path | None = None,
    ) -> None:
        self.model = model
        self.price = price
        self.max_calls = max_calls
        self.cache_dir = cache_dir
        self.calls: list[ModelCall] = []

    @abstractmethod
    def _send(self, request: ModelRequest) -> ModelReply:
        """Raise ModelUnavailable if there is no answer."""

    def ask[T: BaseModel](
        self,
        task: Task,
        instructions: str,
        output: type[T],
        *,
        data: Mapping[str, object] | None = None,
        document: Document | None = None,
    ) -> T:
        if len(self.calls) >= self.max_calls:
            raise CallLimitReached(f"{task}: all {self.max_calls} model calls are used")
        request = ModelRequest(instructions, data, document, output.model_json_schema())
        reply = self._reply(task, request)
        try:
            return output.model_validate_json(reply.text)
        except ValidationError as error:
            raise InvalidOutput(task, reply.text, str(error)) from error

    def _reply(self, task: Task, request: ModelRequest) -> ModelReply:
        path = self.cache_dir / f"{self._cache_key(request)}.json" if self.cache_dir else None
        if path and path.exists():
            entry = _CacheEntry.model_validate_json(path.read_text(encoding="utf-8"))
            self._record(task, "CACHED", entry.reply, entry.latency_ms)
            return entry.reply

        start = perf_counter()
        try:
            reply = self._send(request)
        except ModelUnavailable:
            nothing = ModelReply(text="", tokens_in=0, tokens_out=0)
            self._record(task, "FAILED", nothing, _milliseconds_since(start))
            raise
        latency_ms = _milliseconds_since(start)
        self._record(task, "OK", reply, latency_ms)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Renaming is atomic, so an interrupted run leaves no half-written entry.
            partial = path.with_suffix(".tmp")
            entry = _CacheEntry(reply=reply, latency_ms=latency_ms)
            partial.write_text(entry.model_dump_json(), encoding="utf-8")
            partial.replace(path)
        return reply

    def _record(
        self,
        task: Task,
        status: Literal["OK", "CACHED", "FAILED"],
        reply: ModelReply,
        latency_ms: int,
    ) -> None:
        self.calls.append(
            ModelCall(
                task=task,
                model=self.model,
                status=status,
                tokens_in=reply.tokens_in,
                tokens_out=reply.tokens_out,
                latency_ms=latency_ms,
                cost_usd=self.price.cost(reply),
            )
        )

    def _cache_key(self, request: ModelRequest) -> str:
        """Everything that can change the answer."""
        document = request.document
        parts = {
            "model": self.model,
            "instructions": request.instructions,
            "data": request.data,
            "document": document
            and [document.mime_type, hashlib.sha256(document.content).hexdigest()],
            "json_schema": request.json_schema,
        }
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


Thinking = Literal["minimal", "low", "medium", "high"]

# Paid tier, https://ai.google.dev/gemini-api/docs/pricing on 2026-12-28. The free tier costs
# nothing, but the records keep these prices, because the cost target is about real use.
GEMINI_PRICES = {
    "gemini-3.5-flash-lite": Price(tokens_in=Decimal("0.30"), tokens_out=Decimal("2.50")),
    "gemini-helium": Price(tokens_in=Decimal("1.50"), tokens_out=Decimal("7.50")),
}

# Read all 10 golden invoices right. With less thinking it confused similar items more often.
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_THINKING: Thinking = "medium"


class GeminiProvider(ModelProvider):
    """Google AI Studio. On the free tier Google may use the content: send only sample invoices."""

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        thinking: Thinking = DEFAULT_THINKING,
        *,
        timeout: int = API_TIMEOUT,
        max_calls: int = MAX_LLM_CALLS,
        cache_dir: Path | None = None,
    ) -> None:
        # The thinking level changes the answer, so it is part of the name.
        super().__init__(
            f"{model}:{thinking}", GEMINI_PRICES[model], max_calls=max_calls, cache_dir=cache_dir
        )
        self._model = model
        self._thinking = thinking
        self._timeout = timeout
        # The library would wait as long as the server asks for, so _send repeats the call itself.
        self._client = genai.Client(
            api_key=os.environ["GEMINI_API_KEY"],
            http_options=types.HttpOptions(
                timeout=timeout * 1000,  # in milliseconds
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    def _send(self, request: ModelRequest) -> ModelReply:
        content: list[Any] = []
        if request.data is not None:
            text = json.dumps(request.data, ensure_ascii=False)
            content.append({"type": "text", "text": text})
        if request.document is not None:
            mime_type = request.document.mime_type
            content.append(
                {
                    "type": "image" if mime_type.startswith("image/") else "document",
                    "data": base64.b64encode(request.document.content).decode(),
                    "mime_type": mime_type,
                }
            )
        answer = self._create(
            model=self._model,
            system_instruction=request.instructions,
            input=content,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": request.json_schema,
            },
            generation_config={"thinking_level": self._thinking, "max_output_tokens": 8192},
            store=False,  # do not keep the invoice for later requests
        )
        if answer.status != "completed" or answer.usage is None:
            raise ModelUnavailable(f"{self.model}: no complete answer ({answer.status})")
        usage = answer.usage
        return ModelReply(
            text=answer.output_text or "",
            tokens_in=usage.total_input_tokens or 0,
            # Thinking is billed as output.
            tokens_out=(usage.total_output_tokens or 0) + (usage.total_thought_tokens or 0),
        )

    def _create(self, **request: Any) -> Interaction:
        """Repeat after a rate limit or server error, but only within the time for one call."""
        start = perf_counter()
        for pause in (*RETRY_PAUSES, None):
            try:
                answer = self._client.interactions.create(**request)
                assert isinstance(answer, Interaction)  # not a stream
                return answer
            except (APIConnectionError, RateLimitError, InternalServerError) as error:
                too_late = pause is None or perf_counter() - start + pause > self._timeout
                if too_late or isinstance(error, APIConnectionError):
                    message = f"{self.model}: {type(error).__name__}: {error}"
                    raise ModelUnavailable(message) from error
            sleep(pause or 0)
        raise AssertionError("unreachable")


class FakeModelProvider(ModelProvider):
    """Gives prepared answers in order, for tests. An error in the list is raised."""

    def __init__(
        self,
        replies: Iterable[str | ModelUnavailable],
        *,
        max_calls: int = MAX_LLM_CALLS,
        cache_dir: Path | None = None,
    ) -> None:
        free = Price(tokens_in=Decimal(0), tokens_out=Decimal(0))
        super().__init__("fake", free, max_calls=max_calls, cache_dir=cache_dir)
        self.requests: list[ModelRequest] = []
        self._replies = iter(replies)

    def _send(self, request: ModelRequest) -> ModelReply:
        self.requests.append(request)
        reply = next(self._replies, None)
        if reply is None:
            raise AssertionError("the test prepared no answer for this call")
        if isinstance(reply, ModelUnavailable):
            raise reply
        return ModelReply(text=reply, tokens_in=1000, tokens_out=100)


def _milliseconds_since(start: float) -> int:
    return round((perf_counter() - start) * 1000)
