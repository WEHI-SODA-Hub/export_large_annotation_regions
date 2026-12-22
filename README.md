# export_large_annotation_regions

Nextflow pipeline that exports annotation regions from a QuPath project as OME-TIFF files. Each region is cropped to the bounding box of its annotation, and pixels outside the annotation are set to 0.

## Steps

1. `DESCRIBE_PROJECT`: QuPath reads the project once and writes the annotation outlines and image metadata of each image to a JSON file. The project is not changed.
2. `EXPORT_REGIONS`: one Python task per image reads the image file and writes the regions (`bin/export_regions.py`).
3. `EXPORT_LARGE_ANNOTATION_REGIONS`: QuPath exports the images that Python cannot read the same way as QuPath. This step is slower and needs more memory.

With `--writer auto` (the default), step 3 is used for:

- images that are rotated, cropped or otherwise transformed in QuPath
- RGB images, z-stacks, time series, and images that are not a TIFF file with one plane per channel
- images whose size, pixel type or number of channels in the file is not the same as in QuPath
- `--compression_type` `JPEG`, `J2K` or `J2K_LOSSY`, or a `--tile_size` that is not a multiple of 16

## Usage

```bash
module load nextflow/25.10.0
nextflow run WEHI-SODA-Hub/export_large_annotation_regions \
	--project /vast/projects/project_name/Qupath_project/project.qpproj \
	--target_annotation_names annotation_1,annotation_2 \
	--outdir /path/to/output
```

Save the project in QuPath before the run. The pipeline reads the saved project. If you change annotations after a run, start a new run without `-resume`: with `-resume`, Nextflow uses the annotations of the earlier run.

## Parameters

| Parameter | Default | Description |
|---|---|---|
| `--project` | required | QuPath project file (`.qpproj`) |
| `--outdir` | `results` | Output directory |
| `--target_annotation_names` | empty | Comma-separated annotation names. Upper and lower case are treated the same. Empty exports all annotations. |
| `--writer` | `auto` | `auto`: Python, and QuPath for the images listed above. `python`: Python only; the run fails if an image needs QuPath. `qupath`: QuPath for all images. |
| `--downsample` | `1.0` | Downsample factor (`1.0` = full resolution) |
| `--compression_type` | `LZW` | `LZW`, `ZLIB`, `UNCOMPRESSED`, `DEFAULT`, `JPEG`, `J2K` or `J2K_LOSSY` |
| `--tile_size` | `512` | Tile width and height in pixels |
| `--build_pyramid` | `true` | Also write levels downsampled 4 and 16 times |
| `--big_tiff` | `true` | Write BigTIFF, which is needed for files larger than 4 GB |
| `--qupath_bin` | `/stornext/System/data/software/rhel/9/base/tools/QuPath/0.7.0/bin/QuPath` | QuPath executable |
| `--num_cpus` | `36` | Threads of the QuPath writer. Not used by `EXPORT_REGIONS`. |
| `--script` | `bin/export_large_annotation_region.groovy` | Groovy script of the QuPath writer |
| `--publish_dir_mode` | `copy` | Nextflow `publishDir` mode |

## Resources

| Process | CPUs | Memory | Time |
|---|---:|---:|---:|
| `DESCRIBE_PROJECT` | 2 | 8 or 16 GB | 1 h |
| `EXPORT_REGIONS` | 8 | 64 GB | 6 h |

`EXPORT_REGIONS` uses the same values in every profile. The memory it needs depends on the size of the largest region: about 3 bytes per pixel, plus 0.14 bytes per pixel for each channel (16-bit images). For example, a region of 44,000 x 35,000 px with 34 channels used 15 GB. A task that runs out of memory or time is run again with more, up to two times.

The profile sets the resources of the QuPath writer (`EXPORT_LARGE_ANNOTATION_REGIONS`):

| Profile | CPUs | Memory | Time |
|---|---:|---:|---:|
| `standard` (default) | 48 | 450 GB | 48 h |
| `small` | 16 | 128 GB | 48 h |
| `medium` | 36 | 380 GB | 48 h |
| `large` | 64 | 1200 GB | 48 h |

All profiles use the `regular` Slurm partition. `EXPORT_REGIONS` runs in a container. Apptainer is used by default; add `singularity`, `docker` or `conda` to `-profile` to change this, for example `-profile singularity,medium`. QuPath does not run in a container.

## Outputs

- `ExportedAnnotations/<image>_<annotation>.ome.tif`: one file per annotation. Annotations with the same name get `_2`, `_3` and so on. Annotations without a name use `Unnamed`. If two images in the project have the same name, `_entry<ID>` is added after the image name.
- `describe_project.log`: images and annotations found, and the images that were skipped.
- `annotation_export_*.log`: size and time of each region (Python).
- `qupath_large_annotation_export_*.log`: log of the QuPath writer.
- `pipeline_info/`: Nextflow report, timeline, trace, DAG, and `run_info_<time>.json` with all parameters and the pipeline version.

Channel names, channel colours and the pixel size are taken from the QuPath project.

## Differences between the two writers

- At full resolution the pixel values are the same. Pixels on the outline of the annotation can differ.
- With `--downsample` above 1, and in the lower pyramid levels, Python averages the source pixels. The values are close to those of QuPath but not the same.
- The part of an annotation that is outside the image is filled with 0.
- Lines and points have no area. Python skips them with a warning.
- Python stops the run with an error if a region cannot be exported. The QuPath writer writes the error to its log and continues.

## Tests

```bash
python -m pytest tests
```

The packages are listed in `envs/export_regions.yml`; `pytest` is also needed.
