// Write one JSON file per project image that has annotations to export.
// Each file holds the image location, the image metadata and the annotation outlines,
// so that export_regions.py can export the regions without QuPath.
//
// Usage: QuPath script -a <project.qpproj> -a <output_dir> -a <names> describe_project.groovy
//   <names>: comma-separated annotation names, or "" for all annotations.
//
// The project is only read. It is loaded here instead of with --project, because QuPath runs a
// script once for each image when --project is used without --image.

import com.google.gson.GsonBuilder
import qupath.lib.common.ColorTools
import qupath.lib.images.servers.ImageServerBuilder
import qupath.lib.projects.ProjectIO

import java.awt.image.BufferedImage
import java.nio.file.Files
import java.nio.file.Paths

def projectFile = new File(args[0])
def outputDir = new File(args[1])
def targetNames = (args.length > 2 ? args[2] : '').split(',').collect { it.trim() }.findAll { it }

outputDir.mkdirs()
def gson = new GsonBuilder().serializeSpecialFloatingPointValues().serializeNulls().setPrettyPrinting().create()
def project = ProjectIO.loadProject(projectFile, BufferedImage.class)
def entries = project.getImageList()
def nameCounts = entries.countBy { it.getImageName() }
int nWritten = 0

entries.each { entry ->
    def imageName = entry.getImageName()
    try {
        def annotations = entry.readHierarchy().getAnnotationObjects()
        def available = annotations.collect { it.getName() ?: '(unnamed)' }.unique()
        if (targetNames)
            annotations = annotations.findAll { a -> targetNames.any { it.equalsIgnoreCase(a.getName()) } }
        if (annotations.isEmpty()) {
            println "[SKIP] ${imageName}: no matching annotations. Available: ${available}"
            return
        }

        def builder = entry.getServerBuilder()
        def uris = builder.getURIs() as List
        def path = uris.size() == 1 && uris[0].getScheme() == 'file' ? Paths.get(new URI('file', null, uris[0].getPath(), null)) : null
        if (path != null && !Files.exists(path)) {
            println "[WARN] Skipping ${imageName}: image file not found: ${path}"
            return
        }

        // Only an image that QuPath opens directly from one file has the same pixels as that file.
        // Rotated, cropped, concatenated or otherwise transformed images use another builder class.
        String reason = null
        if (!(builder instanceof ImageServerBuilder.DefaultImageServerBuilder))
            reason = "image is transformed in QuPath (${builder.getClass().getSimpleName()})"
        else if (path == null)
            reason = 'image is not one local file'

        int series = 0
        if (reason == null) {
            def serverArgs = builder.getArgs() as List
            int i = serverArgs.indexOf('--series')
            if (i >= 0)
                series = serverArgs[i + 1] as int
        }

        // Metadata is stored in the project. Open the image only if it is missing.
        def metadata = builder.getMetadata().orElse(null)
        if (metadata == null) {
            def server = builder.build()
            metadata = server.getMetadata()
            server.close()
        }
        def cal = metadata.getPixelCalibration()

        def info = [
            entry_id       : entry.getID(),
            image_name     : imageName,
            duplicate_name : nameCounts[imageName] > 1,
            image_path     : path?.toString(),
            series         : series,
            qupath_only    : reason,
            width          : metadata.getWidth(),
            height         : metadata.getHeight(),
            size_z         : metadata.getSizeZ(),
            size_t         : metadata.getSizeT(),
            pixel_type     : metadata.getPixelType().toString().toLowerCase(),
            is_rgb         : metadata.isRGB(),
            pixel_width_um : cal.hasPixelSizeMicrons() ? cal.getPixelWidthMicrons() : null,
            pixel_height_um: cal.hasPixelSizeMicrons() ? cal.getPixelHeightMicrons() : null,
            channels       : metadata.getChannels().collect {
                [name: it.getName(), color: [ColorTools.red(it.getColor()), ColorTools.green(it.getColor()), ColorTools.blue(it.getColor())]]
            },
            annotations    : annotations.collect { a ->
                def roi = a.getROI()
                [
                    name: a.getName(),
                    x   : roi.getBoundsX(), y: roi.getBoundsY(),
                    w   : roi.getBoundsWidth(), h: roi.getBoundsHeight(),
                    z   : roi.getZ(), t: roi.getT(),
                    wkt : roi.isArea() ? roi.getGeometry().toText() : null
                ]
            }
        ]
        new File(outputDir, "${entry.getID()}.json").setText(gson.toJson(info), 'UTF-8')
        nWritten++
        println "[OK] ${imageName}: ${annotations.size()} annotation(s)${reason ? '. Needs the QuPath writer: ' + reason : ''}"
    } catch (Exception e) {
        println "[ERROR] ${imageName}: ${e}"
        e.printStackTrace()
        System.exit(1)
    }
}
println "Images to export: ${nWritten} of ${entries.size()}"
if (nWritten == 0) {
    println '[ERROR] Nothing to export. See the messages above.'
    System.exit(1)
}
