"""Two separate key files: Fernet for the stored API key, HMAC for the fingerprints of addresses."""
from __future__ import annotations

import hmac
import os
import re
import stat
from base64 import b64decode
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from . import UnisenderError

VERSION = re.compile(r"[A-Za-z0-9_.-]{1,32}")
CHECK_TEXT = b"sku-unisender-hmac-check"


def _read_private(path: str | None, label: str) -> bytes:
    try:
        with Path(path or "").open("rb") as handle:
            mode = os.fstat(handle.fileno()).st_mode
            if not stat.S_ISREG(mode) or mode & 0o077:
                raise UnisenderError(f"{label}: файл доступен другим пользователям сервера. Нужны права 0400.")
            return handle.read(8192).strip()
    except OSError:
        raise UnisenderError(f"{label}: файл на сервере не настроен.") from None


class MasterKey:
    """Encrypts the API key.  A previous file is only needed while the key is being rotated."""

    def __init__(self, path: str | None, version: str, previous_path: str | None = None, previous_version: str = ""):
        self.version = version
        self._files = {version: path, **({previous_version: previous_path} if previous_path else {})}

    def _cipher(self, version: str) -> Fernet:
        if version not in self._files or not VERSION.fullmatch(version):
            raise UnisenderError("Версия мастер-ключа отличается от сохранённой. Обратитесь к администратору сервера.")
        try:
            return Fernet(_read_private(self._files[version], "Мастер-ключ"))
        except ValueError:
            raise UnisenderError("Мастер-ключ: неверный формат файла.") from None

    def raw(self) -> bytes:
        self._cipher(self.version)
        return _read_private(self._files[self.version], "Мастер-ключ")

    def encrypt(self, api_key: str) -> bytes:
        if not re.fullmatch(r"[\x21-\x7e]{8,512}", api_key or ""):
            raise UnisenderError("Проверьте формат ключа API UniSender.")
        return self._cipher(self.version).encrypt(api_key.encode())

    def decrypt(self, token: bytes, version: str) -> str:
        try:
            return self._cipher(version).decrypt(bytes(token)).decode()
        except (InvalidToken, UnicodeError):
            raise UnisenderError("Сохранённый ключ UniSender не удалось открыть.") from None


class HmacKeys:
    """File lines ``version:base64``.  The first line makes new fingerprints, a search uses every line."""

    def __init__(self, path: str | None, master: MasterKey | None = None):
        self._path, self._master = path, master
        self._keys: tuple[tuple[str, bytes], ...] = ()

    @property
    def keys(self) -> tuple[tuple[str, bytes], ...]:
        if not self._keys:
            self._keys = self._load()
        return self._keys

    def _load(self) -> tuple[tuple[str, bytes], ...]:
        found: dict[str, bytes] = {}
        master = self._master.raw() if self._master else b""
        for line in _read_private(self._path, "Ключ отпечатков").decode("ascii", "replace").splitlines():
            version, separator, encoded = line.strip().partition(":")
            try:
                key = b64decode(encoded, validate=True)
            except ValueError:
                key = b""
            if not separator or not VERSION.fullmatch(version) or version in found or len(key) < 32 or key in found.values():
                raise UnisenderError("Ключ отпечатков: неверный формат файла.")
            if master and key == b64decode(master, altchars=b"-_"):
                raise UnisenderError("Ключ отпечатков совпадает с мастер-ключом. Нужен отдельный ключ.")
            found[version] = key
        if not found:
            raise UnisenderError("Ключ отпечатков: файл пустой.")
        return tuple(found.items())

    def fingerprints(self, address: str) -> tuple[tuple[str, str], ...]:
        return tuple((version, hmac.digest(key, address.encode(), "sha256").hex()) for version, key in self.keys)

    def check_values(self) -> dict[str, str]:
        return {version: hmac.digest(key, CHECK_TEXT, "sha256").hex() for version, key in self.keys}
