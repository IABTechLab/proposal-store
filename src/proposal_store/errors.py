"""Errors the store raises. Each carries the HTTP status the API maps it to."""

from __future__ import annotations

from typing import Any


class StoreError(Exception):
    status = 400
    code = "bad_request"
    media_type = "application/json"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.details:
            body["details"] = self.details
        return body


class Unauthorized(StoreError):
    status = 401
    code = "unauthorized"


class Forbidden(StoreError):
    status = 403
    code = "forbidden"


class NotFound(StoreError):
    status = 404
    code = "not_found"


class Conflict(StoreError):
    status = 409
    code = "conflict"


class RateLimited(StoreError):
    status = 429
    code = "rate_limited"


class Invalid(StoreError):
    status = 422
    code = "invalid"


class AdapterError(StoreError):
    status = 502
    code = "adapter_error"
