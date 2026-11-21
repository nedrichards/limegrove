#define GST_USE_UNSTABLE_API

#include "vulkan_hlg.h"

#include <gst/allocators/gstdmabuf.h>
#include <gst/base/gstbasetransform.h>
#include <gst/codecparsers/gsth265parser.h>
#include <gst/video/video.h>
#include <gst/video/video-overlay-composition.h>
#include <unistd.h>

#define HLG_FORMAT "P010:0x0100000000000002"
#define SDR_FORMAT "AB24"
#define PACKAGE "limegrove"

enum { PROP_HEVC_CAPS = 1 };

typedef struct {
    GstBaseTransform parent;
    GstAllocator *allocator;
    LimegroveHlg *hlg;
    GstVideoChromaSite chroma_site;
    int hevc_location, hevc_width, hevc_height;
    int width, height;
} GstLimegroveToneMap;

typedef GstBaseTransformClass GstLimegroveToneMapClass;

G_DEFINE_TYPE(GstLimegroveToneMap, gst_limegrove_tone_map, GST_TYPE_BASE_TRANSFORM)

static GstStaticCaps hlg_caps = GST_STATIC_CAPS(
    "video/x-raw(ANY),format=DMA_DRM,drm-format=" HLG_FORMAT ",colorimetry=bt2100-hlg,"
    "interlace-mode=progressive");
static GstStaticCaps sdr_caps = GST_STATIC_CAPS(
    "video/x-raw(ANY),format=DMA_DRM,drm-format=" SDR_FORMAT ",colorimetry=sRGB,"
    "interlace-mode=progressive");

static gboolean has_colour(GstCaps *caps, const char *colour)
{
    return g_strcmp0(gst_structure_get_string(gst_caps_get_structure(caps, 0), "colorimetry"),
                     colour) == 0;
}

static GstCaps *transform_caps(GstBaseTransform *transform, GstPadDirection direction,
                              GstCaps *caps, GstCaps *filter)
{
    (void)transform;
    gboolean forward = direction == GST_PAD_SINK;
    GstCaps *result = gst_caps_new_empty();
    if (!gst_caps_is_any(caps) &&
        (!forward || !gst_caps_is_fixed(caps) || has_colour(caps, "bt2100-hlg"))) {
        GstCaps *eligible = gst_static_caps_get(forward ? &hlg_caps : &sdr_caps);
        GstCaps *converted = gst_caps_intersect_full(caps, eligible, GST_CAPS_INTERSECT_FIRST);
        gst_caps_unref(eligible);
        for (guint remaining = gst_caps_get_size(converted); remaining > 0; --remaining) {
            guint i = remaining - 1;
            const GstCapsFeatures *features = gst_caps_get_features(converted, i);
            if (gst_caps_features_is_any(features)) {
                gst_caps_set_features(converted, i,
                    gst_caps_features_new_single(GST_CAPS_FEATURE_MEMORY_DMABUF));
            } else if (!gst_caps_features_contains(features, GST_CAPS_FEATURE_MEMORY_DMABUF)) {
                gst_caps_remove_structure(converted, i);
                continue;
            }
            GstStructure *structure = gst_caps_get_structure(converted, i);
            gst_structure_remove_fields(structure, "chroma-site", "mastering-display-info",
                                        "content-light-level", NULL);
            gst_structure_set(structure,
                              "drm-format", G_TYPE_STRING, forward ? SDR_FORMAT : HLG_FORMAT,
                              "colorimetry", G_TYPE_STRING, forward ? "sRGB" : "bt2100-hlg",
                              NULL);
        }
        gst_caps_append(result, converted);
    }
    gst_caps_append(result, gst_caps_copy(caps));
    if (filter) {
        GstCaps *restricted = gst_caps_intersect_full(result, filter, GST_CAPS_INTERSECT_FIRST);
        gst_caps_unref(result);
        result = restricted;
    }
    return result;
}

static gboolean matches(GstCaps *caps, GstStaticCaps *pattern)
{
    GstCaps *possible = gst_static_caps_get(pattern);
    gboolean matched = gst_caps_can_intersect(caps, possible) &&
        gst_caps_features_contains(gst_caps_get_features(caps, 0), GST_CAPS_FEATURE_MEMORY_DMABUF);
    gst_caps_unref(possible);
    return matched;
}

