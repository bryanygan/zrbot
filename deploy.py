"""Deploy the linked production worker only after it confirms an idle window."""
import argparse
import secrets
import shutil
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--identity", help="Optional private key path for Railway SSH")
    parser.add_argument("--message", required=True)
    args = parser.parse_args()
    cli = shutil.which("railway.cmd") or shutil.which("railway")
    if not cli:
        sys.exit("Railway CLI required")
    root = Path(__file__).resolve().parent
    target = ["--project", "449d7283-4890-4bfc-bfdc-a72801cb2e3a", "--service", "worker",
              "--environment", "production"]
    nonce = secrets.token_hex(16)

    def control(action):
        identity = ["-i", args.identity] if args.identity else []
        return subprocess.check_output([cli, "ssh", *target, *identity, "--", "python", "-m",
                                        "utils.deploy_guard", action, nonce],
                                       cwd=root, text=True, timeout=30).strip()

    reply = control("acquire")
    if reply != "idle-and-paused":
        sys.exit(f"Deployment blocked: {reply}")
    try:
        subprocess.run([cli, "up", *target, "--message", args.message, "--detach"], cwd=root, check=True)
    except BaseException:
        control("release")
        raise
    print("Check Railway status and startup logs. The old worker pause expires after 10 minutes.")


if __name__ == "__main__":
    main()
