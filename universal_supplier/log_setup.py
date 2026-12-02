"""One log format for the panel and the manual collection worker.

Without this setup Python prints WARNING and higher records as bare text
(no time, level or logger) and drops INFO records. Docker keeps stderr of
the web container, rotated by compose.release.yml.
"""
import logging
import os
import sys
import time

FORMAT = '%(asctime)s %(levelname)s %(name)s pid=%(process)d %(message)s'
LEVELS = ('DEBUG', 'INFO', 'WARNING', 'ERROR')


class UtcFormatter(logging.Formatter):
    converter = time.gmtime

    def formatTime(self, record, datefmt=None):
        return time.strftime('%Y-%m-%dT%H:%M:%S', self.converter(record.created)) + f'.{int(record.msecs):03d}Z'


def configure_logging():
    """Idempotent. STERBRUST_LOG_LEVEL selects DEBUG/INFO/WARNING/ERROR (default INFO)."""
    root = logging.getLogger()
    if any(getattr(handler, '_sterbrust', False) for handler in root.handlers):
        return
    level = os.environ.get('STERBRUST_LOG_LEVEL', 'INFO').strip().upper()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(UtcFormatter(FORMAT))
    handler._sterbrust = True
    root.addHandler(handler)
    root.setLevel(level if level in LEVELS else 'INFO')
