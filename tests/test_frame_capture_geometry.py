"""test_frame_capture_geometry.py -- US-119 fps drift warning in geometry probe.

Verifies PersistentRTSPReader._subscribe_geometry() logs a FAIL-only WARNING
when the probed main-stream fps differs from 2.0 by more than 0.5, and stays
silent at 2.0. No behavior change: geometry is still written either way.

All IP addresses use RFC 5737 documentation ranges (192.0.2.0/24).
"""

from __future__ import annotations

import importlib
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import cv2


class TestSubscribeGeometryFpsWarning(unittest.TestCase):
    """Tests for the US-119 fps drift warning in _subscribe_geometry()."""

    def _make_cc_module(self, env_content: str):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write(env_content)
            f.flush()
            env_path = f.name

        old = os.environ.get("FARM_CAMERA_CREDS_FILE")
        os.environ["FARM_CAMERA_CREDS_FILE"] = env_path
        import infra.camera_creds as _cc

        importlib.reload(_cc)
        return _cc, env_path, old

    def _restore_cc(self, _cc, old):
        os.environ.pop("FARM_CAMERA_CREDS_FILE", None)
        if old is not None:
            os.environ["FARM_CAMERA_CREDS_FILE"] = old
        importlib.reload(_cc)

    def _get_cap_prop(self, w: int, h: int, fps: float):
        def side_effect(prop):
            return {
                cv2.CAP_PROP_FRAME_WIDTH: w,
                cv2.CAP_PROP_FRAME_HEIGHT: h,
                cv2.CAP_PROP_FPS: fps,
            }.get(prop, 0.0)

        return side_effect

    def setUp(self):
        if "av" not in __import__("sys").modules:
            _av_stub = MagicMock()
            _av_stub.__version__ = "15.1.0"
            _av_stub.container = MagicMock()
            _av_stub.container.InputContainer = MagicMock
            __import__("sys").modules["av"] = _av_stub

    def test_subscribe_geometry_logs_fps_warning(self):
        """Probed 15.0 fps != expected 2.0 -> WARNING naming camera, probed
        fps and expected 2.0; geometry still written (no behavior change)."""
        env_content = (
            "FRONT_IP=192.0.2.1\nFRONT_RTSP_URL=rtsp://admin:pass@192.0.2.1:554/\n"
        )
        _cc, env_path, old = self._make_cc_module(env_content)
        try:
            mock_cap = MagicMock()
            mock_cap.isOpened.return_value = True
            mock_cap.get.side_effect = self._get_cap_prop(2304, 1296, 15.0)

            from infra.frame_capture import PersistentRTSPReader, log as fc_log

            reader = PersistentRTSPReader(
                "rtsp://admin:pass@192.0.2.1:554/", camera_id="FRONT"
            )
            reader._camera_id = "FRONT"

            with patch("cv2.VideoCapture", return_value=mock_cap), \
                    self.assertLogs(fc_log, level="WARNING") as cm:
                reader._subscribe_geometry()

            msgs = [r.getMessage() for r in cm.records]
            self.assertTrue(
                any("FRONT" in m and "15.0" in m and "expected 2.0" in m
                    for m in msgs),
                f"Expected fps drift warning, got: {msgs}",
            )
            geo = _cc.get_frame_geometry("FRONT")
            self.assertEqual(geo["fps"], 15.0)
        finally:
            self._restore_cc(_cc, old)
            os.unlink(env_path)

    def test_subscribe_geometry_no_fps_warning_at_2(self):
        """Probed 2.0 fps matches expected -> INFO only, no WARNING."""
        env_content = (
            "FRONT_IP=192.0.2.1\nFRONT_RTSP_URL=rtsp://admin:pass@192.0.2.1:554/\n"
        )
        _cc, env_path, old = self._make_cc_module(env_content)
        try:
            mock_cap = MagicMock()
            mock_cap.isOpened.return_value = True
            mock_cap.get.side_effect = self._get_cap_prop(2304, 1296, 2.0)

            from infra.frame_capture import PersistentRTSPReader, log as fc_log

            reader = PersistentRTSPReader(
                "rtsp://admin:pass@192.0.2.1:554/", camera_id="FRONT"
            )
            reader._camera_id = "FRONT"

            with patch("cv2.VideoCapture", return_value=mock_cap), \
                    self.assertLogs(fc_log, level="INFO") as cm:
                reader._subscribe_geometry()

            warnings = [r.getMessage() for r in cm.records
                        if r.levelname == "WARNING"]
            self.assertEqual(warnings, [])
        finally:
            self._restore_cc(_cc, old)
            os.unlink(env_path)


