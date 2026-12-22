nextflow.enable.dsl = 2

params.project = null
params.qupath_bin = "/stornext/System/data/software/rhel/9/base/tools/QuPath/0.7.0/bin/QuPath"
params.script = "${projectDir}/bin/export_large_annotation_region.groovy"
// auto:   export with Python, and use QuPath only for images that Python cannot read the same way
// python: export with Python, and stop with an error for those images
// qupath: export every image with QuPath
params.writer = "auto"
// Empty exports every annotation, which is the only default that generalises:
// there is no annotation name every project shares. It also has to be empty
// rather than an example name because the launcher form omits blank fields
// instead of sending "", so any non-empty default here silently overrides a
// user who deliberately left the field blank.
params.target_annotation_names = ""
params.downsample = 1.0
params.compression_type = "LZW"
params.tile_size = 512
params.num_cpus = 36
params.big_tiff = true
params.build_pyramid = true
params.outdir = "results"
params.publish_dir_mode = "copy"
params.validate_params = true

/*
 * Read the project once and write one JSON file per image that has annotations to export.
 * Each file holds the image path, the image metadata and the annotation outlines.
 */
process DESCRIBE_PROJECT {
    tag "${project_path}"
    label 'process_light'

    publishDir "${params.outdir}", mode: params.publish_dir_mode, pattern: "describe_project.log"

    input:
    tuple val(project_path), val(qupath_bin), val(describe_script), val(target_annotation_names)

    output:
    path "images/*.json", optional: true, emit: images
    path "describe_project.log"

    script:
    """
    set -euo pipefail
    mkdir -p images
    "${qupath_bin}" script -a "${project_path}" -a images -a "${target_annotation_names}" "${describe_script}" \
      2>&1 | tee describe_project.log
    """
}

/*
 * Export the annotations of one image with Python (tifffile).
 * An image that Python cannot read the same way as QuPath is reported in needs_qupath.
 */
process EXPORT_REGIONS {
    tag "${image_name}"
    label 'process_export'

    conda "${projectDir}/envs/export_regions.yml"
    container 'community.wave.seqera.io/library/tifffile_pyarrow_rasterio_shapely_pruned:9cab11ac36e81144'

    publishDir "${params.outdir}/ExportedAnnotations", mode: params.publish_dir_mode, pattern: "*.ome.tif"
    publishDir "${params.outdir}", mode: params.publish_dir_mode, pattern: "annotation_export_*.log"

    input:
    tuple val(image_name), path(info), path(image, stageAs: 'source/*')

    output:
    path "*.ome.tif", optional: true
    path "annotation_export_*.log"
    tuple val(image_name), path("needs_qupath"), optional: true, emit: unsupported

    script:
    def safe_name = image_name.replaceAll('[^a-zA-Z0-9_.-]', '_')
    def bigtiff = params.big_tiff ? '' : '--no-bigtiff'
    def pyramid = params.build_pyramid ? '' : '--no-pyramid'
    """
    set +e
    python3 -u ${projectDir}/bin/export_regions.py ${info} \
        --image ${image} \
        --downsample ${params.downsample} \
        --compression ${params.compression_type} \
        --tile-size ${params.tile_size} \
        --threads ${task.cpus} \
        ${bigtiff} ${pyramid} \
        2>&1 | tee "annotation_export_${safe_name}_${info.baseName}.log"
    status=\${PIPESTATUS[0]}
    if [ \$status -eq 3 ] && [ "${params.writer}" = "auto" ]; then
        touch needs_qupath
        exit 0
    fi
    exit \$status
    """
}

/*
 * Export the annotations of one image with QuPath. Slower and needs more memory than EXPORT_REGIONS.
 */
process EXPORT_LARGE_ANNOTATION_REGIONS {
    tag "${image_name}"
    label 'process_heavy'

  publishDir "${params.outdir}/ExportedAnnotations", mode: params.publish_dir_mode, pattern: "*.ome.tif"
  publishDir "${params.outdir}", mode: params.publish_dir_mode, pattern: "qupath_large_annotation_export_*.log"

    input:
    tuple val(project_path), val(qupath_bin), val(script_path), val(image_name), val(target_annotation_names), val(downsample), val(compression_type), val(tile_size), val(num_cpus), val(big_tiff), val(build_pyramid)

    output:
    path "*.ome.tif", optional: true
    path "qupath_large_annotation_export_${image_name}.log"

    script:
    """
    set -euo pipefail

    if [[ ! -f "${project_path}" ]]; then
      echo "ERROR: QuPath project not found: ${project_path}" >&2
      exit 1
    fi

    if [[ ! -x "${qupath_bin}" ]]; then
      echo "ERROR: QuPath binary is not executable: ${qupath_bin}" >&2
      exit 1
    fi

    if [[ ! -f "${script_path}" ]]; then
      echo "ERROR: Groovy script not found: ${script_path}" >&2
      exit 1
    fi

    export TARGET_ANNOTATION_NAMES="${target_annotation_names}"
    export DOWNSAMPLE="${downsample}"
    export COMPRESSION_TYPE="${compression_type}"
    export OUTPUT_DIR="\${PWD}"
    export TILE_SIZE="${tile_size}"
    export NTHREADS="${num_cpus}"
    export BIG_TIFF="${big_tiff}"
    export BUILD_PYRAMID="${build_pyramid}"

    # Disable exit-on-error around the QuPath call so we can inspect the log
    # before deciding whether a non-zero exit is a real failure or a broken URI.
    set +e
    "${qupath_bin}" script "${script_path}" \
      --project "${project_path}" \
      --image "${image_name}" \
      2>&1 | tee "qupath_large_annotation_export_${image_name}.log"
    QUPATH_EXIT=\${PIPESTATUS[0]}
    set -e

    if [[ \$QUPATH_EXIT -ne 0 ]]; then
      if grep -q "Failed to load ImageServer" "qupath_large_annotation_export_${image_name}.log"; then
        echo "[WARN] Skipping ${image_name}: broken image URI in QuPath project (ImageServer could not be opened)" >&2
        exit 0
      fi
      echo "[ERROR] QuPath failed for ${image_name} (exit \${QUPATH_EXIT})" >&2
      exit \$QUPATH_EXIT
    fi
    """
}


