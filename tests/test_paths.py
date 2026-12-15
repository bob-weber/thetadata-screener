"""Working files live in data/; logins live in creds/.

Run:  gui-env/bin/python -m unittest discover tests

Each case runs from a temporary directory so the real files are never touched.
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from core.paths import creds_file, data_file, migrate_layout


class Layout(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix="lso-paths-test-")
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_root_working_files_move_into_data_and_creds(self):
        Path("schwab_creds.txt").write_text("app_key=K\n")
        Path("schwab_token.json").write_text("{}")
        Path("tastytrade_creds.txt").write_text("client_secret=S\n")
        Path("positions.json").write_text("{}")
        Path("my_option_events_IRA.json").write_text("{}")
        Path("price_screen_cache.json").write_text("{}")
        Path("durable-tags.json").write_text("{}")
        Path("litigation.json").write_text("{}")

        migrate_layout()

        self.assertEqual(creds_file("schwab_creds.txt").read_text(), "app_key=K\n")
        self.assertTrue(creds_file("schwab_token.json").exists())
        self.assertTrue(creds_file("tastytrade_creds.txt").exists())
        self.assertTrue(data_file("positions.json").exists())
        self.assertTrue(data_file("my_option_events_IRA.json").exists())
        self.assertTrue(data_file("price_screen_cache.json").exists())
        self.assertFalse(Path("schwab_creds.txt").exists())
        self.assertFalse(Path("positions.json").exists())
        self.assertTrue(Path("durable-tags.json").exists())
        self.assertTrue(Path("litigation.json").exists())

    def test_existing_destination_is_left_alone(self):
        Path("data").mkdir()
        Path("creds").mkdir()
        data_file("positions.json").write_text('{"keep": true}')
        creds_file("schwab_token.json").write_text('{"keep": true}')
        Path("positions.json").write_text('{"old": true}')
        Path("schwab_token.json").write_text('{"old": true}')

        migrate_layout()

        self.assertEqual(data_file("positions.json").read_text(), '{"keep": true}')
        self.assertEqual(creds_file("schwab_token.json").read_text(), '{"keep": true}')
        self.assertTrue(Path("positions.json").exists())
        self.assertTrue(Path("schwab_token.json").exists())
