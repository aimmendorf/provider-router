"""Exercise only the argument parser: no prompt reads, processes or connections."""
import io
import unittest
from contextlib import redirect_stderr

from local_eval import parse_args


class LocalEvalArgs(unittest.TestCase):
    base = ["D:/models/sub/model.gguf", "prompt.txt"]

    def test_default_server(self):
        args = parse_args(self.base + ["--host", "gpu-1.lan"])
        self.assertEqual(args.remote_server, "D:/models/sub/llama-server.exe")
        self.assertEqual(args.port, 18184)

    def test_override_and_port_boundaries(self):
        server = "C:/bin/llama_v2.exe"
        for port in (1024, 65535):
            args = parse_args(self.base + ["--host", "gpu", "--remote-server", server, "--port", str(port)])
            self.assertEqual(args.remote_server, server)
            self.assertEqual(args.port, port)

    def test_invalid_inputs(self):
        cases = [[model, "prompt.txt"] for model in ("relative.gguf", "D:/m.bin", "D:/a;b.gguf")]
        for flag, values in {
            "--host": ["", "-oProxyCommand", "gpu;cmd", "user@host"],
            "--port": ["1023", "65536", "NaN"],
            "--remote-server": ["", "server.exe", "D:/x.cmd", "D:/a b.exe", "D:/x.exe;cmd", r"D:\x.exe"],
        }.items():
            cases.extend(self.base + [flag, value] for value in values)
        for argv in cases:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                parse_args(argv)
            self.assertEqual(error.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
