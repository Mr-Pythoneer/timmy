"""The interface every model runtime implements (llama.cpp today, MLX as an option).

Keeping this small is what makes the runtime swappable: the manager and the agent
only ever call these methods.
"""
from __future__ import annotations

from typing import Any, AsyncIterator, Protocol


class ModelBackend(Protocol):
    name: str

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def load(self, model: str) -> None: ...
    async def unload(self, model: str) -> None: ...
    async def loaded(self) -> set[str]: ...
    def model_footprint(self, model: str) -> int: ...
    async def chat(self, model: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def chat_stream(self, model: str, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]: ...


async def sse_lines(response: Any) -> AsyncIterator[str]:
    """The lines of an event stream. Not httpx's aiter_lines(): that also breaks a line at U+2028, U+0085 and other rare
    characters, which JSON leaves as they are. One of those in a note cut a reply in half (2026-12-22)."""
    rest = b""
    async for part in response.aiter_bytes():
        *lines, rest = (rest + part).split(b"\n")
        for line in lines:
            yield line.rstrip(b"\r").decode("utf-8", "replace")
    if rest:
        yield rest.decode("utf-8", "replace")
