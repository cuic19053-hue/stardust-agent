"""Offline checks. Only synthetic accounts and files."""

import base64
import os
import sys
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import bcrypt
import jwt
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent / "app"))
from identity import Account, authenticate
from sealed import Upload
from storage_api import BUCKET, byte_range, metadata, parse_path, subject


class Checks(unittest.TestCase):
    def test_transition(self):
        original = "兼容-" + os.urandom(8).hex()
        for version in (b"2a", b"2b", b"2y"):
            verifier = bcrypt.hashpw(original.encode(), bcrypt.gensalt(rounds=10))
            account = Account(uuid4(), (b"$" + version + verifier[3:]).decode(), True)
            self.assertIsNone(authenticate(account, original + "x"))
            verified = authenticate(account, original)
            self.assertEqual(verified.user_id, account.user_id)
            self.assertTrue(verified.replacement.startswith("$argon2id$"))
            migrated = replace(account, verifier=verified.replacement)
            self.assertIsNone(authenticate(migrated, original + "x"))
            self.assertIsNone(authenticate(migrated, original).replacement)
            self.assertNotIn(account.verifier, repr(account))

    def test_status(self):
        good = "X" * 72
        verified = Account(
            uuid4(), bcrypt.hashpw(good.encode(), bcrypt.gensalt(10)).decode(), True
        )
        self.assertIsNone(authenticate(verified, good + "Y"))
        for attrs in [
            {"mfa": True},
            {"confirmed": False},
            {"deleted": True},
            {"anonymous": True},
            {"restricted_until": datetime.now(UTC) + timedelta(hours=1)},
            {"verifier": "invalid"},
        ]:
            self.assertIsNone(authenticate(replace(verified, **attrs), good))

    def test_sealed(self):
        u = Upload(uuid4(), "p", "text/plain", 3)
        cipher = AESGCM(os.urandom(32))
        payload = u.seal(cipher, 0, b"abc")
        self.assertEqual(u.open(cipher, 0, payload), b"abc")
        with self.assertRaises(InvalidTag):
            replace(u, name="other").open(cipher, 0, payload)
        with self.assertRaises(InvalidTag):
            u.open(cipher, 0, payload[:-1] + bytes([payload[-1] ^ 1]))
        with self.assertRaises(ValueError):
            u.open(cipher, 0, payload[:-1])

    def test_range(self):
        self.assertEqual(byte_range(None, 100), (0, 99))
        self.assertEqual(byte_range("bytes=80-180", 100), (80, 99))
        self.assertEqual(byte_range("bytes=-13", 100), (87, 99))
        for rg in ("bytes=99-0", "bytes=-0", "bytes=0-10,20-30", "bytes=100-"):
            with self.assertRaises(HTTPException) as err:
                byte_range(rg, 100)
            self.assertEqual(err.exception.status_code, 416)

    def test_path(self):
        owner = str(uuid4())
        pid = uuid4().hex
        path = f"{owner}/{pid}/{uuid4().hex}.txt"
        self.assertEqual(parse_path(owner, path), (pid, "text/plain"))
        for bad in [
            path.replace(owner, str(uuid4())),
            path + "/..",
            path + ".html",
            path + "%2f",
            path + "\n",
        ]:
            with self.assertRaises(HTTPException):
                parse_path(owner, bad)
        label = "bucketName " + base64.b64encode(BUCKET.encode()).decode()
        with self.assertRaises(HTTPException):
            metadata(label + "," + label + ",objectName YQ==")

    def test_tickets(self):
        key = os.urandom(48)
        now = int(time.time())
        data = {
            "iss": "stardust-stage",
            "aud": "stardust-stage",
            "role": "authenticated",
            "sub": str(uuid4()),
            "iat": now,
            "exp": now + 60,
        }

        def issue(**extra):
            return "Bearer " + jwt.encode({**data, **extra}, key, algorithm="HS256")

        self.assertEqual(subject(issue(), key), data["sub"])
        for kwargs in (
            {"iss": "other"},
            {"role": "anon"},
            {"exp": now + 601},
            {"exp": now - 10},
        ):
            with self.assertRaises(HTTPException):
                subject(issue(**kwargs), key)


if __name__ == "__main__":
    unittest.main()
