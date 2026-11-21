/* Check whether the Vulkan driver advertises import of the Intel decoder's
 * P010 DMA-BUF format, then optionally import and read synthetic frames.
 */
#define _POSIX_C_SOURCE 200809L
#include <gst/allocators/gstdmabuf.h>
#include <gst/app/gstappsink.h>
#include <gst/app/gstappsrc.h>
#include <gst/video/video.h>
#include <linux/dma-buf.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include <vulkan/vulkan.h>

#include "vulkan_p010_readback.h"

static int supports_p010(VkPhysicalDevice device)
{
    VkPhysicalDeviceExternalImageFormatInfo handle = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_EXTERNAL_IMAGE_FORMAT_INFO,
        .handleType = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
    };
    VkPhysicalDeviceImageDrmFormatModifierInfoEXT modifier = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_IMAGE_DRM_FORMAT_MODIFIER_INFO_EXT,
        .pNext = &handle,
        .drmFormatModifier = UINT64_C(0x0100000000000002),
        .sharingMode = VK_SHARING_MODE_EXCLUSIVE,
    };
    VkPhysicalDeviceImageFormatInfo2 request = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_IMAGE_FORMAT_INFO_2,
        .pNext = &modifier,
        .format = VK_FORMAT_G10X6_B10X6R10X6_2PLANE_420_UNORM_3PACK16,
        .type = VK_IMAGE_TYPE_2D,
        .tiling = VK_IMAGE_TILING_DRM_FORMAT_MODIFIER_EXT,
        .usage = VK_IMAGE_USAGE_SAMPLED_BIT,
    };
    VkExternalImageFormatProperties external = {
        .sType = VK_STRUCTURE_TYPE_EXTERNAL_IMAGE_FORMAT_PROPERTIES,
    };
    VkImageFormatProperties2 image = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_FORMAT_PROPERTIES_2,
        .pNext = &external,
    };
    if (vkGetPhysicalDeviceImageFormatProperties2(device, &request, &image) != VK_SUCCESS)
        return 0;
    VkExtent3D extent = image.imageFormatProperties.maxExtent;
    return (external.externalMemoryProperties.externalMemoryFeatures &
            VK_EXTERNAL_MEMORY_FEATURE_IMPORTABLE_BIT) &&
           extent.width >= 3840 && extent.height >= 2160;
}

static int expect_success(VkResult result, const char *operation)
{
    if (result != VK_SUCCESS)
        fprintf(stderr, "%s: Vulkan error %d\n", operation, result);
    return result == VK_SUCCESS;
}

static gboolean request_video_meta(GstAppSink *sink, GstQuery *query, gpointer user_data)
{
    (void)sink;
    (void)user_data;
    gst_query_add_allocation_meta(query, GST_VIDEO_META_API_TYPE, NULL);
    return TRUE;
}

static GstBuffer *make_p010_fixture(gboolean reversed)
{
    const size_t stride = FIXTURE_WIDTH * 2;
    const size_t luma_size = stride * FIXTURE_HEIGHT;
    GstBuffer *buffer = gst_buffer_new_allocate(NULL, luma_size * 3 / 2, NULL);
    GstMapInfo data;
    if (!buffer || !gst_buffer_map(buffer, &data, GST_MAP_WRITE)) {
        g_clear_pointer(&buffer, gst_buffer_unref);
        return NULL;
    }
    for (size_t y = 0; y < FIXTURE_HEIGHT; ++y) {
        for (size_t x = 0; x < FIXTURE_WIDTH; ++x) {
            size_t patch_index = x * FIXTURE_PATCH_COUNT / FIXTURE_WIDTH;
            if (reversed)
                patch_index = FIXTURE_PATCH_COUNT - 1 - patch_index;
            const unsigned int *patch = fixture_patches[patch_index];
            GST_WRITE_UINT16_LE(data.data + y * stride + x * 2, patch[0] << 6);
            if (!(y % 2) && !(x % 2)) {
                if (y >= 3 * FIXTURE_HEIGHT / 4)
                    patch = fixture_patches[FIXTURE_PATCH_COUNT - 1 - patch_index];
                guint8 *chroma = data.data + luma_size + (y / 2) * stride + x * 2;
                GST_WRITE_UINT16_LE(chroma, patch[1] << 6);
                GST_WRITE_UINT16_LE(chroma + 2, patch[2] << 6);
            }
        }
    }
    gst_buffer_unmap(buffer, &data);
    GST_BUFFER_PTS(buffer) = 0;
    GST_BUFFER_DURATION(buffer) = GST_SECOND / 50;
    return buffer;
}

