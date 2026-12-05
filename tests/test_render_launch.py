"""Hosting-only tests, runnable without development dependencies."""

import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from scripts.render_launch import main, normalize_database_url


class RenderLaunchTests(unittest.TestCase):
    def test_native_schemes_preserve_credentials_and_options(self):
        suffix = "user:p%40ss%2Fword@host:5432/db?sslmode=require&connect_timeout=3"
        for scheme in ("postgres", "postgresql", "postgresql+psycopg"):
            self.assertEqual(
                normalize_database_url(scheme + "://" + suffix), "postgresql+psycopg://" + suffix
            )

    def test_unsupported_schemes(self):
        for value in ("", "sqlite:///secret", "mysql://secret", "POSTGRES://secret"):
            with self.assertRaises(ValueError):
                normalize_database_url(value)

    def test_normalizes_before_launcher_import_and_closes_proxy_trust(self):
        import types

        def delegated(argv):
            self.assertEqual(os.environ["DATABASE_URL"], "postgresql+psycopg://fixture")
            self.assertEqual(os.environ["FORWARDED_ALLOW_IPS"], "")
            self.assertEqual(os.environ["UVICORN_ACCESS_LOG"], "false")
            self.assertEqual(argv, ["migrate"])
            return 17

        with (
            patch.dict(
                os.environ,
                {"DATABASE_URL": "postgres://fixture", "FORWARDED_ALLOW_IPS": "*"},
                clear=True,
            ),
            patch.dict(sys.modules, {"scripts.launch": types.SimpleNamespace(main=delegated)}),
        ):
            self.assertEqual(main(["migrate"]), 17)

    def test_real_subprocess_refusals_do_not_echo_credentials(self):
        sentinel = "DO-NOT-PRINT-HOSTING-SECRET"
        for dsn in (
            "sqlite:///" + sentinel,
            "postgres://fixture:" + sentinel + "@127.0.0.1:1/no_database",
        ):
            result = subprocess.run(
                [sys.executable, "-m", "scripts.render_launch", "preflight", "web"],
                env={
                    "PATH": os.defpath,
                    "DATABASE_URL": dsn,
                    "APP_SECRET": sentinel * 2,
                    "APP_ENV": "test",
                },
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(sentinel, result.stdout + result.stderr)
            self.assertNotIn("Traceback", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
