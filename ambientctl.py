#!/usr/bin/env python3
"""Ambient: webcam-driven screen brightness and a day/night theme schedule.

One file, standard library only. The Omarchy shell plugin runs `daemon` and
talks to it through `status`, `set` and `poke`.
"""
import argparse
import contextlib
import datetime
import fcntl
import json
import math
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

STATE_DIR = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'omarchy/ambient'
SETTINGS_PATH = STATE_DIR / 'settings.json'
RUNTIME_PATH = STATE_DIR / 'runtime.json'
LOG_PATH = STATE_DIR / 'ambient.log'
LOCK_PATH = STATE_DIR / 'daemon.lock'
CAMERA_RESTORE_PATH = STATE_DIR / 'camera-restore.json'
WEATHER_LOCATION_PATH = STATE_DIR.parent / 'settings/weather.json'

GEO_URL = 'https://geo.omarchy.org/'
GEO_MAX_AGE = 7 * 24 * 3600      # a looked-up location is reused for a week
GEO_RETRY = 6 * 3600             # after a failed lookup, wait before asking again
THEME_CHECK_SEC = 60
THEME_RETRY_SEC = 600
SUN_HORIZON_DEG = -0.833         # refraction plus the sun's radius

DEFAULTS = {
    'auto_brightness': False,
    'camera_device': 'auto',
    'sample_interval_sec': 30,
    'min_brightness': 10,
    'max_brightness': 100,
    'dark_luma': 20.0,
    'bright_luma': 160.0,
    'smoothing': 0.35,
    'min_change_pct': 3,
    'pause_when_camera_busy': True,
    'lock_exposure': True,  # hold the camera's exposure still while measuring; see sample_luma
    'manual_hold_min': 30,  # after a manual brightness change, leave it alone this long; 0 never holds
    'theme_schedule': False,
    'theme_mode': 'auto',  # auto (sunrise/sunset) | manual (fixed hours)
    'light_theme': 'Catppuccin Latte',
    'dark_theme': 'Catppuccin',
    'light_hour': 7,
    'dark_hour': 19,
    'latitude': None,
    'longitude': None,
}


# --- small helpers ---------------------------------------------------------

_last_logged = None


def log(msg):
    """Append to the log, skipping a message identical to the previous one."""
    global _last_logged
    if msg == _last_logged:
        return
    _last_logged = msg
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        with LOG_PATH.open('a', encoding='utf-8') as f:
            f.write(f'[{ts}] {msg}\n')
        if LOG_PATH.stat().st_size > 256 * 1024:
            lines = LOG_PATH.read_text(encoding='utf-8', errors='ignore').splitlines()[-800:]
            _write_atomic(LOG_PATH, '\n'.join(lines) + '\n')
    except OSError:
        pass


def _write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(path)


def _read_json(path):
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _num(value, fallback, cast=float):
    try:
        if isinstance(value, bool):
            return fallback
        out = cast(value)
        return out if math.isfinite(out) else fallback
    except (TypeError, ValueError, OverflowError):
        return fallback


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


def _coord(value, limit):
    out = _num(value, None)
    return out if out is not None and -limit <= out <= limit else None


def run(cmd, timeout=10, detached=False):
    """Run a command; a missing binary or a timeout reads as a failed run."""
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL, start_new_session=detached)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 127, '', str(e))


# --- settings and runtime state --------------------------------------------