static GPtrArray *encode_fixture(unsigned int frames)
{
    GError *error = NULL;
    GstElement *pipeline = gst_parse_launch(
        "appsrc name=source format=time ! vah265enc rate-control=cqp qpi=1 ! "
        "video/x-h265,stream-format=byte-stream,alignment=au ! appsink name=encoded sync=false",
        &error);
    if (!pipeline || error) {
        fprintf(stderr, "Could not set up HEVC fixture encoder: %s\n",
                error ? error->message : "unknown");
        g_clear_error(&error);
        g_clear_object(&pipeline);
        return NULL;
    }
    GstElement *source = gst_bin_get_by_name(GST_BIN(pipeline), "source");
    GstElement *sink = gst_bin_get_by_name(GST_BIN(pipeline), "encoded");
    GstBuffer *fixture = make_p010_fixture(FALSE);
    GstBuffer *reversed = frames > 1 ? make_p010_fixture(TRUE) : NULL;
    GPtrArray *samples = g_ptr_array_new_with_free_func((GDestroyNotify)gst_sample_unref);
    if (!source || !sink || !fixture || (frames > 1 && !reversed))
        goto done;
    GstCaps *caps = gst_caps_new_simple(
        "video/x-raw", "format", G_TYPE_STRING, "P010_10LE",
        "width", G_TYPE_INT, FIXTURE_WIDTH, "height", G_TYPE_INT, FIXTURE_HEIGHT,
        "framerate", GST_TYPE_FRACTION, 50, 1, "colorimetry", G_TYPE_STRING, "bt2100-hlg", NULL);
    gst_app_src_set_caps(GST_APP_SRC(source), caps);
    gst_caps_unref(caps);
    if (gst_element_set_state(pipeline, GST_STATE_PLAYING) == GST_STATE_CHANGE_FAILURE)
        goto done;
    for (unsigned int i = 0; i < frames; ++i) {
        GstBuffer *input = gst_buffer_copy(i % 2 ? reversed : fixture);
        if (!input)
            goto done;
        GST_BUFFER_PTS(input) = i * (GST_SECOND / 50);
        if (gst_app_src_push_buffer(GST_APP_SRC(source), input) != GST_FLOW_OK)
            goto done;
    }
    if (gst_app_src_end_of_stream(GST_APP_SRC(source)) != GST_FLOW_OK)
        goto done;
    for (unsigned int i = 0; i < frames; ++i) {
        GstSample *sample = gst_app_sink_try_pull_sample(GST_APP_SINK(sink), 5 * GST_SECOND);
        if (!sample)
            goto done;
        g_ptr_array_add(samples, sample);
    }

done:
    gst_element_set_state(pipeline, GST_STATE_NULL);
    g_clear_pointer(&fixture, gst_buffer_unref);
    g_clear_pointer(&reversed, gst_buffer_unref);
    g_clear_object(&sink);
    g_clear_object(&source);
    gst_object_unref(pipeline);
    if (samples->len != frames) {
        fprintf(stderr, "HEVC fixture encoder stopped after %u of %u frames\n",
                samples->len, frames);
        g_clear_pointer(&samples, g_ptr_array_unref);
    }
    return samples;
}

