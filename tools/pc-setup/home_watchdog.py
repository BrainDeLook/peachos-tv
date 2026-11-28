"""Keep the original Home recoverable when the desktop loses ADB."""
import secrets
import shlex
import time


RECOVERY_SECONDS = 120
DEVICE_TEMP_DIR = '/data/local/tmp'


class HomeWatchdog:
    def __init__(self, adb, user, home, package_state=None, *, target=None):
        self.adb = adb
        self.directory = DEVICE_TEMP_DIR + '/peachos-home-' + secrets.token_hex(12)
        directory = shlex.quote(self.directory)
        self.confirmed = False
        restore = []
        if package_state is not None:
            package, state = package_state
            restore.append(shlex.join(['pm', 'default-state' if state == 0 else 'enable',
                                       '--user', str(user), package]))
        original = shlex.join(['cmd', 'package', 'set-home-activity', '--user', str(user), home])
        if target is not None:
            resolve = shlex.join(['cmd', 'package', 'resolve-activity', '--brief', '--user', str(user),
                                  '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.HOME'])
            target_package = shlex.quote(target.split('/')[0])
            # With a different concrete Home now selected, only undo the package change.
            # A chooser, a fallback or no Home can be a result of the failed switch.
            restore.insert(0, f'current=$({resolve} 2>/dev/null | tail -n 1)')
            restore.append(
                f'case "$current" in {target_package}/*|android/*|*FallbackHome) {original};; '
                f'*/*) :;; *) {original};; esac'
            )
        else:
            restore.append(original)
        # An atomic hard link lets exactly one side claim the decision. There is no
        # interval between winning the race and recording which side won.
        worker = (
            f'cd {directory} || exit 1; touch ready || exit 1; sleep {RECOVERY_SECONDS}; '
            'if ln rollback decision 2>/dev/null; then '
            + '; '.join(restore) + '; fi; rm -f ready confirmed rollback decision; cd /; '
            f'rmdir {directory}'
        )
        # Older images can lack setsid. The exec'd worker still ignores SIGHUP
        # and has no ADB streams or terminal input when it runs in the background.
        detached = f'sh -c {shlex.quote(worker)} </dev/null >/dev/null 2>&1'
        launch = (
            'umask 077; '
            f'mkdir {directory} && cd {directory} || exit 1; '
            # Verify that hard links work on this filesystem before authorizing a mutation.
            "printf confirmed > confirmed && printf rollback > rollback "
            '&& ln confirmed link-check && rm link-check || exit 1; '
            'if command -v nohup >/dev/null && command -v setsid >/dev/null; then '
            f'nohup setsid {detached} & '
            f"else (trap '' HUP; exec {detached}) & fi; "
            'for n in 1 2 3; do test ! -f ready || '
            '{ echo PeachOS-watchdog-armed; exit 0; }; sleep 1; done; exit 1'
        )
        self.deadline_monotonic = time.monotonic() + RECOVERY_SECONDS
        if adb.shell('sh', '-c', launch) != 'PeachOS-watchdog-armed':
            raise RuntimeError('ТВ не подтвердил таймер восстановления. Home и очистка не изменены.')

    def remaining_seconds(self):
        return max(0, self.deadline_monotonic - time.monotonic())

    def confirm(self):
        if self.confirmed:
            return
        directory = shlex.quote(self.directory)
        command = (
            f'if cd {directory} 2>/dev/null && '
            'test -f ready && '
            '(ln confirmed decision 2>/dev/null || test "$(cat decision 2>/dev/null)" = confirmed); '
            'then echo PeachOS-watchdog-confirmed; fi'
        )
        if self.adb.shell('sh', '-c', command) != 'PeachOS-watchdog-confirmed':
            raise RuntimeError('Не удалось подтвердить Home до истечения таймера. Очистка остановлена.')
        self.confirmed = True
