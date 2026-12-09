"""Run with: python3 -m unittest discover -s tests"""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ambientctl as a  # noqa: E402

UTC = datetime.timezone.utc


def at(*args):
    return datetime.datetime(*args, tzinfo=UTC)


class Settings(unittest.TestCase):
    def test_defaults_survive_garbage(self):
        s = a.normalize_settings({'sample_interval_sec': 'soon', 'smoothing': float('nan'), 'min_brightness': None,
                                  'light_hour': 99, 'theme_mode': 7, 'auto_brightness': 'yes', 'nonsense': 1})
        self.assertEqual(s['sample_interval_sec'], 30)
        self.assertEqual(s['smoothing'], 0.35)
        self.assertEqual(s['min_brightness'], 10)
        self.assertEqual(s['light_hour'], 23)
        self.assertEqual(s['theme_mode'], 'auto')
        self.assertFalse(s['auto_brightness'])
        self.assertNotIn('nonsense', s)

    def test_midnight_is_a_valid_hour(self):
        self.assertEqual(a.normalize_settings({'light_hour': 0, 'dark_hour': 0})['light_hour'], 0)

    def test_max_never_below_min(self):
        s = a.normalize_settings({'min_brightness': 80, 'max_brightness': 20})
        self.assertEqual((s['min_brightness'], s['max_brightness']), (80, 80))

    def test_half_a_coordinate_is_no_coordinate(self):
        s = a.normalize_settings({'latitude': 40.0, 'longitude': 400})
        self.assertIsNone(s['latitude'])
        self.assertIsNone(s['longitude'])

    def test_luma_maps_onto_the_brightness_range(self):
        s = a.normalize_settings({'min_brightness': 10, 'max_brightness': 90, 'dark_luma': 20, 'bright_luma': 120})
        self.assertEqual(a.map_luma_to_brightness(0, s), 10)
        self.assertEqual(a.map_luma_to_brightness(255, s), 90)
        self.assertEqual(a.map_luma_to_brightness(70, s), 50)


class Sun(unittest.TestCase):
    def test_new_york_winter_day(self):
        # 8 Dec: sunrise about 12:07 UTC, sunset about 21:28 UTC.
        self.assertFalse(a.sun_is_up(40.71, -74.01, at(2026, 12, 8, 11, 50)))
        self.assertTrue(a.sun_is_up(40.71, -74.01, at(2026, 12, 8, 12, 25)))
        self.assertTrue(a.sun_is_up(40.71, -74.01, at(2026, 12, 8, 21, 10)))
        self.assertFalse(a.sun_is_up(40.71, -74.01, at(2026, 12, 8, 21, 45)))

    def test_far_side_of_the_date_line(self):
        # Sydney at 02:00 UTC is early afternoon there.
        self.assertTrue(a.sun_is_up(-33.87, 151.21, at(2026, 12, 8, 2, 0)))
        self.assertFalse(a.sun_is_up(-33.87, 151.21, at(2026, 12, 8, 14, 0)))

    def test_polar_night_and_midnight_sun(self):
        for hour in range(24):
            self.assertFalse(a.sun_is_up(69.65, 18.96, at(2026, 12, 21, hour)))
            self.assertTrue(a.sun_is_up(69.65, 18.96, at(2026, 6, 21, hour)))
        self.assertEqual(a.sun_times_today(69.65, 18.96, at(2026, 12, 21, 0)), {'sunrise': '', 'sunset': ''})

    def test_labels_are_the_next_events(self):
        times = a.sun_times_today(51.48, 0.0, at(2026, 3, 20, 0, 0))  # Greenwich at the equinox
        self.assertTrue('05:55' <= times['sunrise'] <= '06:15', times)
        self.assertTrue('18:05' <= times['sunset'] <= '18:25', times)


