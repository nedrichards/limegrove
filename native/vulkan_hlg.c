#define _POSIX_C_SOURCE 200809L

#include "vulkan_hlg.h"

#include <fcntl.h>
#include <linux/dma-buf.h>
#include <poll.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include <vulkan/vulkan.h>

static const uint32_t shader_code[] =
#include "hlg_spirv.h"
;

static const VkFormat p010_views[] = {
    VK_FORMAT_G10X6_B10X6R10X6_2PLANE_420_UNORM_3PACK16,
    VK_FORMAT_R10X6_UNORM_PACK16,
    VK_FORMAT_R10X6G10X6_UNORM_2PACK16,
};
static const VkFormat sdr_format = VK_FORMAT_R8G8B8A8_UNORM;
static const VkExternalMemoryHandleTypeFlagBits dmabuf = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT;

typedef struct {
    VkImage image;
    VkDeviceMemory memory;
    VkImageView views[2];
} FrameImage;

struct LimegroveHlg {
    uint32_t width, height, family;
    uint64_t output_modifier;
    VkInstance instance;
    VkPhysicalDevice physical;
    VkDevice device;
    VkQueue queue;
    PFN_vkGetMemoryFdPropertiesKHR get_fd_properties;
    PFN_vkGetMemoryFdKHR get_fd;
    VkSampler sampler;
    VkSampler chroma_sampler;
    VkDescriptorSetLayout set_layout;
    VkDescriptorPool descriptors;
    VkDescriptorSet set;
    VkPipelineLayout pipeline_layout;
    VkPipeline pipeline;
    VkCommandPool commands;
    VkCommandBuffer command;
    VkFence fence;
};

static gboolean check_result(VkResult result, const char *operation)
{
    if (result != VK_SUCCESS)
        g_debug("%s failed (%d)", operation, result);
    return result == VK_SUCCESS;
}

#define CHECK(call) check_result((call), #call)

static gboolean supports_format(VkPhysicalDevice device, uint32_t width, uint32_t height,
                                 VkFormat format, uint64_t modifier, VkImageUsageFlags usage,
                                 VkImageCreateFlags flags, VkExternalMemoryFeatureFlagBits feature)
{
    VkImageFormatListCreateInfo views = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_FORMAT_LIST_CREATE_INFO,
        .viewFormatCount = G_N_ELEMENTS(p010_views), .pViewFormats = p010_views,
    };
    VkPhysicalDeviceExternalImageFormatInfo handle = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_EXTERNAL_IMAGE_FORMAT_INFO,
        .pNext = (flags & VK_IMAGE_CREATE_MUTABLE_FORMAT_BIT) ? &views : NULL,
        .handleType = dmabuf,
    };
    VkPhysicalDeviceImageDrmFormatModifierInfoEXT layout = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_IMAGE_DRM_FORMAT_MODIFIER_INFO_EXT,
        .pNext = &handle, .drmFormatModifier = modifier,
        .sharingMode = VK_SHARING_MODE_EXCLUSIVE,
    };
    VkPhysicalDeviceImageFormatInfo2 query = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_IMAGE_FORMAT_INFO_2,
        .pNext = &layout, .format = format, .type = VK_IMAGE_TYPE_2D,
        .tiling = VK_IMAGE_TILING_DRM_FORMAT_MODIFIER_EXT, .usage = usage, .flags = flags,
    };
    VkExternalImageFormatProperties external = {
        .sType = VK_STRUCTURE_TYPE_EXTERNAL_IMAGE_FORMAT_PROPERTIES,
    };
    VkImageFormatProperties2 properties = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_FORMAT_PROPERTIES_2, .pNext = &external,
    };
    if (vkGetPhysicalDeviceImageFormatProperties2(device, &query, &properties) != VK_SUCCESS)
        return FALSE;
    VkExtent3D extent = properties.imageFormatProperties.maxExtent;
    return extent.width >= width && extent.height >= height &&
           (external.externalMemoryProperties.externalMemoryFeatures & feature);
}

