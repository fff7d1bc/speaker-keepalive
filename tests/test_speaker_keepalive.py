"""Offline tests. Never open a real audio stream or modify the user's units."""

import json
import math
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

import speaker_keepalive as keepalive


def dac():
    return {
        "name": "usb-output",
        "properties": {"device.bus": "usb", "device.serial": "USB_Audio"},
        "channel_map": "front-left,front-right",
        "volume": {"front-left": {"value": 62258}, "front-right": {"value": 62258}},
        "mute": False,
        "state": "SUSPENDED",
    }


class PlaybackTests(unittest.TestCase):
    def test_device_selection(self):
        sink = dac()
        self.assertIs(keepalive.select_output("usb-output", [sink]), sink)
        self.assertIsNone(keepalive.select_output("hdmi", [sink]))
        for changes in ({"mute": True}, {"volume": {}}, {"channel_map": "mono"}):
            self.assertIsNone(keepalive.select_output("usb-output", [{**sink, **changes}]))
        sink["volume"]["front-left"]["value"] = 0
        self.assertIsNone(keepalive.select_output("usb-output", [sink]))

    def test_no_default_or_placeholder(self):
        for name in (None, "", "auto_null", "FakeMicSink"):
            self.assertIsNone(keepalive.select_output(name, [{**dac(), "name": name}]))

    @patch("speaker_keepalive.subprocess.run")
    @patch("speaker_keepalive.subprocess.check_output")
    def test_kvm_switch_between_pings(self, pactl, player):
        original = dac()
        original["properties"]["object.serial"] = "62"
        other = {**original, "name": "other-stereo", "properties": {}}
        returned = {**original, "properties": {"object.serial": "80"}}
        pactl.side_effect = [
            json.dumps(value)
            for name, devices, queries in [
                (original["name"], [original], 2),
                (original["name"], [], 1),  # unplugged between the two queries
                (None, [], 1),
                (other["name"], [other], 2),
                (returned["name"], [other, returned], 2),
            ]
            for _ in range(queries)  # Check again after playback.
            for value in ({"default_sink_name": name}, devices)
        ]
        for _ in range(5):
            keepalive.ping(-16)
        self.assertEqual([call.args[0][2] for call in player.call_args_list],
                         ["62", "other-stereo", "80"])
        for call in player.call_args_list:
            for prop in ("node.dont-fallback = true", "node.dont-reconnect = true",
                         "node.dont-move = true", "node.follow-default-target = false"):
                self.assertIn(prop, call.args[0][4])

    def test_disconnect_during_playback(self):
        for error, new_target in [(subprocess.CalledProcessError(1, "pw-play"), "80"),
                                  (subprocess.TimeoutExpired("pw-play", 8), None),
                                  (None, "other-stereo")]:
            with self.subTest(error=error), patch("speaker_keepalive.output", side_effect=["62", new_target]), \
                    patch("speaker_keepalive.subprocess.run", side_effect=error) as player, \
                    patch("builtins.print") as log:
                keepalive.ping(-16)
                player.assert_called_once()
                self.assertFalse(Path(player.call_args.args[0][-1]).exists())
                self.assertIn("Output changed", log.call_args.args[0])

    @patch("speaker_keepalive.output", return_value="62")
    @patch("speaker_keepalive.subprocess.run", side_effect=subprocess.CalledProcessError(1, "pw-play"))
    def test_player_error_with_unchanged_output(self, player, output):
        with self.assertRaises(subprocess.CalledProcessError):
            keepalive.ping(-16)
        player.assert_called_once()

    @patch("speaker_keepalive.subprocess.check_output", side_effect=subprocess.TimeoutExpired("pactl", 2))
    @patch("speaker_keepalive.subprocess.run")
    def test_audio_server_unavailable(self, player, pactl):
        keepalive.ping(-16)
        player.assert_not_called()

    @patch("speaker_keepalive.output", return_value=None)
    @patch("speaker_keepalive.subprocess.run")
    def test_skip(self, player, output):
        keepalive.ping(-16)
        player.assert_not_called()

    @patch("speaker_keepalive.output", return_value="usb-output")
    def test_ping(self, output):
        def inspect(command, **kwargs):
            self.assertEqual(command[:3], ["/usr/bin/pw-play", "--target", "usb-output"])
            self.assertIn("node.dont-fallback = true", command[4])
            with wave.open(command[-1], "rb") as wav:
                self.assertEqual(wav.getparams()[:4], (2, 3, 48000, 132000))
                self.assertFalse(any(wav.readframes(96000)))
                data = wav.readframes(24000)
                self.assertFalse(any(wav.readframes(12000)))
            values = []
            for offset in range(0, len(data), 6):
                left = data[offset:offset+3]
                self.assertEqual(left, data[offset+3:offset+6])
                values.append(int.from_bytes(left, "little", signed=True))
            self.assertEqual((values[0], sum(values), values[-1]), (0, 0, 0))
            peak = 20 * math.log10(max(values) / 8388607)
            self.assertAlmostEqual(peak, -16, places=3)
            # Five full 20 Hz periods at the steady level, one period per 2400 frames.
            self.assertEqual(values[6000:8400] * 5, values[6000:18000])

        with patch("speaker_keepalive.subprocess.run", side_effect=inspect) as player:
            keepalive.ping(-16)
            player.assert_called_once()
            self.assertFalse(Path(player.call_args.args[0][-1]).exists())