class Plan(unittest.TestCase):
    def plan(self, hour, **settings):
        s = a.normalize_settings({'theme_mode': 'manual', **settings})
        return a.theme_plan(s, {}, datetime.datetime(2026, 12, 8, hour, 30).astimezone())

    def test_manual_hours(self):
        self.assertEqual(self.plan(6)['phase'], 'dark')
        self.assertEqual(self.plan(7)['phase'], 'light')
        self.assertEqual(self.plan(18)['phase'], 'light')
        self.assertEqual(self.plan(19)['phase'], 'dark')

    def test_hours_that_wrap_past_midnight(self):
        self.assertEqual(self.plan(23, light_hour=22, dark_hour=6)['phase'], 'light')
        self.assertEqual(self.plan(3, light_hour=22, dark_hour=6)['phase'], 'light')
        self.assertEqual(self.plan(12, light_hour=22, dark_hour=6)['phase'], 'dark')

    def test_auto_without_a_location_uses_the_hours(self):
        s = a.normalize_settings({'theme_mode': 'auto'})
        with mock.patch.object(a, 'WEATHER_LOCATION_PATH', Path('/nonexistent/weather.json')):
            plan = a.theme_plan(s, {}, datetime.datetime(2026, 12, 8, 12, 0).astimezone())
        self.assertEqual((plan['basis'], plan['phase']), ('hours', 'light'))

    def test_auto_with_coordinates_uses_the_sun(self):
        s = a.normalize_settings({'theme_mode': 'auto', 'latitude': 69.65, 'longitude': 18.96, 'light_hour': 0, 'dark_hour': 23})
        plan = a.theme_plan(s, {}, at(2026, 12, 21, 12, 0))
        self.assertEqual((plan['basis'], plan['phase'], plan['theme']), ('sun', 'dark', s['dark_theme']))


class FakeDesktop:
    """Stands in for `omarchy theme` so the daemon's decisions can be watched."""

    def __init__(self, theme='Catppuccin'):
        self.theme = theme
        self.sets = []
        self.fail = False

    def run(self, cmd, timeout=10):
        if cmd[:3] == ['omarchy', 'theme', 'current']:
            return subprocess.CompletedProcess(cmd, 0, self.theme + '\n', '')
        if cmd[:3] == ['omarchy', 'theme', 'set']:
            self.sets.append(cmd[3])
            if self.fail:
                return subprocess.CompletedProcess(cmd, 1, '', "Theme 'x' does not exist")
            self.theme = cmd[3]
            return subprocess.CompletedProcess(cmd, 0, '', '')
        raise AssertionError(f'unexpected command {cmd}')