def normalize_settings(raw):
    d = dict(DEFAULTS)
    d.update({k: v for k, v in raw.items() if k in DEFAULTS})
    s = {}
    s['auto_brightness'] = d['auto_brightness'] is True
    s['camera_device'] = str(d['camera_device'] or 'auto')[:256]
    s['sample_interval_sec'] = _clamp(_num(d['sample_interval_sec'], 30, int), 5, 600)
    s['min_brightness'] = _clamp(_num(d['min_brightness'], 10, int), 1, 100)
    s['max_brightness'] = _clamp(_num(d['max_brightness'], 100, int), s['min_brightness'], 100)
    s['dark_luma'] = _clamp(_num(d['dark_luma'], 20.0), 0.0, 254.0)
    s['bright_luma'] = _clamp(_num(d['bright_luma'], 160.0), s['dark_luma'] + 1.0, 255.0)
    s['smoothing'] = _clamp(_num(d['smoothing'], 0.35), 0.05, 1.0)
    s['min_change_pct'] = _clamp(_num(d['min_change_pct'], 3, int), 1, 50)
    s['pause_when_camera_busy'] = d['pause_when_camera_busy'] is not False
    s['lock_exposure'] = d['lock_exposure'] is not False
    s['manual_hold_min'] = _clamp(_num(d['manual_hold_min'], 30, int), 0, 720)
    s['theme_schedule'] = d['theme_schedule'] is True
    s['theme_mode'] = 'manual' if str(d['theme_mode']).lower() == 'manual' else 'auto'
    s['light_theme'] = str(d['light_theme'] or DEFAULTS['light_theme'])[:128]
    s['dark_theme'] = str(d['dark_theme'] or DEFAULTS['dark_theme'])[:128]
    s['light_hour'] = _clamp(_num(d['light_hour'], 7, int), 0, 23)
    s['dark_hour'] = _clamp(_num(d['dark_hour'], 19, int), 0, 23)
    lat, lon = _coord(d['latitude'], 90), _coord(d['longitude'], 180)
    if lat is None or lon is None:
        lat = lon = None
    s['latitude'], s['longitude'] = lat, lon
    return s


def load_settings():
    return normalize_settings(_read_json(SETTINGS_PATH))


def save_settings(settings):
    _write_atomic(SETTINGS_PATH, json.dumps(settings, indent=2) + '\n')


def load_runtime():
    return _read_json(RUNTIME_PATH)


def daemon_pid():
    """PID of the running daemon, or None. The daemon holds a lock for its lifetime."""
    try:
        with LOCK_PATH.open('r+') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return _num(f.read().strip(), None, int)
            fcntl.flock(f, fcntl.LOCK_UN)
    except OSError:
        pass
    return None


# --- location and sun ------------------------------------------------------

def known_location(settings, runtime):
    """Where we are, from local sources only: settings, the weather location, the cache."""
    if settings['latitude'] is not None:
        return {'name': '', 'latitude': settings['latitude'], 'longitude': settings['longitude'], 'source': 'settings'}
    w = _read_json(WEATHER_LOCATION_PATH)
    lat, lon = _coord(w.get('latitude'), 90), _coord(w.get('longitude'), 180)
    if lat is not None and lon is not None:
        return {'name': str(w.get('name') or '')[:80], 'latitude': lat, 'longitude': lon, 'source': 'weather'}
    c = runtime.get('geo') if isinstance(runtime.get('geo'), dict) else {}
    lat, lon = _coord(c.get('latitude'), 90), _coord(c.get('longitude'), 180)
    if lat is not None and lon is not None:
        return {'name': str(c.get('name') or '')[:80], 'latitude': lat, 'longitude': lon, 'source': 'geo',
                'fetched_at': _num(c.get('fetched_at'), 0, int)}
    return None


def fetch_geo():
    """Approximate location from the public IP, using the service Omarchy's weather uses."""
    r = run(['curl', '-fsS', '--proto', '=https', '--max-time', '5', '--max-filesize', '65536', GEO_URL], timeout=8)
    if r.returncode != 0:
        return None
    try:
        raw = json.loads(r.stdout)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    lat, lon = _coord(raw.get('latitude'), 90), _coord(raw.get('longitude'), 180)
    if lat is None or lon is None:
        return None
    return {'name': str(raw.get('name') or '')[:80], 'latitude': lat, 'longitude': lon, 'fetched_at': int(time.time())}


def sun_elevation(lat, lon, when_utc):
    """Solar elevation in degrees (NOAA general solar position equations)."""
    doy = when_utc.timetuple().tm_yday
    minutes = when_utc.hour * 60 + when_utc.minute + when_utc.second / 60.0
    g = 2 * math.pi / 365.0 * (doy - 1 + (minutes / 60.0 - 12) / 24.0)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    hour_angle = math.radians((minutes + eqtime + 4.0 * lon) / 4.0 - 180.0)
    la = math.radians(lat)
    cos_zenith = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(hour_angle)
    return 90.0 - math.degrees(math.acos(_clamp(cos_zenith, -1.0, 1.0)))


def sun_is_up(lat, lon, when=None):
    when = when or datetime.datetime.now(datetime.timezone.utc)
    return sun_elevation(lat, lon, when.astimezone(datetime.timezone.utc)) > SUN_HORIZON_DEG


