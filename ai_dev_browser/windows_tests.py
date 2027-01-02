"""Run one headless Chrome or Edge test group under a dedicated Windows account."""

import argparse
import subprocess

from ._windows_tests import run_group


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--test-sid", required=True, help="SID supplied for the Windows test account"
    )
    parser.add_argument(
        "command", nargs=argparse.REMAINDER, help="Test command after --"
    )
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("Supply the test command after --")
    try:
        return run_group(args.test_sid, command)
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