static int config_chroma_location(GstH265Parser *parser, const GstH265DecoderConfigRecord *config)
{
    int location = -1;
    for (guint i = 0; i < config->nalu_array->len; ++i) {
        const GstH265DecoderConfigRecordNalUnitArray *array =
            &g_array_index(config->nalu_array, GstH265DecoderConfigRecordNalUnitArray, i);
        if (array->nal_unit_type != GST_H265_NAL_SPS)
            continue;
        if (!array->array_completeness || !array->nalu->len)
            return -1;
        for (guint j = 0; j < array->nalu->len; ++j) {
            GstH265NalUnit *nalu = &g_array_index(array->nalu, GstH265NalUnit, j);
            GstH265SPS sps;
            if (nalu->type != GST_H265_NAL_SPS ||
                gst_h265_parser_parse_sps(parser, nalu, &sps, TRUE) != GST_H265_PARSER_OK ||
                sps.chroma_format_idc != 1 || !sps.vui_parameters_present_flag)
                return -1;
            const GstH265VUIParams *vui = &sps.vui_params;
            int site = vui->chroma_sample_loc_type_top_field;
            if (!vui->chroma_loc_info_present_flag || vui->field_seq_flag || site > 5 ||
                site != vui->chroma_sample_loc_type_bottom_field ||
                (location >= 0 && location != site))
                return -1;
            location = site;
        }
    }
    return location;
}

static int hevc_chroma_location(const GstCaps *caps)
{
    if (!caps || !gst_caps_is_fixed(caps))
        return -1;
    const GstStructure *input = gst_caps_get_structure(caps, 0);
    /* hvc1 carries complete out-of-band parameter sets. Other layouts may
     * change the active SPS in-band without changing caps. */
    if (!gst_structure_has_name(input, "video/x-h265") ||
        g_strcmp0(gst_structure_get_string(input, "stream-format"), "hvc1") != 0)
        return -1;
    const GValue *value = gst_structure_get_value(input, "codec_data");
    GstBuffer *record = value && GST_VALUE_HOLDS_BUFFER(value) ? gst_value_get_buffer(value) : NULL;
    GstMapInfo data;
    if (!record || gst_buffer_get_size(record) > 65536 || !gst_buffer_map(record, &data, GST_MAP_READ))
        return -1;
    GstH265Parser *parser = gst_h265_parser_new();
    GstH265DecoderConfigRecord *config = NULL;
    int location = -1;
    if (gst_h265_parser_parse_decoder_config_record(parser, data.data, data.size, &config) ==
        GST_H265_PARSER_OK && config && config->configuration_version == 1 && config->nalu_array)
        location = config_chroma_location(parser, config);
    if (config)
        gst_h265_decoder_config_record_free(config);
    gst_h265_parser_free(parser);
    gst_buffer_unmap(record, &data);
    return location;
}

static void set_property(GObject *object, guint property, const GValue *value, GParamSpec *spec)
{
    GstLimegroveToneMap *self = (GstLimegroveToneMap *)object;
    if (property == PROP_HEVC_CAPS) {
        const GstCaps *caps = gst_value_get_caps(value);
        int location = hevc_chroma_location(caps);
        int width = 0, height = 0;
        if (location >= 0) {
            const GstStructure *input = gst_caps_get_structure(caps, 0);
            if (!gst_structure_get_int(input, "width", &width) ||
                !gst_structure_get_int(input, "height", &height))
                location = -1;
        }
        GST_OBJECT_LOCK(self);
        self->hevc_location = location;
        self->hevc_width = width;
        self->hevc_height = height;
        GST_OBJECT_UNLOCK(self);
    } else {
        G_OBJECT_WARN_INVALID_PROPERTY_ID(object, property, spec);
    }
}

static LimegroveChromaSampling chroma_from_caps(GstVideoChromaSite site)
{
    switch (site) {
    case GST_VIDEO_CHROMA_SITE_NONE:
    case GST_VIDEO_CHROMA_SITE_H_COSITED:
    case GST_VIDEO_CHROMA_SITE_V_COSITED:
    case GST_VIDEO_CHROMA_SITE_COSITED:
        return (LimegroveChromaSampling){
            .x_offset = site & GST_VIDEO_CHROMA_SITE_H_COSITED ? 0.0f : 0.5f,
            .y_offset = site & GST_VIDEO_CHROMA_SITE_V_COSITED ? 0.0f : 0.5f,
            .interpolate = 1,
        };
    default:
        return (LimegroveChromaSampling){0};
    }
}