def sun_times_today(lat, lon, now=None):
    """Local clock labels for the next sunrise and sunset within 24 hours, '' if there is none."""
    now = (now or datetime.datetime.now().astimezone()).replace(second=0, microsecond=0)
    labels = {'sunrise': '', 'sunset': ''}
    prev = sun_is_up(lat, lon, now)
    for step in range(1, 24 * 60 + 1):
        t = now + datetime.timedelta(minutes=step)
        up = sun_is_up(lat, lon, t)
        if up != prev:
            key = 'sunrise' if up else 'sunset'
            if not labels[key]:
                labels[key] = t.strftime('%H:%M')
            prev = up
    return labels


def _hours_phase(settings, now):
    light, dark, hour = settings['light_hour'], settings['dark_hour'], now.hour
    if light == dark:
        return 'dark'
    if light < dark:
        return 'light' if light <= hour < dark else 'dark'
    return 'light' if (hour >= light or hour < dark) else 'dark'


def theme_plan(settings, runtime, now=None):
    """Which theme the schedule wants right now, and why."""
    now = now or datetime.datetime.now().astimezone()
    info = {'mode': settings['theme_mode'], 'basis': 'hours', 'location': '', 'sunrise': '', 'sunset': ''}
    phase = _hours_phase(settings, now)
    if settings['theme_mode'] == 'auto':
        loc = known_location(settings, runtime)
        if loc:
            phase = 'light' if sun_is_up(loc['latitude'], loc['longitude'], now) else 'dark'
            times = sun_times_today(loc['latitude'], loc['longitude'], now)
            info.update(basis='sun', location=loc['name'], source=loc['source'],
                        sunrise=times['sunrise'], sunset=times['sunset'])
    info['phase'] = phase
    info['theme'] = settings['light_theme'] if phase == 'light' else settings['dark_theme']
    return info


def _norm_theme(name):
    return ''.join(ch.lower() for ch in str(name) if ch.isalnum())


def current_theme():
    r = run(['omarchy', 'theme', 'current'], timeout=5)
    lines = r.stdout.strip().splitlines() if r.returncode == 0 else []
    return lines[0].strip() if lines else ''


# --- camera and backlight --------------------------------------------------

def find_camera(setting):
    """The capture node to read: the configured one, or the first camera's main node."""
    if setting != 'auto':
        return setting if os.path.exists(setting) else None
    nodes = []
    for entry in Path('/sys/class/video4linux').glob('video*'):
        try:
            # index 0 is a device's capture node; higher ones carry metadata.
            if (entry / 'index').read_text().strip() == '0':
                nodes.append(int(entry.name[5:]))
        except (OSError, ValueError):
            continue
    return f'/dev/video{min(nodes)}' if nodes else None


def camera_busy(device):
    """True when another of this user's processes has the camera open."""
    try:
        target = os.stat(device).st_rdev
    except OSError:
        return False
    me = os.getpid()
    for proc in os.scandir('/proc'):
        if not proc.name.isdigit() or int(proc.name) == me:
            continue
        try:
            for fd in os.scandir(f'/proc/{proc.name}/fd'):
                try:
                    if os.stat(fd.path).st_rdev == target:
                        return True
                except OSError:
                    continue
        except OSError:
            continue
    return False


# V4L2 control ioctls, so no v4l2-ctl is needed.
VIDIOC_G_CTRL = 0xC008561B
VIDIOC_S_CTRL = 0xC008561C
VIDIOC_QUERYCTRL = 0xC0445624
CID_EXPOSURE_AUTO = 0x009A0901
CID_EXPOSURE_ABSOLUTE = 0x009A0902
EXPOSURE_MANUAL = 1
_QUERYCTRL = struct.Struct('II32siiiiI2I')


def _ctrl_get(fd, cid):
    return struct.unpack('Ii', fcntl.ioctl(fd, VIDIOC_G_CTRL, struct.pack('Ii', cid, 0)))[1]


def _ctrl_set(fd, cid, value):
    fcntl.ioctl(fd, VIDIOC_S_CTRL, struct.pack('Ii', cid, value))


def _ctrl_default(fd, cid):
    buf = fcntl.ioctl(fd, VIDIOC_QUERYCTRL, _QUERYCTRL.pack(cid, 0, b'', 0, 0, 0, 0, 0, 0, 0))
    return _QUERYCTRL.unpack(buf)[6]


def _camera_name(device):
    """The camera's own name, to tell whether a device node is still the same camera."""
    try:
        return Path('/sys/class/video4linux', os.path.basename(device), 'name').read_text().strip()
    except OSError:
        return ''


