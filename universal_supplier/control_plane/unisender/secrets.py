"""Use the SKU dependency for authenticated encryption with a deployment key file."""
from base64 import urlsafe_b64decode
from pathlib import Path
import os
import re
import stat

from cryptography.fernet import Fernet, InvalidToken

from .client import UnisenderError


class Secrets:
    def __init__(self, path, version):
        self.path = Path(path) if path else None
        self.version = version

    def key_material(self):
        try:
            if not self.path or not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", self.version):
                raise ValueError
            with self.path.open("rb") as key_file:
                mode = os.fstat(key_file.fileno()).st_mode
                if not stat.S_ISREG(mode) or (os.name != "nt" and mode & 0o077):
                    raise ValueError
                key = key_file.read(256).strip()
            return Fernet(key), urlsafe_b64decode(key)
        except (OSError, TypeError, ValueError):
            raise UnisenderError("На сервере не настроен файл ключа шифрования Unisender.") from None

    def encrypt(self, value):
        if not isinstance(value, str) or not re.fullmatch(r"[\x21-\x7e]{8,512}", value):
            raise UnisenderError("Проверьте формат ключа API Unisender.")
        cipher, _ = self.key_material()
        return cipher.encrypt(value.encode())

    def open(self, connection):
        if connection["key_version"] != self.version:
            raise UnisenderError("Версия ключа шифрования отличается. Обратитесь к администратору.")
        cipher, key = self.key_material()
        try:
            secret = cipher.decrypt(bytes(connection["encrypted_key"])).decode()
        except (TypeError, ValueError, InvalidToken):
            raise UnisenderError("Сохранённый ключ Unisender не удалось открыть.") from None
        return secret, key