static LimegroveChromaSampling chroma_sampling(GstLimegroveToneMap *self)
{
    static const LimegroveChromaSampling locations[] = {
        {0.0f, 0.5f, 1}, {0.5f, 0.5f, 1}, {0.0f, 0.0f, 1},
        {0.5f, 0.0f, 1}, {0.0f, 1.0f, 1}, {0.5f, 1.0f, 1},
    };
    GST_OBJECT_LOCK(self);
    int location = self->width == self->hevc_width && self->height == self->hevc_height
        ? self->hevc_location : -1;
    GST_OBJECT_UNLOCK(self);
    LimegroveChromaSampling raw = chroma_from_caps(self->chroma_site);
    if (location < 0 || (guint)location >= G_N_ELEMENTS(locations))
        return raw;
    LimegroveChromaSampling encoded = locations[location];
    if (self->chroma_site == GST_VIDEO_CHROMA_SITE_UNKNOWN)
        return encoded;
    if (raw.x_offset != encoded.x_offset || raw.y_offset != encoded.y_offset)
        raw.interpolate = 0;
    return raw;
}

static gboolean set_caps(GstBaseTransform *transform, GstCaps *input, GstCaps *output)
{
    GstLimegroveToneMap *self = (GstLimegroveToneMap *)transform;
    gboolean passthrough = gst_caps_is_equal(input, output);
    if (passthrough) {
        g_clear_pointer(&self->hlg, limegrove_hlg_free);
    } else {
        if (!matches(input, &hlg_caps) || !has_colour(input, "bt2100-hlg") ||
            !matches(output, &sdr_caps) || !has_colour(output, "sRGB"))
            return FALSE;
        const GstStructure *structure = gst_caps_get_structure(input, 0);
        int width, height;
        if (!gst_structure_get_int(structure, "width", &width) ||
            !gst_structure_get_int(structure, "height", &height) || width <= 0 || height <= 0)
            return FALSE;
        const char *site = gst_structure_get_string(structure, "chroma-site");
        self->chroma_site = site ? gst_video_chroma_site_from_string(site)
                                 : GST_VIDEO_CHROMA_SITE_UNKNOWN;
        if (self->width != width || self->height != height) {
            g_clear_pointer(&self->hlg, limegrove_hlg_free);
            self->width = width;
            self->height = height;
        }
    }
    gst_base_transform_set_passthrough(transform, passthrough);
    return TRUE;
}

static gboolean propose_allocation(GstBaseTransform *transform, GstQuery *decide, GstQuery *query)
{
    gboolean accepted = GST_BASE_TRANSFORM_CLASS(gst_limegrove_tone_map_parent_class)
        ->propose_allocation(transform, decide, query);
    if (gst_base_transform_is_passthrough(transform))
        return accepted;
    if (!gst_query_find_allocation_meta(query, GST_VIDEO_META_API_TYPE, NULL))
        gst_query_add_allocation_meta(query, GST_VIDEO_META_API_TYPE, NULL);
    return TRUE;
}

static GstFlowReturn prepare_output(GstBaseTransform *transform, GstBuffer *input, GstBuffer **output)
{
    if (gst_base_transform_is_passthrough(transform))
        return GST_BASE_TRANSFORM_CLASS(gst_limegrove_tone_map_parent_class)
            ->prepare_output_buffer(transform, input, output);
    GstLimegroveToneMap *self = (GstLimegroveToneMap *)transform;
    GstVideoMeta *info = gst_buffer_get_video_meta(input);
    GstMemory *surface = gst_buffer_n_memory(input) == 1 ? gst_buffer_peek_memory(input, 0) : NULL;
    if (!surface || !gst_is_dmabuf_memory(surface) || !info || info->n_planes != 2 ||
        info->width != (guint)self->width || info->height != (guint)self->height)
        goto failed;
    gsize base;
    gst_memory_get_sizes(surface, &base, NULL);
    if (info->offset[0] > G_MAXSIZE - base || info->offset[1] > G_MAXSIZE - base)
        goto failed;
    const size_t offsets[] = {base + info->offset[0], base + info->offset[1]};
    if (!self->hlg)
        self->hlg = limegrove_hlg_new(self->width, self->height, 0);
    LimegroveHlgFrame frame;
    if (!limegrove_hlg_process(self->hlg, gst_dmabuf_memory_get_fd(surface), offsets,
                               info->stride, chroma_sampling(self), &frame))
        goto failed;

    GstMemory *memory = gst_dmabuf_allocator_alloc(self->allocator, frame.fd, frame.size);
    if (!memory) {
        close(frame.fd);
        goto failed;
    }
    GstBuffer *buffer = gst_buffer_new();
    gst_buffer_append_memory(buffer, memory);
    gst_buffer_copy_into(buffer, input, GST_BUFFER_COPY_FLAGS | GST_BUFFER_COPY_TIMESTAMPS, 0, -1);
    gsize plane_offsets[GST_VIDEO_MAX_PLANES] = {frame.offset};
    gint strides[GST_VIDEO_MAX_PLANES] = {(gint)frame.stride};
    gst_buffer_add_video_meta_full(buffer, GST_VIDEO_FRAME_FLAG_NONE, GST_VIDEO_FORMAT_RGBA,
                                   self->width, self->height, 1, plane_offsets, strides);
    GstVideoOverlayCompositionMeta *overlay = gst_buffer_get_video_overlay_composition_meta(input);
    if (overlay)
        gst_buffer_add_video_overlay_composition_meta(buffer, overlay->overlay);
    GstVideoCropMeta *crop = gst_buffer_get_video_crop_meta(input);
    if (crop) {
        GstVideoCropMeta *output_crop = gst_buffer_add_video_crop_meta(buffer);
        output_crop->x = crop->x;
        output_crop->y = crop->y;
        output_crop->width = crop->width;
        output_crop->height = crop->height;
    }
    *output = buffer;
    return GST_FLOW_OK;

failed:
    GST_ELEMENT_ERROR(self, RESOURCE, FAILED, ("The Vulkan HLG filter could not convert a frame."),
                      (NULL));
    return GST_FLOW_ERROR;
}

