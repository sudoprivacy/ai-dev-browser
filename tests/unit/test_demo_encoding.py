"""Viewer-facing path continuity and animated GIF playback contracts."""

import base64
import io
import itertools
import math
import random

from PIL import Image, ImageDraw

from ai_dev_browser.core._recorder import _Gif
from ai_dev_browser.core.human import generate_gaussian_path


def test_curve_settles_at_target_without_endpoint_jumps():
    original = random.getstate()
    try:
        for seed in range(20):
            random.seed(seed)
            path = generate_gaussian_path(100, 100, 400, 100, duration=0.5)
            assert path[0] == (100, 100) and path[-1] == (400, 100)
            assert max(math.dist(a, b) for a, b in itertools.pairwise(path)) < 40
            assert all(85 <= x <= 415 and 70 <= y <= 130 for x, y in path)
    finally:
        random.setstate(original)


def test_moving_pointer_encodes_small_changes_and_erases_old_positions(tmp_path):
    path = tmp_path / "cursor.gif"
    with path.open("wb") as handle:
        gif = _Gif(handle)
        for index in range(60):
            frame = Image.new("RGB", (960, 640), "#eef2f7")
            ImageDraw.Draw(frame).ellipse(
                (index * 8, 100, index * 8 + 12, 112), fill="#2563eb"
            )
            encoded = io.BytesIO()
            frame.save(encoded, format="PNG")
            gif.push(base64.b64encode(encoded.getvalue()).decode(), 100 + index / 10)
        gif.finish(106)
    assert path.stat().st_size < 20_000
    with Image.open(path) as decoded:
        assert decoded.n_frames == 60
        decoded.seek(59)
        frame = decoded.convert("RGB")
        assert frame.getpixel((4, 106)) == (238, 242, 247)
        assert frame.getpixel((59 * 8 + 6, 106)) == (37, 99, 235)


def test_solid_and_high_color_regions_share_one_recording(tmp_path):
    solid = Image.new("RGB", (32, 32), "#334455")
    detail = Image.new("RGB", solid.size)
    detail.putdata([(x * 8, y * 8, 128) for y in range(32) for x in range(32)])
    output = tmp_path / "palette.gif"
    with output.open("wb") as handle:
        gif = _Gif(handle)
        for index, frame in enumerate((solid, detail, solid)):
            gif.push(frame, 100 + index)
        gif.finish(103)

    with Image.open(output) as decoded:
        assert decoded.n_frames == 3
        assert decoded.convert("RGB").tobytes() == solid.tobytes()
        decoded.seek(1)
        assert 128 < len(decoded.convert("RGB").getcolors()) <= 256
        decoded.seek(2)
        assert decoded.convert("RGB").tobytes() == solid.tobytes()
