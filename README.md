# speaker-keepalive

`speaker-keepalive` keeps powered speakers awake on **Linux**. You don't need root access or extra Python packages.

My speakers would go to sleep during quiet cutscenes. Sometimes the next line of dialogue would wake up one speaker and leave the other asleep.

Every **20 minutes**, `speaker-keepalive` sends the same half-second, 20 Hz tone to both speakers to reset their standby timers.

## Install

You'll need Git, Python 3.8 or newer, PipeWire with PulseAudio compatibility (`pactl` and `pw-play`), and a systemd user session with `graphical-session.target`.

**Check your volume and take off headphones first.** The tone can be audible on some setups. Each ping goes to the current default stereo output, including headphones or HDMI if you switch devices.

Paste this into a terminal.

```sh
src=$(mktemp -d) &&
  git clone --depth 1 https://github.com/fff7d1bc/speaker-keepalive "$src" &&
  /usr/bin/python3 -ISB "$src/speaker_keepalive.py" install --dbfs -30
```

The first ping plays about three seconds after the timer starts. The timer starts automatically whenever you log in to a graphical session.

To try it for just this session, replace `install` with `trial`. If your speakers normally sleep after 30 minutes, leave them quiet for 35 minutes. Check both power lights, then play something quiet. You should hear it straight away on both sides.

## Options

| Option | Default | What to set |
| --- | --- | --- |
| `--interval MINUTES` | `20` | Pick an interval shorter than the standby delay. For 15-minute standby, try `--interval 10`. |
| `--dbfs LEVEL` | `-16` | Use the quietest level that keeps both speakers awake. More negative is quieter. The range is −60 to −6 dBFS. |

### Choosing a level

The install example starts at −30 dBFS. If your speakers still fall asleep, try raising the ping by 3 dB at a time, keeping the volume knob at your usual setting. Stop if you hear rattling or see excessive speaker movement.

With a preamp turned far down, you may need a stronger ping. **At the same volume setting, −10 dBFS produces ten times the signal voltage of −30 dBFS.** Check which outputs can become the default before scheduling a stronger ping, especially if you use a USB switch.

If you've tested −10 dBFS on your setup, you can save it as your timer setting offline.

```sh
~/.local/bin/speaker-keepalive install --dbfs -10
```

**Repeat the options you want to keep** when switching from `trial` to `install` or updating. Omitting `--dbfs` resets the timer level to −16 dBFS.

## Update or uninstall

To update, [repeat the install steps](#install) with the latest script.

To stop the timer and remove the installed command and systemd units, run this in a terminal.

```sh
~/.local/bin/speaker-keepalive uninstall
```

## Other commands

| Command | Purpose |
| --- | --- |
| `~/.local/bin/speaker-keepalive status` | Check the output, next ping and recent logs without playing audio. |
| `~/.local/bin/speaker-keepalive ping --dbfs -30` | Play one ping and leave the schedule alone. |
| `systemctl --user stop speaker-keepalive.timer` | Pause the timer. |
| `systemctl --user start speaker-keepalive.timer` | Resume with your saved settings. |

## How it works

A systemd user timer runs `speaker-keepalive` once per interval. The script finds the default stereo output with `pactl` and plays a short WAV file with `pw-play`. Two seconds of silence give an idle DAC time to resume. The tone fades in and out, followed by a quarter-second of silence. Python exits between pings.

If the output is missing or muted, the script skips that ping. If a USB switch disconnects the DAC mid-ping, playback ends there. Reconnecting leaves the timer alone.

## Development

Run `make test` or `python3 -SB -m unittest discover -s tests -b`. The tests use simulated audio devices and a temporary home directory.

[BSD 3-Clause License](LICENSE)
