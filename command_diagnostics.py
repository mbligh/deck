"""Human-readable diagnostics for failed native commands (not Atlas telemetry)."""
import shlex
import sys


def report_command_failure(argv, directory, stderr=None):
    # The temporary output directory is removed after the request. Recreate it
    # before rerunning the exact argv, so a pasted command works as printed.
    command = shlex.join(["mkdir", "-p", "--", str(directory)]) + " && " + shlex.join(argv)
    detail = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    print("Command failed; rerun:\n" + command + ("\n" + detail.rstrip() if isinstance(detail, str) and detail.strip() else ""),
          file=sys.stderr, flush=True)
