/* Compute readback for the synthetic P010 DMA-BUF import probe.
 * The producer must have finished writing before read_p010 is called.
 */
#ifndef LIMEGROVE_TEST_P010_READBACK_H
#define LIMEGROVE_TEST_P010_READBACK_H

#include <gtk/gtk.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <vulkan/vulkan.h>

#include "../native/vulkan_hlg.h"

enum { FIXTURE_WIDTH = 3840, FIXTURE_HEIGHT = 2160, FIXTURE_PATCH_COUNT = 6 };
static const unsigned int fixture_patches[FIXTURE_PATCH_COUNT][3] = {
    {64, 512, 512}, {350, 440, 600}, {502, 512, 512},
    {660, 596, 412}, {721, 512, 512}, {940, 512, 512},
};

static uint32_t *p010_load_shader(const char *path, size_t *size)
{
    FILE *file = fopen(path, "rb");
    if (!file)
        return NULL;
    uint32_t *code = NULL;
    if (!fseek(file, 0, SEEK_END)) {
        long length = ftell(file);
        if (length > 0 && !(length % sizeof(*code)) && !fseek(file, 0, SEEK_SET)) {
            code = malloc((size_t)length);
            if (code && fread(code, 1, (size_t)length, file) == (size_t)length) {
                *size = (size_t)length;
            } else {
                free(code);
                code = NULL;
            }
        }
    }
    fclose(file);
    return code;
}

typedef struct {
    VkImage image;
    VkDeviceMemory memory;
    VkImageView view;
    VkSubresourceLayout layout;
} SdrImage;

static const guint32 sdr_fourcc = GST_MAKE_FOURCC('A', 'B', '2', '4');

static void destroy_sdr_image(VkDevice device, SdrImage *output)
{
    vkDestroyImageView(device, output->view, NULL);
    vkDestroyImage(device, output->image, NULL);
    vkFreeMemory(device, output->memory, NULL);
}