static int create_compute_device(VkPhysicalDevice physical, VkDevice *device, uint32_t *queue_family)
{
    uint32_t queue_count = 0;
    vkGetPhysicalDeviceQueueFamilyProperties(physical, &queue_count, NULL);
    VkQueueFamilyProperties *queues = calloc(queue_count, sizeof *queues);
    if (!queues)
        return 0;
    vkGetPhysicalDeviceQueueFamilyProperties(physical, &queue_count, queues);
    uint32_t family = 0;
    while (family < queue_count && !(queues[family].queueFlags & VK_QUEUE_COMPUTE_BIT))
        ++family;
    free(queues);
    if (family == queue_count)
        return 0;
    const float priority = 1.0f;
    VkDeviceQueueCreateInfo queue = {
        .sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
        .queueFamilyIndex = family, .queueCount = 1, .pQueuePriorities = &priority,
    };
    const char *extensions[] = {
        VK_KHR_EXTERNAL_MEMORY_FD_EXTENSION_NAME, VK_EXT_EXTERNAL_MEMORY_DMA_BUF_EXTENSION_NAME,
        VK_EXT_IMAGE_DRM_FORMAT_MODIFIER_EXTENSION_NAME, VK_EXT_QUEUE_FAMILY_FOREIGN_EXTENSION_NAME,
    };
    VkDeviceCreateInfo create = {
        .sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO,
        .queueCreateInfoCount = 1, .pQueueCreateInfos = &queue,
        .enabledExtensionCount = sizeof extensions / sizeof extensions[0],
        .ppEnabledExtensionNames = extensions,
    };
    *queue_family = family;
    return expect_success(vkCreateDevice(physical, &create, NULL, device), "vkCreateDevice");
}

