"""Save provider credentials privately; does not send mail or call Shopify."""

import argparse
import os
import shlex
from getpass import getpass
from pathlib import Path

from dotenv import dotenv_values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=["shopify", "shopify-client", "resend"])
    args = parser.parse_args()
    path = Path(".local/providers.env")
    values = dict(dotenv_values(path)) if path.exists() else {}
    if args.provider == "shopify":
        values["SHOPIFY_ADMIN_TOKEN"] = getpass("Shopify Admin access token (hidden): ").strip()
    elif args.provider == "shopify-client":
        values.pop("SHOPIFY_ADMIN_TOKEN", None)
        values["SHOPIFY_CLIENT_ID"] = input("Shopify app client ID: ").strip()
        values["SHOPIFY_CLIENT_SECRET"] = getpass("Shopify app client secret (hidden): ").strip()
    else:
        values["RESEND_API_KEY"] = getpass("Resend API key (hidden): ").strip()
        values["EMAIL_FROM"] = input("Verified sender, e.g. rei <hello@example.com>: ").strip()
        values["MAIL_BACKEND"] = "resend"
    if any(not value or "\n" in value or "\r" in value for value in values.values()):
        parser.error("Empty or multiline values are not accepted")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as file:
        for key, value in values.items():
            if key not in {
                "SHOPIFY_ADMIN_TOKEN",
                "SHOPIFY_CLIENT_ID",
                "SHOPIFY_CLIENT_SECRET",
                "RESEND_API_KEY",
                "EMAIL_FROM",
                "MAIL_BACKEND",
            }:
                parser.error("Unexpected configuration key")
            file.write(key + "=" + shlex.quote(value) + "\n")
    os.replace(temporary, path)
    print("Saved privately to .local/providers.env. No provider request or message sent.")


if __name__ == "__main__":
    main()