def restore_camera(interrupted=True):
    """Give a camera its exposure mode back if a sample was cut short before it could.

    The record of what to restore is kept until the setting is really back on
    the same camera, so a camera that is unplugged, asleep or busy is retried
    later rather than forgotten. Returns True when nothing is left to restore.
    """
    try:
        text = CAMERA_RESTORE_PATH.read_text(encoding='utf-8')
    except FileNotFoundError:
        return True
    except OSError as e:
        log(f'camera: cannot read the exposure restore record, will retry: {e}')
        return False
    try:
        saved = json.loads(text)
        device, mode, name = saved['device'], saved['auto'], saved.get('name', '')
        if not isinstance(device, str) or isinstance(mode, bool) or not isinstance(mode, int):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        log('camera: dropping an unreadable exposure restore record')
        return _forget_restore()
    if not os.path.exists(device):
        log(f'camera: {device} is not there to give its exposure mode back to; will retry when it returns')
        return False
    if name and _camera_name(device) != name:
        # Another camera now has this node. The one we changed was unplugged,
        # which resets it, and this one was never ours to change.
        log(f'camera: {device} is a different camera now; nothing to restore')
        return _forget_restore()
    try:
        fd = os.open(device, os.O_RDWR | os.O_NONBLOCK)
        try:
            _ctrl_set(fd, CID_EXPOSURE_AUTO, mode)
            restored = _ctrl_get(fd, CID_EXPOSURE_AUTO) == mode
        finally:
            os.close(fd)
    except OSError as e:
        log(f'camera: could not give {device} its exposure mode back, will retry: {e}')
        return False
    if not restored:
        log(f'camera: {device} did not take its exposure mode back, will retry')
        return False
    if interrupted:
        log(f'camera: gave {device} its exposure mode back after an interrupted reading')
    return _forget_restore()


def _forget_restore():
    try:
        CAMERA_RESTORE_PATH.unlink(missing_ok=True)
        return True
    except OSError as e:
        log(f'camera: could not remove the exposure restore record: {e}')
        return False


@contextlib.contextmanager
def fixed_exposure(device, enabled=True):
    """Hold the camera at its default manual exposure for a measurement, then put it back.

    A webcam on auto-exposure brightens a dim room and darkens a bright one until
    the picture averages the same grey, which is exactly the signal we want to
    read. With the exposure held still, a brighter room is a brighter picture.
    Yields whether the exposure is held; cameras without the control just are not.
    """
    fd, previous, held = None, None, False
    # With an earlier restore still owed, change nothing: taking a new record
    # now would overwrite the only note of what the camera should go back to.
    if restore_camera():
        try:
            if enabled:
                fd = os.open(device, os.O_RDWR | os.O_NONBLOCK)
                mode = _ctrl_get(fd, CID_EXPOSURE_AUTO)
                if mode == EXPOSURE_MANUAL:
                    held = True  # someone set a fixed exposure on purpose; leave theirs
                else:
                    exposure = _ctrl_default(fd, CID_EXPOSURE_ABSOLUTE)
                    _write_atomic(CAMERA_RESTORE_PATH,
                                  json.dumps({'device': device, 'auto': mode, 'name': _camera_name(device)}))
                    previous = mode
                    _ctrl_set(fd, CID_EXPOSURE_AUTO, EXPOSURE_MANUAL)
                    _ctrl_set(fd, CID_EXPOSURE_ABSOLUTE, exposure)
                    held = True
        except (OSError, struct.error):
            held = False
    try:
        yield held
    finally:
        if fd is not None:
            os.close(fd)
        if previous is not None:
            restore_camera(interrupted=False)  # keeps the record, and says so, if it cannot


def sample_luma(device, lock_exposure=True):
    """Mean luma (0-255) of the camera image and whether the exposure was held for it.

    The measurement runs as a process of its own, so that if the daemon is
    stopped in the middle of one, the camera still gets its auto-exposure back.
    """
    r = run([sys.executable, os.path.abspath(__file__), 'measure', device] + ([] if lock_exposure else ['--auto']),
            timeout=25, detached=True)
    try:
        out = json.loads(r.stdout)
        return _num(out.get('luma'), None), out.get('held') is True
    except (ValueError, AttributeError):
        return None, False