class ThemeSchedule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = Path(self.tmp.name)
        self.desk = FakeDesktop()
        for name, value in {'STATE_DIR': state, 'RUNTIME_PATH': state / 'runtime.json', 'LOG_PATH': state / 'log',
                            'SETTINGS_PATH': state / 'settings.json', 'run': self.desk.run}.items():
            patcher = mock.patch.object(a, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.daemon = a.Daemon()
        self.phase = 'dark'
        patcher = mock.patch.object(a, 'theme_plan', self.fake_plan)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = a.normalize_settings({'theme_schedule': True, 'theme_mode': 'manual',
                                              'light_theme': 'Latte', 'dark_theme': 'Catppuccin'})

    def fake_plan(self, settings, runtime, now=None):
        theme = settings['light_theme'] if self.phase == 'light' else settings['dark_theme']
        return {'mode': 'manual', 'basis': 'hours', 'phase': self.phase, 'theme': theme}

    def tick(self, force=False):
        self.daemon.theme_tick(self.settings, force)

    def test_switches_when_the_phase_changes(self):
        self.tick()
        self.assertEqual(self.desk.sets, [])  # already on the dark theme
        self.phase = 'light'
        self.tick()
        self.assertEqual(self.desk.sets, ['Latte'])

    def test_a_theme_picked_by_hand_is_left_alone_until_the_next_change(self):
        self.tick()
        self.desk.theme = 'Tokyo Night'
        self.tick()
        self.tick()
        self.assertEqual(self.desk.sets, [])
        self.phase = 'light'
        self.tick()
        self.assertEqual(self.desk.theme, 'Latte')

    def test_apply_now_overrides_a_hand_picked_theme(self):
        self.tick()
        self.desk.theme = 'Tokyo Night'
        self.tick(force=True)
        self.assertEqual(self.desk.theme, 'Catppuccin')

    def test_choosing_another_theme_applies_it(self):
        self.tick()
        self.settings['dark_theme'] = 'Nord'
        self.tick()
        self.assertEqual(self.desk.sets, ['Nord'])

    def test_a_failing_theme_is_not_retried_every_minute(self):
        self.desk.fail = True
        self.phase = 'light'
        for _ in range(5):
            self.tick()
        self.assertEqual(len(self.desk.sets), 1)
        self.assertIn('does not exist', self.daemon.rt['theme_error'])
        self.daemon.rt['theme_applied']['at'] -= a.THEME_RETRY_SEC + 1
        self.tick()
        self.assertEqual(len(self.desk.sets), 2)

    def test_off_does_nothing_and_on_applies_again(self):
        self.tick()
        self.settings['theme_schedule'] = False
        self.desk.theme = 'Tokyo Night'
        self.tick()
        self.assertEqual(self.desk.sets, [])
        self.settings['theme_schedule'] = True
        self.tick()
        self.assertEqual(self.desk.sets, ['Catppuccin'])

    def test_state_survives_a_restart(self):
        self.tick()
        self.desk.theme = 'Tokyo Night'
        a.Daemon().theme_tick(self.settings, False)
        self.assertEqual(self.desk.sets, [])


class ManualHold(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = Path(self.tmp.name)
        self.level = 50      # the backlight
        self.luma = 20.0     # what the camera sees; 20 maps to 10%, 160 to 100%
        self.clock = 1_000_000.0
        self.samples = 0
        fakes = {'STATE_DIR': state, 'RUNTIME_PATH': state / 'runtime.json', 'LOG_PATH': state / 'log',
                 'get_brightness': lambda: self.level, 'set_brightness': self.set_level,
                 'find_camera': lambda setting: '/dev/video0', 'camera_busy': lambda device: False,
                 'CAMERA_RESTORE_PATH': state / 'camera-restore.json',
                 'sample_luma': self.sample}
        for name, value in fakes.items():
            patcher = mock.patch.object(a, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(a.time, 'time', lambda: self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = a.normalize_settings({'auto_brightness': True, 'smoothing': 1.0})
        self.daemon = a.Daemon()

    def set_level(self, percent):
        self.level = int(percent)
        return True, self.level

    def sample(self, device, lock_exposure=True):
        self.samples += 1
        return self.luma, True

    def tick(self, minutes=0):
        self.clock += minutes * 60
        self.daemon.brightness_tick(self.settings)
        return self.daemon.rt['brightness_state']

    def test_follows_the_room_until_touched(self):
        self.assertEqual(self.tick(), 'set')
        self.assertEqual(self.level, 10)
        self.luma = 160.0
        self.tick(1)
        self.assertEqual(self.level, 100)

    def test_a_manual_change_is_held_for_thirty_minutes(self):
        self.tick()
        self.level = 70  # brightness key
        self.assertEqual(self.tick(1), 'manual_hold')
        samples = self.samples
        self.assertEqual(self.tick(28), 'manual_hold')
        self.assertEqual(self.level, 70)
        self.assertEqual(self.samples, samples)  # the camera rests during a hold
        self.assertEqual(self.tick(2), 'set')
        self.assertEqual(self.level, 10)

    def test_another_change_restarts_the_hold(self):
        self.tick()
        self.level = 70
        self.tick(1)
        self.level = 40
        self.tick(20)
        self.assertEqual(self.tick(25), 'manual_hold')
        self.assertEqual(self.level, 40)

    def test_our_own_changes_do_not_start_a_hold(self):
        for luma in (160.0, 20.0, 90.0, 160.0):
            self.luma = luma
            self.assertEqual(self.tick(1), 'set')

    def test_a_coarse_backlight_does_not_look_like_a_manual_change(self):
        def coarse(percent):
            self.level = round(percent / 14.3) * 14  # eight real steps
            return True, int(percent)
        with mock.patch.object(a, 'set_brightness', coarse):
            self.luma = 90.0
            self.tick()
            self.assertNotEqual(self.tick(1), 'manual_hold')

    def test_the_hold_length_is_a_setting_and_zero_turns_it_off(self):
        self.settings['manual_hold_min'] = 5
        self.tick()
        self.level = 70
        self.assertEqual(self.tick(1), 'manual_hold')
        self.assertEqual(self.tick(6), 'set')
        self.settings['manual_hold_min'] = 0
        self.level = 70
        self.assertEqual(self.tick(1), 'set')

    def test_sample_now_ends_a_hold(self):
        self.tick()
        self.level = 70
        self.tick(1)
        self.daemon.sample_now = True
        self.assertEqual(self.tick(1), 'set')
        self.assertEqual(self.daemon.rt['hold_until'], 0)

    def test_a_hold_survives_a_restart(self):
        self.tick()
        self.level = 70
        self.tick(1)
        self.daemon = a.Daemon()
        self.assertEqual(self.tick(5), 'manual_hold')

    def test_turning_auto_off_forgets_the_hold(self):
        self.tick()
        self.level = 70
        self.tick(1)
        self.settings['auto_brightness'] = False
        self.assertEqual(self.tick(1), 'off')
        self.settings['auto_brightness'] = True
        self.assertEqual(self.tick(1), 'set')


class Exposure(unittest.TestCase):
    """Cameras here are temp files; each has an identity and its own controls."""
    AUTO = 3

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cams = {}
        self.boot = 'boot-1'
        self.now = 1000.0        # seconds since boot
        self.plugs = 0
        self.set_fails = False   # cameras refuse a change (busy, asleep)
        self.ignores = False     # cameras accept a change but do not make it
        self.device = self.plug('video0', 'usb1/1-7|0bda:55bc:A|0')
        fakes = {'CAMERA_RESTORE_PATH': self.dir / 'camera-restore.json', 'LOG_PATH': self.dir / 'log',
                 'STATE_DIR': self.dir, '_ctrl_get': self.get, '_ctrl_set': self.set,
                 '_ctrl_default': lambda fd, cid: 156, '_fd_identity': lambda fd: self.cam(fd)['identity'],
                 '_fd_connection': lambda fd: self.cam(fd)['connection'], '_uptime': lambda: self.now,
                 '_boot_id': lambda: self.boot, '_video_nodes': lambda: sorted(self.cams)}
        for name, value in fakes.items():
            patcher = mock.patch.object(a, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def plug(self, node, identity, mode=None, supported=True):
        path = str(self.dir / node)
        Path(path).touch()
        self.plugs += 1
        self.cams[path] = {'identity': identity, 'supported': supported,
                           'connection': {'devnum': self.plugs, 'since': self.now - 60},
                           'controls': {a.CID_EXPOSURE_AUTO: self.AUTO if mode is None else mode,
                                        a.CID_EXPOSURE_ABSOLUTE: 700}}
        return path

    def unplug(self, path):
        os.unlink(path)
        return self.cams.pop(path)

    def cam(self, fd):
        return self.cams[os.readlink(f'/proc/self/fd/{fd}')]

    def get(self, fd, cid):
        if not self.cam(fd)['supported']:
            raise OSError(25, 'Inappropriate ioctl for device')
        return self.cam(fd)['controls'][cid]

    def set(self, fd, cid, value):
        if self.set_fails:
            raise OSError(16, 'Device or resource busy')
        if not self.ignores:
            self.cam(fd)['controls'][cid] = value

    def mode(self, path=None):
        return self.cams[path or self.device]['controls'][a.CID_EXPOSURE_AUTO]

    def interrupted(self):
        """The state a reading leaves behind when it is killed half way."""
        with mock.patch.object(a, '_hand_back', lambda fd, note: False):
            with a.fixed_exposure(self.device):
                pass
        self.assertEqual(self.mode(), a.EXPOSURE_MANUAL)

    def owed(self):
        return json.loads(a.CAMERA_RESTORE_PATH.read_text()) if a.CAMERA_RESTORE_PATH.exists() else []

    def log_text(self):
        return a.LOG_PATH.read_text() if a.LOG_PATH.exists() else ''

    def test_exposure_is_held_then_handed_back(self):
        with a.fixed_exposure(self.device) as held:
            self.assertTrue(held)
            self.assertEqual(self.cams[self.device]['controls'],
                             {a.CID_EXPOSURE_AUTO: a.EXPOSURE_MANUAL, a.CID_EXPOSURE_ABSOLUTE: 156})
            self.assertEqual(self.owed(), [{'identity': 'usb1/1-7|0bda:55bc:A|0', 'auto': self.AUTO,
                                            'boot': 'boot-1', 'device': self.device,
                                            'devnum': 1, 'since': 940.0, 'noted': 1000.0}])
        self.assertEqual(self.mode(), self.AUTO)
        self.assertEqual(self.owed(), [])

    def test_handed_back_even_when_the_sample_fails(self):
        with self.assertRaises(RuntimeError):
            with a.fixed_exposure(self.device):
                raise RuntimeError('ffmpeg fell over')
        self.assertEqual(self.mode(), self.AUTO)
        self.assertEqual(self.owed(), [])

    def test_a_camera_already_on_manual_is_left_as_it_is(self):
        self.cams[self.device]['controls'][a.CID_EXPOSURE_AUTO] = a.EXPOSURE_MANUAL
        with a.fixed_exposure(self.device) as held:
            self.assertTrue(held)
        self.assertEqual(self.cams[self.device]['controls'],
                         {a.CID_EXPOSURE_AUTO: a.EXPOSURE_MANUAL, a.CID_EXPOSURE_ABSOLUTE: 700})
        self.assertEqual(self.owed(), [])

    def test_a_camera_without_the_control_still_samples(self):
        self.cams[self.device]['supported'] = False
        with a.fixed_exposure(self.device) as held:
            self.assertFalse(held)
        self.assertEqual(self.owed(), [])

    def test_a_camera_that_cannot_be_identified_is_never_changed(self):
        self.cams[self.device]['identity'] = ''
        with a.fixed_exposure(self.device) as held:
            self.assertFalse(held)
            self.assertEqual(self.mode(), self.AUTO)
        self.assertEqual(self.owed(), [])

    def test_a_camera_whose_connection_is_unknown_is_never_changed(self):
        # Not USB, or the kernel does not say: a replacement could not be told apart.
        self.cams[self.device]['connection'] = None
        with a.fixed_exposure(self.device) as held:
            self.assertFalse(held)
            self.assertEqual(self.mode(), self.AUTO)
        self.assertEqual(self.owed(), [])

    def test_a_lookalike_replacement_on_the_same_port_is_not_written_to(self):
        # No serial, same model, same port, same node: identical in every attribute.
        self.interrupted()
        self.unplug(self.device)
        self.now += 30
        twin = self.plug('video0', 'usb1/1-7|0bda:55bc:A|0', mode=a.EXPOSURE_MANUAL)
        self.cams[twin]['connection']['since'] = self.now
        with mock.patch.object(a, '_ctrl_set', side_effect=AssertionError('must not write')):
            self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(twin), a.EXPOSURE_MANUAL)
        self.assertEqual(self.owed(), [])
        self.assertIn('connected after', self.log_text())

    def test_a_replacement_is_caught_by_connection_time_alone(self):
        self.interrupted()
        self.now += 30
        self.cams[self.device]['connection']['since'] = self.now  # same address handed out again
        with mock.patch.object(a, '_ctrl_set', side_effect=AssertionError('must not write')):
            self.assertTrue(a.restore_camera())
        self.assertEqual(self.owed(), [])

    def test_an_unreadable_connection_writes_nothing_and_keeps_the_record(self):
        self.interrupted()
        real = self.cams[self.device]['connection']
        self.cams[self.device]['connection'] = None
        with mock.patch.object(a, '_ctrl_set', side_effect=AssertionError('must not write')):
            self.assertFalse(a.restore_camera())
        self.assertEqual(len(self.owed()), 1)
        self.assertIn('cannot confirm', self.log_text())
        self.cams[self.device]['connection'] = real   # readable again: the same camera
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(), self.AUTO)
        self.assertEqual(self.owed(), [])

    def test_a_camera_plugged_in_after_the_note_is_a_replacement_whatever_its_address(self):
        self.interrupted()
        self.cams[self.device]['connection']['since'] = self.now + 3   # inside the 5 s tolerance
        with mock.patch.object(a, '_ctrl_set', side_effect=AssertionError('must not write')):
            self.assertTrue(a.restore_camera())
        self.assertEqual(self.owed(), [])

    def test_the_mode_goes_back_through_the_same_open_camera_after_a_reading(self):
        # Even if nothing about the camera can be looked up any more.
        with a.fixed_exposure(self.device):
            self.cams[self.device]['connection'] = None
            self.cams[self.device]['identity'] = ''
        self.assertEqual(self.mode(), self.AUTO)
        self.assertEqual(self.owed(), [])

    def test_handing_back_leaves_other_cameras_notes_alone(self):
        self.interrupted()
        self.unplug(self.device)
        second = self.plug('video2', 'usb1/1-3|046d:0825:C|0')
        with a.fixed_exposure(second):
            pass
        self.assertEqual([e['identity'] for e in self.owed()], ['usb1/1-7|0bda:55bc:A|0'])

    def test_the_same_connection_is_restored_days_later_despite_clock_drift(self):
        self.interrupted()
        self.now += 3 * 86400
        self.cams[self.device]['connection']['since'] += 40
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(), self.AUTO)

    def test_a_record_without_a_connection_is_set_aside_not_applied(self):
        # What 1.0.4 wrote.
        self.cams[self.device]['controls'][a.CID_EXPOSURE_AUTO] = a.EXPOSURE_MANUAL
        old = json.dumps([{'identity': 'usb1/1-7|0bda:55bc:A|0', 'auto': self.AUTO, 'boot': 'boot-1',
                           'device': self.device}])
        a.CAMERA_RESTORE_PATH.write_text(old)
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(), a.EXPOSURE_MANUAL)
        self.assertEqual((self.dir / 'camera-restore.unverified.json').read_text(), old)

    def test_switched_off_touches_nothing(self):
        with a.fixed_exposure(self.device, enabled=False) as held:
            self.assertFalse(held)
        self.assertEqual(self.mode(), self.AUTO)

    def test_an_interrupted_sample_is_repaired_at_the_next_start(self):
        self.interrupted()
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(), self.AUTO)
        self.assertEqual(self.owed(), [])

    def test_a_restore_that_fails_keeps_its_record_and_is_retried(self):
        self.interrupted()
        self.set_fails = True
        self.assertFalse(a.restore_camera())
        self.assertEqual(self.owed()[0]['auto'], self.AUTO)
        self.assertIn('will retry', self.log_text())
        self.set_fails = False
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(), self.AUTO)
        self.assertEqual(self.owed(), [])

    def test_a_restore_the_camera_ignores_is_not_counted_as_done(self):
        self.interrupted()
        self.ignores = True
        self.assertFalse(a.restore_camera())
        self.assertEqual(len(self.owed()), 1)

    def test_a_missing_camera_keeps_its_record_until_it_returns(self):
        self.interrupted()
        gone = self.unplug(self.device)
        self.assertFalse(a.restore_camera())
        self.assertEqual(len(self.owed()), 1)
        self.assertIn('not reachable', self.log_text())
        Path(self.device).touch()
        self.cams[self.device] = gone
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(), self.AUTO)

    def test_an_identical_model_on_the_same_node_is_not_touched(self):
        # Same make, model and name; a different unit on a different port.
        self.interrupted()
        self.unplug(self.device)
        twin = self.plug('video0', 'usb1/1-2|0bda:55bc:B|0', mode=a.EXPOSURE_MANUAL)
        self.assertFalse(a.restore_camera())
        self.assertEqual(self.mode(twin), a.EXPOSURE_MANUAL)  # its owner's choice, untouched
        self.assertEqual(len(self.owed()), 1)                 # and ours is still owed

    def test_the_camera_is_followed_to_a_new_node(self):
        self.interrupted()
        ours = self.unplug(self.device)
        other = self.plug('video0', 'usb1/1-2|0bda:55bc:B|0', mode=a.EXPOSURE_MANUAL)
        moved = str(self.dir / 'video4')
        Path(moved).touch()
        self.cams[moved] = ours
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(moved), self.AUTO)
        self.assertEqual(self.mode(other), a.EXPOSURE_MANUAL)
        self.assertEqual(self.owed(), [])

    def test_a_record_without_an_identity_is_set_aside_not_applied(self):
        # What 1.0.3 and earlier wrote.
        self.cams[self.device]['controls'][a.CID_EXPOSURE_AUTO] = a.EXPOSURE_MANUAL
        legacy = json.dumps({'device': self.device, 'auto': self.AUTO, 'name': 'Integrated Webcam'})
        a.CAMERA_RESTORE_PATH.write_text(legacy)
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(), a.EXPOSURE_MANUAL)
        self.assertFalse(a.CAMERA_RESTORE_PATH.exists())
        self.assertEqual((self.dir / 'camera-restore.unverified.json').read_text(), legacy)
        self.assertIn('was not applied', self.log_text())

    def test_unreadable_records_are_set_aside_too(self):
        for junk in ('not json', '[{"identity": "", "auto": 3, "boot": "b", "device": "d"}]', '[5]',
                     '[{"identity": "x", "auto": "3", "boot": "b", "device": "d"}]'):
            a.CAMERA_RESTORE_PATH.write_text(junk)
            self.assertTrue(a.restore_camera())
            self.assertEqual((self.dir / 'camera-restore.unverified.json').read_text(), junk)
        self.assertEqual(self.mode(), self.AUTO)

    def test_a_record_from_before_a_restart_is_dropped(self):
        self.interrupted()
        self.cams[self.device]['controls'][a.CID_EXPOSURE_AUTO] = self.AUTO  # a restart resets the camera
        self.boot = 'boot-2'
        with mock.patch.object(a, '_ctrl_set', side_effect=AssertionError('must not write')):
            self.assertTrue(a.restore_camera())
        self.assertEqual(self.owed(), [])

    def test_an_unreadable_boot_id_keeps_the_record_and_blocks_new_changes(self):
        self.interrupted()
        self.boot = ''
        self.assertFalse(a.restore_camera())
        self.assertEqual(len(self.owed()), 1)
        second = self.plug('video2', 'usb1/1-3|046d:0825:C|0')
        with a.fixed_exposure(second) as held:
            self.assertFalse(held)
            self.assertEqual(self.mode(second), self.AUTO)
        self.boot = 'boot-1'
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(), self.AUTO)

    def test_a_new_reading_never_overwrites_an_owed_restore(self):
        self.interrupted()
        self.set_fails = True
        with a.fixed_exposure(self.device) as held:
            self.assertFalse(held)
        self.assertEqual([e['auto'] for e in self.owed()], [self.AUTO])  # the real mode, not "manual"

    def test_one_camera_owed_does_not_stop_another_being_read(self):
        self.interrupted()
        self.unplug(self.device)
        second = self.plug('video2', 'usb1/1-3|046d:0825:C|0')
        with a.fixed_exposure(second) as held:
            self.assertTrue(held)
            self.assertEqual(len(self.owed()), 2)
        self.assertEqual(self.mode(second), self.AUTO)
        self.assertEqual([e['identity'] for e in self.owed()], ['usb1/1-7|0bda:55bc:A|0'])

    def test_handing_back_that_fails_after_a_reading_keeps_the_record(self):
        with a.fixed_exposure(self.device):
            self.set_fails = True
        self.assertEqual(self.owed()[0]['auto'], self.AUTO)
        self.set_fails = False
        self.assertTrue(a.restore_camera())
        self.assertEqual(self.mode(), self.AUTO)


