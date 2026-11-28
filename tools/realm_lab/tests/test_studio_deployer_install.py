"""Systemd uses a literal WorkingDirectory but word lists for command/paths."""
from pathlib import PurePosixPath as Path
import unittest

from tools.realm_lab.install_studio_deployer import render_unit


class StudioWorkerUnitTests(unittest.TestCase):
    def test_working_directory_is_literal_and_command_paths_are_quoted(self):
        unit = render_unit(Path('/srv/apps/wow lab'), Path('/usr/bin/python3'))
        self.assertIn('\nWorkingDirectory=/srv/apps/wow lab\n', unit)
        self.assertIn('ExecStart="/usr/bin/python3" -u "/srv/apps/wow lab/tools/realm_lab/studio_deploy.py" --serve', unit)
        self.assertIn('ReadWritePaths="/srv/apps/wow lab/runtime/lab/character-deploy"', unit)

    def test_specifiers_are_literal_and_control_characters_are_rejected(self):
        unit = render_unit(Path('/srv/wow%realm'), Path('/usr/bin/python3'))
        self.assertIn('WorkingDirectory=/srv/wow%%realm\n', unit)
        for value in ('/srv/wow\nExecStart=bad', '/srv/wow\r', '/srv/wow$BAD'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                render_unit(Path(value), Path('/usr/bin/python3'))