def cmd_measure(args):
    with fixed_exposure(args.device, not args.auto) as held:
        luma = _read_luma(args.device)
    print(json.dumps({'luma': luma, 'held': held}))


def _read_luma(device):
    # The first frames after opening still carry the old exposure; use the last few.
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-f', 'v4l2', '-i', device,
           '-frames:v', '8', '-vf', 'scale=160:-1,signalstats,metadata=print:file=-', '-f', 'null', '-']
    r = run(cmd, timeout=15)
    values = []
    for line in r.stdout.splitlines():
        if line.strip().startswith('lavfi.signalstats.YAVG='):
            v = _num(line.split('=', 1)[1], None)
            if v is not None:
                values.append(v)
    if not values:
        return None
    tail = values[-3:]
    return sum(tail) / len(tail)


def get_brightness():
    r = run(['brightnessctl', '--class=backlight', '-m'], timeout=4)
    if r.returncode == 0 and r.stdout.strip():
        parts = r.stdout.strip().splitlines()[0].split(',')
        if len(parts) >= 5:
            return _num(parts[3].strip().rstrip('%'), None, lambda v: int(float(v)))
    return None


def set_brightness(percent):
    percent = _clamp(int(round(percent)), 1, 100)
    return run(['brightnessctl', '--class=backlight', 'set', f'{percent}%'], timeout=5).returncode == 0, percent


def map_luma_to_brightness(yavg, settings):
    dark, bright = settings['dark_luma'], settings['bright_luma']
    lo, hi = settings['min_brightness'], settings['max_brightness']
    t = _clamp((yavg - dark) / (bright - dark), 0.0, 1.0)
    return lo + t * (hi - lo)


# --- daemon ----------------------------------------------------------------

