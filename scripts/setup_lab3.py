"""Create a dedicated local Compose env file without overwriting existing configuration."""

import argparse
import os
from pathlib import Path
import secrets
import socket


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path(".env.lab3-compose"))
    parser.add_argument("--empty", action="store_true", help="Start without seed images for the browser acceptance run")
    parser.add_argument("--slot", type=int, help="Isolated project, loopback ports and LAB3_SUBNET for the network override (1–254)")
    args = parser.parse_args()
    values = {
        "LAB3_POSTGRES_PASSWORD": secrets.token_hex(32),
        "LAB3_POSTGRES_TEST_PASSWORD": secrets.token_hex(32),
        "LAB3_API_AUTH_SECRET": secrets.token_hex(32),
        "LAB3_DEMO_SEED": str(int(not args.empty)),
    }
    if args.slot is not None:
        if not 1 <= args.slot <= 254:
            parser.error("--slot must be between 1 and 254")
        values["COMPOSE_PROJECT_NAME"] = f"lab3-{args.slot}-{secrets.token_hex(4)}"
        values["LAB3_SUBNET"] = f"10.254.{args.slot}.0/24"
        for index, service in enumerate(("WEB", "API", "RPC", "TEST_POSTGRES", "TEST_IPFS")):
            port = 20000 + args.slot * 5 + index
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", port))
                except OSError:
                    parser.error(f"Loopback port {port} unavailable. Choose another slot.")
            values[f"LAB3_{service}_PORT"] = str(port)
    try:
        with os.fdopen(os.open(args.env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as stream:
            for key, value in values.items():
                stream.write(f"{key}={value}\n")
    except FileExistsError:
        parser.exit(1, "The selected env file already exists. Keep it for reuse or choose a new path.\n")
    print("Dedicated local Compose environment created.")


if __name__ == "__main__":
    main()
