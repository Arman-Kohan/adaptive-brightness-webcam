"""Tests for the Smart Adaptive improvement pass (2026-11).

Covered here:
* the recalibrated ambient -> brightness curve (170.9 -> ~57%),
* persistent settings in app_config (save/load across restarts),
* the CameraSession lifecycle (one open/capture/release per cycle),
* the BrightnessChangeGate anti-flicker rules,
* autonomous adaptive scheduling (internal bounds, stability backoff,
  rapid-change response, brightness-error feedback),
* the Smart worker end to end with a mocked camera session.
"""
import dataclasses
import json

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import adaptive_brightness as engine


class CalibrationTests(unittest.TestCase):
    def test_reference_points_follow_user_comfort_curve(self):
        # Successive on-device data points from the user; the latest:
        # 177.8 must land at ~54% as the effective target.
        self.assertEqual(engine.value_to_brightness(177.8), 54)
        self.assertEqual(engine.value_to_brightness(170.9), 52)

    def test_calibration_table(self):
        expected = {
            0.0: 10,
            20.0: 12,
            40.0: 15,
            60.0: 20,
            80.0: 25,
            100.0: 30,
            120.0: 36,
            139.6: 42,
            150.0: 45,
            170.9: 52,
            177.8: 54,
            200.0: 61,
            240.0: 75,
            255.0: 75,
        }
        for ambient, brightness in expected.items():
            with self.subTest(ambient=ambient):
                self.assertEqual(engine.value_to_brightness(ambient), brightness)

    def test_curve_is_monotonic_across_full_range(self):
        values = [engine.value_to_brightness(float(v)) for v in range(256)]
        self.assertEqual(values, sorted(values))

    def test_curve_has_no_abrupt_jumps(self):
        values = [engine.value_to_brightness(float(v)) for v in range(256)]
        steps = [abs(b - a) for a, b in zip(values, values[1:])]
        self.assertLessEqual(max(steps), 1)

    def test_curve_neighbourhood_of_reference_point_is_smooth(self):
        neighbourhood = [
            engine.value_to_brightness(170.9 + offset)
            for offset in (-10.0, -5.0, -1.0, 0.0, 1.0, 5.0, 10.0)
        ]
        self.assertEqual(neighbourhood, sorted(neighbourhood))
        self.assertLessEqual(neighbourhood[-1] - neighbourhood[0], 6)

    def test_plain_controller_reading_at_reference_point(self):
        measurement = engine.AmbientMeasurement(
            177.8, 177.8, 177.8, 177.8, 0.0, 0.0, 177.8
        )
        self.assertEqual(engine.BrightnessController().update(measurement), 54)

    def test_typical_scene_at_reference_point_stays_comfortable(self):
        measurement = engine.AmbientMeasurement(
            value=170.9, p50=165.0, p75=178.0, p90=200.0,
            scene_spread=35.0, highlight_ratio=0.02, lower_quartile=150.0,
        )
        target = engine.BrightnessController().update(measurement)
        self.assertGreaterEqual(target, 50)
        self.assertLessEqual(target, 54)

    def test_high_contrast_scene_no_longer_reaches_old_67(self):
        measurement = engine.AmbientMeasurement(
            value=170.9, p50=150.0, p75=185.0, p90=215.0,
            scene_spread=65.0, highlight_ratio=0.06, lower_quartile=130.0,
        )
        target = engine.BrightnessController().update(measurement)
        self.assertLessEqual(target, 55)
        self.assertGreaterEqual(target, 50)


