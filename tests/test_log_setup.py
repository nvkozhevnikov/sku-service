import logging
import re

from universal_supplier import log_setup


def test_configure_logging_is_idempotent_and_formats_utc(monkeypatch):
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        root.handlers = [h for h in root.handlers if not getattr(h, '_sterbrust', False)]
        monkeypatch.setenv('STERBRUST_LOG_LEVEL', 'debug')
        log_setup.configure_logging()
        log_setup.configure_logging()
        ours = [h for h in root.handlers if getattr(h, '_sterbrust', False)]
        assert len(ours) == 1 and root.level == logging.DEBUG
        record = logging.LogRecord('x.y', logging.WARNING, __file__, 1, 'source_collection_finished a=%s', (1,), None)
        line = ours[0].format(record)
        assert re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z WARNING x\.y pid=\d+ source_collection_finished a=1', line)
    finally:
        root.handlers, level = saved
        root.setLevel(level)


def test_unknown_level_falls_back_to_info(monkeypatch):
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        root.handlers = []
        monkeypatch.setenv('STERBRUST_LOG_LEVEL', 'verbose')
        log_setup.configure_logging()
        assert root.level == logging.INFO
    finally:
        root.handlers, level = saved
        root.setLevel(level)