static gboolean init_device(LimegroveHlg *hlg, VkPhysicalDevice physical)
{
    uint32_t count = 0;
    vkGetPhysicalDeviceQueueFamilyProperties(physical, &count, NULL);
    g_autofree VkQueueFamilyProperties *queues = g_new(VkQueueFamilyProperties, count);
    vkGetPhysicalDeviceQueueFamilyProperties(physical, &count, queues);
    uint32_t family = 0;
    while (family < count && !(queues[family].queueFlags & VK_QUEUE_COMPUTE_BIT))
        ++family;
    if (family == count)
        return FALSE;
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
        .enabledExtensionCount = G_N_ELEMENTS(extensions), .ppEnabledExtensionNames = extensions,
    };
    if (!CHECK(vkCreateDevice(physical, &create, NULL, &hlg->device)))
        return FALSE;
    hlg->physical = physical;
    hlg->family = family;
    vkGetDeviceQueue(hlg->device, family, 0, &hlg->queue);
    hlg->get_fd_properties = (PFN_vkGetMemoryFdPropertiesKHR)
        vkGetDeviceProcAddr(hlg->device, "vkGetMemoryFdPropertiesKHR");
    hlg->get_fd = (PFN_vkGetMemoryFdKHR)vkGetDeviceProcAddr(hlg->device, "vkGetMemoryFdKHR");
    return hlg->get_fd_properties && hlg->get_fd;
}

static gboolean init_compute(LimegroveHlg *hlg)
{
    VkDevice device = hlg->device;
    VkSamplerCreateInfo sampler_info = {
        .sType = VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO, .magFilter = VK_FILTER_NEAREST,
        .minFilter = VK_FILTER_NEAREST, .addressModeU = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,
        .addressModeV = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,
    };
    VkDescriptorSetLayoutBinding bindings[] = {
        {0, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
        {1, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
        {3, VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL},
    };
    VkDescriptorSetLayoutCreateInfo set_info = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO,
        .bindingCount = G_N_ELEMENTS(bindings), .pBindings = bindings,
    };
    VkDescriptorPoolSize sizes[] = {
        {VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 2}, {VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, 1},
    };
    VkDescriptorPoolCreateInfo pool_info = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO,
        .maxSets = 1, .poolSizeCount = G_N_ELEMENTS(sizes), .pPoolSizes = sizes,
    };
    const VkPushConstantRange push = {
        VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(LimegroveChromaSampling),
    };
    VkPipelineLayoutCreateInfo layout_info = {
        .sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO,
        .setLayoutCount = 1, .pSetLayouts = &hlg->set_layout,
        .pushConstantRangeCount = 1, .pPushConstantRanges = &push,
    };
    if (!CHECK(vkCreateSampler(device, &sampler_info, NULL, &hlg->sampler)) ||
        !CHECK(vkCreateDescriptorSetLayout(device, &set_info, NULL, &hlg->set_layout)) ||
        !CHECK(vkCreateDescriptorPool(device, &pool_info, NULL, &hlg->descriptors)) ||
        !CHECK(vkCreatePipelineLayout(device, &layout_info, NULL, &hlg->pipeline_layout)))
        return FALSE;
    if (limegrove_hlg_has_linear_chroma(hlg->physical)) {
        sampler_info.magFilter = sampler_info.minFilter = VK_FILTER_LINEAR;
        VkSampler sampler;
        if (CHECK(vkCreateSampler(device, &sampler_info, NULL, &sampler)))
            hlg->chroma_sampler = sampler;
    }

    VkDescriptorSetAllocateInfo sets = {
        .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO, .descriptorPool = hlg->descriptors,
        .descriptorSetCount = 1, .pSetLayouts = &hlg->set_layout,
    };
    VkCommandPoolCreateInfo command_pool = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO, .queueFamilyIndex = hlg->family,
    };
    if (!CHECK(vkAllocateDescriptorSets(device, &sets, &hlg->set)) ||
        !CHECK(vkCreateCommandPool(device, &command_pool, NULL, &hlg->commands)))
        return FALSE;
    VkCommandBufferAllocateInfo command = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = hlg->commands,
        .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = 1,
    };
    VkFenceCreateInfo fence = {.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    if (!CHECK(vkAllocateCommandBuffers(device, &command, &hlg->command)) ||
        !CHECK(vkCreateFence(device, &fence, NULL, &hlg->fence)))
        return FALSE;

    VkShaderModule shader;
    VkShaderModuleCreateInfo module = {
        .sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO,
        .codeSize = sizeof shader_code, .pCode = shader_code,
    };
    if (!CHECK(vkCreateShaderModule(device, &module, NULL, &shader)))
        return FALSE;
    VkComputePipelineCreateInfo pipeline = {
        .sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO,
        .stage = {
            .sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO,
            .stage = VK_SHADER_STAGE_COMPUTE_BIT, .module = shader, .pName = "main",
        },
        .layout = hlg->pipeline_layout,
    };
    gboolean ok = CHECK(vkCreateComputePipelines(device, VK_NULL_HANDLE, 1, &pipeline, NULL,
                                               &hlg->pipeline));
    vkDestroyShaderModule(device, shader, NULL);
    return ok;
}

