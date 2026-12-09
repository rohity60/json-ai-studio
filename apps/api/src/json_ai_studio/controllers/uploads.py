"""JSON upload endpoint: multipart form or raw JSON body."""

from __future__ import annotations

import json as _json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..auth import require_api_key
from ..services import session_service
from ..settings import get_settings

logger = logging.getLogger("json_ai_studio.controllers.uploads")

router = APIRouter(prefix="/api", tags=["upload"])

_BOM = "﻿"


def _parse_json(raw: str | bytes, content_type: str, size: int) -> Any:
    """Parse an uploaded document. A leading UTF-8 BOM (Windows editors) is
    ignored; nothing else is relaxed. Failures are logged with position and
    size only — never the content — and returned with line/column."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    except UnicodeDecodeError as exc:
        logger.warning(
            "upload rejected: not UTF-8 at byte %d size=%d content_type=%s",
            exc.start,
            size,
            content_type,
        )
        raise HTTPException(
            status_code=400,
            detail=f"Invalid JSON in upload body: not UTF-8 text (byte {exc.start})",
        )
    if text.startswith(_BOM):
        text = text[1:]
    try:
        return _json.loads(text)
    except _json.JSONDecodeError as exc:
        logger.warning(
            "upload rejected: invalid JSON msg=%r line=%d column=%d pos=%d "
            "size=%d content_type=%s",
            exc.msg,
            exc.lineno,
            exc.colno,
            exc.pos,
            size,
            content_type,
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid JSON in upload body: {exc.msg} "
                f"(line {exc.lineno}, column {exc.colno})"
            ),
        )


@router.post("/json/upload")
async def endpoint_upload_json(
    request: Request,
    _auth=Depends(require_api_key),
):
    """Accept a JSON body. Use existing session if provided."""
    content_type = request.headers.get("content-type", "")
    content_length = request.headers.get("content-length", "?")
    logger.info(
        "POST /api/json/upload principal=%s content_type=%s content_length=%s",
        _auth.kind,
        content_type,
        content_length,
    )
    max_bytes = get_settings().upload_max_bytes

    sid = None
    if "multipart/form-data" in content_type:
        try:
            form = await request.form(max_part_size=max_bytes)
        except StarletteHTTPException as exc:
            # Starlette's multipart errors (part too large, malformed form).
            logger.warning(
                "upload rejected: form error=%r content_length=%s max_bytes=%d "
                "content_type=%s",
                exc.detail,
                content_length,
                max_bytes,
                content_type,
            )
            if "exceeded maximum size" in str(exc.detail):
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"JSON too large to upload (max {max_bytes // (1024 * 1024)} MB)"
                    ),
                )
            raise
        sid = form.get("session_id", None)  # Reuse from frontend if present
        raw = form.get("json_body", "{}")
        if hasattr(raw, "read"):  # sent as a file part
            raw = await raw.read()
        size = len(raw.encode("utf-8") if isinstance(raw, str) else raw)
        data = _parse_json(raw, content_type, size)
    else:
        body_bytes = await request.body()
        if len(body_bytes) > max_bytes:
            logger.warning(
                "upload rejected: body size=%d max_bytes=%d", len(body_bytes), max_bytes
            )
            raise HTTPException(
                status_code=413,
                detail=f"JSON too large to upload (max {max_bytes // (1024 * 1024)} MB)",
            )
        raw_data = _parse_json(body_bytes, content_type, len(body_bytes))
        # Raw-body uploads smuggle session_id inside the document itself —
        # pop it here so the stored JSON is exactly what the user sent.
        sid = raw_data.pop("session_id", None) if isinstance(raw_data, dict) else None
        data = raw_data

    return await session_service.upload_json(data, sid, _auth)