static VkResult create_sdr_image(VkPhysicalDevice physical, VkDevice device,
                                 SdrImage *output, const uint64_t *drm_modifier)
{
    gboolean exportable = drm_modifier != NULL;
    VkImageDrmFormatModifierListCreateInfoEXT modifier = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_DRM_FORMAT_MODIFIER_LIST_CREATE_INFO_EXT,
        .drmFormatModifierCount = 1,
        .pDrmFormatModifiers = drm_modifier,
    };
    VkExternalMemoryImageCreateInfo external = {
        .sType = VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_IMAGE_CREATE_INFO,
        .pNext = &modifier,
        .handleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
    };
    VkImageCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO,
        .pNext = exportable ? &external : NULL,
        .imageType = VK_IMAGE_TYPE_2D,
        .format = VK_FORMAT_R8G8B8A8_UNORM,
        .extent = {FIXTURE_WIDTH, FIXTURE_HEIGHT, 1},
        .mipLevels = 1,
        .arrayLayers = 1,
        .samples = VK_SAMPLE_COUNT_1_BIT,
        .tiling = exportable ? VK_IMAGE_TILING_DRM_FORMAT_MODIFIER_EXT : VK_IMAGE_TILING_OPTIMAL,
        .usage = VK_IMAGE_USAGE_STORAGE_BIT,
        .sharingMode = VK_SHARING_MODE_EXCLUSIVE,
    };
    VkPhysicalDeviceExternalImageFormatInfo handle_info = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_EXTERNAL_IMAGE_FORMAT_INFO,
        .handleType = external.handleTypes,
    };
    VkPhysicalDeviceImageDrmFormatModifierInfoEXT modifier_info = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_IMAGE_DRM_FORMAT_MODIFIER_INFO_EXT,
        .pNext = &handle_info,
        .drmFormatModifier = exportable ? *drm_modifier : 0,
        .sharingMode = info.sharingMode,
    };
    VkPhysicalDeviceImageFormatInfo2 request = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_IMAGE_FORMAT_INFO_2,
        .pNext = exportable ? &modifier_info : NULL,
        .format = info.format,
        .type = info.imageType,
        .tiling = info.tiling,
        .usage = info.usage,
    };
    VkExternalImageFormatProperties external_properties = {
        .sType = VK_STRUCTURE_TYPE_EXTERNAL_IMAGE_FORMAT_PROPERTIES,
    };
    VkImageFormatProperties2 properties = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_FORMAT_PROPERTIES_2,
        .pNext = exportable ? &external_properties : NULL,
    };
    VkResult result = vkGetPhysicalDeviceImageFormatProperties2(physical, &request, &properties);
    if (result != VK_SUCCESS)
        return result;
    VkExtent3D max = properties.imageFormatProperties.maxExtent;
    if (max.width < FIXTURE_WIDTH || max.height < FIXTURE_HEIGHT ||
        (exportable && !(external_properties.externalMemoryProperties.externalMemoryFeatures &
                         VK_EXTERNAL_MEMORY_FEATURE_EXPORTABLE_BIT)))
        return VK_ERROR_FORMAT_NOT_SUPPORTED;
    result = vkCreateImage(device, &info, NULL, &output->image);
    if (result != VK_SUCCESS)
        return result;
    VkMemoryRequirements requirements;
    vkGetImageMemoryRequirements(device, output->image, &requirements);
    if (!requirements.memoryTypeBits)
        return VK_ERROR_FEATURE_NOT_PRESENT;
    uint32_t type = 0;
    while (!(requirements.memoryTypeBits & (UINT32_C(1) << type)))
        ++type;
    VkMemoryDedicatedAllocateInfo dedicated = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO,
        .image = output->image,
    };
    VkExportMemoryAllocateInfo handle = {
        .sType = VK_STRUCTURE_TYPE_EXPORT_MEMORY_ALLOCATE_INFO,
        .pNext = &dedicated,
        .handleTypes = external.handleTypes,
    };
    VkMemoryAllocateInfo allocation = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
        .pNext = exportable ? (const void *)&handle : &dedicated,
        .allocationSize = requirements.size,
        .memoryTypeIndex = type,
    };
    result = vkAllocateMemory(device, &allocation, NULL, &output->memory);
    if (result != VK_SUCCESS)
        return result;
    result = vkBindImageMemory(device, output->image, output->memory, 0);
    if (result != VK_SUCCESS)
        return result;
    if (exportable) {
        VkImageSubresource plane = {VK_IMAGE_ASPECT_MEMORY_PLANE_0_BIT_EXT, 0, 0};
        vkGetImageSubresourceLayout(device, output->image, &plane, &output->layout);
    }
    VkImageViewCreateInfo view = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO,
        .image = output->image,
        .viewType = VK_IMAGE_VIEW_TYPE_2D,
        .format = info.format,
        .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1},
    };
    return vkCreateImageView(device, &view, NULL, &output->view);
}

static void close_texture_fd(gpointer data)
{
    close(GPOINTER_TO_INT(data));
}

static GdkTexture *import_sdr_texture(VkDevice device, const SdrImage *export, uint64_t modifier)
{
    GdkDisplay *display = gdk_display_get_default();
    if (export->layout.offset > G_MAXUINT || export->layout.rowPitch > G_MAXUINT) {
        fprintf(stderr, "Exported SDR DMA-BUF layout is too large for GDK\n");
        return NULL;
    }
    PFN_vkGetMemoryFdKHR get_fd = (PFN_vkGetMemoryFdKHR)vkGetDeviceProcAddr(device, "vkGetMemoryFdKHR");
    VkMemoryGetFdInfoKHR info = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_GET_FD_INFO_KHR,
        .memory = export->memory,
        .handleType = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
    };
    int fd;
    if (!get_fd || get_fd(device, &info, &fd) != VK_SUCCESS) {
        fprintf(stderr, "Could not export the Vulkan SDR image as a DMA-BUF\n");
        return NULL;
    }
    GdkDmabufTextureBuilder *builder = gdk_dmabuf_texture_builder_new();
    gdk_dmabuf_texture_builder_set_display(builder, display);
    gdk_dmabuf_texture_builder_set_width(builder, FIXTURE_WIDTH);
    gdk_dmabuf_texture_builder_set_height(builder, FIXTURE_HEIGHT);
    gdk_dmabuf_texture_builder_set_fourcc(builder, sdr_fourcc);
    gdk_dmabuf_texture_builder_set_modifier(builder, modifier);
    gdk_dmabuf_texture_builder_set_color_state(builder, gdk_color_state_get_srgb());
    gdk_dmabuf_texture_builder_set_n_planes(builder, 1);
    gdk_dmabuf_texture_builder_set_fd(builder, 0, fd);
    gdk_dmabuf_texture_builder_set_offset(builder, 0, (unsigned int)export->layout.offset);
    gdk_dmabuf_texture_builder_set_stride(builder, 0, (unsigned int)export->layout.rowPitch);
    GError *error = NULL;
    GdkTexture *texture = gdk_dmabuf_texture_builder_build(
        builder, close_texture_fd, GINT_TO_POINTER(fd), &error);
    g_object_unref(builder);
    if (!texture) {
        fprintf(stderr, "GDK could not import the SDR DMA-BUF: %s\n",
                error ? error->message : "unknown");
        g_clear_error(&error);
        close(fd);
    }
    return texture;
}