LimegroveHlg *limegrove_hlg_new(uint32_t width, uint32_t height, uint64_t output_modifier)
{
    if (!width || !height || width > G_MAXINT / 2 || width % 2 || height % 2)
        return NULL;
    LimegroveHlg *hlg = g_new0(LimegroveHlg, 1);
    hlg->width = width;
    hlg->height = height;
    hlg->output_modifier = output_modifier;
    g_autofree VkPhysicalDevice *devices = NULL;
    VkApplicationInfo application = {
        .sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .apiVersion = VK_API_VERSION_1_2,
    };
    VkInstanceCreateInfo create = {
        .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &application,
    };
    if (!CHECK(vkCreateInstance(&create, NULL, &hlg->instance)))
        goto failed;
    uint32_t count = 0;
    if (!CHECK(vkEnumeratePhysicalDevices(hlg->instance, &count, NULL)) || !count)
        goto failed;
    devices = g_new(VkPhysicalDevice, count);
    if (!CHECK(vkEnumeratePhysicalDevices(hlg->instance, &count, devices)))
        goto failed;
    for (uint32_t i = 0; i < count; ++i) {
        VkPhysicalDeviceProperties properties;
        vkGetPhysicalDeviceProperties(devices[i], &properties);
        if (properties.apiVersion < VK_API_VERSION_1_2 || properties.vendorID != 0x8086 ||
            properties.deviceType != VK_PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU)
            continue;
        if (supports_format(devices[i], width, height, p010_views[0], LIMEGROVE_INTEL_Y_MODIFIER,
                            VK_IMAGE_USAGE_SAMPLED_BIT, VK_IMAGE_CREATE_MUTABLE_FORMAT_BIT,
                            VK_EXTERNAL_MEMORY_FEATURE_IMPORTABLE_BIT) &&
            supports_format(devices[i], width, height, sdr_format, output_modifier,
                            VK_IMAGE_USAGE_STORAGE_BIT, 0, VK_EXTERNAL_MEMORY_FEATURE_EXPORTABLE_BIT) &&
            init_device(hlg, devices[i]) && init_compute(hlg))
            return hlg;
        if (hlg->device)
            break;
    }

failed:
    limegrove_hlg_free(hlg);
    return NULL;
}

void limegrove_hlg_free(LimegroveHlg *hlg)
{
    if (!hlg)
        return;
    VkDevice device = hlg->device;
    if (device) {
        vkDestroyFence(device, hlg->fence, NULL);
        vkDestroyCommandPool(device, hlg->commands, NULL);
        vkDestroyPipeline(device, hlg->pipeline, NULL);
        vkDestroyPipelineLayout(device, hlg->pipeline_layout, NULL);
        vkDestroyDescriptorPool(device, hlg->descriptors, NULL);
        vkDestroyDescriptorSetLayout(device, hlg->set_layout, NULL);
        vkDestroySampler(device, hlg->chroma_sampler, NULL);
        vkDestroySampler(device, hlg->sampler, NULL);
        vkDestroyDevice(device, NULL);
    }
    vkDestroyInstance(hlg->instance, NULL);
    g_free(hlg);
}

static void release_image(VkDevice device, const FrameImage *frame)
{
    vkDestroyImageView(device, frame->views[1], NULL);
    vkDestroyImageView(device, frame->views[0], NULL);
    vkDestroyImage(device, frame->image, NULL);
    vkFreeMemory(device, frame->memory, NULL);
}

static gboolean create_view(VkDevice device, VkImage image, VkFormat format,
                            VkImageAspectFlags aspect, VkImageView *view)
{
    VkImageViewCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO, .image = image,
        .viewType = VK_IMAGE_VIEW_TYPE_2D, .format = format,
        .subresourceRange = {aspect, 0, 1, 0, 1},
    };
    return CHECK(vkCreateImageView(device, &info, NULL, view));
}

