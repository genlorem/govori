"""Токен шортката (`?token=`) не попадает в relay.log: маска в access-логе uvicorn (решение 05.12.2026)."""
from __future__ import annotations

import io
import logging
import logging.config

from govori import server

TOKEN = "0123456789abcdef0123456789abcdef"


def _access_record(path: str) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                             ("172.20.0.4:59724", "POST", path, "1.1", 200), None)


def test_mask_token_in_query_keeps_other_params():
    assert server.mask_token(f"/note?stage=classify&token={TOKEN}") == "/note?stage=classify&token=***"
    assert server.mask_token(f"/note?token={TOKEN}&text=1") == "/note?token=***&text=1"
    assert server.mask_token("/note?stage=auto") == "/note?stage=auto"
    assert server.mask_token("/v1/onboarding/config?token= HTTP") == "/v1/onboarding/config?token=*** HTTP"


def test_filter_masks_access_record_args():
    rec = _access_record(f"/note?stage=classify&token={TOKEN}")
    assert server.MaskTokenFilter().filter(rec) is True
    assert TOKEN not in rec.getMessage() and "token=***" in rec.getMessage()


def test_uvicorn_log_config_writes_masked_access_line():
    conf = server.uvicorn_log_config()
    logging.config.dictConfig(conf)
    buf = io.StringIO()
    lg = logging.getLogger("uvicorn.access")
    handler = lg.handlers[0]
    handler.setStream(buf)
    lg.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "POST", f"/note?stage=auto&async=1&token={TOKEN}", "1.1", 200)
    out = buf.getvalue()
    assert TOKEN not in out and "token=***" in out


def test_install_access_log_mask_is_idempotent():
    server.install_access_log_mask()
    server.install_access_log_mask()
    lg = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, server.MaskTokenFilter) for f in lg.filters) == 1
