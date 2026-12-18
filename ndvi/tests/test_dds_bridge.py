"""Contrato ROS 2/DDS testavel sem instalar ROS 2 no ambiente de CI."""
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dds_contract import capture_id, capture_key, decode_ros_image, image_to_tiff, ndvi_to_ros_image, validate_flight_id
from dds_ros2_bridge import processed_captures, ready_mosaics


def message(array, stamp=(123, 456), encoding="mono16", step=None, bigendian=False):
    dtype = np.dtype(">u2" if bigendian else "<u2") if encoding in ("mono16", "16UC1") else array.dtype
    raw = np.asarray(array, dtype=dtype).tobytes()
    stride = step or array.shape[1] * dtype.itemsize
    if step is not None and stride > array.shape[1] * dtype.itemsize:
        width = array.shape[1] * dtype.itemsize
        raw = b"".join(raw[i:i+width] + b"\x00" * (stride-width)
                       for i in range(0, len(raw), width))
    return types.SimpleNamespace(
        header=types.SimpleNamespace(stamp=types.SimpleNamespace(sec=stamp[0], nanosec=stamp[1]),
                                     frame_id="camera_optical"),
        width=array.shape[1], height=array.shape[0], step=stride,
        is_bigendian=1 if bigendian else 0,
        encoding=encoding, data=raw)


class DDSContractTests(unittest.TestCase):
    def test_synchronization_and_flight_id(self):
        m = message(np.ones((2, 3), dtype=np.uint16))
        self.assertEqual(capture_key(m), (123, 456))
        self.assertEqual(capture_id(capture_key(m)), "dds_123_000000456")
        self.assertEqual(validate_flight_id("voo_01"), "voo_01")
        for bad in ("", "../outside", "a" * 65):
            with self.assertRaises(ValueError):
                validate_flight_id(bad)
        m.header.stamp.sec = 0
        m.header.stamp.nanosec = 0
        with self.assertRaises(ValueError):
            capture_key(m)

    def test_mono16_tiff_preserves_pixel_values(self):
        original = np.array([[12, 950, 60000], [0, 245, 65535]], dtype=np.uint16)
        result = decode_ros_image(message(original))
        self.assertTrue(np.array_equal(result, original))
        with Image.open(__import__("io").BytesIO(image_to_tiff(result))) as im:
            self.assertTrue(np.array_equal(np.asarray(im), original))

    def test_big_endian_and_stride_padding(self):
        original = np.array([[1, 256], [1000, 65535]], dtype=np.uint16)
        result = decode_ros_image(message(original, step=6, bigendian=True))
        self.assertTrue(np.array_equal(result, original))

    def test_float32_ndvi_image_contract(self):
        original = np.array([[0.3, np.nan], [-0.2, 1.0]], dtype=np.float32)
        fields = ndvi_to_ros_image(original, "stamp")
        self.assertEqual((fields["height"], fields["width"], fields["step"]), (2, 2, 8))
        self.assertEqual(fields["encoding"], "32FC1")
        self.assertEqual(fields["stamp"], "stamp")
        self.assertTrue(np.allclose(np.frombuffer(fields["data"], dtype="<f4").reshape(2, 2),
                                    original, equal_nan=True))
        with Image.open(__import__("io").BytesIO(image_to_tiff(original))) as im:
            self.assertTrue(np.allclose(np.asarray(im), original, equal_nan=True))

    def test_reject_bad_payload(self):
        bad = message(np.ones((2, 2), dtype=np.uint16))
        bad.step = 3
        with self.assertRaises(ValueError):
            decode_ros_image(bad)
        bad = message(np.ones((2, 2), dtype=np.uint16))
        bad.data = b""
        with self.assertRaises(ValueError):
            decode_ros_image(bad)
        bad = message(np.ones((2, 2), dtype=np.uint16), encoding="rgb8")
        with self.assertRaises(ValueError):
            decode_ros_image(bad)

    def test_local_completed_results_listing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(processed_captures(root), [])
            db = root / "dados"
            db.mkdir()
            with sqlite3.connect(db / "capturas.sqlite3") as conn:
                conn.execute("CREATE TABLE captures (capture_id TEXT, flight_id TEXT, status TEXT, "
                             "mean_ndvi REAL, valid_pixels INTEGER, width INTEGER, height INTEGER)")
                conn.execute("INSERT INTO captures VALUES ('c1','voo','processed',0.42,12,3,4)")
                conn.execute("INSERT INTO captures VALUES ('c2','voo','failed',NULL,NULL,NULL,NULL)")
            result = processed_captures(root)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]["mean_ndvi"], 0.42)
            mosaics = root / "ortomosaicos" / "voo"
            mosaics.mkdir(parents=True)
            (mosaics / "ndvi_ortomosaico.json").write_text(json.dumps(
                {"status": "ready", "mean_ndvi": 0.52, "created_at": "now"}))
            self.assertEqual(len(ready_mosaics(root)), 1)


if __name__ == "__main__":
    unittest.main()
