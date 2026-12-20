import unittest

from rgb_sync import apply_palettes, palette_bytes, rain_title, validate_palettes


class PaletteTests(unittest.TestCase):
    def test_bands_and_gradient(self):
        colors = ("#ff0000", "#00ff00", "#0000ff")
        self.assertEqual(palette_bytes("bands", colors, 6, 100, None),
                         bytes.fromhex("ff000000"*2 + "00ff0000"*2 + "0000ff00"*2))
        self.assertEqual(palette_bytes("gradient", colors, 5, 100, None),
                         bytes.fromhex("ff000000 80800000 00ff0000 00808000 0000ff00"))

    def test_zone_isolation_and_reset(self):
        ctrl = {"name": "MSI MYSTIC LIGHT", "leds": 90,
                "zones": [{"name": "JARGB 1", "count": 80}, {"name": "IO Shield", "count": 10}]}
        item = {"target": "MSI MYSTIC LIGHT / IO Shield", "style": "bands", "colors": ["#ffbf80"]}
        packet = bytearray(6 + 90 * 4)
        apply_palettes(ctrl, packet, validate_palettes([item]), 100)
        self.assertEqual(packet[:-40], bytes(326))
        self.assertEqual(packet[-40:], bytes.fromhex("ffbf8000") * 10)
        original = bytearray(366)
        apply_palettes(ctrl, original, validate_palettes([]), 100)
        self.assertEqual(original, bytes(366))

    def test_color_limits(self):
        for n in range(1, 9):
            item = {"target": "LED", "style": "bands", "colors": ["#ff0000"] * n}
            style, colors = validate_palettes([item])["LED"]
            self.assertEqual(len(palette_bytes(style, colors, 24, 50, None)), 96)
        for bad in [[], ["red"], ["#000000"] * 9, [None]]:
            with self.assertRaises(ValueError):
                validate_palettes([{**item, "colors": bad}])
        with self.assertRaises(ValueError):
            validate_palettes([item, item])

    def test_weather(self):
        self.assertTrue(rain_title("live:cyberrain", {}))
        self.assertTrue(rain_title("test", {"filename": "Rainy_Night.mp4"}))
        self.assertFalse(rain_title("test", {"name": "Rainbow Train"}))


if __name__ == "__main__":
    unittest.main()
