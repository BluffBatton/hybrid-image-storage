"""Initialize a new local Lab 4 configuration without copying credentials."""
import argparse
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--api", type=int, default=8224)
parser.add_argument("--frontend", type=int, default=5294)
parser.add_argument("--rpc", type=int, default=8664)
parser.add_argument("--centralized", type=int, default=8225)
parser.add_argument("--cpuset", default="0,1,2,3")
args = parser.parse_args()
ports = [args.api, args.frontend, args.rpc, args.centralized]
cpus = args.cpuset.split(",")
if len(set(ports)) != 4 or any(not 1024 <= port <= 65535 for port in ports):
    parser.error("Provide four distinct, unprivileged ports")
if len(cpus) != 4 or len(set(cpus)) != 4 or not all(cpu.isascii() and cpu.isdecimal() for cpu in cpus):
    parser.error("Provide four distinct logical CPU IDs separated by commas")
if subprocess.check_output(["git", "branch", "--show-current"], text=True).strip() != "feature/lab4-experiments":
    parser.error("Run setup only in the Lab 4 worktree")
path = Path(".env.lab4-experiments")
if path.exists():
    parser.error("Keep the existing experimental env file")
for port in ports:
    try:
        with socket.socket() as sock:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("127.0.0.1", port))
    except OSError:
        parser.error(f"Loopback port {port} is unavailable")
Path("runtime/lab4").mkdir(parents=True, exist_ok=True)
subprocess.run([sys.executable, "-B", "-m", "scripts.setup_lab3", "--env-file", str(path)], check=True)
with path.open("a", encoding="ascii") as f:
    f.write(f"LAB3_API_PORT={args.api}\nLAB3_WEB_PORT={args.frontend}\nLAB3_RPC_PORT={args.rpc}\n"
            f"LAB4_CENTRAL_PORT={args.centralized}\nLAB4_CPUSET={args.cpuset}\n"
            f"LAB4_ENTROPY={secrets.token_hex(16)}\nLAB4_CENTRAL_AUTH={secrets.token_hex(32)}\n")
print("Local Lab 4 configuration created.")
