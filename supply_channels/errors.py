"""One error type with a stable machine code; the code is stored on the file version and shown to the operator."""
from __future__ import annotations


class ChannelError(RuntimeError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)
