"""Seed a disposable account for the documentation images.

Every host is `example.com` and every credential is generated at run time, so what this
writes is synthetic: point it at a throwaway data directory, capture the pictures
`docs/development.md` describes, then delete the directory. It writes no reading, no
workout and no medicine value, because a real one must never reach this tree.
"""

from __future__ import annotations

import argparse
import os
import secrets
from pathlib import Path

SOURCES = {
    "omron": {"url": "https://omron.example.com", "enabled": True},
    "strong": {"url": "https://strong.example.com", "owner_id": "demo", "enabled": True},
    "records": {"url": "https://health.example.com", "enabled": False},
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default="data/demo", help="a throwaway data directory")
    parser.add_argument("--user", default="demo")
    parser.add_argument("--password", default=None, help="generated and printed when omitted")
    args = parser.parse_args()

    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["HEALTH_MCP_DATA_DIR"] = str(data_dir)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "health_mcp.web.settings")

    import django

    django.setup()

    from django.contrib.auth.models import User
    from django.core.management import call_command

    call_command("migrate", verbosity=0)

    from health_mcp.config import SettingsDocument, save_settings
    from health_mcp.web.models import issue
    from health_mcp.web.source_config import set_source_config

    account, _ = User.objects.get_or_create(username=args.user)
    account.is_staff = account.is_superuser = account.is_active = True
    password = args.password or secrets.token_urlsafe(16)
    account.set_password(password)
    account.save()

    save_settings(
        account,
        SettingsDocument(
            sources=SOURCES,
            categories={"disabled": ["labs"]},
            writes={"collections": ["memory", "symptoms", "measurements"]},
            context={"disabled": ["environment"]},
            tz="Pacific/Auckland",
        ),
    )
    for name in SOURCES:
        set_source_config(account, name, token=secrets.token_urlsafe(24))
    issue(account, "laptop")
    issue(account, "old-phone", days=90)

    print(f"data: {data_dir}")
    print(f"user: {args.user}  password: {password}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