static gboolean render_sdr_texture(GskRenderer *renderer, GdkTexture *texture,
                                  const uint32_t *rgba, const char *filename)
{
    graphene_rect_t bounds = GRAPHENE_RECT_INIT(0, 0, 640, 360);
    GskRenderNode *node = gsk_texture_node_new(texture, &bounds);
    GdkTexture *image = gsk_renderer_render_texture(renderer, node, &bounds);
    gsk_render_node_unref(node);
    if (!image) {
        fprintf(stderr, "GTK could not render the SDR DMA-BUF\n");
        return FALSE;
    }
    if (!filename) {
        g_object_unref(image);
        return TRUE;
    }

    GdkTextureDownloader *download = gdk_texture_downloader_new(image);
    gdk_texture_downloader_set_format(download, GDK_MEMORY_R8G8B8A8);
    gdk_texture_downloader_set_color_state(download, gdk_color_state_get_srgb());
    gsize rendered_stride;
    GBytes *rendered = gdk_texture_downloader_download_bytes(download, &rendered_stride);
    const guint8 *data = g_bytes_get_data(rendered, NULL);
    gboolean matches = TRUE;
    for (unsigned int i = 0; i < FIXTURE_PATCH_COUNT; ++i) {
        unsigned int image_x = 640 * (2 * i + 1) / (2 * FIXTURE_PATCH_COUNT);
        uint32_t input = rgba[i];
        const guint8 *pixel = data + 180 * rendered_stride + image_x * 4;
        for (unsigned int channel = 0; channel < 4; ++channel) {
            int expected = (input >> (channel * 8)) & 255;
            if (abs((int)pixel[channel] - expected) > 2)
                matches = FALSE;
        }
    }
    gboolean saved = matches && gdk_texture_save_to_png(image, filename);
    g_bytes_unref(rendered);
    gdk_texture_downloader_free(download);
    g_object_unref(image);
    if (!saved)
        fprintf(stderr, "%s\n", matches ? "Could not save the GTK readback"
                                         : "GTK SDR render changed the sampled output colours");
    else
        puts("GTK SDR DMA-BUF render matched all six GPU output patches within two codes");
    return saved;
}

enum { PATCH_SAMPLE_COUNT = FIXTURE_PATCH_COUNT * 3, CHROMA_EDGE_SAMPLE_COUNT = 16 };
static const VkDeviceSize readback_size =
    (PATCH_SAMPLE_COUNT + FIXTURE_PATCH_COUNT + CHROMA_EDGE_SAMPLE_COUNT) * sizeof(uint32_t);

typedef struct {
    VkSampler sampler;
    VkSampler chroma_sampler;
    VkBuffer result;
    VkDeviceMemory memory;
    void *mapped;
    VkDescriptorSetLayout set_layout;
    VkDescriptorPool descriptors;
    VkDescriptorSet set;
    VkPipelineLayout pipeline_layout;
    VkPipeline pipeline;
    VkCommandPool commands;
    VkCommandBuffer command;
    VkFence fence;
    VkQueue queue;
    SdrImage scratch_image;
    uint64_t export_modifier;
} P010Readback;

