# Ambient Lighting

Auto brightness for laptops that don't have an ambient light sensor, and light
and dark themes that follow the sun. A plugin for [Omarchy](https://omarchy.org).

![The Ambient Lighting panel open under its bar icon](preview.png)

A MacBook dims its screen when you turn the lights off because it has a light
sensor next to the camera. Most PC laptops don't have one, so on Linux the
screen stays wherever you last left it. Ambient uses the one light sensor those
laptops do have, the webcam: every so often it takes a quick look at how bright
the room is and sets the backlight to match.

It also does the other thing macOS does on its own: switch to your light theme
at sunrise and your dark theme at sunset.

## What it does

**Auto brightness**

- Reads the room through the webcam every 30 seconds (you choose how often) and
  eases the backlight toward it, between a minimum and maximum you set.
- **Leaves you alone when you take over.** Change the brightness yourself, with
  the keyboard keys or the slider in the plugin, and Ambient keeps its hands
  off for 30 minutes. That hold is yours to set, from never to two hours.
- Steps aside while another app is using the camera, so it never interrupts a
  video call.
- Right-click the bar icon to turn it on or off.

**Day and night themes**

- Pick any installed theme for day and any for night.
- Switches at sunrise and sunset for where you are, or at hours you set.
- Only acts when day turns to night or back. If you pick another theme by hand
  in the afternoon, it stays until sunset.

## Install

```bash
omarchy plugin add https://github.com/mhalpert/omarchy-ambient --enable
```

That puts the Ambient Lighting icon on the right of the bar. Click it for the controls;
both features start switched off.

Updating is `omarchy plugin update io.github.mhalpert.ambient`.

## Requirements

Omarchy 4.5 or newer, on a laptop with a built-in or USB webcam and a backlight
that `brightnessctl` can control. Ambient uses programs Omarchy already ships:

| Program | Used for |
|---|---|
| `python3` | The background helper (standard library only) |
| `ffmpeg` | Reading a frame from the webcam |
| `brightnessctl` | Reading and setting the backlight |
| `curl` | Looking up your approximate location, only if needed (see Privacy) |

Nothing is installed outside the plugin folder, and nothing needs root.

## Using it

Click the icon in the bar.

| Control | What it does |
|---|---|
| Auto brightness | Turns the webcam readings on or off |
| Brightness | Sets the backlight now. Counts as a manual change, so it starts the hold |
| Ambient light | What the camera last saw, and the brightness that maps to |
| Sample now | Takes a reading right away. Also ends a manual hold |
| Min / Max brightness | The range auto brightness works within |
| Check every | How often the camera is read, 10 seconds to 5 minutes |
| Manual hold | How long a brightness you set by hand is left alone. 30 minutes by default; "Never" turns the hold off |
| Day and night themes | Turns the theme schedule on or off |
| Switch at | Sunrise and sunset, or hours you set |
| Light theme / Dark theme | Step through your installed themes with the arrows |
| Apply now | Switches to the theme the schedule calls for right now |

### More settings

A few settings have no control in the panel. They live in
`~/.local/state/omarchy/ambient/settings.json`, and are easiest to change with
the helper, which checks the values and applies them at once:

```bash
python3 ~/.config/omarchy/plugins/io.github.mhalpert.ambient/ambientctl.py set --json '{"dark_luma": 18, "bright_luma": 140}'
```

| Setting | Default | Meaning |
|---|---|---|
| `camera_device` | `"auto"` | Which camera to read, such as `"/dev/video2"`. `auto` takes the first one |
| `dark_luma` | `20` | Camera reading (0 to 255) at or below which you get the minimum brightness |
| `bright_luma` | `160` | Camera reading at or above which you get the maximum brightness |
| `smoothing` | `0.35` | How far each reading moves the result. Lower is steadier, `1` follows every reading |
| `min_change_pct` | `3` | Smallest brightness change worth making |
| `pause_when_camera_busy` | `true` | Skip readings while another app has the camera open |
| `lock_exposure` | `true` | Hold the camera's exposure still while reading (see below) |
| `latitude`, `longitude` | unset | Your location for sunrise and sunset, if you'd rather give it than have it looked up |

**Tuning it to your room.** Click *Sample now* in a dark room and again in a
bright one, and note the *Ambient light* number each time. Set `dark_luma` a
little above the first and `bright_luma` a little below the second.

## How it works

A webcam left on automatic adjusts its exposure until the picture looks evenly
lit, whether the room is dim or bright, which hides the very thing Ambient
wants to measure. So for the second a reading takes, Ambient holds the camera at
a fixed exposure, averages the brightness of a few frames, and gives the camera
its automatic exposure back. With the exposure held still, a brighter room is a
brighter picture.

If a reading is cut short before the camera gets its setting back (the helper
is stopped, the camera is unplugged or goes to sleep), Ambient keeps a note of
what the camera should return to and retries until it has, logging each
attempt that could not finish. The note identifies the camera by where it is
plugged in, its make, model and serial, and which connection of it this is
(the USB address and the moment it was plugged in), all checked on the device
as it is opened. So the setting never lands on a different camera that has
taken over the same `/dev/video` name, nor on a look-alike plugged into the
same port: anything connected after the note was written is left alone, since
unplugging the original already reset it. If Ambient cannot tell for certain
either way, it writes nothing and keeps the note until it can. A camera that cannot be identified
that far (one that is not USB, for example) is read on automatic exposure
without the setting being touched at all, which makes its readings less
accurate.

A small Python helper does this in the background. The Omarchy shell starts it
when the plugin is enabled and stops it when the plugin is disabled or removed.

Sunrise and sunset are worked out on your machine from your latitude and
longitude, using NOAA's solar position equations.

## Privacy

- **Camera.** Frames are read into memory, reduced to one number (average
  brightness), and thrown away. Nothing is saved or sent anywhere. Your
  camera's light will blink for about a second at each reading, since it really
  is being switched on. Turn auto brightness off and the camera is never
  touched.
- **Network.** Ambient makes one kind of request: if the theme schedule is on,
  set to sunrise and sunset, and it has no other way to know where you are, it
  asks `https://geo.omarchy.org` (the service Omarchy's weather uses) for an
  approximate location based on your IP address, at most once a week. It skips
  that entirely if you have set a weather location in Omarchy, given
  `latitude` and `longitude` yourself, or chosen set hours.

## Troubleshooting

- **"No backlight to control on this machine."** Desktop monitors have no
  backlight `brightnessctl` can reach. Ambient is for laptop screens.
- **"Could not read the camera."** Check that `ffmpeg -f v4l2 -i /dev/video0 -frames:v 1 -f null -` works,
  and set `camera_device` if your camera is not the first one.
- **Too dim or too bright.** Raise *Min brightness*, or tune `dark_luma` and
  `bright_luma` as described above.
- **Readings barely change with the room.** Your camera may not allow its
  exposure to be held. Readings still work but are less telling.
- A log is kept at `~/.local/state/omarchy/ambient/ambient.log`.

## Removing it

```bash
omarchy plugin remove io.github.mhalpert.ambient
```

That stops the helper and removes the plugin. Your settings and log are left
in `~/.local/state/omarchy/ambient`; delete that folder too if you want
nothing left behind. Your theme and brightness stay as they were.

## Development

```bash
python3 -m unittest discover -s tests
omarchy plugin validate .
```

## License

[MIT](LICENSE)
