import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from signal import SIGINT, SIGTERM
from unittest import mock

from click.testing import CliRunner

from iSponsorBlockTV import helpers


class TestConfigValidationAndWait(unittest.TestCase):
    def test_validate_missing_config_does_not_sleep_or_exit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                mock.patch.object(helpers.time, "sleep") as mock_sleep,
                redirect_stdout(io.StringIO()),
            ):
                config = helpers.Config(tmpdir)
                result = config.validate()

            self.assertFalse(result)
            mock_sleep.assert_not_called()

    def test_validate_empty_devices_does_not_sleep_or_exit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "config.json").write_text(json.dumps({"devices": []}), encoding="utf-8")
            with (
                mock.patch.object(helpers.time, "sleep") as mock_sleep,
                redirect_stdout(io.StringIO()),
            ):
                config = helpers.Config(tmpdir)
                result = config.validate()

            self.assertFalse(result)
            mock_sleep.assert_not_called()

    def test_validate_valid_config_and_skip_categories(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "config.json").write_text(
                json.dumps({"devices": [{"screen_id": "abc123", "name": "Living Room"}]}),
                encoding="utf-8",
            )
            with redirect_stdout(io.StringIO()):
                config = helpers.Config(tmpdir)
                self.assertTrue(config.validate())
            self.assertEqual(len(config.devices), 1)
            self.assertIsInstance(config.devices[0], helpers.Device)
            self.assertEqual(config.devices[0].screen_id, "abc123")
            self.assertEqual(config.skip_categories, ["sponsor"])

        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "config.json").write_text(
                json.dumps(
                    {
                        "devices": [{"screen_id": "abc123", "name": "Living Room"}],
                        "skip_categories": [],
                    }
                ),
                encoding="utf-8",
            )
            with redirect_stdout(io.StringIO()):
                config = helpers.Config(tmpdir)
                self.assertTrue(config.validate())
            self.assertEqual(config.skip_categories, [])

    def test_validate_invalid_config_still_raises(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "config.json").write_text(
                json.dumps(
                    {
                        "devices": [{"screen_id": "abc123", "name": "TV"}],
                        "channel_whitelist": [{"id": "UC123"}],
                    }
                ),
                encoding="utf-8",
            )
            config = helpers.Config(tmpdir)
            with self.assertRaises(ValueError):
                config.validate()

        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "config.json").write_text(
                json.dumps({"devices": [{"screen_id": "", "name": "TV"}]}),
                encoding="utf-8",
            )
            config = helpers.Config(tmpdir)
            with self.assertRaises(ValueError):
                config.validate()

    def test_wait_for_config_recovers_from_missing_and_invalid_until_valid(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir, "config.json")
            with redirect_stdout(io.StringIO()):
                config = helpers.Config(tmpdir)

            def writer():
                time.sleep(0.05)
                # Partial / malformed JSON while editing
                config_path.write_text("{invalid json", encoding="utf-8")
                time.sleep(0.06)
                # Non-object JSON values while editing
                config_path.write_text("[1]", encoding="utf-8")
                time.sleep(0.06)
                # Valid JSON but still no devices
                config_path.write_text(json.dumps({"devices": []}), encoding="utf-8")
                time.sleep(0.08)
                # Invalid device (empty screen_id)
                config_path.write_text(
                    json.dumps({"devices": [{"screen_id": "", "name": "TV"}]}),
                    encoding="utf-8",
                )
                time.sleep(0.06)
                # Valid config with device
                config_path.write_text(
                    json.dumps({"devices": [{"screen_id": "tv-1", "name": "Living Room"}]}),
                    encoding="utf-8",
                )

            thread = threading.Thread(target=writer, daemon=True)
            thread.start()
            buf = io.StringIO()
            with redirect_stdout(buf):
                loaded = helpers._wait_for_config(config, poll_interval=0.02)
            thread.join(timeout=2.0)

            self.assertIsNotNone(loaded)
            self.assertEqual(len(loaded.devices), 1)
            self.assertEqual(loaded.devices[0].screen_id, "tv-1")
            output = buf.getvalue()
            self.assertEqual(output.count("Waiting for devices to be configured"), 1)
            self.assertIn("Configuration loaded, starting...", output)

    def test_wait_for_config_does_not_spam_logs_while_idle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "config.json").write_text(json.dumps({"devices": []}), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                config = helpers.Config(tmpdir)

            stop_event = threading.Event()
            timer = threading.Timer(0.12, stop_event.set)
            timer.start()
            buf = io.StringIO()
            try:
                with redirect_stdout(buf):
                    result = helpers._wait_for_config(
                        config, poll_interval=0.02, stop_event=stop_event
                    )
            finally:
                timer.cancel()

            self.assertIsNone(result)
            lines = [line for line in buf.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(lines), 1)
            self.assertIn("Waiting for devices to be configured", lines[0])

    def test_wait_for_config_stops_promptly_on_stop_event(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with redirect_stdout(io.StringIO()):
                config = helpers.Config(tmpdir)

            stop_event = threading.Event()
            timer = threading.Timer(0.05, stop_event.set)
            timer.start()
            start_time = time.monotonic()
            try:
                with redirect_stdout(io.StringIO()):
                    result = helpers._wait_for_config(
                        config, poll_interval=5.0, stop_event=stop_event
                    )
            finally:
                timer.cancel()

            elapsed = time.monotonic() - start_time
            self.assertIsNone(result)
            self.assertLess(elapsed, 1.0)

    def test_wait_for_config_registers_and_restores_signals(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with redirect_stdout(io.StringIO()):
                config = helpers.Config(tmpdir)

            registered = {}
            timers = []
            orig_sigterm = object()
            orig_sigint = object()

            def fake_signal(sig, handler):
                prev = orig_sigterm if sig == SIGTERM else orig_sigint
                registered[sig] = handler
                if sig == SIGTERM and callable(handler):
                    timer = threading.Timer(0.05, lambda: handler(SIGTERM, None))
                    timers.append(timer)
                    timer.start()
                return prev

            try:
                with (
                    mock.patch.object(helpers, "signal", side_effect=fake_signal) as mock_signal,
                    redirect_stdout(io.StringIO()),
                ):
                    result = helpers._wait_for_config(config, poll_interval=5.0)
            finally:
                for timer in timers:
                    timer.cancel()
                    timer.join(timeout=1.0)

            self.assertIsNone(result)
            self.assertIn(SIGTERM, registered)
            self.assertIn(SIGINT, registered)
            # Final calls should restore the original handlers
            self.assertEqual(mock_signal.call_args_list[-2], mock.call(SIGTERM, orig_sigterm))
            self.assertEqual(mock_signal.call_args_list[-1], mock.call(SIGINT, orig_sigint))

    def test_start_command_with_valid_config_skips_waiting(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "config.json").write_text(
                json.dumps({"devices": [{"screen_id": "ready-tv", "name": "Den"}]}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(helpers, "_wait_for_config") as mock_wait,
                mock.patch.object(helpers.main, "main") as mock_main,
            ):
                runner = CliRunner()
                result = runner.invoke(helpers.cli, ["--data", tmpdir], obj={})

            self.assertEqual(result.exit_code, 0)
            mock_wait.assert_not_called()
            mock_main.assert_called_once()
            passed_config = mock_main.call_args[0][0]
            self.assertEqual(passed_config.devices[0].screen_id, "ready-tv")

    def test_docker_missing_data_dir_still_exits(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_dir = os.path.join(tmpdir, "unmounted_data")
            with (
                mock.patch.dict(os.environ, {"iSPBTV_docker": "True"}),
                mock.patch.object(helpers.time, "sleep") as mock_sleep,
                redirect_stdout(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                helpers.Config(missing_dir)
            mock_sleep.assert_called_once_with(10)

    def test_start_command_waits_for_config_in_docker_mode(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir, "config.json")

            def writer():
                time.sleep(0.08)
                config_path.write_text(
                    json.dumps({"devices": [{"screen_id": "docker-tv", "name": "Bedroom"}]}),
                    encoding="utf-8",
                )

            thread = threading.Thread(target=writer, daemon=True)
            thread.start()

            orig_wait = helpers._wait_for_config

            def fast_wait(config, _poll_interval=0.02, stop_event=None):
                return orig_wait(config, poll_interval=0.02, stop_event=stop_event)

            with (
                mock.patch.dict(os.environ, {"iSPBTV_docker": "True"}),
                mock.patch.object(helpers, "_wait_for_config", side_effect=fast_wait),
                mock.patch.object(helpers.main, "main") as mock_main,
            ):
                runner = CliRunner()
                result = runner.invoke(helpers.cli, ["--data", tmpdir], obj={})
            thread.join(timeout=2.0)

            self.assertEqual(result.exit_code, 0)
            mock_main.assert_called_once()
            passed_config = mock_main.call_args[0][0]
            self.assertEqual(len(passed_config.devices), 1)
            self.assertEqual(passed_config.devices[0].screen_id, "docker-tv")

    def test_start_command_exits_cleanly_when_interrupted_while_waiting(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                mock.patch.object(helpers, "_wait_for_config", return_value=None) as mock_wait,
                mock.patch.object(helpers.main, "main") as mock_main,
            ):
                runner = CliRunner()
                result = runner.invoke(helpers.cli, ["--data", tmpdir], obj={})

            self.assertEqual(result.exit_code, 0)
            mock_wait.assert_called_once()
            mock_main.assert_not_called()


if __name__ == "__main__":
    unittest.main()
