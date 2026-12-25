"""Base provider infrastructure for LLM call capture."""

from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Callable,
    Iterator,
    Literal,
    Protocol,
    Sequence,
    runtime_checkable,
)

from inspect_ai.event import Event
from typing_extensions import Self
from wrapt import ObjectProxy

# wrapt's stubs (shipped since 2.2.0) make ObjectProxy generic, but subscripting
# it at runtime raises TypeError on the older wrapt versions this package still
# supports, so only the type checker sees the parameterized base.
if TYPE_CHECKING:
    ObjectProxyBase = ObjectProxy[Any]
else:
    ObjectProxyBase = ObjectProxy

# Valid built-in provider names
ObserveProviderName = Literal["inspect", "openai", "anthropic", "google"]

# Callback type - provider calls this with raw captured data (always sync)
ObserveEmit = Callable[[dict[str, Any]], None]
"""Sync function to emit raw captured data. Called by provider wrappers."""


class StreamCaptureState:
    """What a stream capture has recorded, and whether it still has to be emitted.

    Providers subclass this with the conversion of stream items to a response.
    The same state serves the sync and the async capture.
    """

    def __init__(self, request_kwargs: dict[str, Any], emit: ObserveEmit) -> None:
        self.request_kwargs = request_kwargs
        self.emit = emit
        self.error: Exception | None = None
        self.ended = False
        self.has_unemitted = False
        self.context_depth = 0

    def record_item(self, item: Any) -> None:
        """Record an item the SDK stream produced."""
        raise NotImplementedError

    def record(self, item: Any) -> None:
        """Record an item, keeping a failure to do so away from the caller."""
        try:
            self.record_item(item)
        except Exception as e:
            self.record_error(e)

    def response_data(self) -> dict[str, Any]:
        """The response recorded so far, as entries for the emitted data."""
        raise NotImplementedError

    def record_end(self) -> None:
        """Record that the SDK stream is exhausted, possibly without any item."""
        if not self.ended:
            self.ended = self.has_unemitted = True

    def record_error(self, error: Exception) -> None:
        self.error = error
        self.has_unemitted = True

    def emit_pending(self) -> None:
        if not self.has_unemitted:
            return
        self.has_unemitted = False
        data: dict[str, Any] = {"request": self.request_kwargs, **self.response_data()}
        if self.error is not None:
            data["error"] = self.error
        self.emit(data)


class StreamCapture(ObjectProxyBase):
    """Proxy for an SDK's sync `Stream` that records the items consumed through it.

    The SDK's `__enter__` returns the SDK stream, so the context manager methods
    are overridden as well: iterating over the `as` target of a `with` statement
    must go through this proxy. A partially consumed stream is emitted when the
    `with` block ends. Outside of `with`, it is emitted when a loop over it stops,
    or on `close()` if it was read with `next()`.
    """

    def __init__(self, stream: Any, state: StreamCaptureState) -> None:
        super().__init__(stream)
        self._self_state = state

    def close(self) -> Any:
        try:
            return self.__wrapped__.close()
        finally:
            self._self_state.emit_pending()

    def __enter__(self) -> Self:
        self.__wrapped__.__enter__()
        self._self_state.context_depth += 1
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        self._self_state.context_depth = max(0, self._self_state.context_depth - 1)
        try:
            return self.__wrapped__.__exit__(exc_type, exc_val, exc_tb)
        finally:
            if self._self_state.context_depth == 0:
                self._self_state.emit_pending()

    def __next__(self) -> Any:
        try:
            item = next(self.__wrapped__)
        except StopIteration:
            self._self_state.record_end()
            self._self_state.emit_pending()
            raise
        except Exception as e:
            self._self_state.record_error(e)
            self._self_state.emit_pending()
            raise
        self._self_state.record(item)
        return item

    def __iter__(self) -> Iterator[Any]:
        completed = False
        wrapped_iter = iter(self.__wrapped__)
        try:
            while True:
                try:
                    item = next(wrapped_iter)
                except StopIteration:
                    self._self_state.record_end()
                    completed = True
                    return
                except Exception as e:
                    self._self_state.record_error(e)
                    completed = True
                    raise
                self._self_state.record(item)
                yield item
        finally:
            if completed or self._self_state.context_depth == 0:
                self._self_state.emit_pending()


class AsyncStreamCapture(ObjectProxyBase):
    """Async counterpart of `StreamCapture`, for an SDK's `AsyncStream`.

    wrapt 1.x proxies do not forward `__aenter__` and `__aexit__` at all.
    """

    def __init__(self, stream: Any, state: StreamCaptureState) -> None:
        super().__init__(stream)
        self._self_state = state

    async def close(self) -> Any:
        try:
            return await self.__wrapped__.close()
        finally:
            self._self_state.emit_pending()

    async def __aenter__(self) -> Self:
        await self.__wrapped__.__aenter__()
        self._self_state.context_depth += 1
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        self._self_state.context_depth = max(0, self._self_state.context_depth - 1)
        try:
            return await self.__wrapped__.__aexit__(exc_type, exc_val, exc_tb)
        finally:
            if self._self_state.context_depth == 0:
                self._self_state.emit_pending()

    async def __anext__(self) -> Any:
        try:
            item = await self.__wrapped__.__anext__()
        except StopAsyncIteration:
            self._self_state.record_end()
            self._self_state.emit_pending()
            raise
        except Exception as e:
            self._self_state.record_error(e)
            self._self_state.emit_pending()
            raise
        self._self_state.record(item)
        return item

    async def __aiter__(self) -> AsyncIterator[Any]:
        completed = False
        wrapped_iter = aiter(self.__wrapped__)
        try:
            while True:
                try:
                    item = await anext(wrapped_iter)
                except StopAsyncIteration:
                    self._self_state.record_end()
                    completed = True
                    return
                except Exception as e:
                    self._self_state.record_error(e)
                    completed = True
                    raise
                self._self_state.record(item)
                yield item
        finally:
            if completed or self._self_state.context_depth == 0:
                self._self_state.emit_pending()