static gboolean bind_image(LimegroveHlg *hlg, FrameImage *frame, int *import_fd, VkDeviceSize *size)
{
    VkMemoryRequirements requirements;
    vkGetImageMemoryRequirements(hlg->device, frame->image, &requirements);
    uint32_t compatible = requirements.memoryTypeBits;
    if (import_fd) {
        VkMemoryFdPropertiesKHR fd_properties = {
            .sType = VK_STRUCTURE_TYPE_MEMORY_FD_PROPERTIES_KHR,
        };
        if (!CHECK(hlg->get_fd_properties(hlg->device, dmabuf, *import_fd, &fd_properties)))
            return FALSE;
        compatible &= fd_properties.memoryTypeBits;
    }
    if (!compatible)
        return FALSE;
    uint32_t type = 0;
    while (!(compatible & (UINT32_C(1) << type)))
        ++type;
    VkMemoryDedicatedAllocateInfo dedicated = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO, .image = frame->image,
    };
    VkImportMemoryFdInfoKHR import = {
        .sType = VK_STRUCTURE_TYPE_IMPORT_MEMORY_FD_INFO_KHR, .pNext = &dedicated,
        .handleType = dmabuf, .fd = import_fd ? *import_fd : -1,
    };
    VkExportMemoryAllocateInfo export = {
        .sType = VK_STRUCTURE_TYPE_EXPORT_MEMORY_ALLOCATE_INFO, .pNext = &dedicated,
        .handleTypes = dmabuf,
    };
    VkMemoryAllocateInfo allocation = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
        .pNext = import_fd ? (const void *)&import : &export,
        .allocationSize = requirements.size, .memoryTypeIndex = type,
    };
    if (!CHECK(vkAllocateMemory(hlg->device, &allocation, NULL, &frame->memory)))
        return FALSE;
    if (import_fd)
        *import_fd = -1; /* The Vulkan allocation now owns the duplicate. */
    if (size)
        *size = allocation.allocationSize;
    return CHECK(vkBindImageMemory(hlg->device, frame->image, frame->memory, 0));
}

static gboolean import_source(LimegroveHlg *hlg, int *fd, const size_t offsets[2],
                              const int strides[2], FrameImage *source)
{
    VkSubresourceLayout planes[] = {
        {.offset = offsets[0], .rowPitch = (VkDeviceSize)strides[0]},
        {.offset = offsets[1], .rowPitch = (VkDeviceSize)strides[1]},
    };
    VkImageFormatListCreateInfo view_formats = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_FORMAT_LIST_CREATE_INFO,
        .viewFormatCount = G_N_ELEMENTS(p010_views), .pViewFormats = p010_views,
    };
    VkExternalMemoryImageCreateInfo external = {
        .sType = VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_IMAGE_CREATE_INFO,
        .pNext = &view_formats, .handleTypes = dmabuf,
    };
    VkImageDrmFormatModifierExplicitCreateInfoEXT layout = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_DRM_FORMAT_MODIFIER_EXPLICIT_CREATE_INFO_EXT,
        .pNext = &external, .drmFormatModifier = LIMEGROVE_INTEL_Y_MODIFIER,
        .drmFormatModifierPlaneCount = G_N_ELEMENTS(planes), .pPlaneLayouts = planes,
    };
    VkImageCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO, .pNext = &layout,
        .flags = VK_IMAGE_CREATE_MUTABLE_FORMAT_BIT,
        .imageType = VK_IMAGE_TYPE_2D, .format = p010_views[0],
        .extent = {hlg->width, hlg->height, 1},
        .mipLevels = 1, .arrayLayers = 1, .samples = VK_SAMPLE_COUNT_1_BIT,
        .tiling = VK_IMAGE_TILING_DRM_FORMAT_MODIFIER_EXT, .usage = VK_IMAGE_USAGE_SAMPLED_BIT,
        .sharingMode = VK_SHARING_MODE_EXCLUSIVE,
    };
    return CHECK(vkCreateImage(hlg->device, &info, NULL, &source->image)) &&
           bind_image(hlg, source, fd, NULL) &&
           create_view(hlg->device, source->image, p010_views[1], VK_IMAGE_ASPECT_PLANE_0_BIT,
                       &source->views[0]) &&
           create_view(hlg->device, source->image, p010_views[2], VK_IMAGE_ASPECT_PLANE_1_BIT,
                       &source->views[1]);
}