static VkResult find_export_modifier(VkPhysicalDevice physical, VkDevice device, uint64_t *modifier)
{
    GdkDisplay *display = gdk_display_get_default();
    GdkDmabufFormats *formats = gdk_display_get_dmabuf_formats(display);
    const uint64_t candidates[] = {UINT64_C(0x0100000000000002), 0};
    VkResult result = VK_ERROR_FORMAT_NOT_SUPPORTED;
    for (size_t i = 0; i < G_N_ELEMENTS(candidates); ++i) {
        if (!gdk_dmabuf_formats_contains(formats, sdr_fourcc, candidates[i]))
            continue;
        SdrImage image = {0};
        result = create_sdr_image(physical, device, &image, &candidates[i]);
        destroy_sdr_image(device, &image);
        if (result == VK_SUCCESS) {
            *modifier = candidates[i];
            printf("GTK SDR DMA-BUF format: AB24:0x%016" PRIx64 "\n", *modifier);
            break;
        }
    }
    return result;
}

static void destroy_p010_readback(VkDevice device, P010Readback *readback)
{
    vkDestroyFence(device, readback->fence, NULL);
    vkDestroyCommandPool(device, readback->commands, NULL);
    vkDestroyPipeline(device, readback->pipeline, NULL);
    vkDestroyPipelineLayout(device, readback->pipeline_layout, NULL);
    vkDestroyDescriptorPool(device, readback->descriptors, NULL);
    vkDestroyDescriptorSetLayout(device, readback->set_layout, NULL);
    vkDestroyBuffer(device, readback->result, NULL);
    if (readback->mapped)
        vkUnmapMemory(device, readback->memory);
    vkFreeMemory(device, readback->memory, NULL);
    vkDestroySampler(device, readback->chroma_sampler, NULL);
    vkDestroySampler(device, readback->sampler, NULL);
    destroy_sdr_image(device, &readback->scratch_image);
}

#define CHECK_P010(call) do { \
    VkResult result_code = (call); \
    if (result_code != VK_SUCCESS) { \
        fprintf(stderr, "%s failed (%d)\n", #call, result_code); \
        goto cleanup; \
    } \
} while (0)