static int probe_frame(VkPhysicalDevice physical, VkDevice device, uint32_t family,
                       P010Readback *readback, GstSample *sample, GskRenderer *renderer,
                       const char *snapshot, unsigned int passes, unsigned int frame, gboolean verbose)
{
    int verified = 0, fd = -1;
    VkImage image = VK_NULL_HANDLE;
    VkDeviceMemory memory = VK_NULL_HANDLE;
    GstBuffer *buffer = gst_sample_get_buffer(sample);
    GstVideoMeta *meta = gst_buffer_get_video_meta(buffer);
    if (!meta || meta->n_planes != 2 || gst_buffer_n_memory(buffer) != 1 ||
        meta->width != FIXTURE_WIDTH || meta->height != FIXTURE_HEIGHT ||
        meta->stride[0] < 2 * FIXTURE_WIDTH || meta->stride[1] < 2 * FIXTURE_WIDTH) {
        fprintf(stderr, "Unexpected dimensions or plane layout for the P010 fixture\n");
        goto done;
    }
    const GstStructure *caps = gst_caps_get_structure(gst_sample_get_caps(sample), 0);
    const char *colour = gst_structure_get_string(caps, "colorimetry");
    GstVideoColorimetry colorimetry;
    if (!colour || !gst_video_colorimetry_from_string(&colorimetry, colour) ||
        !gst_video_colorimetry_matches(&colorimetry, GST_VIDEO_COLORIMETRY_BT2100_HLG)) {
        fprintf(stderr, "Expected limited-range BT.2020 HLG decoder output\n");
        goto done;
    }
    GstMemory *surface = gst_buffer_peek_memory(buffer, 0);
    if (!gst_is_dmabuf_memory(surface))
        goto done;
    fd = dup(gst_dmabuf_memory_get_fd(surface));
    if (fd < 0)
        goto done;

    /* Wait for any implicit producer write fence before the Vulkan read. */
    struct dma_buf_export_sync_file fence = {.flags = DMA_BUF_SYNC_READ};
    if (ioctl(fd, DMA_BUF_IOCTL_EXPORT_SYNC_FILE, &fence) < 0) {
        perror("Export DMA-BUF read fence");
        goto done;
    }
    struct pollfd wait = {.fd = fence.fd, .events = POLLIN};
    int ready = poll(&wait, 1, 5000);
    close(fence.fd);
    if (ready != 1 || !(wait.revents & POLLIN) || (wait.revents & POLLERR)) {
        fprintf(stderr, "DMA-BUF producer fence did not signal successfully\n");
        goto done;
    }

    gsize offset;
    gst_memory_get_sizes(surface, &offset, NULL);
    VkSubresourceLayout planes[] = {
        {.offset = offset + meta->offset[0], .rowPitch = (VkDeviceSize)meta->stride[0]},
        {.offset = offset + meta->offset[1], .rowPitch = (VkDeviceSize)meta->stride[1]},
    };
    const VkFormat p010 = VK_FORMAT_G10X6_B10X6R10X6_2PLANE_420_UNORM_3PACK16;
    VkFormat views[] = {p010, VK_FORMAT_R10X6_UNORM_PACK16, VK_FORMAT_R10X6G10X6_UNORM_2PACK16};
    VkImageFormatListCreateInfo view_formats = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_FORMAT_LIST_CREATE_INFO,
        .viewFormatCount = sizeof views / sizeof views[0], .pViewFormats = views,
    };
    VkExternalMemoryImageCreateInfo external = {
        .sType = VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_IMAGE_CREATE_INFO, .pNext = &view_formats,
        .handleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
    };
    VkImageDrmFormatModifierExplicitCreateInfoEXT layout = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_DRM_FORMAT_MODIFIER_EXPLICIT_CREATE_INFO_EXT,
        .pNext = &external, .drmFormatModifier = UINT64_C(0x0100000000000002),
        .drmFormatModifierPlaneCount = 2, .pPlaneLayouts = planes,
    };
    VkImageCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO, .pNext = &layout,
        .flags = VK_IMAGE_CREATE_MUTABLE_FORMAT_BIT,
        .imageType = VK_IMAGE_TYPE_2D, .format = p010,
        .extent = {meta->width, meta->height, 1},
        .mipLevels = 1, .arrayLayers = 1, .samples = VK_SAMPLE_COUNT_1_BIT,
        .tiling = VK_IMAGE_TILING_DRM_FORMAT_MODIFIER_EXT, .usage = VK_IMAGE_USAGE_SAMPLED_BIT,
        .sharingMode = VK_SHARING_MODE_EXCLUSIVE, .initialLayout = VK_IMAGE_LAYOUT_UNDEFINED,
    };
    if (!expect_success(vkCreateImage(device, &info, NULL, &image), "vkCreateImage"))
        goto done;

    PFN_vkGetMemoryFdPropertiesKHR get_fd_properties =
        (PFN_vkGetMemoryFdPropertiesKHR)vkGetDeviceProcAddr(device, "vkGetMemoryFdPropertiesKHR");
    VkMemoryFdPropertiesKHR fd_properties = {.sType = VK_STRUCTURE_TYPE_MEMORY_FD_PROPERTIES_KHR};
    if (!get_fd_properties ||
        !expect_success(get_fd_properties(device, external.handleTypes, fd, &fd_properties),
                        "vkGetMemoryFdPropertiesKHR"))
        goto done;
    VkMemoryRequirements requirements;
    vkGetImageMemoryRequirements(device, image, &requirements);
    uint32_t compatible = requirements.memoryTypeBits & fd_properties.memoryTypeBits;
    if (!compatible) {
        fprintf(stderr, "No Vulkan memory type matches the P010 DMA-BUF\n");
        goto done;
    }
    uint32_t type = 0;
    while (!(compatible & (UINT32_C(1) << type)))
        ++type;
    VkMemoryDedicatedAllocateInfo dedicated = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO, .image = image,
    };
    VkImportMemoryFdInfoKHR import = {
        .sType = VK_STRUCTURE_TYPE_IMPORT_MEMORY_FD_INFO_KHR, .pNext = &dedicated,
        .handleType = external.handleTypes, .fd = fd,
    };
    VkMemoryAllocateInfo allocation = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .pNext = &import,
        .allocationSize = requirements.size, .memoryTypeIndex = type,
    };
    if (!expect_success(vkAllocateMemory(device, &allocation, NULL, &memory), "DMA-BUF import"))
        goto done;
    fd = -1; /* Vulkan owns the duplicated descriptor after successful allocation. */
    if (!expect_success(vkBindImageMemory(device, image, memory, 0), "vkBindImageMemory"))
        goto done;
    if (verbose)
        printf("Vulkan bound a %ux%u P010 DMA-BUF with plane strides %d and %d\n",
               meta->width, meta->height, meta->stride[0], meta->stride[1]);
    verified = read_p010(physical, device, family, readback, image, renderer, snapshot,
                         passes, frame, verbose) == 0;