static gboolean create_target(LimegroveHlg *hlg, FrameImage *target, VkDeviceSize *size)
{
    VkImageDrmFormatModifierListCreateInfoEXT modifier = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_DRM_FORMAT_MODIFIER_LIST_CREATE_INFO_EXT,
        .drmFormatModifierCount = 1, .pDrmFormatModifiers = &hlg->output_modifier,
    };
    VkExternalMemoryImageCreateInfo external = {
        .sType = VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_IMAGE_CREATE_INFO,
        .pNext = &modifier, .handleTypes = dmabuf,
    };
    VkImageCreateInfo info = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO, .pNext = &external,
        .imageType = VK_IMAGE_TYPE_2D, .format = sdr_format,
        .extent = {hlg->width, hlg->height, 1},
        .mipLevels = 1, .arrayLayers = 1, .samples = VK_SAMPLE_COUNT_1_BIT,
        .tiling = VK_IMAGE_TILING_DRM_FORMAT_MODIFIER_EXT, .usage = VK_IMAGE_USAGE_STORAGE_BIT,
        .sharingMode = VK_SHARING_MODE_EXCLUSIVE,
    };
    return CHECK(vkCreateImage(hlg->device, &info, NULL, &target->image)) &&
           bind_image(hlg, target, NULL, size) &&
           create_view(hlg->device, target->image, sdr_format, VK_IMAGE_ASPECT_COLOR_BIT,
                       &target->views[0]);
}

static gboolean wait_for_producer(int fd)
{
    struct dma_buf_export_sync_file fence = {.flags = DMA_BUF_SYNC_READ};
    if (ioctl(fd, DMA_BUF_IOCTL_EXPORT_SYNC_FILE, &fence) < 0)
        return FALSE;
    struct pollfd wait = {.fd = fence.fd, .events = POLLIN};
    int ready = poll(&wait, 1, 2000);
    close(fence.fd);
    return ready == 1 && (wait.revents & POLLIN) && !(wait.revents & POLLERR);
}

static gboolean render(LimegroveHlg *hlg, const FrameImage *source, const FrameImage *target,
                       LimegroveChromaSampling sampling)
{
    VkCommandBuffer command = hlg->command;
    if (!CHECK(vkResetCommandPool(hlg->device, hlg->commands, 0)) ||
        !CHECK(vkResetFences(hlg->device, 1, &hlg->fence)))
        return FALSE;
    sampling.interpolate = sampling.interpolate && hlg->chroma_sampler != VK_NULL_HANDLE;
    VkSampler chroma_sampler = sampling.interpolate ? hlg->chroma_sampler : hlg->sampler;
    VkDescriptorImageInfo images[] = {
        {hlg->sampler, source->views[0], VK_IMAGE_LAYOUT_GENERAL},
        {chroma_sampler, source->views[1], VK_IMAGE_LAYOUT_GENERAL},
        {VK_NULL_HANDLE, target->views[0], VK_IMAGE_LAYOUT_GENERAL},
    };
    VkWriteDescriptorSet writes[] = {
        {
            .sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, .dstSet = hlg->set,
            .dstBinding = 0, .descriptorCount = 1,
            .descriptorType = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, .pImageInfo = &images[0],
        },
        {
            .sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, .dstSet = hlg->set,
            .dstBinding = 1, .descriptorCount = 1,
            .descriptorType = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, .pImageInfo = &images[1],
        },
        {
            .sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, .dstSet = hlg->set,
            .dstBinding = 3, .descriptorCount = 1,
            .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, .pImageInfo = &images[2],
        },
    };
    vkUpdateDescriptorSets(hlg->device, G_N_ELEMENTS(writes), writes, 0, NULL);
    VkCommandBufferBeginInfo begin = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
        .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT,
    };
    if (!CHECK(vkBeginCommandBuffer(command, &begin)))
        return FALSE;
    VkImageMemoryBarrier barriers[] = {
        {
            .sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
            .dstAccessMask = VK_ACCESS_SHADER_READ_BIT,
            .oldLayout = VK_IMAGE_LAYOUT_GENERAL, .newLayout = VK_IMAGE_LAYOUT_GENERAL,
            .srcQueueFamilyIndex = VK_QUEUE_FAMILY_FOREIGN_EXT, .dstQueueFamilyIndex = hlg->family,
            .image = source->image, .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1},
        },
        {
            .sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
            .dstAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
            .oldLayout = VK_IMAGE_LAYOUT_UNDEFINED, .newLayout = VK_IMAGE_LAYOUT_GENERAL,
            .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED, .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
            .image = target->image, .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1},
        },
    };
    vkCmdPipelineBarrier(command, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                         0, 0, NULL, 0, NULL, G_N_ELEMENTS(barriers), barriers);
    vkCmdBindPipeline(command, VK_PIPELINE_BIND_POINT_COMPUTE, hlg->pipeline);
    vkCmdBindDescriptorSets(command, VK_PIPELINE_BIND_POINT_COMPUTE, hlg->pipeline_layout,
                            0, 1, &hlg->set, 0, NULL);
    vkCmdPushConstants(command, hlg->pipeline_layout, VK_SHADER_STAGE_COMPUTE_BIT,
                       0, sizeof sampling, &sampling);
    vkCmdDispatch(command, (hlg->width + 15) / 16, (hlg->height + 7) / 8, 1);
    for (size_t i = 0; i < G_N_ELEMENTS(barriers); ++i) {
        barriers[i].srcAccessMask = barriers[i].dstAccessMask;
        barriers[i].dstAccessMask = 0;
        barriers[i].oldLayout = VK_IMAGE_LAYOUT_GENERAL;
        barriers[i].srcQueueFamilyIndex = hlg->family;
        barriers[i].dstQueueFamilyIndex = VK_QUEUE_FAMILY_FOREIGN_EXT;
    }
    vkCmdPipelineBarrier(command, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT,
                         0, 0, NULL, 0, NULL, G_N_ELEMENTS(barriers), barriers);
    if (!CHECK(vkEndCommandBuffer(command)))
        return FALSE;
    VkSubmitInfo submit = {
        .sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
        .commandBufferCount = 1, .pCommandBuffers = &command,
    };
    if (!CHECK(vkQueueSubmit(hlg->queue, 1, &submit, hlg->fence)))
        return FALSE;
    if (CHECK(vkWaitForFences(hlg->device, 1, &hlg->fence, VK_TRUE, UINT64_MAX)))
        return TRUE;
    vkQueueWaitIdle(hlg->queue);
    return FALSE;
}

