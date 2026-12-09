"""Scanner 404s (/.env, /.git/config, actuator) leave app.log (prod 2026-12)."""

from __future__ import annotations

import logging

from src.json_ai_studio.logging_config import UnknownPath404Filter
from src.json_ai_studio.main import app


def _record(path: str, status: int) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "h11_impl.py",
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", path, "1.1", status),
        None,
    )


def _filter() -> UnknownPath404Filter:
    f = UnknownPath404Filter()
    f.route_patterns = [r.path_regex for r in app.routes if hasattr(r, "path_regex")]
    return f


def test_unknown_path_404_demoted_and_dropped_at_info():
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
    f = _filter()
    for path in ("/.env", "/.git/config", "/actuator/health", "/phpinfo.php"):
        rec = _record(path, 404)
        assert f.filter(rec) is False
        assert rec.levelname == "DEBUG"


def test_unknown_path_404_kept_when_debug():
    access = logging.getLogger("uvicorn.access")
    old = access.level
    access.setLevel(logging.DEBUG)
    try:
        assert _filter().filter(_record("/.env", 404)) is True
    finally:
        access.setLevel(old)


def test_route_404_and_other_statuses_untouched():
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
    f = _filter()
    rec = _record("/api/sessions/deadbeef?x=1", 404)  # real route, unknown id
    assert f.filter(rec) is True and rec.levelname == "INFO"
    assert f.filter(_record("/.env", 401)) is True
    assert f.filter(_record("/api/health", 200)) is True


def test_filter_installed_on_access_logger():
    assert any(
        isinstance(x, UnknownPath404Filter)
        for x in logging.getLogger("uvicorn.access").filters
    )


def test_unknown_path_with_query_and_post_demoted():
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
    rec = _record("/wp-login.php?redirect=/admin", 404)
    assert _filter().filter(rec) is False


def test_non_tuple_args_pass_through():
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "f", 1, "plain", None, None)
    assert _filter().filter(rec) is True
