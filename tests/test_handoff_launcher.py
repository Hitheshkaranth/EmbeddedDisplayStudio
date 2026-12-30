"""Run the hardware launcher against a fake target filesystem."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.name == 'posix', 'POSIX target launcher; run under WSL')
class LauncherTests(unittest.TestCase):
    def test_release_map_and_operator_override(self):
        launcher = Path(__file__).resolve().parents[1] / 'target/bin/hmi-hwd-launch'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / 'usr/bin/hmi-hwd-native'
            binary.parent.mkdir(parents=True)
            binary.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            binary.chmod(0o755)
            config = root / 'opt/hmi_apps/current/hwd.json'
            config.parent.mkdir(parents=True)
            config.write_text('{}')
            env = dict(os.environ, HMI_ROOT=directory)
            env.pop('HMI_HWD_CONFIG', None)
            env.pop('HMI_HWD_PYTHON_ONLY', None)
            result = subprocess.run(['sh', str(launcher)], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(str(config), result.stdout)
            defaults = root / 'etc/default/hmi-hwd'
            defaults.parent.mkdir(parents=True)
            defaults.write_text('HMI_HWD_CONFIG=/custom/operator-hwd.json\n')
            result = subprocess.run(['sh', str(launcher)], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('/custom/operator-hwd.json', result.stdout)


if __name__ == '__main__':
    unittest.main()
