import io
import shlex
import unittest
from contextlib import redirect_stderr
from command_diagnostics import report_command_failure


class CommandDiagnosticsTests(unittest.TestCase):
    def test_shell_quoting_and_temporary_directory(self):
        argv = ["curl", "--write-out", "%{http_code}\\n%{url_effective}",
                "--", "https://example.org/feed?a=1&b=two words"]
        directory = "/tmp/deck example"
        output = io.StringIO()
        with redirect_stderr(output):
            report_command_failure(argv, directory, b"curl: bad option\n")
        message = output.getvalue()
        command = message.split("Command failed; rerun:\n", 1)[1].split("\ncurl: bad option", 1)[0]
        self.assertEqual(shlex.split(command), ["mkdir", "-p", "--", directory, "&&"] + argv)
        self.assertIn("curl: bad option", message)