class TestCaptureWorkerPngSaveCost(unittest.TestCase):
    """US-120: capture worker saves PNGs at a fast compress level, same
    paths/order/frames, pixels unchanged, elapsed ms logged."""

    def _make_reader(self, ring_colors):
        from PIL import Image

        from infra.frame_capture import PersistentRTSPReader

        reader = PersistentRTSPReader(
            "rtsp://192.0.2.1/stream", camera_id="TEST_CAM", ring_size=200,
        )
        reader._ring.clear()
        for color in ring_colors:
            reader._ring.append(Image.new("RGB", (16, 16), color=color))
        return reader

    def test_save_one_uses_fast_png_compress_level(self):
        """Default compress_level is 1; FARMSURV_PNG_COMPRESS_LEVEL overrides."""
        from PIL import Image

        reader = self._make_reader([(10, 20, 30)])
        img = Image.new("RGB", (16, 16), color=(10, 20, 30))
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.dict(os.environ, {}, clear=False), \
                patch.object(Image.Image, "save") as mock_save:
            os.environ.pop("FARMSURV_PNG_COMPRESS_LEVEL", None)
            reader._save_one(img, tmpdir, 1, [])
            kwargs = mock_save.call_args.kwargs
            self.assertEqual(kwargs.get("format"), "PNG")
            self.assertEqual(kwargs.get("compress_level"), 1)

            with patch.dict(os.environ, {"FARMSURV_PNG_COMPRESS_LEVEL": "6"}), \
                    patch.object(Image.Image, "save") as mock_save:
                reader._save_one(img, tmpdir, 2, [])
            kwargs = mock_save.call_args.kwargs
            self.assertEqual(kwargs.get("format"), "PNG")
            self.assertEqual(kwargs.get("compress_level"), 6)

    def test_capture_worker_paths_and_order_unchanged(self):
        """Four PNGs frame_001..004 in slot order [-5,-4,-2,-1]; elapsed logged."""
        from PIL import Image

        from infra.frame_capture import log as fc_log

        colors = [(i * 10, 0, 0) for i in range(6)]
        reader = self._make_reader(colors)
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch("infra.frame_capture.time.sleep") as mock_sleep, \
                self.assertLogs(fc_log, level="INFO") as cm:
            paths = reader._capture_worker(4, 0.05, tmpdir)

            self.assertEqual(mock_sleep.call_count, 1)
            self.assertEqual(
                [os.path.basename(p) for p in paths],
                ["frame_001.png", "frame_002.png", "frame_003.png", "frame_004.png"],
            )
            for p in paths:
                self.assertTrue(p.startswith(tmpdir))
                self.assertTrue(os.path.isfile(p))
            # ring of 6: slots -5,-4,-2,-1 -> indices 1,2,4,5
            expected = [colors[1], colors[2], colors[4], colors[5]]
            for p, color in zip(paths, expected):
                self.assertEqual(Image.open(p).getpixel((0, 0)), color)
            self.assertEqual(
                [n for n in os.listdir(tmpdir) if n.lower().endswith(".jpg")], []
            )
            msgs = [r.getMessage() for r in cm.records]
            self.assertTrue(
                any("capture_worker TEST_CAM" in m and " ms" in m for m in msgs),
                f"Expected elapsed-ms log, got: {msgs}",
            )

    def test_png_pixels_equal_after_save(self):
        """Lossless PNG at compress_level 1: reloaded pixels equal the source."""
        from PIL import Image

        reader = self._make_reader([(0, 0, 0)])
        img = Image.new("RGB", (32, 24))
        img.putdata([((x * 7) % 256, (y * 11) % 256, (x + y) % 256)
                     for y in range(24) for x in range(32)])
        original = img.tobytes()
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.dict(os.environ, {"FARMSURV_PNG_COMPRESS_LEVEL": "1"}):
            out_paths = []
            reader._save_one(img, tmpdir, 1, out_paths)
            reloaded = Image.open(out_paths[0])
            self.assertEqual(reloaded.format, "PNG")
            self.assertEqual(reloaded.size, img.size)
            self.assertEqual(reloaded.mode, img.mode)
            self.assertEqual(reloaded.tobytes(), original)


if __name__ == "__main__":
    unittest.main()
