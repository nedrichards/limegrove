#ifndef LIMEGROVE_VULKAN_HLG_H
#define LIMEGROVE_VULKAN_HLG_H

#include <glib.h>
#include <stdint.h>
#include <vulkan/vulkan.h>

#define LIMEGROVE_INTEL_Y_MODIFIER UINT64_C(0x0100000000000002)

typedef struct LimegroveHlg LimegroveHlg;

typedef struct {
    /* Location of the first chroma sample relative to the first luma centre. */
    float x_offset, y_offset;
    uint32_t interpolate;
} LimegroveChromaSampling;

typedef struct {
    int fd;
    size_t size;
    unsigned int offset, stride;
    uint64_t modifier;
} LimegroveHlgFrame;

LimegroveHlg *limegrove_hlg_new(uint32_t width, uint32_t height, uint64_t output_modifier);
void limegrove_hlg_free(LimegroveHlg *hlg);

/* The caller retains the input buffer until this synchronous call returns.
 * A successful call transfers ownership of the output DMA-BUF descriptor. */
gboolean limegrove_hlg_process(LimegroveHlg *hlg, int fd, const size_t offsets[2],
                               const int strides[2], LimegroveChromaSampling sampling,
                               LimegroveHlgFrame *output);

static inline gboolean limegrove_hlg_has_linear_chroma(VkPhysicalDevice physical)
{
    VkDrmFormatModifierPropertiesListEXT modifiers = {
        .sType = VK_STRUCTURE_TYPE_DRM_FORMAT_MODIFIER_PROPERTIES_LIST_EXT,
    };
    VkFormatProperties2 properties = {
        .sType = VK_STRUCTURE_TYPE_FORMAT_PROPERTIES_2, .pNext = &modifiers,
    };
    VkFormat format = VK_FORMAT_R10X6G10X6_UNORM_2PACK16;
    vkGetPhysicalDeviceFormatProperties2(physical, format, &properties);
    if (!modifiers.drmFormatModifierCount)
        return FALSE;
    g_autofree VkDrmFormatModifierPropertiesEXT *entries =
        g_new(VkDrmFormatModifierPropertiesEXT, modifiers.drmFormatModifierCount);
    modifiers.pDrmFormatModifierProperties = entries;
    vkGetPhysicalDeviceFormatProperties2(physical, format, &properties);
    for (uint32_t i = 0; i < modifiers.drmFormatModifierCount; ++i) {
        if (entries[i].drmFormatModifier == LIMEGROVE_INTEL_Y_MODIFIER)
            return (entries[i].drmFormatModifierTilingFeatures &
                    VK_FORMAT_FEATURE_SAMPLED_IMAGE_FILTER_LINEAR_BIT) != 0;
    }
    return FALSE;
}

#endif
