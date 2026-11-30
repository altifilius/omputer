#!/usr/bin/env python3
"""Real user-systemd regressions; only task-owned fixture units run.

The timer template is cloned with its Unit target replaced by a tiny private
marker writer. No fixture can invoke the production archiver or its NAS/config.
Run: python3 -m unittest discover -s scripts -p test_omputer_backup_timer.py -v
"""
import configparser
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

TEMPLATE = Path(__file__).with_name('systemd') / 'omputer-nas-backup.timer'


class BackupTimerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which('systemctl') or not os.environ.get('XDG_RUNTIME_DIR'):
            raise unittest.SkipTest('real user-systemd session is required')
        result = subprocess.run(['systemctl', '--user', 'show', '-p', 'Version'], capture_output=True, text=True, timeout=10)
        if result.returncode:
            raise unittest.SkipTest('user-systemd manager unavailable')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='omputer-timer-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o700)
        self.name = 'omputer-backup-test-' + uuid.uuid4().hex
        self.timer = self.name + '.timer'
        self.service = self.name + '.service'
        self.runtime_units = Path(os.environ['XDG_RUNTIME_DIR']) / 'systemd/user'
        # The installed user manager's XDG_DATA_HOME is normally unset. Explicit
        # override allows an isolated manager to exercise the same tests.
        data_home = Path(os.environ.get('OMPUTER_TEST_MANAGER_DATA_HOME', str(Path.home() / '.local/share')))
        self.stamp = data_home / 'systemd/timers' / ('stamp-' + self.timer)
        self.marker = self.root / 'executions.jsonl'
        self.addCleanup(self.cleanup_units)
        self.results = []

    def command(self, *arguments):
        result = subprocess.run(['systemctl', '--user', *arguments], capture_output=True, text=True, timeout=15)
        self.results.append({'arguments': list(arguments), 'exit_code': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def install_fixture(self, stale=True):
        template = TEMPLATE.read_text(encoding='utf-8')
        # Only redirect the effect target. Timing behavior remains byte-for-byte
        # from the production template, including the original RED configuration.
        assignments = [line for line in template.splitlines() if re.match(r'^\s*Unit\s*=', line)]
        self.assertEqual(len(assignments), 1, 'Refuse an absent or ambiguous fixture effect target')
        lines = [f'Unit={self.service}' if re.match(r'^\s*Unit\s*=', line) else line for line in template.splitlines()]
        parsed = configparser.ConfigParser(interpolation=None)
        parsed.read_string('\n'.join(line.lstrip() for line in lines))
        self.assertEqual(parsed['Timer']['Unit'], self.service)
        timer_file = self.root / self.timer
        timer_file.write_text('\n'.join(lines) + '\n')
        timer_file.chmod(0o600)
        writer = self.root / 'marker.py'
        writer.write_text('import json,os,sys,time\np=sys.argv[1]\nf=os.open(p,os.O_WRONLY|os.O_APPEND|os.O_CREAT|os.O_NOFOLLOW,0o600)\nos.write(f,(json.dumps({"time_ns":time.time_ns()})+"\\n").encode())\nos.fsync(f)\nos.close(f)\n')
        writer.chmod(0o600)
        service_file = self.root / self.service
        service_file.write_text('[Unit]\nDescription=Owned Omputer backup timer regression fixture\n[Service]\nType=oneshot\nExecStart=' + sys.executable + ' ' + str(writer) + ' ' + str(self.marker) + '\nUMask=0077\nNoNewPrivileges=yes\nMemoryMax=64M\nTasksMax=8\nTimeoutStartSec=10s\n')
        service_file.chmod(0o600)
        self.command('link', '--runtime', str(timer_file), str(service_file))
        self.command('daemon-reload')
        self.assertEqual(self.command('show', self.timer, '-p', 'Unit', '--value').strip(), self.service,
                         'Effective systemd target must be the owned marker service before start')
        # Seed only this disposable timer's persisted last-trigger stamp. This
        # emulates a manager starting after several missed calendar days without
        # suspending/rebooting or changing the real PC clock.
        self.stamp.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.stamp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        stamp = time.time() - 3 * 86400 if stale else time.time()
        os.utime(self.stamp, (stamp, stamp))

    def execution_count(self):
        if not self.marker.exists():
            return 0
        rows = [json.loads(line) for line in self.marker.read_text().splitlines()]
        self.assertTrue(all(isinstance(row.get('time_ns'), int) for row in rows))
        return len(rows)

    def wait_for_execution(self, seconds=5):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.execution_count():
                return
            time.sleep(0.05)

    def test_missed_calendar_day_runs_without_24_awake_hours(self):
        self.install_fixture(stale=True)
        self.command('start', self.timer)
        self.wait_for_execution()
        self.assertEqual(self.execution_count(), 1, 'Missed daily work did not run after timer activation; the former 24-awake-hour starvation is still present')
        self.assertIn('Persistent=yes', self.command('show', self.timer, '-p', 'Persistent'))
        self.assertIn('WakeSystem=no', self.command('show', self.timer, '-p', 'WakeSystem'))
        self.assertIn('Result=success', self.command('show', self.service, '-p', 'Result'))

    def test_indented_effect_target_is_redirected_before_manager_load(self):
        candidate = self.root / 'indented.timer'
        candidate.write_text(TEMPLATE.read_text().replace('Unit=omputer-nas-backup.service', '  Unit=omputer-nas-backup.service'))
        observed = []

        def reject_unsafe_link(*arguments):
            if arguments[0] == 'link':
                parsed = configparser.ConfigParser(interpolation=None)
                parsed.read_string('\n'.join(line.lstrip() for line in (self.root / self.timer).read_text().splitlines()))
                self.assertEqual(parsed['Timer']['Unit'], self.service, 'Fixture still targets the production archiver before manager load')
                observed.append(True)
            if arguments[0] == 'show':
                return self.service + '\n'
            return ''

        # Assert before even linking: this negative test cannot invoke production.
        with mock.patch.dict(globals(), TEMPLATE=candidate), mock.patch.object(self, 'command', side_effect=reject_unsafe_link):
            self.install_fixture(stale=True)
        self.assertEqual(observed, [True])

    def test_successful_trigger_stamp_survives_restart_without_duplicate(self):
        self.install_fixture(stale=True)
        self.command('start', self.timer)
        self.wait_for_execution()
        self.assertEqual(self.execution_count(), 1)
        # Wait for the marker unit to settle before stopping the timer.
        for _ in range(100):
            if 'SubState=dead' in self.command('show', self.service, '-p', 'SubState'):
                break
            time.sleep(0.02)
        self.command('stop', self.timer)
        last_trigger = self.stamp.stat().st_mtime
        self.assertLess(abs(last_trigger - time.time()), 15)
        self.command('start', self.timer)
        time.sleep(0.5)
        self.assertEqual(self.execution_count(), 1, 'Restart replayed an already consumed calendar event')
        properties = self.command('show', self.timer, '-p', 'TimersCalendar', '-p', 'TimersMonotonic')
        self.assertIn('TimersCalendar=', properties)
        self.assertNotIn('OnActiveUSec=', properties)
        self.assertNotIn('OnUnitActiveUSec=', properties)

    def test_calendar_keeps_daily_wall_clock_deadline_across_sleep_window(self):
        config = configparser.ConfigParser(interpolation=None)
        config.read(TEMPLATE)
        expressions = config['Timer'].get('OnCalendar')
        self.assertIsNotNone(expressions, 'No wall-clock calendar deadline exists')
        assert expressions is not None
        result = subprocess.run(['systemd-analyze', 'calendar', '--base-time=2026-11-27 20:35:45 +03:00', '--iterations=2', expressions], capture_output=True, text=True, timeout=10, env=dict(os.environ, LC_ALL='C', TZ='Europe/Istanbul'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('2026-11-28 00:00:00 +03', result.stdout)
        self.assertIn('2026-11-29 00:00:00 +03', result.stdout)
        self.assertEqual(config['Timer'].getboolean('Persistent'), True)
        self.assertEqual(config['Timer'].getboolean('WakeSystem'), False)

    def cleanup_units(self):
        # Cleanup never matches a production prefix or touches unrelated stamps.
        assert self.name.startswith('omputer-backup-test-')
        subprocess.run(['systemctl', '--user', 'stop', self.timer, self.service], capture_output=True, text=True, timeout=15)
        for suffix in ('.timer', '.service'):
            link = self.runtime_units / (self.name + suffix)
            if link.is_symlink() and os.readlink(link) == str(self.root / (self.name + suffix)):
                link.unlink()
            self.assertFalse(link.exists(), 'Owned test unit link was not removed')
        if self.stamp.exists():
            self.stamp.unlink()
        subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True, text=True, timeout=15, check=True)
        self.assertFalse(self.stamp.exists())


if __name__ == '__main__':
    unittest.main()
