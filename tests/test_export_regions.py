"""Tests for bin/export_regions.py. Run: python -m pytest tests"""

import json
import sys
from pathlib import Path

import numpy as np
import pytest
import tifffile

sys.path.insert(0, str(Path(__file__).parents[1] / "bin"))
import export_regions as er  # noqa: E402

H, W, C = 1003, 1501, 3


@pytest.fixture(scope="module")
def pixels():
    # Never 0, so that every 0 in an export is masked or outside the image.
    return np.random.default_rng(0).integers(1, 60000, (C, H, W), dtype=np.uint16)


@pytest.fixture(scope="module", params=["tiled_pyramid", "strips"])
def source(request, tmp_path_factory, pixels):
    path = tmp_path_factory.mktemp("src") / f"{request.param}.ome.tif"
    with tifffile.TiffWriter(path, ome=True) as tif:
        if request.param == "strips":
            tif.write(pixels, metadata={"axes": "CYX"}, rowsperstrip=7)
        else:
            tif.write(pixels, subifds=1, tile=(256, 256), compression="lzw", metadata={"axes": "CYX"})
            tif.write(pixels[:, ::2, ::2], subfiletype=1, tile=(256, 256), compression="lzw")
    return path


def box(x, y, w, h):
    return f"POLYGON (({x} {y}, {x + w} {y}, {x + w} {y + h}, {x} {y + h}, {x} {y}))"


def run(tmp_path, source, annotations, *args, **changes):
    info = {
        "entry_id": "1", "image_name": "my image.ome.tif", "duplicate_name": False, "image_path": str(source),
        "series": 0, "qupath_only": None, "width": W, "height": H, "size_z": 1, "size_t": 1,
        "pixel_type": "uint16", "is_rgb": False, "pixel_width_um": 0.28, "pixel_height_um": 0.28,
        "channels": [{"name": n, "color": c} for n, c in zip(("DAPI", "CD3", "µ"), ([0, 0, 255], [255, 0, 0], [0, 9, 0]))],
        "annotations": [
            dict(name=n, x=b[0], y=b[1], w=b[2], h=b[3], z=0, t=0, wkt=wkt or box(*b)) for n, b, wkt in annotations
        ],
    } | changes
    (tmp_path / "1.json").write_text(json.dumps(info), encoding="utf-8")
    return er.main([str(tmp_path / "1.json"), "--outdir", str(tmp_path / "out"), "--threads", "2", *args])


def expected(pixels, x, y, w, h):
    """The region, with 0 outside the image."""
    out = np.zeros((C, h, w), np.uint16)
    y0, x0, y1, x1 = max(y, 0), max(x, 0), min(y + h, H), min(x + w, W)
    out[:, y0 - y : y1 - y, x0 - x : x1 - x] = pixels[:, y0:y1, x0:x1]
    return out


@pytest.mark.parametrize(
    "b",
    [(100, 90, 700, 650), (W - 300, 10, 300, 200), (10, H - 77, 200, 77), (0, 0, W, H), (-50, -20, 300, 200), (W - 100, H - 60, 400, 300)],
    ids=["inside", "right_edge", "bottom_edge", "whole_image", "past_top_left", "past_bottom_right"],
)
def test_full_resolution_pixels(tmp_path, source, pixels, b):
    assert run(tmp_path, source, [("r", b, None)]) == 0
    np.testing.assert_array_equal(tifffile.imread(tmp_path / "out/my_image_r.ome.tif"), expected(pixels, *b))


def test_mask_with_hole(tmp_path, source, pixels):
    wkt = "POLYGON ((100 100, 400 100, 400 400, 100 400, 100 100), (200 200, 300 200, 300 300, 200 300, 200 200))"
    assert run(tmp_path, source, [("r", (100, 100, 300, 300), wkt)]) == 0
    want = pixels[:, 100:400, 100:400].copy()
    want[:, 100:200, 100:200] = 0
    np.testing.assert_array_equal(tifffile.imread(tmp_path / "out/my_image_r.ome.tif"), want)


@pytest.mark.parametrize("downsample", ["2", "4", "2.5"])
@pytest.mark.parametrize("b", [(0, 0, W, H), (W - 301, 10, 301, 201), (-50, 100, 300, 300)])
def test_downsample(tmp_path, source, pixels, downsample, b):
    assert run(tmp_path, source, [("r", b, None)], "--downsample", downsample) == 0
    out = tifffile.imread(tmp_path / "out/my_image_r.ome.tif")
    d = float(downsample)
    assert out.shape == (C, int(np.ceil(b[3] / d)), int(np.ceil(b[2] / d)))
    # Noise averages to the mean of the pixels that are inside the image.
    assert abs(out[out > 0].mean() / 30000 - 1) < 0.05


def test_metadata_and_pyramid(tmp_path, source, pixels):
    assert run(tmp_path, source, [("r", (0, 0, 1024, 1000), None)], "--downsample", "1") == 0
    with tifffile.TiffFile(tmp_path / "out/my_image_r.ome.tif") as tif:
        levels = tif.series[0].levels
        assert [level.shape for level in levels] == [(3, 1000, 1024), (3, 250, 256), (3, 63, 64)]
        want = pixels[:, :1000, :1024].reshape(3, 250, 4, 256, 4).mean(axis=(2, 4))
        np.testing.assert_allclose(levels[1].asarray(), want, atol=0.5001)
        ome = tifffile.xml2dict(tif.ome_metadata)["OME"]["Image"]["Pixels"]
    assert [c["Name"] for c in ome["Channel"]] == ["DAPI", "CD3", "µ"]
    assert [c["Color"] for c in ome["Channel"]] == [65280, -16777216, 589824]
    assert ome["PhysicalSizeX"] == 0.28


def test_names(tmp_path, source):
    b = (10, 10, 50, 50)
    assert run(tmp_path, source, [("a/b", b, None), ("a/b", b, None), (None, b, None)], "--no-pyramid") == 0
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == [
        "my_image_Unnamed.ome.tif", "my_image_a_b.ome.tif", "my_image_a_b_2.ome.tif",
    ]


@pytest.mark.parametrize(
    "changes",
    [{"qupath_only": "rotated"}, {"is_rgb": True}, {"size_z": 5}, {"width": W + 1}, {"pixel_type": "uint8"}, {"series": 4}],
    ids=lambda c: next(iter(c)),
)
def test_unsupported_images_use_qupath(tmp_path, source, changes):
    assert run(tmp_path, source, [("r", (0, 0, 9, 9), None)], **changes) == er.EXIT_UNSUPPORTED


@pytest.mark.parametrize("args", [("--compression", "JPEG"), ("--tile-size", "100")])
def test_unsupported_settings_use_qupath(tmp_path, source, args):
    assert run(tmp_path, source, [("r", (0, 0, 9, 9), None)], *args) == er.EXIT_UNSUPPORTED


def test_damaged_image_fails(tmp_path, source, pixels):
    bad = tmp_path / "bad.ome.tif"
    data = bytearray(source.read_bytes())
    with tifffile.TiffFile(source) as tif:
        page = tif.series[0].pages[1]
        data = data[: page.dataoffsets[len(page.dataoffsets) // 2]]
    bad.write_bytes(data)
    assert run(tmp_path, bad, [("r", (0, 0, W, H), None)]) != 0
    assert not list((tmp_path / "out").glob("*")) if (tmp_path / "out").exists() else True
