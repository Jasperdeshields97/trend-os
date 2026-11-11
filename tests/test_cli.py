"""The command line wires the configured brakes through."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from trend_os import cli
from trend_os.config import Config


class WallClockWiring(unittest.TestCase):
    def _deadline(self, func, *args):
        cfg = Config({}, {}, (), 900)
        with mock.patch.object(cli, "make_context", side_effect=RuntimeError("stop")) as made:
            with self.assertRaises(RuntimeError):
                func(Path(tempfile.mkdtemp()), cfg, *args)
        return made.call_args.args[2]

    def test_run_passes_deadline(self):
        self.assertAlmostEqual(self._deadline(cli.cmd_run, False), time.time() + 900, delta=5)

    def test_health_passes_deadline(self):
        self.assertAlmostEqual(self._deadline(cli.cmd_health), time.time() + 900, delta=5)


if __name__ == "__main__":
    unittest.main()
