#!/usr/bin/env python3
"""Export annotation regions of one image as masked, pyramidal OME-TIFF files.

Input is a JSON file from describe_project.groovy. Each region is cropped to the bounding box of
the annotation, and pixels outside the annotation are set to 0. Channels are read and written one
at a time, so memory use depends on the region size and not on the number of channels.

Exit codes: 0 = done, 1 = one or more regions failed, 3 = the image needs the QuPath writer.
"""

import argparse
import json
import math
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import rasterio
import rasterio.features
import rasterio.warp
import shapely
import tifffile

COMPRESSION = {"LZW": "lzw", "ZLIB": "zlib", "UNCOMPRESSED": None}
PYRAMID_FACTOR = 4
PYRAMID_LEVELS = 3
EXIT_UNSUPPORTED = 3


class UnsupportedImage(Exception):
    """The image or the settings need the QuPath writer."""


class PlanarImage:
    """Reads parts of single channels from a TIFF that stores one plane per channel."""

    def __init__(self, info, workers):
        try:
            self.tif = tifffile.TiffFile(info["image_path"])
        except tifffile.TiffFileError as e:
            raise UnsupportedImage(f"not a TIFF file: {e}") from e
        if info["is_rgb"]:
            raise UnsupportedImage("RGB image")
        if info["size_z"] != 1 or info["size_t"] != 1:
            raise UnsupportedImage("z-stack or time series")
        if info["series"] >= len(self.tif.series):
            raise UnsupportedImage(f"series {info['series']} not found")
        series = self.tif.series[info["series"]]
        if series.is_multifile:
            raise UnsupportedImage("image is stored in more than one file")

        self.n_channels = len(info["channels"])
        self.shape = (info["height"], info["width"])
        self.dtype = series.dtype
        if str(self.dtype) != info["pixel_type"]:
            raise UnsupportedImage(f"pixel type is {self.dtype}, but QuPath reports {info['pixel_type']}")
        self.levels = [level for level in series.levels if self._is_planar(level)]
        if not self.levels or self.levels[0] is not series.levels[0]:
            raise UnsupportedImage(f"layout {series.axes} {series.shape} is not one plane per channel")
        if self.levels[0].pages[0].shape != self.shape:
            raise UnsupportedImage(f"size is {self.levels[0].pages[0].shape}, but QuPath reports {self.shape}")
        self.workers = workers
        self.pool = ThreadPoolExecutor(workers)

    def _is_planar(self, level):
        pages = level.pages
        return len(pages) == self.n_channels and all(p is not None for p in pages) and len(pages[0].shape) == 2

    def level_for(self, downsample):
        """Smallest stored level that is not smaller than the requested downsample."""
        best = 0
        for i, level in enumerate(self.levels):
            if self.shape[0] / level.pages[0].shape[0] <= downsample * 1.001:
                best = i
        return best

    def read(self, channel, level, y0, x0, height, width):
        """Read a window. Pixels outside the image are 0."""
        page = self.levels[level].pages[channel]
        frame = page.keyframe
        out = np.zeros((height, width), self.dtype)
        page_h, page_w = frame.shape
        ya, yb = max(y0, 0), min(y0 + height, page_h)
        xa, xb = max(x0, 0), min(x0 + width, page_w)
        if ya >= yb or xa >= xb:
            return out
        if frame.is_tiled:
            seg_h, seg_w = frame.tilelength, frame.tilewidth
        else:
            seg_h, seg_w = frame.rowsperstrip, page_w
        per_row = math.ceil(page_w / seg_w)
        indices = [
            r * per_row + c
            for r in range(ya // seg_h, (yb - 1) // seg_h + 1)
            for c in range(xa // seg_w, (xb - 1) // seg_w + 1)
        ]

        def place(segment):
            data, i = segment
            if data is None:
                return
            pixels, position, _ = frame.decode(data, indices[i], jpegtables=page.jpegtables)
            if pixels is None:
                return
            pixels = pixels.reshape(pixels.shape[-3:-1])
            ty, tx = position[-3], position[-2]
            r0, r1 = max(ty, ya), min(ty + pixels.shape[0], yb)
            c0, c1 = max(tx, xa), min(tx + pixels.shape[1], xb)
            if r0 < r1 and c0 < c1:
                out[r0 - y0 : r1 - y0, c0 - x0 : c1 - x0] = pixels[r0 - ty : r1 - ty, c0 - tx : c1 - tx]

        # The "indices" argument of read_segments fails for a single segment (tifffile 2025.6.11),
        # so segments are numbered by their position in "indices".
        segments = page.parent.filehandle.read_segments(
            [page.dataoffsets[i] for i in indices],
            [page.databytecounts[i] for i in indices],
            buffersize=64 * 1024 * 1024,
            flat=False,
        )
        for batch in segments:
            list(self.pool.map(place, batch))
        return out

    def close(self):
        self.pool.shutdown()
        self.tif.close()


def block_mean(plane, factor):
    """Downsample by averaging blocks. Edge blocks average the pixels that exist."""
    rows = np.arange(0, plane.shape[0], factor)
    cols = np.arange(0, plane.shape[1], factor)
    out = np.empty((len(rows), len(cols)), plane.dtype)
    n_cols = np.diff(np.append(cols, plane.shape[1]))
    for i, r in enumerate(rows):
        block = plane[r : r + factor]
        mean = np.add.reduceat(block.sum(axis=0, dtype=np.float64), cols) / (n_cols * block.shape[0])
        out[i] = np.rint(mean) if np.issubdtype(plane.dtype, np.integer) else mean
    return out


def region_mask(wkt, x0, y0, downsample, height, width):
    """Mask of pixels whose centre is inside the annotation."""
    transform = rasterio.Affine(downsample, 0, x0, 0, downsample, y0)
    return rasterio.features.rasterize(
        [(shapely.from_wkt(wkt), 1)], out_shape=(height, width), transform=transform, dtype=np.uint8
    )


def read_region(image, channel, x0, y0, downsample, height, width):
    if downsample == 1:
        return image.read(channel, 0, y0, x0, height, width)
    # Read the closest higher-resolution level, then average down to the exact output grid.
    level = image.level_for(downsample)
    level_h, level_w = image.levels[level].pages[0].shape
    sy, sx = image.shape[0] / level_h, image.shape[1] / level_w
    ya, xa = math.floor(y0 / sy), math.floor(x0 / sx)
    yb, xb = math.ceil((y0 + height * downsample) / sy), math.ceil((x0 + width * downsample) / sx)
    source = image.read(channel, level, ya, xa, yb - ya, xb - xa)
    out = np.zeros((height, width), image.dtype)
    rasterio.warp.reproject(
        source,
        out,
        src_transform=rasterio.Affine(sx, 0, xa * sx, 0, sy, ya * sy),
        dst_transform=rasterio.Affine(downsample, 0, x0, 0, downsample, y0),
        src_crs="EPSG:3857",
        dst_crs="EPSG:3857",
        resampling=rasterio.enums.Resampling.average,
        num_threads=image.workers,
    )
    return out


def ome_color(rgb):
    """RGBA as a signed 32-bit integer. The alpha value is 0, as in files written by QuPath."""
    value = (rgb[0] << 24) | (rgb[1] << 16) | (rgb[2] << 8)
    return value - (1 << 32) if value >= (1 << 31) else value


def tiles(plane, size):
    """Tiles of a plane, padded with 0 to the full tile size."""
    for y in range(0, plane.shape[0], size):
        for x in range(0, plane.shape[1], size):
            tile = plane[y : y + size, x : x + size]
            if tile.shape != (size, size):
                tile = np.pad(tile, ((0, size - tile.shape[0]), (0, size - tile.shape[1])))
            yield np.ascontiguousarray(tile)


def export_region(image, info, annotation, out_path, args):
    downsample = args.downsample
    x0, y0 = int(annotation["x"]), int(annotation["y"])
    width = max(1, math.ceil(annotation["w"] / downsample))
    height = max(1, math.ceil(annotation["h"] / downsample))
    mask = region_mask(annotation["wkt"], x0, y0, downsample, height, width)
    masked = not mask.all()
    n_sub = PYRAMID_LEVELS - 1 if args.pyramid else 0
    pyramid = [[] for _ in range(n_sub)]

    def full_resolution_tiles():
        for channel in range(image.n_channels):
            plane = read_region(image, channel, x0, y0, downsample, height, width)
            if masked:
                plane *= mask
            smaller = plane
            for level in pyramid:
                smaller = block_mean(smaller, PYRAMID_FACTOR)
                level.append(smaller)
            yield from tiles(plane, args.tile_size)

    metadata = {
        "axes": "CYX",
        "Name": out_path.name,
        "Channel": {
            "Name": [c["name"] for c in info["channels"]],
            "Color": [ome_color(c["color"]) for c in info["channels"]],
        },
    }
    if info["pixel_width_um"] is not None:
        metadata.update(
            PhysicalSizeX=info["pixel_width_um"] * downsample,
            PhysicalSizeXUnit="µm",
            PhysicalSizeY=info["pixel_height_um"] * downsample,
            PhysicalSizeYUnit="µm",
        )
    options = {
        "tile": (args.tile_size, args.tile_size),
        "compression": COMPRESSION[args.compression],
        "photometric": "minisblack",
        "maxworkers": args.threads,
    }
    # Write to a temporary name so that a failed export does not leave a file that looks complete.
    partial = out_path.with_name(out_path.name + ".partial")
    try:
        with tifffile.TiffWriter(partial, bigtiff=args.bigtiff, ome=True) as tif:
            tif.write(
                full_resolution_tiles(),
                shape=(image.n_channels, height, width),
                dtype=image.dtype,
                subifds=n_sub,
                metadata=metadata,
                **options,
            )
            for level in pyramid:
                tif.write(np.stack(level), subfiletype=1, **options)
        partial.rename(out_path)
    finally:
        partial.unlink(missing_ok=True)
    return width, height


def output_name(info, annotation, counts):
    """Same file names as the QuPath writer: <image>_<annotation>[_<n>].ome.tif"""
    stem = re.sub(r"(?i)\.tiff?$", "", re.sub(r"(?i)\.ome\.tiff?$", "", info["image_name"]))
    stem = re.sub(r'[\\/:*?"<>|\s]+', "_", stem)
    if info["duplicate_name"]:
        stem += f"_entry{info['entry_id']}"
    name = re.sub(r'[\\/:*?"<>|]', "_", (annotation["name"] or "").strip() or "Unnamed")
    counts[name] = counts.get(name, 0) + 1
    suffix = f"_{counts[name]}" if counts[name] > 1 else ""
    return f"{stem}_{name}{suffix}.ome.tif"


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("info", type=Path, help="JSON file from describe_project.groovy")
    parser.add_argument("--image", help="image file to read instead of the path in the JSON file")
    parser.add_argument("--outdir", type=Path, default=Path("."))
    parser.add_argument("--downsample", type=float, default=1.0)
    parser.add_argument("--compression", type=str.upper, default="LZW")
    parser.add_argument("--tile-size", type=int, default=512)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--no-bigtiff", dest="bigtiff", action="store_false")
    parser.add_argument("--no-pyramid", dest="pyramid", action="store_false")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    info = json.loads(args.info.read_text(encoding="utf-8"))
    if args.image:
        info["image_path"] = args.image
    try:
        if info["qupath_only"]:
            raise UnsupportedImage(info["qupath_only"])
        if args.compression == "DEFAULT":  # same rule as QuPath for images that are not RGB
            args.compression = "LZW" if info["pixel_type"] == "uint8" else "ZLIB"
        if args.compression not in COMPRESSION:
            raise UnsupportedImage(f"compression {args.compression}")
        if args.tile_size % 16:
            raise UnsupportedImage(f"tile size {args.tile_size} is not a multiple of 16")
        image = PlanarImage(info, args.threads)
    except UnsupportedImage as e:
        print(f"[UNSUPPORTED] {info['image_name']}: {e}")
        return EXIT_UNSUPPORTED

    args.outdir.mkdir(parents=True, exist_ok=True)
    print(f"Image: {info['image_name']} ({info['width']} x {info['height']} px, {image.n_channels} channels)")
    counts, failed = {}, 0
    for annotation in info["annotations"]:
        out_path = args.outdir / output_name(info, annotation, counts)
        if annotation["wkt"] is None:
            print(f"[WARN] Skipping {annotation['name']}: not an area annotation (line or points)")
            continue
        start = time.perf_counter()
        try:
            width, height = export_region(image, info, annotation, out_path, args)
        except Exception as e:  # report every region, then fail
            failed += 1
            print(f"[ERROR] {out_path.name}: {type(e).__name__}: {e}", flush=True)
            continue
        size = out_path.stat().st_size / 1e9
        print(f"[OK] {out_path.name}: {width} x {height} px, {size:.2f} GB, {time.perf_counter() - start:.1f} s", flush=True)
    image.close()
    print(f"Done: {failed} region(s) failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
