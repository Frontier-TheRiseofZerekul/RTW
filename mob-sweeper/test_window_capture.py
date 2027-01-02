import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

import sweeper
from window_capture import WindowViewport, canonical_runner_files, decode_window_capture, qualify_window_capture


PROCESS = str(Path(__file__).resolve().with_name("BlueStacks.exe"))


def fake_payload(first, last, events, *, initial=True, final=True, byte_count=None):
    images = [cv2.cvtColor(image, cv2.COLOR_BGR2BGRA).tobytes() for image in (first, last)]
    metadata = {"protocol": 1, "frame_bytes": len(images[0]) if byte_count is None else byte_count,
                "initial_background": initial, "final_background": final, "stale_rejections": 0,
                "samples": events}
    return json.dumps(metadata).encode() + b"\n" + b"".join(images)


class WindowProbeTests(unittest.TestCase):
    def setUp(self):
        self.pin = WindowViewport(19, 29, PROCESS, 168, 100, 2, 4, 160, 90)
        self.first = np.zeros((90, 160, 3), dtype=np.uint8)
        self.first[:, :80] = (22, 37, 80)
        self.first[:, 80:] = (63, 123, 48)
        self.last = self.first.copy()
        self.last[30:60, 25:50] = (140, 36, 18)
        self.device = Mock(serial="127.0.0.1:6610", capture_id=(None,), w=160, h=90,
                           raw_supported=True, input_generation=0)
        self.device.shot.side_effect = [self.first, self.last]
        self.clock = 2_000_000_000

    def now(self):
        self.clock += 3_000_000
        return self.clock

    def launch(self, args, **options):
        self.assertEqual(args[:4], ["window_capture.exe", "19", "29", PROCESS])
        self.assertEqual(options["timeout"], 12)
        origin = int(args[-2])
        events = [[origin + 3000, origin + 3100, origin + 3500, origin + 3550, True, True],
                  [origin + 26000, origin + 26200, origin + 26600, origin + 26700, True, False]]
        payload = fake_payload(self.first, self.last, events)
        return SimpleNamespace(stdout=payload, stderr=b"", returncode=0)

    def probe(self, **kwargs):
        kwargs.setdefault("observe", lambda frame: ("map", "exact stable scope"))
        kwargs.setdefault("run", self.launch)
        kwargs.setdefault("now", self.now)
        return qualify_window_capture(self.device, self.pin, "window_capture.exe",
                                      summarize=sweeper.Sweeper.sample_summary, **kwargs)

    def test_background_change_and_nearby_window_are_reported_without_input(self):
        result = self.probe()
        self.assertEqual(result["background"], "fresh_compositor_frames_and_viewport_changed")
        self.assertEqual(result["background_frame_count"], 2)
        self.assertEqual(result["possibly_occluded_frame_count"], 1)
        self.assertEqual(result["sample_count"], 2)
        self.assertEqual(result["runtime_capture"], "raw")
        self.assertTrue(result["exact_scope_parity"])
        self.assertEqual(result["input_generation"], 0)
        self.assertFalse(result["minimized"])
        self.assertEqual(result["gpu_to_cpu_ms"]["p95_ms"], .04)
        self.assertEqual(result["frame_timestamps_ms"][1]["verified"], 2.67)
        self.assertEqual(self.device.shot.call_count, 2)
        self.device.tap.assert_not_called()
        self.device.swipe.assert_not_called()
        self.device.checked_input.assert_not_called()

    def test_frames_without_pixel_change_do_not_prove_background_viewport_updates(self):
        self.last = self.first.copy()
        self.device.shot.side_effect = [self.first, self.last]
        self.assertEqual(self.probe()["background"], "compositor_frames_fresh_viewport_change_unverified")

    def test_foreground_change_leaves_continuous_background_unverified(self):
        def launch(args, **options):
            native = self.launch(args, **options)
            header, _, pixels = native.stdout.partition(b"\n")
            info = json.loads(header)
            info["samples"][0][4] = False
            native.stdout = json.dumps(info).encode() + b"\n" + pixels
            return native

        result = self.probe(run=launch)
        self.assertEqual(result["background"], "continuous_background_unverified")

    def test_native_rechecks_generation_before_reusing_result(self):
        def launch(args, **options):
            result = self.launch(args, **options)
            self.device.input_generation = 1
            return result

        with self.assertRaisesRegex(ValueError, "input generation changed"):
            self.probe(run=launch)
        self.device.shot.assert_called_once()

    def test_scope_verification_is_required_even_for_similar_pixels(self):
        observe = Mock(side_effect=[("search", (40, (570, 933), 1, 4)), ("search", (40, (570, 933), 1, 4)),
                                    ("search", (40, (570, 933), 2, 4))])
        with self.assertRaisesRegex(ValueError, "exact displayed scope differed"):
            self.probe(observe=observe)

    def test_scope_equality_cannot_hide_incorrect_viewport(self):
        # Simulate a misleading crop that the exact semantic fields alone would accept.
        self.device.shot.side_effect = [np.roll(self.first, 18, axis=1), self.last]
        with self.assertRaisesRegex(ValueError, "viewport pixels did not match"):
            self.probe()

    def test_malformed_and_stale_native_evidence_are_refused(self):
        base = [[110, 120, 130, 140, True, False], [160, 170, 180, 190, True, True]]
        tests = (
            (fake_payload(self.first, self.last, base, byte_count=10), "pinned BGRA"),
            (fake_payload(self.first, self.last, base)[:-1], "pinned BGRA"),
            (fake_payload(self.first, self.last, [base[0], base[0]]), "stale or out-of-order"),
            (fake_payload(self.first, self.last, [[100, 120, 130, 140, True, False], base[1]]), "stale or out-of-order"),
            (fake_payload(self.first, self.last, [base[0], [160, 170, 180, 210, True, True]]), "stale or out-of-order"),
            (fake_payload(self.first, self.last, [base[0], [160, 170, 180, 190, 1, True]]), "invalid timestamp"),
        )
        for payload, message in tests:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                decode_window_capture(payload, self.pin, 100, 200, 20)
        with self.assertRaisesRegex(ValueError, "stale or out-of-order"):
            decode_window_capture(fake_payload(self.first, self.last, [base[0], [160, 170, 180, 3_000_000, True, False]]),
                                  self.pin, 100, 4_000_000, 20)

    def test_window_pin_checks_dimensions_and_preserves_input_values(self):
        with self.assertRaisesRegex(ValueError, "fit within the pinned window"):
            WindowViewport(19, 29, PROCESS, 168, 100, 10, 4, 160, 90)
        with self.assertRaisesRegex(ValueError, "absolute executable path"):
            WindowViewport(19, 29, "app.exe", 168, 100, 2, 4, 160, 90)
        self.device.h = 91
        with self.assertRaisesRegex(ValueError, "preserve the Android capture aspect ratio"):
            self.probe()
        self.device.shot.assert_not_called()

    def test_android_aspect_ratio_accepts_exact_pinned_windows_pixel_rounding(self):
        self.device.w, self.device.h = 3840, 2160
        rounded = WindowViewport(19, 29, PROCESS, 1920, 1032, 55, 32, 1778, 1000)
        distorted = WindowViewport(19, 29, PROCESS, 1920, 1032, 55, 32, 1779, 1000)
        raw_capture = Mock(side_effect=ValueError("raw reference reached"))
        for pin, expected in ((rounded, "raw reference reached"), (distorted, "capture aspect ratio")):
            with self.subTest(pin=pin), self.assertRaisesRegex(ValueError, expected):
                qualify_window_capture(self.device, pin, "window_capture.exe", Mock(),
                                       sweeper.Sweeper.sample_summary, raw_capture=raw_capture)
        raw_capture.assert_called_once()

    def test_timeout_or_minimized_window_leaves_raw_capture_in_use(self):
        native = SimpleNamespace(stdout=b"", stderr=b"pinned window is minimized", returncode=1)
        with self.assertRaisesRegex(ValueError, "pinned window is minimized"):
            self.probe(run=Mock(return_value=native))
        self.assertTrue(self.device.raw_supported)
        self.device.shot.side_effect = [self.first]
        with self.assertRaisesRegex(ValueError, "native window capture timed out"):
            self.probe(run=Mock(side_effect=subprocess.TimeoutExpired("window_capture.exe", 12)))
        self.device.checked_input.assert_not_called()

    @unittest.skipUnless(os.getenv("RTW_WINDOW_CAPTURE_FIXTURE"), "saved viewport replay was not supplied")
    def test_saved_world_map_viewport_crops_host_chrome(self):
        raw = cv2.imread(os.environ["RTW_WINDOW_CAPTURE_FIXTURE"])
        self.assertIsNotNone(raw)
        height, width = raw.shape[:2]
        window = cv2.copyMakeBorder(raw, 16, 20, 4, 64, cv2.BORDER_CONSTANT, value=(75, 30, 19))
        viewport = WindowViewport(19, 29, PROCESS, width + 68, height + 36, 4, 16, width, height)
        viewport_pixels = window[viewport.y:viewport.y + viewport.height, viewport.x:viewport.x + viewport.width]
        reader = sweeper.Reader(inference_threads=4)

        def observe(frame):
            return sweeper.capture_map_evidence(reader, frame, reader.screen(frame))

        device = Mock(serial="127.0.0.1:6610", capture_id=(None,), w=width, h=height,
                      raw_supported=True, input_generation=0)
        device.shot.return_value = raw

        def launch(args, **_options):
            base = int(args[-2])
            events = [[base + 3000, base + 3100, base + 3500, base + 3550, True, True],
                      [base + 26000, base + 26200, base + 26600, base + 26700, True, True]]
            return SimpleNamespace(stdout=fake_payload(viewport_pixels, viewport_pixels, events),
                                   stderr=b"", returncode=0)

        result = qualify_window_capture(device, viewport, "window_capture.exe", observe,
                                        sweeper.Sweeper.sample_summary, run=launch, now=self.now)
        self.assertEqual(result["screen"], "map")
        self.assertTrue(result["exact_scope_parity"])
        self.assertEqual(result["background"], "compositor_frames_fresh_viewport_change_unverified")

    @unittest.skipUnless(os.getenv("RTW_WINDOW_CAPTURE_HELPER"), "built native helper was not supplied")
    def test_native_binary_produces_valid_protocol_without_opening_a_capture_session(self):
        start = perf_counter_ns() // 100
        helper = os.environ["RTW_WINDOW_CAPTURE_HELPER"]
        result = subprocess.run([helper, "--self-test"], capture_output=True, timeout=5, check=True)
        pin = WindowViewport(19, 29, PROCESS, 2, 1, 0, 0, 2, 1)
        info, first, last = decode_window_capture(result.stdout, pin, start, perf_counter_ns() // 100, 2)
        self.assertTrue(info["samples"][1][-1])
        self.assertEqual(first.tolist(), [[[7, 17, 27], [38, 48, 58]]])
        self.assertEqual(last.tolist(), [[[9, 19, 29], [39, 49, 59]]])


class WindowProbeCliTests(unittest.TestCase):
    def prepare_runner(self, directory):
        repo = Path(directory, "primary")
        metadata = repo / ".git"
        metadata.mkdir(parents=True)
        (metadata / "HEAD").write_text("ref: refs/heads/scripts\n", encoding="utf-8")
        runner = repo / "mob-sweeper"
        runner.mkdir()
        adb = runner / "HD-Adb.exe"
        adb.touch()
        cfg = {"adb_serial": "127.0.0.1:6610", "adb_server_port": 5037, "capture_mode": "raw",
               "adb_path": str(adb), "package": "com.fixture.rtw", "ocr_threads": 4, "shared_order_ocr": True}
        (runner / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        (runner / "runner.lock").write_bytes(b"\0")
        helper = runner / ".tmp" / "window-capture" / "window_capture.exe"
        helper.parent.mkdir(parents=True)
        helper.touch()
        return runner, cfg

    def arguments(self, runner):
        return ["--window-runner-root", str(runner), "--window-capture-checkpoint",
                "0x13", "29", PROCESS, "168", "100", "2", "4", "160", "90"]

    def test_cli_uses_existing_lock_and_raw_route_and_never_creates_controller(self):
        device = Mock(capture_id=(None,), w=160, h=90, raw_supported=True, input_generation=0)

        def block(connected, pin, helper, observe, summarize, raw_capture, verify_runner):
            self.assertIs(connected, device)
            self.assertEqual(pin.hwnd, 19)
            self.assertEqual(pin.pid, 29)
            self.assertTrue(Path(helper).is_file())
            self.assertTrue(callable(raw_capture))
            verify_runner()
            with self.assertRaisesRegex(RuntimeError, "already owns"):
                with sweeper.runner_lock(runner / "runner.lock", existing=True):
                    self.fail("the canonical lock was available inside the probe")
            raise ValueError("Native window capture blocked: pinned window is minimized")

        with TemporaryDirectory() as directory, patch.object(sweeper, "Device", return_value=device) as connect, \
                patch.object(sweeper, "Reader"), patch.object(sweeper, "Sweeper", wraps=sweeper.Sweeper) as controller, \
                patch("window_capture.qualify_window_capture", side_effect=block) as probe, \
                patch.object(sweeper, "load_config") as generic_config, contextlib.redirect_stdout(io.StringIO()):
            runner, cfg = self.prepare_runner(directory)
            device.configure_mock(serial=cfg["adb_serial"], adb=cfg["adb_path"], package=cfg["package"],
                                  server=["-P", "5037"])
            with patch.object(sweeper, "HERE", str(runner)):
                self.assertEqual(sweeper.main(self.arguments(runner)), 1)
            report = json.loads((runner / ".tmp/window-capture-checkpoint.json").read_text(encoding="utf-8"))
        generic_config.assert_not_called()
        self.assertEqual(connect.call_args.args[0]["adb_path"], cfg["adb_path"])
        self.assertEqual(connect.call_args.args[0]["adb_serial"], cfg["adb_serial"])
        probe.assert_called_once()
        controller.assert_not_called()
        device.tap.assert_not_called()
        device.swipe.assert_not_called()
        self.assertEqual(report["state"], "blocked")
        self.assertEqual(report["runtime_capture"], "raw")
        self.assertEqual((report["pinned_hwnd"], report["pinned_pid"], report["pinned_process_name"]),
                         ("0x13", 29, "BlueStacks.exe"))
        self.assertTrue(report["minimized"])
        self.assertEqual(report["background"], "unverified")

    def test_runner_lock_blocks_probe_before_opening_a_device_or_helper(self):
        with TemporaryDirectory() as directory, patch("window_capture.runner_config_signature") as config_signature, \
                patch.object(sweeper, "Device") as connect, patch.object(sweeper, "window_capture_checkpoint") as invoke, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            runner, _ = self.prepare_runner(directory)
            with patch.object(sweeper, "HERE", str(runner)), sweeper.runner_lock(runner / "runner.lock"):
                self.assertEqual(sweeper.main(self.arguments(runner)), 1)
        config_signature.assert_not_called()
        connect.assert_not_called()
        invoke.assert_not_called()

    def test_linked_worktree_cannot_choose_canonical_or_its_local_lock(self):
        with TemporaryDirectory() as directory:
            canonical, _ = self.prepare_runner(directory)
            linked = Path(directory, "linked", "mob-sweeper")
            linked.mkdir(parents=True)
            (linked.parent / ".git").write_text("gitdir: ../primary/.git/worktrees/linked", encoding="utf-8")
            (linked / "runner.lock").write_bytes(b"\0")
            (linked / "config.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "pinned RTW1 runner checkout"):
                canonical_runner_files(canonical, linked)
            with self.assertRaisesRegex(ValueError, "primary Git checkout"):
                canonical_runner_files(linked, linked)

    def test_missing_lock_is_never_created_and_empty_lock_stays_empty(self):
        with TemporaryDirectory() as directory, patch.object(sweeper, "Device") as connect, \
                contextlib.redirect_stderr(io.StringIO()):
            runner, _ = self.prepare_runner(directory)
            lock = runner / "runner.lock"
            lock.unlink()
            with patch.object(sweeper, "HERE", str(runner)):
                self.assertEqual(sweeper.main(self.arguments(runner)), 1)
                self.assertFalse(lock.exists())
                lock.touch()
                self.assertEqual(sweeper.main(self.arguments(runner)), 1)
                self.assertEqual(lock.stat().st_size, 0)
        connect.assert_not_called()

    def test_configuration_change_under_lock_blocks_the_probe(self):
        def change_config(cfg, arguments, verify_runner):
            (runner / "config.json").write_text("{}", encoding="utf-8")
            verify_runner()

        with TemporaryDirectory() as directory, patch.object(sweeper, "Device") as connect, \
                patch.object(sweeper, "window_capture_checkpoint", side_effect=change_config), \
                contextlib.redirect_stderr(io.StringIO()) as error:
            runner, _ = self.prepare_runner(directory)
            with patch.object(sweeper, "HERE", str(runner)):
                self.assertEqual(sweeper.main(self.arguments(runner)), 1)
        connect.assert_not_called()
        self.assertIn("canonical raw config.json changed", error.getvalue())

    def test_connected_device_mismatch_cannot_reach_native_probe(self):
        with TemporaryDirectory() as directory, patch.object(sweeper, "Reader") as reader, \
                patch.object(sweeper, "Device") as connect, patch("window_capture.qualify_window_capture") as native, \
                contextlib.redirect_stdout(io.StringIO()):
            runner, cfg = self.prepare_runner(directory)
            connect.return_value = Mock(serial=cfg["adb_serial"], adb=cfg["adb_path"], package="com.fixture.other",
                                        server=["-P", "5037"])
            with patch.object(sweeper, "HERE", str(runner)):
                self.assertEqual(sweeper.main(self.arguments(runner)), 1)
            report = json.loads((runner / ".tmp/window-capture-checkpoint.json").read_text(encoding="utf-8"))
        self.assertIn("does not match the canonical raw configuration", report["reason"])
        reader.assert_not_called()
        native.assert_not_called()
