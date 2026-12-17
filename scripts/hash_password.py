"""Print an ADMIN_PASSWORD_HASH for the .env file. Usage: python scripts/hash_password.py"""

import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.auth import hash_password  # noqa: E402


def main() -> None:
    pw = getpass.getpass("New admin password: ")
    if len(pw) < 12:
        sys.exit("Use at least 12 characters.")
    if pw != getpass.getpass("Repeat: "):
        sys.exit("Passwords do not match.")
    print(hash_password(pw))


if __name__ == "__main__":
    main()
