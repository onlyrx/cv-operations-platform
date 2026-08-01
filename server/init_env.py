"""Create a local .env file with fresh bootstrap credentials."""

import argparse
import base64
import os
import secrets
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate a secure CVOPS .env file")
    parser.add_argument("--output", type=Path, default=Path(".env"))
    parser.add_argument("--email", default="admin@cvops.local")
    args = parser.parse_args()

    output = args.output.resolve()
    if output.exists():
        parser.error("refusing to overwrite existing file: {}".format(output))

    password = secrets.token_urlsafe(18)
    master_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    content = "\n".join([
        "CVOPS_BOOTSTRAP_ADMIN_EMAIL={}".format(args.email.strip() or "admin@cvops.local"),
        "CVOPS_BOOTSTRAP_ADMIN_PASSWORD={}".format(password),
        "CVOPS_MASTER_KEY={}".format(master_key),
        "CVOPS_DB_PATH=server/data/cvops.db",
        "CVOPS_SEED_DEMO=0",
        "CVOPS_COOKIE_SECURE=false",
        "CVOPS_ALLOW_TEST_IDENTITY=false",
        "CVOPS_TRUST_PROXY_HEADERS=false",
        "CVOPS_ACCESS_TOKEN_MINUTES=30",
        "CVOPS_REFRESH_TOKEN_DAYS=14",
        "CVOPS_ALARM_WORKERS=4",
        "CVOPS_NOTIFICATION_WORKERS=4",
        "CVOPS_WORK_ORDER_WORKERS=4",
        "CVOPS_API_PROXY_TARGET=http://127.0.0.1:8000",
        "",
    ])
    output.write_text(content, encoding="utf-8")
    try:
        output.chmod(0o600)
    except OSError:
        pass

    print("Created {}".format(output))
    print("Bootstrap email: {}".format(args.email.strip() or "admin@cvops.local"))
    print("Bootstrap password: {}".format(password))
    print("Store the password securely; it is not written anywhere else.")


if __name__ == "__main__":
    main()

