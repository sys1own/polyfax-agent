"""A refusal with the HTTP status a web client should see."""

from __future__ import annotations

from polyfax_agent.schemas.errors import PreflightError


class ServiceError(PreflightError):
    def __init__(self, http_status: int, message: str):
        super().__init__(message)
        self.http_status = http_status
