"""Manual upload in the panel (permission ``channels.upload``).  Same size, format and ZIP checks as a download."""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import BinaryIO

from ..config import Limits
from ..errors import ChannelError
from ..storage import FileStore
from .base import Fetched
from .http import Downloaded, finish


def receive_upload(stream: BinaryIO, store: FileStore, limits: Limits, *, filename: str,
                   modified_at: datetime | None = None, hint: str | None = None) -> Fetched:
    """Write an uploaded stream to a temp file under the limits and describe it.  The caller registers the version."""
    handle, temp = store.new_temp()
    digest, size = hashlib.sha256(), 0
    try:
        with handle:
            for chunk in iter(lambda: stream.read(64 * 1024), b""):
                size += len(chunk)
                if size > limits.max_file_bytes:
                    raise ChannelError("FILE_TOO_LARGE", f">{limits.max_file_bytes}")
                digest.update(chunk)
                handle.write(chunk)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    safe_name = "".join(ch for ch in filename.replace("\\", "/").rsplit("/", 1)[-1] if ch.isprintable())[:200]
    return finish(Downloaded(200, {}, size, digest.hexdigest(), temp), limits, hint=hint,
                  original_name=safe_name, remote_modified_at=modified_at)
