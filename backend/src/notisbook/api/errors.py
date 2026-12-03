"""Shared HTTP error mapping for the notebook store."""

from fastapi import HTTPException

from ..notebooks.store import StoreError


def http_error(exc: StoreError) -> HTTPException:
    return HTTPException(exc.status_code, str(exc) or type(exc).__name__)