static gboolean export_target(LimegroveHlg *hlg, const FrameImage *target, VkDeviceSize size,
                              LimegroveHlgFrame *output)
{
    VkImageSubresource plane = {VK_IMAGE_ASPECT_MEMORY_PLANE_0_BIT_EXT, 0, 0};
    VkSubresourceLayout layout;
    vkGetImageSubresourceLayout(hlg->device, target->image, &plane, &layout);
    if (size > G_MAXSIZE || layout.offset > G_MAXUINT || layout.rowPitch > G_MAXINT)
        return FALSE;
    VkMemoryGetFdInfoKHR info = {
        .sType = VK_STRUCTURE_TYPE_MEMORY_GET_FD_INFO_KHR,
        .memory = target->memory, .handleType = dmabuf,
    };
    int fd;
    if (!CHECK(hlg->get_fd(hlg->device, &info, &fd)))
        return FALSE;
    *output = (LimegroveHlgFrame){
        .fd = fd, .size = (size_t)size, .offset = (unsigned int)layout.offset,
        .stride = (unsigned int)layout.rowPitch, .modifier = hlg->output_modifier,
    };
    return TRUE;
}

gboolean limegrove_hlg_process(LimegroveHlg *hlg, int fd, const size_t offsets[2],
                               const int strides[2], LimegroveChromaSampling sampling,
                               LimegroveHlgFrame *output)
{
    if (!hlg || strides[0] < (int)(hlg->width * 2) || strides[1] < (int)(hlg->width * 2) ||
        !wait_for_producer(fd))
        return FALSE;
    int import_fd = fcntl(fd, F_DUPFD_CLOEXEC, 0);
    if (import_fd < 0)
        return FALSE;
    FrameImage source = {0}, target = {0};
    VkDeviceSize size;
    gboolean ok = import_source(hlg, &import_fd, offsets, strides, &source) &&
                  create_target(hlg, &target, &size) &&
                  render(hlg, &source, &target, sampling) &&
                  export_target(hlg, &target, size, output);
    /* The output fd owns a separate reference to the memory payload. */
    release_image(hlg->device, &target);
    release_image(hlg->device, &source);
    if (import_fd >= 0)
        close(import_fd);
    return ok;
}

#undef CHECK