// Write <outdir>/pipeline_info/run_info_<time>.json: parameters, pipeline commit, Nextflow version, command line.
def writeRunInfo() {
    def info = [
        pipeline     : workflow.manifest.name,
        version      : workflow.manifest.version,
        revision     : workflow.revision,
        commit       : workflow.commitId,
        run_name     : workflow.runName,
        session_id   : workflow.sessionId?.toString(),
        start        : workflow.start?.toString(),
        profile      : workflow.profile,
        nextflow     : nextflow.version.toString(),
        command_line : workflow.commandLine,
        params       : params.collectEntries { k, v -> [k, (v instanceof Number || v instanceof Boolean || v == null) ? v : v.toString()] }
    ]
    def dir = file("${params.outdir}/pipeline_info")
    dir.mkdirs()
    def stamp = new java.util.Date().format('yyyy-MM-dd_HH-mm-ss')
    file("${dir}/run_info_${stamp}.json").text = groovy.json.JsonOutput.prettyPrint(groovy.json.JsonOutput.toJson(info))
}

workflow {
    writeRunInfo()
    if (!params.project) {
        error "Missing required parameter: --project"
    }
    if (!params.qupath_bin) {
        error "Missing required parameter: --qupath_bin"
    }

    def projectFile = file(params.project)
    if (!projectFile.exists()) {
        error "Project file does not exist: ${params.project}"
    }

    def qupathExe = file(params.qupath_bin)
    if (!qupathExe.exists()) {
        error "QuPath binary does not exist: ${params.qupath_bin}"
    }

    def scriptParam = params.script.toString()
    def scriptCandidates = [
        file(scriptParam),
        file("${projectDir}/${scriptParam}")
    ]
    def scriptFile = scriptCandidates.find { candidate -> candidate.exists() }
    if (!scriptFile) {
        error "Groovy script does not exist: ${params.script} (tried: ${scriptCandidates*.toString().join(', ')})"
    }

    if (!(params.writer in ['auto', 'python', 'qupath'])) {
        error "writer must be auto, python or qupath, not: ${params.writer}"
    }

    def targetAnnotationNamesParam = params.get('target_annotation_names', '').toString()
    def downsampleParam = params.get('downsample', 1.0) as double
    def compressionTypeParam = params.get('compression_type', 'LZW').toString()
    def tileSizeParam = params.get('tile_size', 512) as int
    def numCpusParam = params.get('num_cpus', 36) as int
    def bigTiffParam = params.get('big_tiff', true) as boolean
    def buildPyramidParam = params.get('build_pyramid', true) as boolean

    if (downsampleParam <= 0) {
      error "downsample must be > 0"
    }
    if (tileSizeParam <= 0) {
      error "tile_size must be > 0"
    }
    if (numCpusParam <= 0) {
      error "num_cpus must be > 0"
    }

    // Step 1: read the images and annotations from the project
    DESCRIBE_PROJECT(
        channel.of(
            tuple(
                projectFile.toString(),
                qupathExe.toString(),
                "${projectDir}/bin/describe_project.groovy".toString(),
                targetAnnotationNamesParam
            )
        )
    )

    images = DESCRIBE_PROJECT.out.images
        .flatten()
        .map { json -> tuple(new groovy.json.JsonSlurper().parse(json), json) }
        .branch { info, _json ->
            python: params.writer != 'qupath' && (params.writer == 'python' || !info.qupath_only)
            qupath: true
        }

    // Step 2: one Python task per image. The real path is used so that the container can mount it.
    EXPORT_REGIONS(
        images.python.map { info, json ->
            if (info.qupath_only) {
                error "${info.image_name} cannot be exported with --writer python: ${info.qupath_only}"
            }
            tuple(info.image_name, json, file(info.image_path, glob: false).toRealPath())
        }
    )

    // Step 3: images that need QuPath
    image_names = images.qupath
        .map { info, _json -> info.image_name }
        .mix(EXPORT_REGIONS.out.unsupported.map { name, _flag -> name })
        .distinct()

    export_input = image_names.map { img_name ->
        tuple(
            projectFile.toString(),
            qupathExe.toString(),
            scriptFile.toString(),
            img_name,
            targetAnnotationNamesParam,
            downsampleParam,
            compressionTypeParam,
            tileSizeParam,
            numCpusParam,
            bigTiffParam,
            buildPyramidParam
        )
    }

    EXPORT_LARGE_ANNOTATION_REGIONS(export_input)
}