static int create_p010_readback(VkPhysicalDevice physical, VkDevice device, uint32_t queue_family,
                                const char *shader_path, gboolean render, P010Readback *readback)
{
    VkShaderModule shader = VK_NULL_HANDLE;
    int status = EXIT_FAILURE;

    VkSamplerCreateInfo sampler_info = {
        .sType = VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO,
        .magFilter = VK_FILTER_NEAREST,
        .minFilter = VK_FILTER_NEAREST,
        .addressModeU = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,
        .addressModeV = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,
    };
    CHECK_P010(vkCreateSampler(device, &sampler_info, NULL, &readback->sampler));
    if (limegrove_hlg_has_linear_chroma(physical)) {
        sampler_info.magFilter = sampler_info.minFilter = VK_FILTER_LINEAR;
        CHECK_P010(vkCreateSampler(device, &sampler_info, NULL, &readback->chroma_sampler));
    } else {
        fprintf(stderr, "Linear filtering is unavailable for the Intel Y chroma view\n");
    }

    VkBufferCreateInfo buffer_info = {
        .sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO,
        .size = readback_size,
        .usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT,
        .sharingMode = VK_SHARING_MODE_EXCLUSIVE,
    };
    CHECK_P010(vkCreateBuffer(device, &buffer_info, NULL, &readback->result));
    VkMemoryRequirements requirements;
    vkGetBufferMemoryRequirements(device, readback->result, &requirements);
    VkPhysicalDeviceMemoryProperties properties;
    vkGetPhysicalDeviceMemoryProperties(physical, &properties);
    VkMemoryPropertyFlags host_flags =
        VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
    uint32_t memory_type = 0;
    while (memory_type < properties.memoryTypeCount) {
        if ((requirements.memoryTypeBits & (UINT32_C(1) << memory_type)) &&
            (properties.memoryTypes[memory_type].propertyFlags & host_flags) == host_flags)
            break;
        ++memory_type;
    }
    if (memory_type == properties.memoryTypeCount) {
        fprintf(stderr, "No host-coherent readback memory type\n");
        goto cleanup;
    }
    VkMemoryAllocateInfo memory_info = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
        .allocationSize = requirements.size,
        .memoryTypeIndex = memory_type,
    };
    CHECK_P010(vkAllocateMemory(device, &memory_info, NULL, &readback->memory));
    CHECK_P010(vkBindBufferMemory(device, readback->result, readback->memory, 0));

    VkDescriptorSetLayoutBinding bindings[] = {
        {0, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
        {1, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
        {2, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
        {3, VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
    };
    VkDescriptorSetLayoutCreateInfo set_info = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO,
        .bindingCount = G_N_ELEMENTS(bindings),
        .pBindings = bindings,
    };
    CHECK_P010(vkCreateDescriptorSetLayout(device, &set_info, NULL, &readback->set_layout));
    VkDescriptorPoolSize sizes[] = {
        {VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 2},
        {VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 1},
        {VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, 1},
    };
    VkDescriptorPoolCreateInfo descriptor_info = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO,
        .maxSets = 1,
        .poolSizeCount = G_N_ELEMENTS(sizes),
        .pPoolSizes = sizes,
    };
    CHECK_P010(vkCreateDescriptorPool(device, &descriptor_info, NULL, &readback->descriptors));
    VkDescriptorSetAllocateInfo set_allocation = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO,
        .descriptorPool = readback->descriptors,
        .descriptorSetCount = 1,
        .pSetLayouts = &readback->set_layout,
    };
    CHECK_P010(vkAllocateDescriptorSets(device, &set_allocation, &readback->set));
    size_t code_size;
    uint32_t *code = p010_load_shader(shader_path, &code_size);
    if (!code) {
        fprintf(stderr, "Could not read SPIR-V shader\n");
        goto cleanup;
    }
    VkShaderModuleCreateInfo shader_info = {
        .sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO,
        .codeSize = code_size,
        .pCode = code,
    };
    VkResult shader_result = vkCreateShaderModule(device, &shader_info, NULL, &shader);
    free(code);
    CHECK_P010(shader_result);

    const VkPushConstantRange push = {
        VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(LimegroveChromaSampling),
    };
    VkPipelineLayoutCreateInfo layout_info = {
        .sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO,
        .setLayoutCount = 1,
        .pSetLayouts = &readback->set_layout,
        .pushConstantRangeCount = 1,
        .pPushConstantRanges = &push,
    };
    CHECK_P010(vkCreatePipelineLayout(device, &layout_info, NULL, &readback->pipeline_layout));
    VkComputePipelineCreateInfo pipeline_info = {
        .sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO,
        .stage = {
            .sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO,
            .stage = VK_SHADER_STAGE_COMPUTE_BIT,
            .module = shader,
            .pName = "main",
        },
        .layout = readback->pipeline_layout,
    };
    CHECK_P010(vkCreateComputePipelines(device, VK_NULL_HANDLE, 1, &pipeline_info, NULL, &readback->pipeline));

    VkCommandPoolCreateInfo command_info = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
        .queueFamilyIndex = queue_family,
    };
    CHECK_P010(vkCreateCommandPool(device, &command_info, NULL, &readback->commands));
    VkCommandBufferAllocateInfo command_allocation = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO,
        .commandPool = readback->commands,
        .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY,
        .commandBufferCount = 1,
    };
    CHECK_P010(vkAllocateCommandBuffers(device, &command_allocation, &readback->command));
    VkFenceCreateInfo fence_info = {.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    CHECK_P010(vkCreateFence(device, &fence_info, NULL, &readback->fence));
    CHECK_P010(vkMapMemory(device, readback->memory, 0, readback_size, 0, &readback->mapped));
    vkGetDeviceQueue(device, queue_family, 0, &readback->queue);
    if (render)
        CHECK_P010(find_export_modifier(physical, device, &readback->export_modifier));
    else
        CHECK_P010(create_sdr_image(physical, device, &readback->scratch_image, NULL));
    status = EXIT_SUCCESS;

cleanup:
    vkDestroyShaderModule(device, shader, NULL);
    return status;
}

static gboolean verify_chroma_edges(const uint32_t *edges, LimegroveChromaSampling sampling,
                                    gboolean verbose)
{
    const float offsets[] = {sampling.x_offset, sampling.y_offset};
    for (unsigned int axis = 0; axis < G_N_ELEMENTS(offsets); ++axis) {
        const uint32_t *before = edges + axis * 8;
        const uint32_t *after = before + 4;
        for (unsigned int channel = 0; channel < 2; ++channel) {
            int step = (int)after[channel] - (int)before[channel];
            if (abs(step) < 32) {
                fprintf(stderr, "Chroma edge fixture lost its input step\n");
                return FALSE;
            }
            for (unsigned int pixel = 0; pixel < 2; ++pixel) {
                float weight = sampling.interpolate ? 0.5f * (1 + pixel - offsets[axis])
                                                    : (float)pixel;
                float expected = before[channel] + weight * step;
                uint32_t actual = (pixel == 0 ? before : after)[channel + 2];
                if (verbose)
                    printf("Chroma edge axis %u pixel %u channel %u: %u (expected %.1f)\n",
                           axis, pixel, channel, actual, expected);
                if (actual - expected > 3 || expected - actual > 3) {
                    fprintf(stderr, "Chroma edge reconstruction did not match the declared site\n");
                    return FALSE;
                }
            }
        }
    }
    return TRUE;
}