class ConfigPersistenceTests(unittest.TestCase):
    def setUp(self):
        import app_config

        self.app_config = app_config
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "nested" / "settings.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_then_load_simulates_restart(self):
        saved = self.app_config.AppSettings(
            camera_index=2,
            sampling_mode=self.app_config.FIXED_INTERVAL_MODE,
            fixed_interval=180.0,
            close_to_tray=False,
        )
        self.assertTrue(self.app_config.save_settings(saved, self.path))
        self.assertNotIn(
            "theme_mode",
            json.loads(self.path.read_text(encoding="utf-8")),
        )
        loaded = self.app_config.load_settings(self.path)
        self.assertEqual(loaded, saved)

    def test_missing_file_yields_defaults(self):
        loaded = self.app_config.load_settings(self.path)
        self.assertEqual(loaded, self.app_config.AppSettings())

    def test_corrupted_file_yields_defaults_and_is_not_rewritten(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{ not json !!", encoding="utf-8")
        loaded = self.app_config.load_settings(self.path)
        self.assertEqual(loaded, self.app_config.AppSettings())
        # Loading must never overwrite anything on disk.
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{ not json !!")

    def test_non_object_json_yields_defaults(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual(
            self.app_config.load_settings(self.path), self.app_config.AppSettings()
        )

    def test_legacy_smart_interval_keys_are_ignored(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "camera_index": 1,
                    "sampling_mode": "Smart Adaptive",
                    "minimum_interval": 3,
                    "maximum_interval": 90,
                }
            ),
            encoding="utf-8",
        )
        loaded = self.app_config.load_settings(self.path)
        self.assertEqual(loaded.camera_index, 1)
        self.assertEqual(loaded.sampling_mode, "Smart Adaptive")
        self.assertFalse(hasattr(loaded, "minimum_interval"))
        self.assertFalse(hasattr(loaded, "maximum_interval"))

    def test_invalid_values_fall_back_per_field(self):
        settings = self.app_config.settings_from_dict(
            {
                "camera_index": -4,
                "sampling_mode": "Banana",
                "fixed_interval": "abc",
                "theme_mode": "Auto",
                "close_to_tray": "yes",
            }
        )
        self.assertEqual(settings, self.app_config.AppSettings())
        self.assertFalse(hasattr(settings, "theme_mode"))

    def test_partially_valid_file_keeps_valid_fields(self):
        settings = self.app_config.settings_from_dict(
            {"camera_index": 3, "fixed_interval": 5}
        )
        self.assertEqual(settings.camera_index, 3)
        # 5s is below the fixed-mode minimum, so it is clamped, and the
        # remaining fields keep their defaults.
        self.assertEqual(settings.fixed_interval, 30.0)
        self.assertEqual(settings.sampling_mode, "Smart Adaptive")

    def test_saved_preferences_are_not_overwritten_by_defaults_on_load(self):
        saved = self.app_config.AppSettings(camera_index=4, fixed_interval=240.0)
        self.app_config.save_settings(saved, self.path)
        first = self.app_config.load_settings(self.path)
        second = self.app_config.load_settings(self.path)
        self.assertEqual(first.camera_index, 4)
        self.assertEqual(second.fixed_interval, 240.0)

    def test_save_is_atomic_and_leaves_no_temp_file(self):
        self.assertTrue(
            self.app_config.save_settings(self.app_config.AppSettings(), self.path)
        )
        self.assertTrue(self.path.exists())
        self.assertFalse(self.path.with_suffix(".tmp").exists())

    def test_default_path_is_in_per_user_app_data(self):
        path = self.app_config.default_config_path()
        self.assertEqual(path.name, "settings.json")
        self.assertEqual(path.parent.name, "Adaptive Brightness Webcam")


class AppAppearanceTests(unittest.TestCase):
    def test_responsive_text_wrap_respects_container_width(self):
        import app

        self.assertEqual(app._responsive_wraplength(300, 520), 288)
        self.assertEqual(app._responsive_wraplength(900, 520), 520)
        self.assertEqual(app._responsive_wraplength(120, 320), 108)

    def test_responsive_wrapped_label_grows_for_multiple_lines(self):
        import app

        class FakeTkLabel:
            def winfo_reqheight(self):
                return 70

        class FakeLabel:
            def __init__(self):
                self.options = {
                    "wraplength": 520,
                    "height": 28,
                    "anchor": "center",
                    "justify": "center",
                }
                self._label = FakeTkLabel()
                self.configure_count = 0

            def bind(self, _sequence, callback, **_kwargs):
                self.configure_callback = callback

            def after_idle(self, callback):
                callback()

            def winfo_width(self):
                return 600

            def _reverse_widget_scaling(self, value):
                return value // 2

            def cget(self, option):
                return self.options[option]

            def configure(self, **kwargs):
                self.configure_count += 1
                self.options.update(kwargs)

        label = FakeLabel()
        app.BrightnessApp._fit_label_wrap(object(), label, 520)

        self.assertEqual(label.options["wraplength"], 288)
        self.assertEqual(label.options["height"], 35)
        self.assertEqual(label.options["anchor"], "w")
        self.assertEqual(label.options["justify"], "left")
        configure_count = label.configure_count
        label.configure_callback(type("Event", (), {"width": 50})())
        self.assertEqual(label.configure_count, configure_count)

    def test_metric_card_wraps_values_above_a_separate_unit_line(self):
        import app

        class FakeTkLabel:
            def winfo_reqheight(self):
                return 70

        class FakeFrame:
            def __init__(self):
                self.children = []

            def pack(self, **kwargs):
                self.pack_options = kwargs

        class FakeLabel:
            def __init__(self, master, **options):
                self.master = master
                self.options = options
                self._label = FakeTkLabel()

            def pack(self, **kwargs):
                self.pack_options = kwargs
                self.master.children.append(self)

            def bind(self, *_args, **_kwargs):
                pass

            def after_idle(self, callback):
                callback()

            def winfo_width(self):
                return 600

            def _reverse_widget_scaling(self, value):
                return value // 2

            def cget(self, option):
                return self.options.get(option, 28)

            def configure(self, **kwargs):
                self.options.update(kwargs)

        class FakeApp:
            def make_frame(self, *_args, **_kwargs):
                return FakeFrame()

            def _fit_label_wrap(self, label, maximum):
                return app.BrightnessApp._fit_label_wrap(self, label, maximum)

        with mock.patch.object(app, "SurfaceLabel", FakeLabel):
            app_instance = FakeApp()
            inner = app.BrightnessApp.metric_card(
                app_instance, object(), "Metric", object(), "units"
            )

        _, value_label, unit_label = inner.children
        self.assertEqual(value_label.options["wraplength"], 288)
        self.assertEqual(value_label.options["height"], 35)
        self.assertEqual(value_label.pack_options["fill"], "x")
        self.assertEqual(unit_label.pack_options["anchor"], "w")

    def test_surface_color_skips_transparent_wrappers(self):
        import app

        class FakeWidget:
            def __init__(self, color, master=None):
                self.color = color
                self.master = master

            def cget(self, name):
                self.asserted_name = name
                return self.color

        page = FakeWidget(app.APP_BG)
        card = FakeWidget(app.CARD_BG, page)
        wrapper = FakeWidget("transparent", card)

        self.assertEqual(app._surface_color_for(wrapper), app.CARD_BG)

    def test_keyboard_activatable_control_binds_enter_and_space(self):
        import app

        class FakeControl:
            def __init__(self):
                self.configured = {}
                self.bindings = {}
                self.activations = 0

            def configure(self, **kwargs):
                self.configured.update(kwargs)

            def bind(self, sequence, callback, add=None):
                self.bindings[sequence] = (callback, add)

            def invoke(self):
                self.activations += 1

        control = FakeControl()
        app.BrightnessApp._make_keyboard_activatable(object(), control)

        self.assertEqual(control.configured, {"takefocus": 1})
        for key in ("<Return>", "<space>"):
            callback, add = control.bindings[key]
            self.assertEqual(add, "+")
            self.assertEqual(callback(None), "break")
        self.assertEqual(control.activations, 2)

    def test_keyboard_shortcuts_do_not_intercept_interval_editing(self):
        import app

        class FakeApp:
            interval_entry = object()

        class Event:
            def __init__(self, widget):
                self.widget = widget

        called = []
        instance = FakeApp()
        self.assertIsNone(
            app.BrightnessApp._dispatch_shortcut(
                instance,
                Event(instance.interval_entry),
                lambda: called.append(True),
            )
        )
        self.assertEqual(called, [])
        self.assertEqual(
            app.BrightnessApp._dispatch_shortcut(
                instance,
                Event(object()),
                lambda: called.append(True),
            ),
            "break",
        )
        self.assertEqual(called, [True])

    def test_quit_does_not_change_saved_close_to_tray_preference(self):
        import app

        class FakeVariable:
            def get(self):
                return True

        class FakeStopEvent:
            def __init__(self):
                self.is_set = False

            def set(self):
                self.is_set = True

        class FakeApp:
            close_to_tray_var = FakeVariable()
            tray_icon = object()
            stop_event = FakeStopEvent()
            worker_generation = 0
            is_running = True
            worker_thread = None

            def _persist_settings(self):
                self.persisted_close_to_tray = self.close_to_tray_var.get()

            def _finish_close(self):
                self.finished = True

            def on_close(self, force=False):
                app.BrightnessApp.on_close(self, force=force)

        instance = FakeApp()
        app.BrightnessApp.quit_app(instance)

        self.assertTrue(instance.persisted_close_to_tray)
        self.assertTrue(instance.close_to_tray_var.get())
        self.assertTrue(instance.stop_event.is_set)
        self.assertTrue(instance.finished)

    def test_icon_uses_the_supplied_high_resolution_asset(self):
        import app

        icon = app.create_app_icon(32)
        self.assertEqual(icon.size, (32, 32))
        self.assertEqual(icon.mode, "RGBA")

    def test_icon_crops_empty_margin_for_taskbar_sizes(self):
        import app

        icon = app.create_app_icon(64)
        visible = icon.getchannel("A").point(
            lambda alpha: 255 if alpha >= 16 else 0
        )
        bounds = visible.getbbox()
        self.assertIsNotNone(bounds)
        left, top, right, bottom = bounds
        self.assertGreaterEqual((right - left) / icon.width, 0.9)
        self.assertGreaterEqual((bottom - top) / icon.height, 0.9)

    def test_taskbar_icon_frames_use_native_resampling_at_all_dpi_sizes(self):
        import app
        from PIL import Image

        master = app._get_icon_master()
        unsharpened = master.resize((32, 32), app.LANCZOS)
        self.assertEqual(app.create_app_icon(32).tobytes(), unsharpened.tobytes())

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "taskbar.ico"
            app.save_app_icon_ico(path)

            with Image.open(path) as icon:
                self.assertEqual(
                    icon.ico.sizes(),
                    {(size, size) for size in app.APP_ICON_SIZES},
                )
                frame = icon.ico.getimage((32, 32)).convert("RGBA")

        self.assertEqual(frame.tobytes(), app.create_app_icon(32).tobytes())

    def test_window_prefers_high_resolution_photo_icons_even_when_ico_loads(self):
        import app

        class FakeWindow:
            def __init__(self):
                self._icon_path = "app.ico"
                self._icon_fallback_images = []
                self.iconbitmap_calls = []
                self.iconphoto_calls = []

            def update_idletasks(self):
                pass

            def iconbitmap(self, *args, **kwargs):
                self.iconbitmap_calls.append((args, kwargs))

            def iconphoto(self, *args):
                self.iconphoto_calls.append(args)

        window = FakeWindow()
        with (
            mock.patch.object(
                app.ImageTk,
                "PhotoImage",
                side_effect=lambda image: image.size,
            ),
            mock.patch.object(app, "create_app_icon", wraps=app.create_app_icon) as create,
        ):
            app.BrightnessApp._apply_window_icon(window)

        self.assertEqual(len(window.iconbitmap_calls), 2)
        self.assertEqual(len(window.iconphoto_calls), 1)
        self.assertEqual(
            window.iconphoto_calls[0],
            (True, *((size, size) for size in app.APP_ICON_SIZES)),
        )
        self.assertEqual(create.call_count, len(app.APP_ICON_SIZES))

    def test_theme_detection_uses_windows_theme_without_user_mode(self):
        import app

        with mock.patch.object(app, "get_windows_theme", return_value="dark"):
            self.assertEqual(app.BrightnessApp.detect_theme(object()), "dark")


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class CameraSessionTests(unittest.TestCase):
    class ValidFrame:
        shape = (2, 2, 3)
        size = 12

    def make_camera(self, opened=True, fail_reads=False):
        outer = self

        class FakeCamera:
            def __init__(self):
                self.read_count = 0
                self.release_count = 0

            def isOpened(self):
                return opened

            def get(self, _prop):
                return 0.0

            def set(self, _prop, _value):
                return True

            def read(self):
                self.read_count += 1
                if fail_reads:
                    return False, None
                return True, outer.ValidFrame()

            def release(self):
                self.release_count += 1

        return FakeCamera()

    def measurement(self, value):
        return engine.AmbientMeasurement(value, 0.0, 0.0, 0.0, 0.0, 0.0)

    def test_session_opens_camera_once_for_many_samples(self):
        camera = self.make_camera()
        values = iter([100.0] * 15)
        with mock.patch.object(
            engine.cv2, "VideoCapture", return_value=camera
        ) as capture, mock.patch.object(
            engine, "ambient_measurement",
            side_effect=lambda _f: self.measurement(next(values)),
        ), mock.patch.object(engine.time, "sleep"):
            session = engine.CameraSession(0)
            results = [session.sample() for _ in range(3)]
            self.assertEqual(results, [100.0, 100.0, 100.0])
            self.assertEqual(capture.call_count, 1)
            self.assertEqual(session.open_count, 1)
            # Warm-up happens only on the single open.
            self.assertEqual(
                camera.read_count,
                engine.CameraSession.WARMUP_FRAMES + 5 * 3,
            )
            self.assertEqual(camera.release_count, 0)
            session.close()
            self.assertEqual(camera.release_count, 1)

    def test_close_is_idempotent(self):
        camera = self.make_camera()
        values = iter([100.0] * 5)
        with mock.patch.object(
            engine.cv2, "VideoCapture", return_value=camera
        ), mock.patch.object(
            engine, "ambient_measurement",
            side_effect=lambda _f: self.measurement(next(values)),
        ), mock.patch.object(engine.time, "sleep"):
            session = engine.CameraSession(0)
            session.sample()
            session.close()
            session.close()
        self.assertEqual(camera.release_count, 1)
        self.assertFalse(session.is_open)

    def test_failed_open_is_rate_limited_by_cooldown(self):
        clock = FakeClock()
        camera = self.make_camera(opened=False)
        with mock.patch.object(
            engine.cv2, "VideoCapture", return_value=camera
        ) as capture, mock.patch.object(engine.time, "sleep"):
            session = engine.CameraSession(0, clock=clock, reopen_cooldown=10.0)
            self.assertIsNone(session.sample())
            self.assertIsNone(session.sample())
            self.assertEqual(capture.call_count, 1)
            clock.now += 11.0
            self.assertIsNone(session.sample())
            self.assertEqual(capture.call_count, 2)

    def test_dead_device_invalidates_session_and_recovers_after_cooldown(self):
        clock = FakeClock()
        state = {"failing": False}
        cameras = []

        outer = self

        class FlakyCamera:
            def __init__(self):
                self.read_count = 0
                self.release_count = 0
                cameras.append(self)

            def isOpened(self):
                return True

            def get(self, _prop):
                return 0.0

            def set(self, _prop, _value):
                return True

            def read(self):
                self.read_count += 1
                if state["failing"]:
                    return False, None
                return True, outer.ValidFrame()

            def release(self):
                self.release_count += 1

        values = iter([100.0] * 20)
        with mock.patch.object(
            engine.cv2, "VideoCapture", side_effect=lambda *_a, **_k: FlakyCamera()
        ) as capture, mock.patch.object(
            engine, "ambient_measurement",
            side_effect=lambda _f: self.measurement(next(values)),
        ), mock.patch.object(engine.time, "sleep"):
            session = engine.CameraSession(0, clock=clock, reopen_cooldown=10.0)
            self.assertEqual(session.sample(), 100.0)
            state["failing"] = True
            self.assertIsNone(session.sample())
            self.assertFalse(session.is_open)
            self.assertEqual(cameras[0].release_count, 1)
            # Cooldown prevents an immediate reopen storm.
            self.assertIsNone(session.sample())
            self.assertEqual(capture.call_count, 1)
            state["failing"] = False
            clock.now += 11.0
            self.assertEqual(session.sample(), 100.0)
            self.assertEqual(capture.call_count, 2)
            session.close()

    def test_dark_scene_is_not_a_device_failure(self):
        camera = self.make_camera()
        with mock.patch.object(
            engine.cv2, "VideoCapture", return_value=camera
        ), mock.patch.object(
            engine, "ambient_measurement",
            side_effect=lambda _f: self.measurement(0.5),
        ), mock.patch.object(engine.time, "sleep"):
            session = engine.CameraSession(0)
            self.assertIsNone(session.sample())
            self.assertTrue(session.is_open)
            session.close()


class BrightnessGateTests(unittest.TestCase):
    def make_gate(self):
        return engine.BrightnessChangeGate()

    def establish(self, gate, target=50):
        applied = None
        for index in range(6):
            result = gate.observe(target, applied, now=float(index * 30))
            if result is not None:
                applied = result
        return applied

    def test_startup_stabilization_blocks_early_changes(self):
        gate = self.make_gate()
        results = [gate.observe(50, None, now=float(i * 10)) for i in range(3)]
        self.assertEqual(results, [None, None, None])
        self.assertEqual(gate.observe(50, None, now=40.0), 50)

    def test_insignificant_fluctuations_never_apply(self):
        gate = self.make_gate()
        applied = self.establish(gate)
        self.assertEqual(applied, 50)
        for index, jitter in enumerate((51, 49, 52, 48, 50, 53, 47)):
            self.assertIsNone(
                gate.observe(jitter, applied, now=300.0 + index * 30)
            )

    def test_moderate_change_needs_confirmation(self):
        gate = self.make_gate()
        applied = self.establish(gate)
        self.assertIsNone(gate.observe(58, applied, now=300.0))
        self.assertEqual(gate.observe(58, applied, now=330.0), 58)

    def test_inconsistent_proposals_reset_confirmation(self):
        gate = self.make_gate()
        applied = self.establish(gate)
        self.assertIsNone(gate.observe(58, applied, now=300.0))
        self.assertIsNone(gate.observe(42, applied, now=330.0))
        self.assertIsNone(gate.observe(58, applied, now=360.0))
        self.assertEqual(gate.observe(58, applied, now=390.0), 58)

    def test_large_change_applies_immediately_but_step_is_limited(self):
        gate = self.make_gate()
        applied = self.establish(gate)
        # +40 requested: applied in one gated step of at most max_step.
        self.assertEqual(gate.observe(90, applied, now=300.0), 70)

    def test_rate_limit_blocks_rapid_successive_moderate_changes(self):
        gate = self.make_gate()
        applied = self.establish(gate)
        self.assertEqual(gate.observe(90, applied, now=300.0), 70)
        applied = 70
        self.assertIsNone(gate.observe(78, applied, now=305.0))
        self.assertIsNone(gate.observe(78, applied, now=310.0))
        # After the rate-limit window, confirmation applies the change.
        self.assertIsNone(gate.observe(78, applied, now=330.0))
        self.assertEqual(gate.observe(78, applied, now=360.0), 78)

    def test_none_proposal_is_ignored(self):
        gate = self.make_gate()
        self.assertIsNone(gate.observe(None, None, now=0.0))
        self.assertEqual(gate.observations, 0)


class AdaptiveSchedulingV2Tests(unittest.TestCase):
    def test_interval_bounds_are_not_user_configurable(self):
        fields = {field.name for field in dataclasses.fields(engine.AdaptiveSamplingConfig)}
        self.assertNotIn("minimum_interval", fields)
        self.assertNotIn("maximum_interval", fields)
        self.assertNotIn("initial_interval", fields)
        with self.assertRaises(TypeError):
            engine.AdaptiveSamplingConfig(minimum_interval=3.0)  # type: ignore[call-arg]

    def test_stable_environment_efficiency_over_simulated_hour(self):
        controller = engine.AdaptiveSamplingController()
        timestamp = 0.0
        samples = 0
        while timestamp < 3600.0:
            decision = controller.update(100.0, timestamp=timestamp)
            timestamp += decision.interval
            samples += 1
        # A fixed 5-second schedule would take 720 samples; autonomous
        # backoff needs only a few dozen while remaining responsive.
        self.assertLess(samples, 60)
        self.assertEqual(controller.current_interval, engine.SMART_MAX_INTERVAL)

    def test_single_noisy_sample_does_not_collapse_grown_interval(self):
        controller = engine.AdaptiveSamplingController()
        timestamp = 0.0
        while controller.current_interval < engine.SMART_MAX_INTERVAL:
            decision = controller.update(100.0, timestamp=timestamp)
            timestamp += decision.interval
        timestamp += controller.current_interval
        decision = controller.update(106.0, timestamp=timestamp)
        self.assertGreater(decision.interval, engine.SMART_MIN_INTERVAL)
        self.assertEqual(decision.state, "highly stable")

    def test_recovery_after_change_grows_interval_again(self):
        controller = engine.AdaptiveSamplingController()
        timestamp = 0.0
        for _ in range(6):
            decision = controller.update(100.0, timestamp=timestamp)
            timestamp += decision.interval
        decision = controller.update(220.0, timestamp=timestamp)
        self.assertEqual(decision.interval, engine.SMART_MIN_INTERVAL)
        intervals = []
        for _ in range(25):
            timestamp += controller.current_interval
            decision = controller.update(220.0, timestamp=timestamp)
            intervals.append(decision.interval)
        self.assertEqual(intervals[:3], [engine.SMART_MIN_INTERVAL] * 3)
        self.assertEqual(intervals, sorted(intervals))
        self.assertEqual(intervals[-1], engine.SMART_MAX_INTERVAL)

    def test_large_brightness_error_shortens_interval(self):
        controller = engine.AdaptiveSamplingController()
        timestamp = 0.0
        while controller.current_interval < engine.SMART_MAX_INTERVAL:
            decision = controller.update(100.0, timestamp=timestamp)
            timestamp += decision.interval
        timestamp += controller.current_interval
        decision = controller.update(
            101.0, timestamp=timestamp, brightness_error=15.0
        )
        self.assertLess(decision.interval, engine.SMART_MAX_INTERVAL)
        self.assertEqual(decision.state, "moderately changing")

    def test_small_brightness_error_does_not_block_stability(self):
        controller = engine.AdaptiveSamplingController()
        decision = None
        for index in range(16):
            decision = controller.update(
                100.0, timestamp=float(index * 10), brightness_error=2.0
            )
        self.assertGreater(decision.interval, engine.SMART_INITIAL_INTERVAL)


class SmartWorkerIntegrationTests(unittest.TestCase):
    @staticmethod
    def make_owner():
        import app

        owner = type("SmartWorkerOwner", (), {})()
        owner.stop_event = threading.Event()
        owner.worker_generation = 1
        owner.worker_thread = threading.current_thread()
        owner.camera_lock = threading.Lock()
        owner.brightness_lock = threading.Lock()
        owner.events = mock.Mock()
        owner.power_aware_interval = lambda _interval: 0
        owner.worker = app.BrightnessApp.worker.__get__(owner, type(owner))
        return owner

    def test_smart_worker_stabilizes_then_applies_without_persistent_camera(self):
        import app

        owner = self.make_owner()
        # Ambient sequence: stable 100 (target 30), tiny jitter, then a
        # jump to 220. The gate must ignore the first three proposals,
        # apply 30 once, ignore jitter, and ramp on the jump. Capture is
        # intermittent: sample_camera runs once per cycle and no
        # persistent CameraSession is ever created by the worker.
        ambient_values = iter([100.0, 100.0, 100.0, 100.0, 101.0, 99.0, 220.0])

        def sample(_camera, **_kwargs):
            try:
                return next(ambient_values)
            except StopIteration:
                owner.stop_event.set()
                return 220.0

        adaptive = mock.Mock()
        adaptive.current_interval = 0.0
        adaptive.update.return_value = engine.AdaptiveSamplingDecision(
            interval=0.0, state="relatively stable", trend=0.0,
            stability_score=1.0, filtered_value=100.0,
        )

        with mock.patch.object(
            app.engine, "sample_camera", side_effect=sample
        ) as sample_camera, mock.patch.object(
            app.engine, "CameraSession"
        ) as session_class, mock.patch.object(
            app.engine, "AdaptiveSamplingController", return_value=adaptive
        ), mock.patch.object(
            app.engine, "apply_brightness",
            return_value=engine.BrightnessApplicationResult(
                30, "verified", 30, 1, "wmi"
            ),
        ) as apply_brightness, mock.patch.object(
            app.engine, "ramp_brightness", return_value=True
        ) as ramp:
            owner.worker(
                0, 120.0, 1, owner.stop_event,
                app.SMART_ADAPTIVE_MODE, engine.AdaptiveSamplingConfig(),
            )

        session_class.assert_not_called()
        self.assertGreaterEqual(sample_camera.call_count, 7)
        apply_brightness.assert_called_once_with(30)
        ramp.assert_called_once()
        self.assertEqual(ramp.call_args.args[:2], (30, 50))

    def test_smart_worker_camera_failure_keeps_loop_alive_until_stop(self):
        import app

        owner = self.make_owner()
        calls = {"count": 0}

        def failing_sample(_camera, **_kwargs):
            calls["count"] += 1
            if calls["count"] >= 3:
                owner.stop_event.set()
            return None

        adaptive = mock.Mock()
        adaptive.current_interval = 0.0

        with mock.patch.object(
            app.engine, "sample_camera", side_effect=failing_sample
        ), mock.patch.object(
            app.engine, "AdaptiveSamplingController", return_value=adaptive
        ), mock.patch.object(
            app.engine, "apply_brightness"
        ) as apply_brightness, mock.patch.object(
            app.engine, "ramp_brightness"
        ) as ramp:
            owner.worker(
                0, 120.0, 1, owner.stop_event,
                app.SMART_ADAPTIVE_MODE, engine.AdaptiveSamplingConfig(),
            )

        self.assertEqual(calls["count"], 3)
        apply_brightness.assert_not_called()
        ramp.assert_not_called()


class IntermittentCaptureTests(unittest.TestCase):
    """Each measurement cycle: exactly one open, warm-up, capture, release."""

    class ValidFrame:
        shape = (2, 2, 3)
        size = 12

    def make_factory(self, fail_after=None):
        created = []
        outer = self

        class FakeCamera:
            def __init__(self):
                self.read_count = 0
                self.release_count = 0
                created.append(self)

            def isOpened(self):
                return True

            def get(self, _prop):
                return 0.0

            def set(self, _prop, _value):
                return True

            def read(self):
                self.read_count += 1
                if fail_after is not None and self.read_count > fail_after:
                    return False, None
                return True, outer.ValidFrame()

            def release(self):
                self.release_count += 1

        return created, FakeCamera

    def test_each_cycle_opens_and_releases_exactly_once(self):
        created, factory = self.make_factory()
        values = iter([100.0] * 10)
        with mock.patch.object(
            engine.cv2, "VideoCapture", side_effect=lambda *_a, **_k: factory()
        ) as capture, mock.patch.object(
            engine, "ambient_measurement",
            side_effect=lambda _f: engine.AmbientMeasurement(
                next(values), 0.0, 0.0, 0.0, 0.0, 0.0
            ),
        ), mock.patch.object(engine.time, "sleep"):
            first = engine.sample_camera(0)
            # Between cycles no camera object is alive: the first one
            # was already released before the second cycle begins.
            self.assertEqual(created[0].release_count, 1)
            second = engine.sample_camera(0)

        self.assertEqual((first, second), (100.0, 100.0))
        self.assertEqual(capture.call_count, 2)
        self.assertEqual(len(created), 2)
        for camera in created:
            self.assertEqual(camera.release_count, 1)
            self.assertEqual(
                camera.read_count,
                engine.CameraSession.WARMUP_FRAMES + engine.MEASUREMENT_SAMPLE_COUNT,
            )

    def test_warmup_frames_are_discarded_not_measured(self):
        # Frames carry their exposure level: 220 during warm-up reads
        # (unstable exposure), 100 afterwards. Only the five
        # post-warm-up frames may influence the measurement.
        outer = self

        class TaggedCamera:
            def __init__(self):
                self.read_count = 0
                self.release_count = 0

            def isOpened(self):
                return True

            def get(self, _prop):
                return 0.0

            def set(self, _prop, _value):
                return True

            def read(self):
                self.read_count += 1
                frame = outer.ValidFrame()
                frame.level = (
                    220.0
                    if self.read_count <= engine.CameraSession.WARMUP_FRAMES
                    else 100.0
                )
                return True, frame

            def release(self):
                self.release_count += 1

        with mock.patch.object(
            engine.cv2, "VideoCapture", side_effect=lambda *_a, **_k: TaggedCamera()
        ), mock.patch.object(
            engine, "ambient_measurement",
            side_effect=lambda f: engine.AmbientMeasurement(
                f.level, 0.0, 0.0, 0.0, 0.0, 0.0
            ),
        ) as measure, mock.patch.object(engine.time, "sleep"):
            result = engine.sample_camera(0)
        self.assertEqual(result, 100.0)
        self.assertEqual(measure.call_count, engine.MEASUREMENT_SAMPLE_COUNT)

    def test_mid_cycle_failure_still_releases_camera(self):
        created, factory = self.make_factory(
            fail_after=engine.CameraSession.WARMUP_FRAMES
        )
        with mock.patch.object(
            engine.cv2, "VideoCapture", side_effect=lambda *_a, **_k: factory()
        ), mock.patch.object(
            engine, "ambient_measurement",
            side_effect=lambda _f: engine.AmbientMeasurement(
                100.0, 0.0, 0.0, 0.0, 0.0, 0.0
            ),
        ), mock.patch.object(engine.time, "sleep"):
            result = engine.sample_camera(0)
        self.assertIsNone(result)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].release_count, 1)

    def test_scheduling_with_intermittent_capture_limits_activations(self):
        # Drive sample cycles from the adaptive scheduler over a
        # simulated stable hour: activations must stay sparse, and the
        # camera must be closed again after every single one.
        created, factory = self.make_factory()
        values = iter([100.0] * 500)
        controller = engine.AdaptiveSamplingController()
        timestamp = 0.0
        activations = 0
        with mock.patch.object(
            engine.cv2, "VideoCapture", side_effect=lambda *_a, **_k: factory()
        ), mock.patch.object(
            engine, "ambient_measurement",
            side_effect=lambda _f: engine.AmbientMeasurement(
                next(values), 0.0, 0.0, 0.0, 0.0, 0.0
            ),
        ), mock.patch.object(engine.time, "sleep"):
            while timestamp < 3600.0:
                value = engine.sample_camera(0)
                self.assertEqual(value, 100.0)
                activations += 1
                decision = controller.update(value, timestamp=timestamp)
                timestamp += decision.interval
        self.assertLess(activations, 60)
        self.assertEqual(len(created), activations)
        self.assertTrue(all(c.release_count == 1 for c in created))


