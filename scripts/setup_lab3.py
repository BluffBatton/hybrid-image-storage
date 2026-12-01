"""Create a dedicated local Compose env file without overwriting existing configuration."""

import argparse
import os
from pathlib import Path
import secrets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path(".env.lab3-compose"))
    parser.add_argument("--empty", action="store_true", help="Start without seed images for the browser acceptance run")
    args = parser.parse_args()
    values = {
        "LAB3_POSTGRES_PASSWORD": secrets.token_hex(32),
        "LAB3_POSTGRES_TEST_PASSWORD": secrets.token_hex(32),
        "LAB3_API_AUTH_SECRET": secrets.token_hex(32),
        "LAB3_DEMO_SEED": str(int(not args.empty)),
    }
    try:
        with os.fdopen(os.open(args.env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as stream:
            for key, value in values.items():
                stream.write(f"{key}={value}\n")
    except FileExistsError:
        parser.exit(1, "The selected env file already exists. Keep it for reuse or choose a new path.\n")
    print("Dedicated local Compose environment created.")


if __name__ == "__main__":
    main()
