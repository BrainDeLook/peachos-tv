import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from home_watchdog import HomeWatchdog


STOCK = 'org.vendor.home/.Home'
PEACH = 'com.gathin.tvhome.backdrops/com.gathin.tvhome.MainActivity'
POSIX_SHELL = os.environ.get('PEACHOS_TEST_POSIX_SHELL') or (shutil.which('sh') if os.name == 'posix' else None)


class HomeWatchdogTests(unittest.TestCase):
    def test_confirmation_is_idempotent_on_desktop(self):
        adb = Mock()
        adb.shell.side_effect = ['PeachOS-watchdog-armed', 'PeachOS-watchdog-confirmed']
        watchdog = HomeWatchdog(adb, 0, STOCK, target=PEACH)
        self.assertGreater(watchdog.remaining_seconds(), 0)
        watchdog.confirm()
        watchdog.confirm()
        self.assertEqual(2, adb.shell.call_count)

    def test_unarmed_worker_is_rejected(self):
        adb = Mock()
        adb.shell.return_value = ''
        with self.assertRaises(RuntimeError):
            HomeWatchdog(adb, 0, STOCK, target=PEACH)

    def test_expired_worker_does_not_allow_cleanup(self):
        adb = Mock()
        adb.shell.side_effect = ['PeachOS-watchdog-armed', '']
        watchdog = HomeWatchdog(adb, 0, STOCK, target=PEACH)
        with self.assertRaises(RuntimeError):
            watchdog.confirm()


@unittest.skipUnless(POSIX_SHELL, 'A POSIX shell is required for standalone watchdog tests')
class ShellWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        shell_root = self.root.as_posix()
        if os.name == 'nt':
            shell_root = '/' + shell_root[0].lower() + shell_root[2:]
        self.shell_root = shell_root
        self.enterContext(patch('home_watchdog.DEVICE_TEMP_DIR', shell_root))
        self.enterContext(patch('home_watchdog.RECOVERY_SECONDS', 4))
        self.home = self.root / 'home'
        self.home.write_text(PEACH + '\n', encoding='utf-8')
        self.log = self.root / 'calls'
        self.log.touch()
        (self.root / 'cmd').write_text(
            '#!/bin/sh\nif [ "$2" = resolve-activity ]; then cat "$TEST_ROOT/home"; '
            'else printf "%s\\n" "$*" >> "$TEST_ROOT/calls"; fi\n', encoding='utf-8')
        (self.root / 'pm').write_text(
            '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_ROOT/calls"\n', encoding='utf-8')
        for name in ('cmd', 'pm'):
            (self.root / name).chmod(0o755)

    def shell(self, *args):
        return subprocess.run(
            [POSIX_SHELL, '-c', f'export TEST_ROOT={shlex.quote(self.shell_root)}; '
             'export PATH="$TEST_ROOT:$PATH"; "$@"', 'watchdog-test', *args],
            capture_output=True, text=True, timeout=8, check=False,
        ).stdout.strip()

    def wait_finished(self, watchdog):
        directory = self.root / watchdog.directory.rsplit('/', 1)[-1]
        deadline = time.monotonic() + 7
        while directory.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse(directory.exists(), 'The detached worker did not finish')
        return self.log.read_text(encoding='utf-8').splitlines()

    def test_disconnected_desktop_restores_home_and_xiaomi_package(self):
        watchdog = HomeWatchdog(self, 0, STOCK, ('org.vendor.home', 0), target=PEACH)
        self.assertEqual([
            'default-state --user 0 org.vendor.home',
            f'package set-home-activity --user 0 {STOCK}',
        ], self.wait_finished(watchdog))

    def test_later_home_selection_survives(self):
        watchdog = HomeWatchdog(self, 0, STOCK, ('org.vendor.home', 1), target=PEACH)
        self.home.write_text('org.example.other/.Home\n', encoding='utf-8')
        self.assertEqual(['enable --user 0 org.vendor.home'], self.wait_finished(watchdog))

    def test_desktop_confirmation_survives_lost_acknowledgement(self):
        watchdog = HomeWatchdog(self, 0, STOCK, target=PEACH)
        shell = self.shell
        adb = Mock()
        adb.shell.side_effect = lambda *args: (shell(*args), '')[1]
        watchdog.adb = adb
        with self.assertRaises(RuntimeError):
            watchdog.confirm()
        watchdog.adb = self
        watchdog.confirm()
        self.assertEqual([], self.wait_finished(watchdog))


if __name__ == '__main__':
    unittest.main()