done:
    vkDestroyImage(device, image, NULL);
    vkFreeMemory(device, memory, NULL);
    if (fd >= 0)
        close(fd);
    return verified;
}

static int probe_sequence(VkPhysicalDevice physical, const char *shader_path,
                          const char *snapshot, unsigned int frames)
{
    unsigned int completed = 0;
    GPtrArray *encoded = encode_fixture(frames);
    if (!encoded)
        return 0;
    GstElement *sink = NULL, *source = NULL;
    GtkWidget *window = NULL;
    GskRenderer *renderer = NULL;
    VkDevice device = VK_NULL_HANDLE;
    P010Readback readback = {0};
    uint32_t family;
    GError *error = NULL;
    GstElement *pipeline = gst_parse_launch(
        "appsrc name=source format=time ! h265parse ! vah265dec ! "
        "video/x-raw(memory:DMABuf),format=DMA_DRM,"
        "drm-format=P010:0x0100000000000002 ! appsink name=frame sync=false emit-signals=true max-buffers=4",
        &error);
    if (!pipeline || error) {
        fprintf(stderr, "Could not set up VA decoder: %s\n", error ? error->message : "unknown");
        g_clear_error(&error);
        goto done;
    }
    sink = gst_bin_get_by_name(GST_BIN(pipeline), "frame");
    source = gst_bin_get_by_name(GST_BIN(pipeline), "source");
    if (!sink || !source)
        goto done;
    GstSample *first_sample = g_ptr_array_index(encoded, 0);
    gst_app_src_set_caps(GST_APP_SRC(source), gst_sample_get_caps(first_sample));
    g_signal_connect(sink, "propose-allocation", G_CALLBACK(request_video_meta), NULL);
    if (!create_compute_device(physical, &device, &family))
        goto done;
    if (snapshot) {
        if (!gtk_init_check()) {
            fprintf(stderr, "GTK readback needs a display\n");
            goto done;
        }
        window = gtk_window_new();
        gtk_widget_realize(window);
        renderer = gtk_native_get_renderer(GTK_NATIVE(window));
        if (!renderer) {
            fprintf(stderr, "GTK did not initialize a renderer\n");
            goto done;
        }
        printf("GTK renderer: %s\n", G_OBJECT_TYPE_NAME(renderer));
    }
    if (create_p010_readback(physical, device, family, shader_path, renderer != NULL,
                             &readback) != EXIT_SUCCESS)
        goto done;
    if (gst_element_set_state(pipeline, GST_STATE_PLAYING) == GST_STATE_CHANGE_FAILURE)
        goto done;
    gint64 started = g_get_monotonic_time();
    for (unsigned int i = 0; i < frames; ++i) {
        GstSample *sample = g_ptr_array_index(encoded, i);
        GstBuffer *input = gst_buffer_ref(gst_sample_get_buffer(sample));
        if (gst_app_src_push_buffer(GST_APP_SRC(source), input) != GST_FLOW_OK)
            goto done;
    }
    if (gst_app_src_end_of_stream(GST_APP_SRC(source)) != GST_FLOW_OK)
        goto done;

    GstClockTime first_timestamp = GST_CLOCK_TIME_NONE;
    for (unsigned int i = 0; i < frames; ++i) {
        GstSample *sample = gst_app_sink_try_pull_sample(GST_APP_SINK(sink), 5 * GST_SECOND);
        if (!sample) {
            fprintf(stderr, "VA pipeline stopped after %u frames\n", completed);
            goto done;
        }
        GstClockTime timestamp = GST_BUFFER_PTS(gst_sample_get_buffer(sample));
        if (i == 0)
            first_timestamp = timestamp;
        GstClockTime expected = first_timestamp + i * (GST_SECOND / 50);
        gboolean last = i + 1 == frames;
        if (!GST_CLOCK_TIME_IS_VALID(timestamp) || timestamp != expected) {
            fprintf(stderr, "Unexpected timestamp at decoded frame %u: %" GST_TIME_FORMAT "\n",
                    i, GST_TIME_ARGS(timestamp));
            gst_sample_unref(sample);
            goto done;
        }
        int ok = probe_frame(physical, device, family, &readback, sample, renderer,
                             last ? snapshot : NULL, frames == 1 ? 60 : 1, i, last);
        gst_sample_unref(sample);
        if (!ok)
            goto done;
        ++completed;
    }
    if (frames > 1) {
        double seconds = (g_get_monotonic_time() - started) / 1000000.0;
        printf("%u decoded and tone-mapped frames%s in %.3f seconds (%.1f frames/s)\n",
               completed, renderer ? " rendered in GTK" : "", seconds, completed / seconds);
    }

done:
    if (pipeline)
        gst_element_set_state(pipeline, GST_STATE_NULL);
    if (window)
        gtk_window_destroy(GTK_WINDOW(window));
    if (device) {
        destroy_p010_readback(device, &readback);
        vkDestroyDevice(device, NULL);
    }
    g_ptr_array_unref(encoded);
    g_clear_object(&source);
    g_clear_object(&sink);
    g_clear_object(&pipeline);
    return completed == frames;
}

