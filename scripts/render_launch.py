"""Render DSN adapter. Run as a module from the release root, before app imports."""

import json
import os
import sys


def normalize_database_url(value):
    # Replace only the scheme: do not decode/re-encode credentials or query options.
    for prefix in ("postgres://", "postgresql://", "postgresql+psycopg://"):
        if value.startswith(prefix):
            return "postgresql+psycopg://" + value[len(prefix) :]
    raise ValueError("unsupported_database_scheme")


def main(argv=None):
    try:
        os.environ["DATABASE_URL"] = normalize_database_url(os.environ.get("DATABASE_URL", ""))
    except ValueError:
        print(json.dumps({"status": "rejected", "reason": "unsupported_database_scheme"}))
        return 2
    # No verified Render proxy trust boundary yet. Never accept arbitrary forwarded IPs.
    os.environ["FORWARDED_ALLOW_IPS"] = ""
    # Confirmation links carry tokens; Uvicorn's request access log would record them.
    os.environ["UVICORN_ACCESS_LOG"] = "false"
    from scripts.launch import main as launch

    return launch(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    sys.exit(main())