class PipelineCalibrationTests(unittest.TestCase):
    """Regression tests for the FULL effective-brightness pipeline.

    The v1.1.0 bug: the isolated curve mapped 173 -> 58%, but a real
    bright-room scene reached 71-72% because _effective_ambient added
    up to +54 of scene boost, and its bright-scene gating preserved
    the full boost exactly when the scene was already bright. These
    tests exercise controller.update() (boost, dim logic, cap,
    filtering, hysteresis) rather than value_to_brightness() alone.
    """

    BRIGHT_SCENES_AT_173 = [
        engine.AmbientMeasurement(173.0, 173.0, 173.0, 173.0, 0.0, 0.0, 173.0),
        engine.AmbientMeasurement(173.0, 140.0, 190.0, 230.0, 90.0, 0.08, 110.0),
        engine.AmbientMeasurement(173.0, 150.0, 185.0, 215.0, 65.0, 0.06, 130.0),
        engine.AmbientMeasurement(173.0, 135.0, 195.0, 240.0, 105.0, 0.12, 100.0),
        engine.AmbientMeasurement(173.0, 160.0, 180.0, 195.0, 35.0, 0.02, 145.0),
    ]

    def test_user_scenario_bright_room_at_173(self):
        # The scene measured on the user's laptop (bright room, window
        # highlights) produced 71% before the fix.
        scene = self.BRIGHT_SCENES_AT_173[1]
        target = engine.BrightnessController().update(scene)
        self.assertGreaterEqual(target, 50)
        self.assertLessEqual(target, 55)

    def test_all_scene_shapes_at_173_stay_in_comfort_band(self):
        for scene in self.BRIGHT_SCENES_AT_173:
            with self.subTest(scene=scene):
                target = engine.BrightnessController().update(scene)
                self.assertGreaterEqual(target, 50)
                self.assertLessEqual(target, 55)

    def test_pipeline_never_exceeds_curve_plus_allowance(self):
        scene_shapes = [
            lambda v: engine.AmbientMeasurement(v, v, v, v, 0.0, 0.0, v),
            lambda v: engine.AmbientMeasurement(
                v, v * 0.8, v * 1.1, min(255.0, v * 1.35),
                min(255.0, v * 1.35) - v * 0.8, 0.09, v * 0.62,
            ),
            lambda v: engine.AmbientMeasurement(
                v, v * 0.72, v * 1.05, min(255.0, v * 1.4),
                min(255.0, v * 1.4) - v * 0.72, 0.03, v * 0.55,
            ),
        ]
        for value in (30.0, 60.0, 90.0, 120.0, 145.0, 160.0, 173.0, 190.0, 210.0, 235.0):
            for make in scene_shapes:
                with self.subTest(value=value):
                    target = engine.BrightnessController().update(make(value))
                    ceiling = engine.value_to_brightness(
                        value
                    ) + engine.scene_boost_allowance(value)
                    self.assertLessEqual(target, ceiling + 1)

    def test_exposure_compensation_cannot_bypass_the_cap(self):
        calibration = engine.ExposureCalibration()
        calibration.adjust(86.5, engine.CameraProperties(exposure=-6.0))
        adjusted = calibration.adjust(86.5, engine.CameraProperties(exposure=-7.0))
        self.assertEqual(adjusted, 173.0)
        scene = engine.AmbientMeasurement(
            adjusted, 140.0, 190.0, 230.0, 90.0, 0.08, 110.0
        )
        target = engine.BrightnessController().update(scene)
        self.assertLessEqual(target, 55)

    def test_dark_and_midrange_levels_are_preserved(self):
        # Plain scalar readings (no scene context) follow the bare
        # calibrated curve exactly; the cap must not distort them.
        self.assertEqual(engine.BrightnessController().update(40.0), 15)
        self.assertEqual(engine.BrightnessController().update(100.0), 30)
        self.assertEqual(engine.BrightnessController().update(240.0), 75)

    def test_boost_allowance_tapers_to_zero_in_bright_range(self):
        self.assertEqual(
            engine.scene_boost_allowance(100.0),
            engine.DEFAULT_BRIGHTNESS_CONFIG.boost_cap_points,
        )
        self.assertEqual(engine.scene_boost_allowance(220.0), 0.0)
        self.assertEqual(engine.scene_boost_allowance(173.0), 0.0)
        mid = engine.scene_boost_allowance(160.0)
        self.assertGreater(mid, 0.0)
        self.assertLess(mid, engine.DEFAULT_BRIGHTNESS_CONFIG.boost_cap_points)


