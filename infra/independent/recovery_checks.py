"""Offline regression tests for the source gate and encrypted recovery inputs."""

import hashlib
import hmac
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

from app.sealed import AESGCM
from cold_recovery import isolated_postgres, unseal
from source_check import FIELDS, HEADER, differences, parse_csv, source_sql


class RecoveryChecks(unittest.TestCase):
    def setUp(self):
        self.rows = [",".join(HEADER)] + [f"{name},3,{'a' * 64}" for name in FIELDS]
        self.baseline = parse_csv("\n".join(self.rows))

    def test_same_count_different_content(self):
        result = self.baseline.copy()
        result["public.projects"] = (3, "b" * 64)
        result["public.messages"] = (5, "c" * 64)
        result["public.documents"] = (2, "d" * 64)
        self.assertEqual(
            differences(self.baseline, result),
            {"public.projects": 0, "public.messages": 2, "public.documents": -1},
        )

    def test_order_and_csv_encoding(self):
        actual = parse_csv(
            "\ufeff" + "\r\n".join([self.rows[0], *reversed(self.rows[1:])])
        )
        self.assertEqual(differences(self.baseline, actual), {})

    def test_incomplete_or_corrupt_metrics(self):
        for rows in (
            self.rows[:-1],
            self.rows + [self.rows[2]],
            self.rows[1:],
            self.rows[:-1] + ["storage.objects,1,bad"],
            self.rows + ["unexpected,1," + "b" * 64],
        ):
            with self.assertRaises(RuntimeError):
                parse_csv("\n".join(rows))

    def test_read_only_scope(self):
        q = source_sql().lower()
        self.assertEqual(len(FIELDS), 34)
        self.assertIn("repeatable read read only", q)
        self.assertEqual(q.count("having not row_security_active("), len(FIELDS))
        for forbidden in (
            "encrypted_password",
            "confirmation_token",
            "recovery_token",
            "refresh_token",
            "select *",
            "auth.sessions",
            "auth.refresh_tokens",
        ):
            self.assertNotIn(forbidden, q)

    def test_invalid_docker_target(self):
        with (
            patch.dict(os.environ, DOCKER_HOST="tcp://example.invalid:1234"),
            self.assertRaises(RuntimeError),
            isolated_postgres(),
        ):
            self.fail("must not create container")

    def test_archive_and_object_authentication(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "objects").mkdir()
            master = os.urandom(32)
            for fmt, file in (
                (b"SDB1", root / "sample.gcm"),
                (b"SDB2", root / "objects" / "sample.gcm"),
            ):
                nonce = os.urandom(12)
                aad = file.name.encode()
                key = (
                    master
                    if fmt == b"SDB1"
                    else hmac.new(
                        master, b"stardust/object/v2\0" + aad, hashlib.sha256
                    ).digest()
                )
                data = fmt + nonce + AESGCM(key).encrypt(nonce, b"sample", aad)
                file.write_bytes(data)
                self.assertEqual(unseal(file, master), b"sample")
                renamed = file.with_name("changed.gcm")
                renamed.write_bytes(data)
                with self.assertRaises(InvalidTag):
                    unseal(renamed, master)
                file.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
                with self.assertRaises(InvalidTag):
                    unseal(file, master)


if __name__ == "__main__":
    unittest.main()