class Daemon:
    def __init__(self):
        self.running = True
        self.wake = threading.Event()
        self.sample_now = False
        self.force_theme = False
        self.reload = False
        self.rt = {k: v for k, v in load_runtime().items() if k in ('geo', 'geo_tried_at', 'theme_applied', 'hold_until')}
        # The backlight level we last left it at; a different reading means someone changed it.
        self.baseline = None
        self.ema = None
        self.next_sample = 0.0
        self.next_theme = 0.0

    def on_stop(self, *_):
        self.running = False
        self.wake.set()

    def on_poke(self, signum, _frame):
        if signum == signal.SIGUSR2:
            self.force_theme = True
        elif signum == signal.SIGUSR1:
            self.sample_now = True
        else:
            self.reload = True
        self.wake.set()

    def publish(self, **changes):
        self.rt.update(changes)
        self.rt['updated_at'] = int(time.time())
        try:
            _write_atomic(RUNTIME_PATH, json.dumps(self.rt, indent=2) + '\n')
        except OSError:
            pass

    def refresh_geo(self, settings):
        """Look the location up over the network only when nothing local can answer."""
        if not (settings['theme_schedule'] and settings['theme_mode'] == 'auto'):
            return
        loc = known_location(settings, self.rt)
        now = time.time()
        if loc and (loc['source'] != 'geo' or now - loc.get('fetched_at', 0) < GEO_MAX_AGE):
            return
        if now - _num(self.rt.get('geo_tried_at'), 0) < GEO_RETRY:
            return
        self.rt['geo_tried_at'] = int(now)
        geo = fetch_geo()
        if geo:
            self.rt['geo'] = geo
            log(f"location for sun times: {geo['name'] or 'unnamed'} (from {GEO_URL})")
        else:
            log('location lookup failed; using the manual hours until one is known')

    def theme_tick(self, settings, force):
        if not settings['theme_schedule']:
            # Forget what was applied so that turning the schedule on applies again.
            self.publish(theme_applied=None, theme_error='', theme=None)
            if not force:
                return
        self.refresh_geo(settings)
        plan = theme_plan(settings, self.rt)
        wanted = plan['theme']
        key = f"{plan['phase']}|{wanted}"
        applied = self.rt.get('theme_applied') or {}
        # The schedule acts on a change of phase or of the chosen theme, not on
        # every check, so a theme picked by hand lasts until the next sunrise
        # or sunset instead of being reverted a minute later.
        if not force and applied.get('key') == key:
            if not applied.get('error') or time.time() - applied.get('at', 0) < THEME_RETRY_SEC:
                self.publish(theme=plan)
                return
        error = ''
        if _norm_theme(current_theme()) != _norm_theme(wanted):
            r = run(['omarchy', 'theme', 'set', wanted], timeout=60)
            if r.returncode == 0:
                log(f"theme: switched to {wanted} ({plan['phase']}, by {plan['basis']})")
            else:
                error = ((r.stderr or r.stdout or '').strip().splitlines() or ['theme set failed'])[-1][:200]
                log(f'theme: could not set {wanted}: {error}')
        applied = {'key': key, 'at': int(time.time()), 'error': error}
        self.publish(theme=plan, theme_error=error, theme_applied=applied if settings['theme_schedule'] else None)

    def brightness_tick(self, settings):
        asked = self.sample_now
        # Retried here on every tick, with auto brightness on or off, until it is done.
        pending = CAMERA_RESTORE_PATH.exists() and not restore_camera()
        if pending != bool(self.rt.get('camera_restore_pending')):
            self.publish(camera_restore_pending=pending)
        if not settings['auto_brightness'] and not asked:
            self.ema = self.baseline = None
            self.publish(brightness_state='off', hold_until=0)
            return
        current = get_brightness()
        if current is None:
            self.publish(brightness_state='no_backlight')
            log('brightness: no backlight device found')
            return
        now = time.time()
        hold_sec = settings['manual_hold_min'] * 60
        hold_until = _num(self.rt.get('hold_until'), 0)
        if asked or not hold_sec:
            hold_until = 0  # "Sample now" hands control back
        elif self.baseline is not None and abs(current - self.baseline) > 1:
            # Not where we left it: the brightness keys or a slider moved it.
            hold_until = now + hold_sec
            log(f"brightness: changed by hand to {current}%, holding for {settings['manual_hold_min']} min")
        self.baseline = current
        if hold_until > now:
            self.ema = None
            self.publish(brightness_state='manual_hold', hold_until=int(hold_until))
            return
        device = find_camera(settings['camera_device'])
        if not device:
            self.publish(brightness_state='no_camera', camera='', hold_until=0)
            log('brightness: no camera found')
            return
        if settings['pause_when_camera_busy'] and camera_busy(device):
            self.publish(brightness_state='camera_busy', camera=device, hold_until=0)
            return
        y, held = sample_luma(device, settings['lock_exposure'])
        if y is None:
            self.publish(brightness_state='camera_error', camera=device, hold_until=0)
            log(f'brightness: could not read a frame from {device}')
            return
        # A requested sample, or the first after a pause, answers at once; the rest are smoothed.
        if self.ema is None or asked:
            self.ema = y
        else:
            self.ema = settings['smoothing'] * y + (1.0 - settings['smoothing']) * self.ema
        target = int(round(map_luma_to_brightness(self.ema, settings)))
        state = 'steady'
        if abs(target - current) >= settings['min_change_pct']:
            ok, _ = set_brightness(target)
            state = 'set' if ok else 'set_failed'
            if ok:
                # Read it back: coarse backlights land near, not on, the request.
                self.baseline = _num(get_brightness(), target)
            else:
                log('brightness: brightnessctl could not set the backlight')
        self.publish(brightness_state=state, camera=device, luma=round(y, 1), luma_smoothed=round(self.ema, 1),
                     target=target, sampled_at=int(now), hold_until=0, exposure_held=held)

    def loop(self):
        while self.running:
            self.wake.clear()
            settings = load_settings()
            now = time.monotonic()
            force, self.force_theme = self.force_theme, False
            # A settings change (reload) runs both ticks now, as the settings say.
            reload, self.reload = self.reload, False
            poked = self.sample_now
            if force or reload or now >= self.next_theme:
                try:
                    self.theme_tick(settings, force)
                except Exception as e:  # keep the daemon alive whatever a tick hits
                    log(f'theme: unexpected error: {e!r}')
                self.next_theme = time.monotonic() + THEME_CHECK_SEC
            if poked or reload or now >= self.next_sample:
                try:
                    self.brightness_tick(settings)
                except Exception as e:
                    log(f'brightness: unexpected error: {e!r}')
                self.sample_now = False
                self.next_sample = time.monotonic() + settings['sample_interval_sec']
            if self.running and not (self.force_theme or self.sample_now or self.reload):
                self.wake.wait(max(1.0, min(self.next_theme, self.next_sample) - time.monotonic()))