static GstFlowReturn transform_frame(GstBaseTransform *transform, GstBuffer *input, GstBuffer *output)
{
    /* prepare_output_buffer fills the DMA-BUF across both the native layout
     * negotiation and conversion. No CPU mapping or mutable input is used. */
    (void)transform;
    (void)input;
    (void)output;
    return GST_FLOW_OK;
}

static gboolean stop(GstBaseTransform *transform)
{
    GstLimegroveToneMap *self = (GstLimegroveToneMap *)transform;
    g_clear_pointer(&self->hlg, limegrove_hlg_free);
    return TRUE;
}

static void finalize(GObject *object)
{
    GstLimegroveToneMap *self = (GstLimegroveToneMap *)object;
    g_clear_pointer(&self->hlg, limegrove_hlg_free);
    g_clear_object(&self->allocator);
    G_OBJECT_CLASS(gst_limegrove_tone_map_parent_class)->finalize(object);
}

static void gst_limegrove_tone_map_class_init(GstLimegroveToneMapClass *class)
{
    GstElementClass *element = GST_ELEMENT_CLASS(class);
    GstBaseTransformClass *base = GST_BASE_TRANSFORM_CLASS(class);
    G_OBJECT_CLASS(class)->set_property = set_property;
    G_OBJECT_CLASS(class)->finalize = finalize;
    g_object_class_install_property(G_OBJECT_CLASS(class), PROP_HEVC_CAPS,
        g_param_spec_boxed("hevc-caps", "HEVC caps", "Decoder input caps for chroma siting",
            GST_TYPE_CAPS, G_PARAM_WRITABLE | G_PARAM_STATIC_STRINGS));
    gst_element_class_set_static_metadata(element, "Limegrove HLG tone mapper",
        "Filter/Effect/Video", "Convert Intel P010 HLG DMA-BUF to SDR", "Limegrove");
    GstCaps *raw = gst_caps_from_string("video/x-raw(ANY)");
    gst_element_class_add_pad_template(element, gst_pad_template_new("sink", GST_PAD_SINK,
                                                                    GST_PAD_ALWAYS, raw));
    gst_element_class_add_pad_template(element, gst_pad_template_new("src", GST_PAD_SRC,
                                                                    GST_PAD_ALWAYS, raw));
    gst_caps_unref(raw);
    base->transform_caps = transform_caps;
    base->set_caps = set_caps;
    base->propose_allocation = propose_allocation;
    base->prepare_output_buffer = prepare_output;
    base->transform = transform_frame;
    base->stop = stop;
}

static void gst_limegrove_tone_map_init(GstLimegroveToneMap *self)
{
    self->allocator = gst_dmabuf_allocator_new();
    self->hevc_location = -1;
    gst_base_transform_set_prefer_passthrough(GST_BASE_TRANSFORM(self), FALSE);
}

static gboolean plugin_init(GstPlugin *plugin)
{
    return gst_element_register(plugin, "limegrovehlgtonemap", GST_RANK_NONE,
                                gst_limegrove_tone_map_get_type());
}

GST_PLUGIN_DEFINE(GST_VERSION_MAJOR, GST_VERSION_MINOR, limegrove, "Limegrove Vulkan video filter",
                  plugin_init, "0.1.0", "GPL", "Limegrove", "https://nedrichards.com")
