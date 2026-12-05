"""Metadata-only catalog operations; apply defaults to dry run."""

import argparse
import json
import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.catalog import CatalogError, edit_catalog, export_catalog, load_draft


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=os.environ.get("CATALOG_DATABASE_URL"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    sub.add_parser("export")
    sub.add_parser("validate").add_argument("file", type=Path)
    apply = sub.add_parser("apply")
    apply.add_argument("file", type=Path)
    apply.add_argument("--apply", action="store_true", help="Commit the complete batch")
    args = parser.parse_args()
    if not args.database_url or not args.database_url.startswith("postgresql"):
        parser.error("explicit PostgreSQL --database-url or CATALOG_DATABASE_URL required")
    engine = None
    try:
        draft = None
        if args.command in ("validate", "apply"):
            if args.file.stat().st_size > 1048576:
                raise CatalogError("draft exceeds 1 MiB")
            draft = load_draft(args.file.read_text())
        engine = create_engine(
            args.database_url,
            hide_parameters=True,
            connect_args={"connect_timeout": 3, "options": "-c statement_timeout=10000"},
        )
        with Session(engine) as db, db.begin():
            if draft is None:
                result = export_catalog(db)
            else:
                result = edit_catalog(db, draft, apply=bool(getattr(args, "apply", False)))
        print(json.dumps(result, indent=2))
    except CatalogError as exc:
        parser.exit(1, f"Catalog rejected: {exc}\n")
    except (ValueError, OSError, SQLAlchemyError):
        parser.exit(1, "Catalog rejected: invalid input, configuration or database conflict.\n")
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    main()
