from __future__ import annotations

import argparse
from getpass import getpass
from pathlib import Path

from argon2 import PasswordHasher

from app.db import Database


def reset_password(database_path: Path, password: str, confirmation: str) -> None:
    if not database_path.is_file():
        raise ValueError("The database does not exist.")
    if not password:
        raise ValueError("The password cannot be empty.")
    if password != confirmation:
        raise ValueError("The passwords do not match.")
    Database(database_path).replace_administrator_password(PasswordHasher().hash(password))


def main() -> None:
    parser = argparse.ArgumentParser(description="Reset the administrator password.")
    parser.add_argument("--database", type=Path, required=True)
    arguments = parser.parse_args()
    reset_password(
        arguments.database,
        getpass("New administrator password: "),
        getpass("Confirm administrator password: "),
    )
    print("The administrator password was reset.")


if __name__ == "__main__":
    main()
