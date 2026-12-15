"""Authenticated, ordered blocks. The unencrypted name and size are bound to each block."""

import os
from dataclasses import dataclass
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BLOCK = 6 * 1024 * 1024
MAX_FILE = 50_000_000


@dataclass(frozen=True)
class Upload:
    id: UUID
    name: str
    mime: str
    size: int

    def aad(self, offset):
        if (
            not 0 < self.size <= MAX_FILE
            or not 0 <= offset < self.size
            or offset % BLOCK
        ):
            raise ValueError("bad block bounds")
        return (
            b"stardust-file-v1\0"
            + self.id.bytes
            + self.size.to_bytes(8, "big")
            + offset.to_bytes(8, "big")
            + (self.mime + "\0" + self.name).encode()
        )

    def seal(self, cipher: AESGCM, offset: int, data: bytes) -> bytes:
        if len(data) != min(BLOCK, self.size - offset):
            raise ValueError("bad block length")
        nonce = os.urandom(12)
        return nonce + cipher.encrypt(nonce, data, self.aad(offset))

    def open(self, cipher: AESGCM, offset: int, data: bytes) -> bytes:
        if len(data) != min(BLOCK, self.size - offset) + 28:
            raise ValueError("bad encrypted block length")
        return cipher.decrypt(data[:12], data[12:], self.aad(offset))