static int read_p010(VkPhysicalDevice physical, VkDevice device, uint32_t queue_family,
                     P010Readback *readback, VkImage image, GskRenderer *renderer,
                     const char *snapshot, unsigned int passes, unsigned int frame, gboolean verbose)
{
    const unsigned int tolerance = 4;
    const LimegroveChromaSampling modes[] = {
        {0.0f, 0.5f, 1}, {0.5f, 0.5f, 1}, {0.0f, 0.0f, 1}, {0.5f, 0.0f, 1},
        {0.0f, 1.0f, 1}, {0.5f, 1.0f, 1}, {0.0f, 0.0f, 0},
    };
    LimegroveChromaSampling sampling = modes[frame < G_N_ELEMENTS(modes) ? frame : 0];
    sampling.interpolate = sampling.interpolate && readback->chroma_sampler != VK_NULL_HANDLE;
    gboolean reversed = frame % 2;
    VkImageView view = VK_NULL_HANDLE, chroma_view = VK_NULL_HANDLE;
    SdrImage export = {0};
    const SdrImage *target = renderer ? &export : &readback->scratch_image;
    int status = EXIT_FAILURE;

    // The last submission completed before returning to the caller.
    CHECK_P010(vkResetCommandPool(device, readback->commands, 0));
    CHECK_P010(vkResetFences(device, 1, &readback->fence));

    VkImageViewCreateInfo view_info = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO,
        .image = image,
        .viewType = VK_IMAGE_VIEW_TYPE_2D,
        .format = VK_FORMAT_R10X6_UNORM_PACK16,
        .subresourceRange = {VK_IMAGE_ASPECT_PLANE_0_BIT, 0, 1, 0, 1},
    };
    CHECK_P010(vkCreateImageView(device, &view_info, NULL, &view));
    view_info.format = VK_FORMAT_R10X6G10X6_UNORM_2PACK16;
    view_info.subresourceRange.aspectMask = VK_IMAGE_ASPECT_PLANE_1_BIT;
    CHECK_P010(vkCreateImageView(device, &view_info, NULL, &chroma_view));
    if (renderer)
        CHECK_P010(create_sdr_image(physical, device, &export, &readback->export_modifier));

    VkDescriptorImageInfo source_image = {readback->sampler, view, VK_IMAGE_LAYOUT_GENERAL};
    VkSampler chroma_sampler = sampling.interpolate ? readback->chroma_sampler : readback->sampler;
    VkDescriptorImageInfo chroma_image = {chroma_sampler, chroma_view, VK_IMAGE_LAYOUT_GENERAL};
    VkDescriptorImageInfo target_image = {VK_NULL_HANDLE, target->view, VK_IMAGE_LAYOUT_GENERAL};
    VkDescriptorBufferInfo output = {readback->result, 0, readback_size};
    VkWriteDescriptorSet writes[] = {
        {
            .sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET,
            .dstSet = readback->set,
            .dstBinding = 0,
            .descriptorCount = 1,
            .descriptorType = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER,
            .pImageInfo = &source_image,
        },
        {
            .sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET,
            .dstSet = readback->set,
            .dstBinding = 1,
            .descriptorCount = 1,
            .descriptorType = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER,
            .pImageInfo = &chroma_image,
        },
        {
            .sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET,
            .dstSet = readback->set,
            .dstBinding = 2,
            .descriptorCount = 1,
            .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
            .pBufferInfo = &output,
        },
        {
            .sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET,
            .dstSet = readback->set,
            .dstBinding = 3,
            .descriptorCount = 1,
            .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_IMAGE,
            .pImageInfo = &target_image,
        },
    };
    vkUpdateDescriptorSets(device, G_N_ELEMENTS(writes), writes, 0, NULL);

    VkCommandBufferBeginInfo begin = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
        .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT,
    };
    CHECK_P010(vkBeginCommandBuffer(readback->command, &begin));
    VkImageMemoryBarrier acquire = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
        .dstAccessMask = VK_ACCESS_SHADER_READ_BIT,
        .oldLayout = VK_IMAGE_LAYOUT_GENERAL,
        .newLayout = VK_IMAGE_LAYOUT_GENERAL,
        .srcQueueFamilyIndex = VK_QUEUE_FAMILY_FOREIGN_EXT,
        .dstQueueFamilyIndex = queue_family,
        .image = image,
        .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1},
    };
    vkCmdPipelineBarrier(readback->command, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT,
                         VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 0, NULL, 0, NULL, 1, &acquire);
    VkImageMemoryBarrier prepare_target = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
        .dstAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
        .oldLayout = VK_IMAGE_LAYOUT_UNDEFINED,
        .newLayout = VK_IMAGE_LAYOUT_GENERAL,
        .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .image = target->image,
        .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1},
    };
    vkCmdPipelineBarrier(readback->command, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT,
                         VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 0, NULL, 0, NULL, 1,
                         &prepare_target);
    vkCmdBindPipeline(readback->command, VK_PIPELINE_BIND_POINT_COMPUTE, readback->pipeline);
    vkCmdBindDescriptorSets(readback->command, VK_PIPELINE_BIND_POINT_COMPUTE, readback->pipeline_layout,
                            0, 1, &readback->set, 0, NULL);
    vkCmdPushConstants(readback->command, readback->pipeline_layout, VK_SHADER_STAGE_COMPUTE_BIT,
                       0, sizeof sampling, &sampling);
    VkMemoryBarrier serialize_writes = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_BARRIER,
        .srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
        .dstAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
    };
    for (unsigned int pass = 0; pass < passes; ++pass) {
        if (pass)
            vkCmdPipelineBarrier(readback->command, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                                 VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 1, &serialize_writes,
                                 0, NULL, 0, NULL);
        vkCmdDispatch(readback->command, (FIXTURE_WIDTH + 15) / 16, (FIXTURE_HEIGHT + 7) / 8, 1);
    }
    if (renderer) {
        VkImageMemoryBarrier release_target = prepare_target;
        release_target.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT;
        release_target.dstAccessMask = 0;
        release_target.oldLayout = VK_IMAGE_LAYOUT_GENERAL;
        release_target.srcQueueFamilyIndex = queue_family;
        release_target.dstQueueFamilyIndex = VK_QUEUE_FAMILY_FOREIGN_EXT;
        vkCmdPipelineBarrier(readback->command, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                             VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, 0, 0, NULL, 0, NULL, 1,
                             &release_target);
    }
    VkImageMemoryBarrier release = acquire;
    release.srcAccessMask = VK_ACCESS_SHADER_READ_BIT;
    release.dstAccessMask = 0;
    release.srcQueueFamilyIndex = queue_family;
    release.dstQueueFamilyIndex = VK_QUEUE_FAMILY_FOREIGN_EXT;
    vkCmdPipelineBarrier(readback->command, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                         VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, 0, 0, NULL, 0, NULL, 1, &release);
    VkBufferMemoryBarrier host_read = {
        .sType = VK_STRUCTURE_TYPE_BUFFER_MEMORY_BARRIER,
        .srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
        .dstAccessMask = VK_ACCESS_HOST_READ_BIT,
        .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .buffer = readback->result,
        .size = readback_size,
    };
    vkCmdPipelineBarrier(readback->command, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                         VK_PIPELINE_STAGE_HOST_BIT, 0, 0, NULL, 1, &host_read, 0, NULL);
    CHECK_P010(vkEndCommandBuffer(readback->command));

    VkSubmitInfo submit = {
        .sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
        .commandBufferCount = 1,
        .pCommandBuffers = &readback->command,
    };
    struct timespec started, finished;
    if (clock_gettime(CLOCK_MONOTONIC, &started) != 0)
        goto cleanup;
    CHECK_P010(vkQueueSubmit(readback->queue, 1, &submit, readback->fence));
    VkResult waited = vkWaitForFences(device, 1, &readback->fence, VK_TRUE, UINT64_MAX);
    if (waited != VK_SUCCESS) {
        vkQueueWaitIdle(readback->queue);
        CHECK_P010(waited);
    }

    if (clock_gettime(CLOCK_MONOTONIC, &finished) != 0)
        goto cleanup;
    double seconds = (finished.tv_sec - started.tv_sec) +
                     (finished.tv_nsec - started.tv_nsec) / 1000000000.0;
    if (verbose && seconds > 0.0)
        printf("%u full-frame GPU passes in %.3f seconds (%.1f frames/s)\n",
               (unsigned int)passes, seconds, passes / seconds);

    const uint32_t *pixels = readback->mapped;
    status = EXIT_SUCCESS;
    if (!verify_chroma_edges(pixels + PATCH_SAMPLE_COUNT + FIXTURE_PATCH_COUNT, sampling, verbose))
        status = EXIT_FAILURE;
    for (unsigned int i = 0; i < FIXTURE_PATCH_COUNT; ++i) {
        if (verbose)
            printf("Patch %u Y/Cb/Cr:", i + 1);
        unsigned int index = reversed ? FIXTURE_PATCH_COUNT - 1 - i : i;
        for (unsigned int component = 0; component < 3; ++component) {
            unsigned int actual = pixels[3 * index + component];
            unsigned int expected = fixture_patches[i][component];
            if (verbose)
                printf(" %u (expected %u)", actual, expected);
            if (actual < expected - tolerance || actual > expected + tolerance)
                status = EXIT_FAILURE;
        }
        if (verbose)
            putchar('\n');
    }
    unsigned int luma_levels[FIXTURE_PATCH_COUNT];
    /* Reference sRGB codes calculated from the fixture's nominal YCbCr values.
     * Allow for the encoder's small contribution to chroma error. */
    const int reference_rgb[FIXTURE_PATCH_COUNT][3] = {
        {0, 0, 0}, {144, 67, 38}, {130, 130, 130},
        {132, 211, 255}, {215, 215, 215}, {255, 255, 255},
    };
    const int rgb_tolerance[FIXTURE_PATCH_COUNT] = {3, 5, 3, 5, 3, 3};
    for (unsigned int i = 0; i < FIXTURE_PATCH_COUNT; ++i) {
        unsigned int index = reversed ? FIXTURE_PATCH_COUNT - 1 - i : i;
        uint32_t rgba = pixels[PATCH_SAMPLE_COUNT + index];
        unsigned int red = rgba & 255, green = (rgba >> 8) & 255, blue = (rgba >> 16) & 255;
        if (verbose)
            printf("Patch %u SDR RGB: %u %u %u\n", i + 1, red, green, blue);
        luma_levels[i] = 2126 * red + 7152 * green + 722 * blue;
        if ((rgba >> 24) != 255 || (i && luma_levels[i] <= luma_levels[i - 1]))
            status = EXIT_FAILURE;
        if (abs((int)red - reference_rgb[i][0]) > rgb_tolerance[i] ||
            abs((int)green - reference_rgb[i][1]) > rgb_tolerance[i] ||
            abs((int)blue - reference_rgb[i][2]) > rgb_tolerance[i])
            status = EXIT_FAILURE;
    }
    if (luma_levels[0] > 10000 || luma_levels[FIXTURE_PATCH_COUNT - 1] < 2500000 ||
        luma_levels[FIXTURE_PATCH_COUNT - 1] - luma_levels[FIXTURE_PATCH_COUNT - 2] < 100000)
        status = EXIT_FAILURE;
    if (renderer && status == EXIT_SUCCESS) {
        GdkTexture *texture = import_sdr_texture(device, &export, readback->export_modifier);
        if (!texture || !render_sdr_texture(renderer, texture, pixels + PATCH_SAMPLE_COUNT, snapshot))
            status = EXIT_FAILURE;
        g_clear_object(&texture);
    }

cleanup:
    destroy_sdr_image(device, &export);
    vkDestroyImageView(device, chroma_view, NULL);
    vkDestroyImageView(device, view, NULL);
    if (status != EXIT_SUCCESS)
        fprintf(stderr, "P010 import or SDR readback did not verify\n");
    return status;
}

#undef CHECK_P010

#endif