class CommandTests(unittest.TestCase):
    def test_defaults(self):
        for action in ("trial", "install"):
            args = keepalive.parse_args([action])
            self.assertEqual((args.interval, args.dbfs), (20, -16))
        args = keepalive.parse_args(["install", "--dbfs", "-24", "--interval", "8"])
        self.assertEqual((args.interval, args.dbfs), (8, -24))

    def test_invalid_options(self):
        for command in ("trial --interval 0", "install --interval 1.5", "ping --interval 5",
                        "status --dbfs -12", "ping --dbfs nan", "install --dbfs -5"):
            with self.subTest(command=command), self.assertRaises(SystemExit) as failure:
                keepalive.parse_args(command.split())
            self.assertEqual(failure.exception.code, 2)


class TimerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.units = self.home / ".config/systemd/user"
        self.binary = self.home / ".local/bin/speaker-keepalive"
        self.calls = []
        self.active = True
        self.enabled = False

        def ctl(*args, **kwargs):
            self.calls.append(args)
            if args[0] == "is-active":
                self.assertEqual(args[2], "graphical-session.target")
                return int(not self.active)
            if args[0] == "is-enabled":
                return int(not self.enabled)
            return 0

        for mock in (patch.object(Path, "home", return_value=self.home),
                     patch("speaker_keepalive.output", side_effect=AssertionError("Audio queried during setup")),
                     patch("speaker_keepalive.systemctl", side_effect=ctl)):
            mock.start()
            self.addCleanup(mock.stop)

    def test_trial_install_uninstall(self):
        keepalive.manage("trial", -16)
        timer = self.units / "speaker-keepalive.timer"
        service = self.units / "speaker-keepalive.service"
        self.assertIn("OnUnitActiveSec=20min", timer.read_text())
        self.assertIn("OnActiveSec=3s", timer.read_text())
        self.assertIn("PartOf=graphical-session.target", timer.read_text())
        self.assertIn("WantedBy=graphical-session.target", timer.read_text())
        self.assertIn("Requisite=graphical-session.target", service.read_text())
        self.assertNotIn("gamescope", timer.read_text() + service.read_text())
        self.assertIn("Type=oneshot", service.read_text())
        self.assertIn("%h/.local/bin/speaker-keepalive ping --dbfs -16", service.read_text())
        self.assertIn(("restart", timer.name), self.calls)
        self.assertNotIn(("enable", timer.name), self.calls)
        keepalive.manage("install", -18, 8)
        self.assertIn(("enable", timer.name), self.calls)
        self.assertIn("ping --dbfs -18", service.read_text())
        self.assertIn("OnUnitActiveSec=8min", timer.read_text())
        self.assertEqual(self.binary.read_bytes(), Path(keepalive.__file__).read_bytes())
        keepalive.manage("uninstall")
        self.assertIn(("disable", "--now", timer.name), self.calls)
        self.assertFalse(any(p.exists() for p in (timer, service, self.binary)))

    def test_install_before_graphical_login(self):
        self.active = False
        with self.assertRaises(RuntimeError):
            keepalive.manage("trial")
        self.assertFalse(self.binary.exists())
        keepalive.manage("install")
        self.assertIn(("enable", keepalive.TIMER), self.calls)
        self.assertNotIn(("restart", keepalive.TIMER), self.calls)

    def test_trial_leaves_enabled_timer_alone(self):
        keepalive.manage("install", -30, 12)
        self.enabled = True
        self.calls.clear()
        with self.assertRaises(RuntimeError):
            keepalive.manage("trial")
        self.assertIn("OnUnitActiveSec=12min", (self.units / keepalive.TIMER).read_text())
        self.assertNotIn(("restart", keepalive.TIMER), self.calls)

    def test_unrelated_file_untouched(self):
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text("unrelated")
        for action in ("trial", "install", "uninstall"):
            with self.assertRaises(RuntimeError):
                keepalive.manage(action, -16)
        self.assertEqual(self.binary.read_text(), "unrelated")
        self.assertFalse(self.calls)

    def test_refuse_symlink_before_writing_any_files(self):
        self.units.mkdir(parents=True)
        timer = self.units / keepalive.TIMER
        timer.symlink_to(self.home / "missing")
        for action in ("trial", "install", "uninstall"):
            with self.assertRaises(RuntimeError):
                keepalive.manage(action)
        self.assertTrue(timer.is_symlink())
        self.assertFalse(self.binary.exists())
        self.assertFalse((self.units / keepalive.SERVICE).exists())
        self.assertFalse(self.calls)