@runtime_checkable
class ObserveProvider(Protocol):
    """Protocol for LLM capture providers."""

    def install(self, emit: ObserveEmit) -> None:
        """Install hooks/patches for capturing LLM calls.

        Called once per provider class. Implementations should be idempotent.

        Args:
            emit: Sync callback to emit raw captured data. Call with a dict
                  containing request/response data. Framework handles context
                  checking - emit() is a no-op if not inside an observe context.
                  The dict structure is provider-defined and passed to build_event().
        """
        ...

    async def build_event(self, data: dict[str, Any]) -> Event:
        """Convert raw captured data to an Inspect Event.

        Called by the framework at observe exit for each captured item.
        This is where async conversion (using Inspect AI converters) happens.

        Args:
            data: The dict passed to emit() during capture.

        Returns:
            An Inspect Event (typically ModelEvent).
        """
        ...


# Registry of installed providers - tracked by class name
_installed_providers: set[str] = set()

# Registry of provider instances by class name (for build_event)
_provider_instances: dict[str, ObserveProvider] = {}


def _resolve_provider_key(provider: str | ObserveProvider) -> str:
    """Resolve provider to its unique registry key.

    For string names, returns the string as-is.
    For provider instances, returns the class name.
    """
    if isinstance(provider, str):
        return provider
    return provider.__class__.__name__


def _normalize_to_sequence(
    providers: str | ObserveProvider | Sequence[str | ObserveProvider] | None,
) -> Sequence[str | ObserveProvider]:
    """Normalize provider input to a sequence for iteration."""
    if providers is None:
        return []
    if isinstance(providers, (str, ObserveProvider)):
        return [providers]
    return providers


def get_provider_instance(key: str) -> ObserveProvider | None:
    """Get an installed provider instance by its registry key.

    Args:
        key: Provider registry key (class name for custom providers,
            or 'inspect', 'openai', 'anthropic', 'google' for built-ins).

    Returns:
        The provider instance if installed, None otherwise.
    """
    return _provider_instances.get(key)


def create_emit_callback(provider: ObserveProvider) -> ObserveEmit:
    """Create an emit callback for a provider.

    The callback is context-checked: it only queues data if called within
    an active observe context. Otherwise it's a no-op.

    Args:
        provider: The provider instance to create the callback for.

    Returns:
        A sync callback that queues captured data for later processing.
    """
    provider_key = _resolve_provider_key(provider)

    def emit(data: dict[str, Any]) -> None:
        from ..context import current_observe_context

        ctx = current_observe_context()
        if ctx is not None:
            ctx.pending_captures.append((data, provider_key))

    return emit


def get_provider(
    name: str,
) -> ObserveProvider:
    """Get a provider instance by name.

    Args:
        name: Provider name ('inspect', 'openai', 'anthropic', 'google').

    Returns:
        Provider instance.

    Raises:
        ValueError: If provider name is not recognized.
    """
    if name == "inspect":
        from ._inspect import InspectProvider

        return InspectProvider()
    elif name == "openai":
        from .openai import OpenAIProvider

        return OpenAIProvider()
    elif name == "anthropic":
        from .anthropic import AnthropicProvider

        return AnthropicProvider()
    elif name == "google":
        from .google import GoogleProvider

        return GoogleProvider()
    else:
        raise ValueError(
            f"Unknown provider: {name}. "
            f"Valid providers: 'inspect', 'openai', 'anthropic', 'google'"
        )


def install_providers(
    providers: str | ObserveProvider | Sequence[str | ObserveProvider] | None,
) -> None:
    """Install specified providers (idempotent, tracked by class name).

    Args:
        providers: Provider name(s), instance(s), or sequence of either.
    """
    provider_list = _normalize_to_sequence(providers)

    for provider in provider_list:
        # Resolve string to provider instance first
        if isinstance(provider, str):
            provider = get_provider(provider)

        # Get key from the resolved provider instance
        key = _resolve_provider_key(provider)
        if key in _installed_providers:
            continue  # Already installed

        # Store provider instance for build_event
        _provider_instances[key] = provider

        # Create emit callback bound to this provider
        emit = create_emit_callback(provider)
        provider.install(emit)
        _installed_providers.add(key)


def reset_providers() -> None:
    """Reset provider state (for testing only)."""
    global _installed_providers, _provider_instances
    _installed_providers = set()
    _provider_instances = {}