int main(int argc, char **argv)
{
    unsigned int frames = 1;
    if (argc > 3) {
        char *end = NULL;
        guint64 requested = g_ascii_strtoull(argv[3], &end, 10);
        if (!argv[3][0] || *end || requested < 1 || requested > 300) {
            fprintf(stderr, "Frame count must be between 1 and 300\n");
            return EXIT_FAILURE;
        }
        frames = (unsigned int)requested;
    }
    const char *snapshot = argc > 2 && g_strcmp0(argv[2], "-") ? argv[2] : NULL;
    gst_init(NULL, NULL);
    VkApplicationInfo app = {
        .sType = VK_STRUCTURE_TYPE_APPLICATION_INFO,
        .apiVersion = VK_API_VERSION_1_2,
    };
    VkInstanceCreateInfo create = {
        .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO,
        .pApplicationInfo = &app,
    };
    VkInstance instance;
    if (vkCreateInstance(&create, NULL, &instance) != VK_SUCCESS)
        return EXIT_FAILURE;

    int supported = 0;
    uint32_t count = 0;
    VkPhysicalDevice *devices = NULL;
    if (vkEnumeratePhysicalDevices(instance, &count, NULL) == VK_SUCCESS && count)
        devices = calloc(count, sizeof *devices);
    if (devices && vkEnumeratePhysicalDevices(instance, &count, devices) == VK_SUCCESS) {
        for (uint32_t i = 0; i < count; ++i) {
            VkPhysicalDeviceProperties properties;
            vkGetPhysicalDeviceProperties(devices[i], &properties);
            if (properties.vendorID != 0x8086 ||
                properties.deviceType != VK_PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU)
                continue;
            int importable = supports_p010(devices[i]);
            printf("%s: sampled 2160p P010 DMA-BUF import advertised: %s\n",
                   properties.deviceName, importable ? "yes" : "no");
            supported |= importable && (argc < 2 || probe_sequence(devices[i], argv[1], snapshot, frames));
            if (supported)
                break;
        }
    }
    free(devices);
    vkDestroyInstance(instance, NULL);
    return supported ? EXIT_SUCCESS : EXIT_FAILURE;
}