def _die_with_parent():
    """Ask the kernel to stop us when the shell that started us goes away."""
    try:
        import ctypes
        ctypes.CDLL('libc.so.6', use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


def cmd_daemon(_args):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = LOCK_PATH.open('a+')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('ambient daemon is already running', file=sys.stderr)
        sys.exit(3)
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))
    lock.flush()
    _die_with_parent()
    restore_camera()
    d = Daemon()
    signal.signal(signal.SIGTERM, d.on_stop)
    signal.signal(signal.SIGINT, d.on_stop)
    signal.signal(signal.SIGUSR1, d.on_poke)
    signal.signal(signal.SIGUSR2, d.on_poke)
    signal.signal(signal.SIGHUP, d.on_poke)
    log('daemon started')
    try:
        d.loop()
    finally:
        log('daemon stopped')


# --- commands --------------------------------------------------------------

def cmd_status(_args):
    settings = load_settings()
    runtime = load_runtime()
    out = {
        'settings': settings,
        'runtime': runtime,
        'daemon_running': daemon_pid() is not None,
        'brightness': get_brightness(),
        'camera': find_camera(settings['camera_device']) or '',
        'camera_restore_pending': CAMERA_RESTORE_PATH.exists(),
        'theme': theme_plan(settings, runtime),
    }
    print(json.dumps(out))


def poke(sig=signal.SIGHUP):
    pid = daemon_pid()
    if not pid:
        return False
    try:
        os.kill(pid, sig)
        return True
    except OSError:
        return False


def cmd_set(args):
    try:
        patch = json.loads(args.json)
        if not isinstance(patch, dict):
            raise ValueError('patch must be a JSON object')
    except ValueError as e:
        print(json.dumps({'ok': False, 'error': str(e)}))
        sys.exit(1)
    unknown = sorted(k for k in patch if k not in DEFAULTS)
    if unknown:
        print(json.dumps({'ok': False, 'error': 'unknown setting: ' + ', '.join(unknown)}))
        sys.exit(1)
    # Read, change and write under a lock so two quick changes cannot lose one.
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / 'settings.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        raw = _read_json(SETTINGS_PATH)
        raw.update(patch)
        settings = normalize_settings(raw)
        save_settings(settings)
    poke()
    print(json.dumps({'ok': True, 'settings': settings}))


def cmd_poke(args):
    ok = poke(signal.SIGUSR2 if args.theme else signal.SIGUSR1)
    print(json.dumps({'ok': ok} if ok else {'ok': False, 'error': 'daemon is not running'}))
    sys.exit(0 if ok else 1)


def cmd_brightness(args):
    ok, percent = set_brightness(args.percent)
    poke()  # let the daemon see the change now, so the manual hold starts at once
    print(json.dumps({'ok': ok, 'brightness': percent}))
    sys.exit(0 if ok else 1)


def cmd_sample(_args):
    settings = load_settings()
    device = find_camera(settings['camera_device'])
    y, held = sample_luma(device, settings['lock_exposure']) if device else (None, False)
    if y is None:
        print(json.dumps({'ok': False, 'camera': device or '', 'error': 'could not read the camera'}))
        sys.exit(1)
    print(json.dumps({'ok': True, 'camera': device, 'luma': round(y, 1), 'exposure_held': held,
                      'target': int(round(map_luma_to_brightness(y, settings))), 'brightness': get_brightness()}))


def main():
    p = argparse.ArgumentParser(description='Ambient brightness and theme schedule helper')
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('status', help='print settings and live state as JSON')
    s = sub.add_parser('set', help='change settings')
    s.add_argument('--json', required=True, help='JSON object of settings to change')
    k = sub.add_parser('poke', help='make the daemon sample now, or apply the scheduled theme')
    k.add_argument('--theme', action='store_true', help='apply the scheduled theme now')
    b = sub.add_parser('brightness', help='set the backlight by hand, which starts the manual hold')
    b.add_argument('percent', type=int)
    sub.add_parser('sample', help='read the camera once and print what it would do, changing nothing')
    m = sub.add_parser('measure', help='read one luma value from a camera (used by the daemon)')
    m.add_argument('device')
    m.add_argument('--auto', action='store_true', help='leave the camera on auto-exposure')
    sub.add_parser('daemon', help='run the background loop')
    args = p.parse_args()
    {'status': cmd_status, 'set': cmd_set, 'poke': cmd_poke, 'brightness': cmd_brightness, 'sample': cmd_sample, 'measure': cmd_measure, 'daemon': cmd_daemon}[args.cmd](args)


if __name__ == '__main__':
    main()
