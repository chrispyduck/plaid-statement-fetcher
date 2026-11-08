from __future__ import annotations

from typing import Any


class ProviderAPIError(RuntimeError):
    """Base error for any statement provider."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retriable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retriable = retriable
        self.details = details or {}
