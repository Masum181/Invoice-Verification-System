"""Run the suite on a newly initialized, password-protected loopback cluster."""

import argparse
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pg-bin", type=Path, help="Directory containing initdb and pg_ctl"
    )
    args = parser.parse_args()
    pg_bin = args.pg_bin
    if pg_bin is None:
        initdb = shutil.which("initdb")
        if not initdb:
            parser.error("Specify --pg-bin or add PostgreSQL binaries to PATH")
        pg_bin = Path(initdb).parent
    pg_bin = pg_bin.resolve()
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    def run(tool, *args):
        binary = pg_bin / (tool + ".exe" if os.name == "nt" else tool)
        subprocess.run(
            [str(binary), *args],
            check=True,
            creationflags=flags,
            stdout=subprocess.DEVNULL,
        )

    with tempfile.TemporaryDirectory(prefix="invoice_verify_") as folder:
        root = Path(folder)
        data = root / "cluster"
        password = secrets.token_hex(24)
        secret = root / "initial-password"
        secret.write_text(password, encoding="ascii")
        run(
            "initdb",
            "-D",
            str(data),
            "-U",
            "testadmin",
            "-A",
            "scram-sha-256",
            "--pwfile=" + str(secret),
            "--no-sync",
            "--encoding=UTF8",
            "--locale=C",
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        options = f"-h 127.0.0.1 -p {port}"
        if os.name != "nt":
            options += " -k ''"
        run(
            "pg_ctl",
            "-D",
            str(data),
            "-l",
            str(root / "postgres.log"),
            "-o",
            options,
            "-w",
            "start",
        )
        try:
            url = f"postgresql+asyncpg://testadmin:{password}@127.0.0.1:{port}/postgres"
            return subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    "--tb=short",
                    "tests",
                ],
                cwd=Path(__file__).resolve().parents[1],
                env={**os.environ, "TEST_DATABASE_URL": url},
                check=False,
            ).returncode
        finally:
            run("pg_ctl", "-D", str(data), "-m", "fast", "-w", "stop")


if __name__ == "__main__":
    sys.exit(main())