class Geo(unittest.TestCase):
    def test_no_lookup_unless_the_sun_schedule_needs_one(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(a, 'RUNTIME_PATH', Path(tmp) / 'runtime.json'), \
                mock.patch.object(a, 'LOG_PATH', Path(tmp) / 'log'), \
                mock.patch.object(a, 'WEATHER_LOCATION_PATH', Path(tmp) / 'weather.json'), \
                mock.patch.object(a, 'fetch_geo', return_value={'name': 'X', 'latitude': 1.0, 'longitude': 2.0,
                                                                'fetched_at': 10 ** 10}) as fetch:
            d = a.Daemon()
            d.refresh_geo(a.normalize_settings({'theme_schedule': False}))
            d.refresh_geo(a.normalize_settings({'theme_schedule': True, 'theme_mode': 'manual'}))
            d.refresh_geo(a.normalize_settings({'theme_schedule': True, 'latitude': 5, 'longitude': 5}))
            self.assertEqual(fetch.call_count, 0)
            auto = a.normalize_settings({'theme_schedule': True})
            d.refresh_geo(auto)
            d.refresh_geo(auto)
            self.assertEqual(fetch.call_count, 1)  # the answer is cached

    def test_a_failed_lookup_backs_off(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(a, 'RUNTIME_PATH', Path(tmp) / 'runtime.json'), \
                mock.patch.object(a, 'LOG_PATH', Path(tmp) / 'log'), \
                mock.patch.object(a, 'WEATHER_LOCATION_PATH', Path(tmp) / 'weather.json'), \
                mock.patch.object(a, 'fetch_geo', return_value=None) as fetch:
            d = a.Daemon()
            for _ in range(4):
                d.refresh_geo(a.normalize_settings({'theme_schedule': True}))
            self.assertEqual(fetch.call_count, 1)


class CommandLine(unittest.TestCase):
    def cli(self, *args, state):
        env = dict(os.environ, XDG_STATE_HOME=state, PATH='/nonexistent')
        return subprocess.run([sys.executable, str(Path(a.__file__)), *args], env=env, capture_output=True, text=True)

    def test_set_then_status_round_trip(self):
        with tempfile.TemporaryDirectory() as state:
            r = self.cli('set', '--json', '{"light_hour": 0, "min_brightness": 25}', state=state)
            self.assertEqual(r.returncode, 0, r.stderr)
            status = json.loads(self.cli('status', state=state).stdout)
            self.assertEqual(status['settings']['light_hour'], 0)
            self.assertEqual(status['settings']['min_brightness'], 25)
            self.assertFalse(status['daemon_running'])
            self.assertIsNone(status['brightness'])  # no brightnessctl on this PATH

    def test_unknown_settings_are_refused(self):
        with tempfile.TemporaryDirectory() as state:
            r = self.cli('set', '--json', '{"camera": "/dev/video9"}', state=state)
            self.assertEqual(r.returncode, 1)
            self.assertFalse(json.loads(r.stdout)['ok'])

    def test_only_one_daemon_runs(self):
        with tempfile.TemporaryDirectory() as state:
            env = dict(os.environ, XDG_STATE_HOME=state, PATH='/nonexistent')
            first = subprocess.Popen([sys.executable, str(Path(a.__file__)), 'daemon'], env=env)
            try:
                for _ in range(50):
                    if json.loads(self.cli('status', state=state).stdout)['daemon_running']:
                        break
                    subprocess.run(['/usr/bin/sleep', '0.1'])
                else:
                    self.fail('daemon did not start')
                self.assertEqual(self.cli('daemon', state=state).returncode, 3)
                self.assertEqual(self.cli('poke', state=state).returncode, 0)
            finally:
                first.terminate()
                self.assertEqual(first.wait(timeout=10), 0)
            self.assertFalse(json.loads(self.cli('status', state=state).stdout)['daemon_running'])


if __name__ == '__main__':
    unittest.main()