class BrightnessApplicationTests(unittest.TestCase):
    """The v1.2.0 application layer: verified, serialized, retried."""

    def make_applier(self, set_and_read, **kwargs):
        kwargs.setdefault("sleeper", lambda _seconds: None)
        return engine.BrightnessApplier(set_and_read=set_and_read, **kwargs)

    def test_verified_success_records_all_states(self):
        applier = self.make_applier(lambda percent: percent)
        result = applier.apply(55)
        self.assertEqual(result.status, "verified")
        self.assertTrue(result.ok)
        self.assertEqual(result.readback, 55)
        self.assertEqual(applier.last_requested, 55)
        self.assertEqual(applier.last_applied, 55)
        self.assertEqual(applier.last_verified, 55)
        self.assertIsNone(applier.last_error)

    def test_unverified_success_is_not_reported_as_verified(self):
        applier = self.make_applier(lambda percent: None)
        result = applier.apply(55)
        self.assertEqual(result.status, "applied_unverified")
        self.assertTrue(result.ok)
        self.assertEqual(applier.last_applied, 55)
        self.assertIsNone(applier.last_verified)

    def test_transient_failure_is_retried_with_backoff(self):
        attempts = {"count": 0}
        sleeps = []

        def flaky(percent):
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise engine.BrightnessApiError("transient WMI error")
            return percent

        applier = engine.BrightnessApplier(
            set_and_read=flaky, sleeper=sleeps.append
        )
        result = applier.apply(60)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.attempts, 3)
        self.assertEqual(sleeps, [0.3, 0.6])

    def test_permanent_failure_reports_failed_and_keeps_state(self):
        def broken(percent):
            raise engine.BrightnessApiError("WMI exploded")

        applier = self.make_applier(broken)
        result = applier.apply(60)
        self.assertEqual(result.status, "failed")
        self.assertFalse(result.ok)
        self.assertEqual(result.attempts, 3)
        self.assertIsNone(applier.last_applied)
        self.assertIsNone(applier.last_verified)
        self.assertIn("exploded", applier.last_error)

    def test_readback_mismatch_is_retried_then_fails(self):
        applier = self.make_applier(lambda percent: 30)
        result = applier.apply(60)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.attempts, 3)
        # The readback is still recorded as the known actual value.
        self.assertEqual(applier.last_verified, 30)

    def test_delayed_update_eventually_verifies(self):
        readings = iter([40, 40, 55])
        applier = self.make_applier(lambda percent: next(readings))
        result = applier.apply(55)
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.attempts, 3)

    def test_unavailable_wmi_falls_back_to_powercfg_unverified(self):
        def unavailable(percent):
            raise engine.BrightnessUnavailableError("no WMI classes")

        fallback_calls = []
        applier = engine.BrightnessApplier(
            set_and_read=unavailable,
            fallback_set=lambda percent: fallback_calls.append(percent),
            sleeper=lambda _s: None,
        )
        result = applier.apply(48)
        self.assertEqual(result.status, "applied_unverified")
        self.assertEqual(result.method, "powercfg")
        self.assertEqual(fallback_calls, [48])
        self.assertIsNone(applier.last_verified)

    def test_already_set_skips_api_only_when_verified(self):
        calls = []
        applier = self.make_applier(
            lambda percent: calls.append(percent) or percent
        )
        applier.apply(55)
        second = applier.apply(55)
        self.assertEqual(second.status, "already_set")
        self.assertEqual(second.attempts, 0)
        self.assertEqual(calls, [55])

    def test_unverified_value_is_never_skipped(self):
        calls = []
        applier = self.make_applier(
            lambda percent: calls.append(percent) or None
        )
        applier.apply(55)
        applier.apply(55)
        self.assertEqual(calls, [55, 55])

    def test_stale_request_is_superseded_without_api_call(self):
        calls = []
        applier = self.make_applier(
            lambda percent: calls.append(percent) or percent
        )
        stale = applier.note_request(40)
        applier.note_request(70)
        result = applier.apply(40, generation=stale)
        self.assertEqual(result.status, "superseded")
        self.assertFalse(result.ok)
        self.assertEqual(calls, [])

    def test_concurrent_requests_are_serialized(self):
        order = []
        barrier = threading.Barrier(2)

        def slow_set(percent):
            order.append(("start", percent))
            threading.Event().wait(0.05)
            order.append(("end", percent))
            return percent

        applier = self.make_applier(slow_set)
        results = {}

        def apply_in_thread(name, value):
            barrier.wait()
            results[name] = applier.apply(value)

        threads = [
            threading.Thread(target=apply_in_thread, args=("a", 40)),
            threading.Thread(target=apply_in_thread, args=("b", 70)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertTrue(all(r.ok for r in results.values()))
        # No interleaving: each start is immediately followed by its end.
        kinds = [kind for kind, _value in order]
        self.assertEqual(kinds, ["start", "end", "start", "end"])
        self.assertIn(applier.last_verified, (40, 70))

    def test_set_brightness_wrapper_raises_on_failure(self):
        original = engine._default_applier
        engine._default_applier = self.make_applier(
            lambda percent: (_ for _ in ()).throw(
                engine.BrightnessApiError("nope")
            )
        )
        try:
            with self.assertRaises(RuntimeError):
                engine.set_brightness(50)
        finally:
            engine._default_applier = original

    def test_structured_logging_contains_required_fields(self):
        applier = self.make_applier(lambda percent: percent)
        with self.assertLogs("adaptive_brightness.application", level="INFO") as logs:
            applier.apply(55)
        line = logs.output[-1]
        for field in ("target=55", "previous=None", "method=wmi",
                      "attempt=1", "readback=55", "result=verified"):
            self.assertIn(field, line)


class BrightnessDiagnosticTests(unittest.TestCase):
    """The on-hardware diagnostic's decision logic, with fake hardware."""

    def load_diagnostic(self):
        import brightness_diagnostic

        return brightness_diagnostic

    def test_verified_hardware_passes_and_restores(self):
        diagnostic = self.load_diagnostic()
        state = {"brightness": 50}

        def fake_apply(percent):
            state["brightness"] = percent
            return engine.BrightnessApplicationResult(
                percent, "verified", percent, 1, "wmi"
            )

        lines = []
        code = diagnostic.run_diagnostic(
            applier_apply=fake_apply,
            read_current=lambda: state["brightness"],
            out=lines.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(state["brightness"], 50)
        self.assertTrue(any("PASS" in line for line in lines))

    def test_unreadable_panel_returns_code_2(self):
        diagnostic = self.load_diagnostic()
        code = diagnostic.run_diagnostic(
            applier_apply=lambda percent: None,
            read_current=lambda: None,
            out=lambda _line: None,
        )
        self.assertEqual(code, 2)

    def test_unverified_step_fails_but_still_restores(self):
        diagnostic = self.load_diagnostic()
        state = {"brightness": 50}
        applied = []

        def lying_apply(percent):
            applied.append(percent)
            return engine.BrightnessApplicationResult(
                percent, "applied_unverified", None, 1, "wmi"
            )

        code = diagnostic.run_diagnostic(
            applier_apply=lying_apply,
            read_current=lambda: state["brightness"],
            out=lambda _line: None,
        )
        self.assertEqual(code, 1)
        self.assertEqual(applied[-1], 50)


if __name__ == "__main__":
    unittest.main()
