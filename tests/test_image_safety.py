"""Tests for QQ image safety normalization."""

from __future__ import annotations

from io import BytesIO
import unittest

from PIL import Image

from _plugin_loader import load_plugin_module

image_safety = load_plugin_module("image_safety")


class ImageSafetyTests(unittest.TestCase):
    def test_normalizes_rgba_png_to_valid_jpeg(self):
        buf = BytesIO()
        with Image.new("RGBA", (320, 240), (40, 120, 220, 128)) as img:
            img.save(buf, format="PNG")

        result = image_safety.normalize_image_for_qq(buf.getvalue())
        image_safety.validate_qq_image(result)
        with Image.open(BytesIO(result)) as decoded:
            self.assertEqual(decoded.format, "JPEG")
            self.assertEqual(decoded.size, (320, 240))

    def test_rejects_corrupt_bytes(self):
        with self.assertRaises(ValueError):
            image_safety.normalize_image_for_qq(b"not-an-image")


if __name__ == "__main__":
    unittest.main()
