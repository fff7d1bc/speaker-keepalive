#!/usr/bin/python3 -ISB
# speaker-keepalive
"""Keep powered speakers awake on Linux with PipeWire and systemd."""

import argparse
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import wave

RATE = 48_000
MAX_FADE = RATE // 4
ZERO = bytes(3)  # One silent 24-bit sample
NAME = "speaker-keepalive"
TARGET = "graphical-session.target"
TIMER = NAME + ".timer"
SERVICE = NAME + ".service"
MARKER = f"# Installed by {NAME}"
DEFAULT_DBFS = -16
DEFAULT_INTERVAL = 20


def burst(dbfs, seconds=0.5, hz=20, channel="both"):
    frames = round(RATE * seconds)
    # Keep at least half the burst at the requested level, even for short tests.
    fade = min(MAX_FADE, frames // 4)
    peak = (2**23 - 1) * 10 ** (dbfs / 20)
    step = math.tau * hz / RATE
    center = (frames - 1) / 2
    pcm_frames = bytearray()
    for i in range(frames):
        # A symmetric envelope and centered sine give zero net DC even with
        # fractional cycles. Each edge has a raised-cosine fade.
        edge = min(i, frames - 1 - i)
        gain = 0.5 - 0.5 * math.cos(math.pi * edge / fade) if edge < fade else 1.0
        sample = round(peak * gain * math.sin(step * (i - center)))
        pcm = sample.to_bytes(3, "little", signed=True)
        pcm_frames.extend(ZERO if channel == "right" else pcm)
        pcm_frames.extend(ZERO if channel == "left" else pcm)

    return pcm_frames


def select_output(default, sinks):
    """Resolve the current stereo output independently for each burst."""
    if not default or default in {"auto_null", "FakeMicSink"}:
        return None
    for sink in sinks:
        if sink.get("name") != default:
            continue
        volume = sink.get("volume", {})
        if (sink.get("channel_map") == "front-left,front-right"
                and sink.get("mute") is False
                and all(volume.get(side, {}).get("value", 0) > 0
                        for side in ("front-left", "front-right"))):
            return sink
    return None


def output(*, quiet=False):
    """Return a PipeWire target for this connection, or skip this tick."""
    def pactl(*args):
        return json.loads(subprocess.check_output(
            ["/usr/bin/pactl", "-f", "json", *args], timeout=2
        ))

    try:
        default = pactl("info").get("default_sink_name")
        sink = select_output(default, pactl("list", "sinks"))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        print(f"Skipped. Audio server unavailable ({error}).")
        return None
    if not sink:
        if not quiet:
            print(f"Skipped. No usable, unmuted stereo output (default: {default or 'none'}).")
        return None
    if not quiet:
        print(f"Default output: {default} ({sink.get('state', 'unknown')})", flush=True)
    # A reconnected USB device may have the same name but a new node.
    return str(sink.get("properties", {}).get("object.serial") or default)


def write_wave(file, pcm, *, lead=0, gap=None, tail=0):
    """Write 24-bit stereo samples, with optional timing in seconds."""
    silence = ZERO * 2
    with wave.open(file, "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(3)
        wav.setframerate(RATE)
        wav.writeframesraw(silence * round(RATE * lead))
        wav.writeframesraw(pcm)
        if gap is not None:
            wav.writeframesraw(silence * round(RATE * gap))
            wav.writeframesraw(pcm)
        wav.writeframesraw(silence * round(RATE * tail))


def ping(dbfs):
    target = output()
    if not target:
        return
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "ping.wav"
        # Resume an idle output before the tone. Keep this burst on one device
        # even if a KVM changes the default while pw-play is running.
        write_wave(str(path), burst(dbfs), lead=2, tail=0.25)
        command = [
            "/usr/bin/pw-play", "--target", target, "--properties",
            f"{{ node.name = {NAME} node.dont-fallback = true "
            "node.dont-reconnect = true node.dont-move = true "
            "node.follow-default-target = false }", str(path),
        ]
        try:
            subprocess.run(command, check=True, timeout=8)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if output(quiet=True) == target:
                raise
            print("Skipped. Output changed or disappeared during playback.")
            return
    # The player can also exit cleanly when its stream is removed.
    if output(quiet=True) != target:
        print("Output changed during playback. Delivery unconfirmed.")
        return
    print(f"Sent one 20 Hz stereo ping, 0.5 s at {dbfs:g} dBFS.")


def units(dbfs, interval):
    return {
        SERVICE: f"""{MARKER}
[Unit]
Description=Send a short stereo signal to keep powered speakers awake
Requisite={TARGET}
After={TARGET} pipewire.service wireplumber.service

[Service]
Type=oneshot
Environment=PATH=/bin:/usr/bin:/sbin:/usr/sbin
UnsetEnvironment=LD_LIBRARY_PATH LD_PRELOAD PYTHONHOME PYTHONPATH VIRTUAL_ENV
ExecStart=/usr/bin/python3 -ISBu %h/.local/bin/{NAME} ping --dbfs {dbfs:g}
TimeoutStartSec=20s
""",
        TIMER: f"""{MARKER}
[Unit]
Description=Keep powered speakers awake during the graphical session
PartOf={TARGET}

[Timer]
OnActiveSec=3s
OnUnitActiveSec={interval}min
AccuracySec=1s

[Install]
WantedBy={TARGET}
""",
    }


def systemctl(*args, check=True):
    return subprocess.run(["/usr/bin/systemctl", "--user", *args], check=check).returncode


def check_path(path, marker):
    """Only replace or remove files written by this installer."""
    if not path.is_symlink():
        if not path.exists():
            return
        if path.is_file():
            with path.open("rb") as file:
                if file.read(len(marker)) == marker:
                    return
    raise RuntimeError(f"Unrecognized file at {path}, leaving it alone.")


def manage(command, dbfs=DEFAULT_DBFS, interval=DEFAULT_INTERVAL):
    home = Path.home()
    binary = home / ".local/bin" / NAME
    unit_dir = home / ".config/systemd/user"
    files = {binary: Path(__file__).read_bytes()}
    check_path(binary, f"#!/usr/bin/python3 -ISB\n# {NAME}\n".encode())
    for name, body in units(dbfs, interval).items():
        check_path(unit_dir / name, (MARKER + "\n").encode())
        files[unit_dir / name] = body.encode()

    if command == "uninstall":
        if (unit_dir / TIMER).exists():
            systemctl("disable", "--now", TIMER)
        for path in files:
            path.unlink(missing_ok=True)
        systemctl("daemon-reload")
        print(f"Removed {NAME}.")
        return

    active = systemctl("is-active", "--quiet", TARGET, check=False) == 0
    if command == "trial":
        if not active:
            raise RuntimeError("Start a graphical session before the trial.")
        if ((unit_dir / TIMER).exists()
                and systemctl("is-enabled", "--quiet", TIMER, check=False) == 0):
            raise RuntimeError("The timer is already enabled. Use install to update it.")
    # A KVM may have the output attached to the other PC during setup.
    for path, data in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            temp = Path(folder) / path.name
            temp.write_bytes(data)
            temp.chmod(0o755 if path == binary else 0o644)
            temp.replace(path)
    systemctl("daemon-reload")
    if command == "install":
        systemctl("enable", TIMER)
    if active:
        systemctl("restart", TIMER)
    print("Timer started for this session." if command == "trial"
          else "Timer enabled for graphical sessions.")
    print(f"Interval {interval} min, peak {dbfs:g} dBFS on the default stereo output.")
    print(f"Run '{binary} status' to check the timer.")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False,
        epilog="Check the default output with status first. The tone may be audible.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    for name, help_text in [
        ("status", "show the output and timer without playing audio"),
        ("ping", "send one 20 Hz stereo ping and exit"),
        ("trial", "start a timer for this graphical session only"),
        ("install", "enable or update the timer for graphical sessions"),
        ("uninstall", "stop the timer and remove the installed files"),
    ]:
        command = commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        if name in ("ping", "trial", "install"):
            command.add_argument("--dbfs", type=float, default=DEFAULT_DBFS,
                                 help="peak level from -60 to -6 dBFS (default %(default)s)")
        if name in ("trial", "install"):
            command.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, metavar="MINUTES",
                                 help="1 to 1440 minutes between pings (default %(default)s)")
    args = parser.parse_args(argv)
    if hasattr(args, "dbfs") and not -60 <= args.dbfs <= -6:
        parser.error("--dbfs must be between -60 and -6")
    if hasattr(args, "interval") and not 1 <= args.interval <= 1440:
        parser.error("--interval must be between 1 and 1440 minutes")
    return args


def main():
    args = parse_args()
    if sys.platform != "linux":
        sys.exit("This command needs Linux with PipeWire and systemd.")
    if args.command == "ping":
        ping(args.dbfs)
    elif args.command == "status":
        output()
        if not (Path.home() / ".config/systemd/user" / TIMER).is_file():
            print("Timer is not installed.")
            return
        systemctl("list-timers", "--all", "--no-pager", TIMER)
        systemctl("show", TIMER, "-p", "ActiveState", "-p", "UnitFileState")
        subprocess.run(["/usr/bin/journalctl", "--user", "-b", "-u", SERVICE,
                        "-n", "4", "--no-pager"])
    else:
        manage(**vars(args))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError) as error:
        sys.exit(f"speaker-keepalive: {error}")
