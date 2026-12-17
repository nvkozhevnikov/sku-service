"""Files of supplier versions on the VM disk, outside the web root.  Name = channel id / sha256 + extension."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path

from .errors import ChannelError

EXTENSIONS = {"xlsx": "xlsx", "csv": "csv", "xml": "xml", "yml": "xml"}
RELATIVE = re.compile(r"^[0-9]+/[0-9a-f]{64}\.(xlsx|csv|xml)$")


class FileStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.incoming = self.root / "incoming"

    def new_temp(self):
        """Open an exclusive temp file in ``incoming``; the caller streams into it and calls :meth:`place`."""
        self.incoming.mkdir(parents=True, exist_ok=True, mode=0o750)
        handle, name = tempfile.mkstemp(dir=self.incoming, prefix="part-")
        return os.fdopen(handle, "wb"), Path(name)

    @staticmethod
    def sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def place(self, channel_id: int, temp: Path, sha256: str, fmt: str) -> str:
        extension = EXTENSIONS.get(fmt)
        if extension is None or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ChannelError("STORE_BAD_NAME")
        relative = f"{int(channel_id)}/{sha256}.{extension}"
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        if target.exists():
            temp.unlink(missing_ok=True)  # same bytes already stored for this channel
        else:
            shutil.move(str(temp), target)
            os.chmod(target, 0o640)
        return relative

    def path(self, relative: str) -> Path:
        if not RELATIVE.fullmatch(relative or ""):
            raise ChannelError("STORE_BAD_PATH")
        full = (self.root / relative).resolve()
        if self.root.resolve() not in full.parents:
            raise ChannelError("STORE_BAD_PATH")
        return full

    def remove(self, relative: str) -> bool:
        path = self.path(relative)
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
