"""Upload 400 diagnostics (prod 2026-12: Firefox uploads → bare 400)."""

from __future__ import annotations

import json
import logging
import uuid

import pytest
from fastapi.testclient import TestClient

from src.json_ai_studio.main import app
from src.json_ai_studio.settings import get_settings


@pytest.fixture
def caplog(caplog):
    """The app's loggers don't propagate (logging_config); attach directly."""
    logger = logging.getLogger("json_ai_studio.controllers.uploads")
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


@pytest.fixture
def client():
    with TestClient(app, headers={"X-API-Key": f"test-{uuid.uuid4().hex}"}) as c:
        yield c


def _upload(client, body: str | bytes, as_file: bool = False):
    part = ("doc.json", body, "application/json") if as_file else (None, body)
    return client.post("/api/json/upload", files={"json_body": part})


def test_invalid_json_logs_position_not_content(client, caplog):
    secret = "s3cr3t-value"
    body = '{\n  "a": "' + secret + '",\n  "b": 1,\n}'
    with caplog.at_level(logging.WARNING, "json_ai_studio.controllers.uploads"):
        resp = _upload(client, body)
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "line 3, column 9" in detail and detail.startswith("Invalid JSON")
    log = caplog.text
    assert "line=3 column=9" in log and f"size={len(body)}" in log
    assert "multipart/form-data" in log
    assert secret not in log


def test_bom_is_ignored(client):
    resp = _upload(client, "﻿" + json.dumps({"a": 1}))
    assert resp.status_code == 200, resp.text
    assert resp.json()["after"] == {"a": 1}


def test_raw_body_with_bom_and_bad_json(client, caplog):
    ok = client.post(
        "/api/json/upload",
        content='﻿{"a": 2}'.encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert ok.status_code == 200, ok.text
    with caplog.at_level(logging.WARNING, "json_ai_studio.controllers.uploads"):
        bad = client.post(
            "/api/json/upload",
            content=b'{"a": }',
            headers={"content-type": "application/json"},
        )
    assert bad.status_code == 400 and "column 7" in bad.json()["detail"]
    assert "content_type=application/json" in caplog.text


def test_json_sent_as_file_part(client):
    resp = _upload(client, json.dumps({"f": True}), as_file=True)
    assert resp.status_code == 200, resp.text


def test_over_1mb_accepted_and_over_limit_is_413(client, monkeypatch):
    big = json.dumps({"items": ["x" * 100] * 15_000})  # ~1.6 MB > Starlette's 1 MB
    assert _upload(client, big).status_code == 200

    monkeypatch.setenv("UPLOAD_MAX_BYTES", str(1024 * 1024))
    get_settings.cache_clear()
    try:
        resp = _upload(client, big)
    finally:
        get_settings.cache_clear()
    assert resp.status_code == 413
    assert "too large" in resp.json()["detail"]


def test_non_utf8_body_is_400_with_byte_offset(client):
    resp = client.post(
        "/api/json/upload",
        content=b'{"a": "\xff"}',
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 400
    assert "not UTF-8" in resp.json()["detail"] and "byte 7" in resp.json()["detail"]


def test_empty_multipart_body_field_uses_empty_object(client):
    resp = client.post("/api/json/upload", files={"session_id": (None, "")})
    assert resp.status_code in (200, 400)  # never 500
