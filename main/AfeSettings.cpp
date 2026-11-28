#include "support.h"

#include "AfeSettings.h"

#include <strings.h>

static const char* const NLP_LEVELS[] = {"normal", "aggr", "veryaggr"};
static constexpr int NLP_LEVEL_COUNT = sizeof(NLP_LEVELS) / sizeof(NLP_LEVELS[0]);

static_assert(AEC_NLP_LEVEL_NORMAL == 0 && AEC_NLP_LEVEL_AGGR == 1 && AEC_NLP_LEVEL_VERYAGGR == 2,
              "NLP_LEVELS is indexed by aec_nlp_level_t");

AfeSettings AfeSettings::from_vc_defaults(const afe_config_t& config) {
    return {
        .type = AFE_TYPE_VC,
        .nlp_level = config.aec_nlp_level,
        .filter_length = config.aec_filter_length,
        .ns = config.ns_init,
        // The firmware has always turned it on.
        .agc = true,
        .agc_gain_db = config.agc_compression_gain_db,
        .agc_target_dbfs = config.agc_target_level_dbfs,
        .linear_gain = config.afe_linear_gain,
    };
}

void AfeSettings::apply(afe_config_t& config) const {
    config.aec_mode = type == AFE_TYPE_FD ? AEC_MODE_FD_HIGH_PERF : AEC_MODE_VOIP_HIGH_PERF;
    config.aec_nlp_level = nlp_level;
    config.aec_filter_length = filter_length;
    config.ns_init = ns;
    config.agc_init = agc;
    // As VC has it. FD's default is AFE_AGC_MODE_WAKENET, which without WakeNet leaves the gain and the
    // target unused.
    config.agc_mode = AFE_AGC_MODE_WEBRTC;
    config.agc_compression_gain_db = agc_gain_db;
    config.agc_target_level_dbfs = agc_target_dbfs;
    config.afe_linear_gain = linear_gain;
}

static bool parse_on_off(const char* value, bool& result) {
    if (!strcasecmp(value, "on") || !strcasecmp(value, "true") || !strcmp(value, "1")) {
        result = true;
        return true;
    }
    if (!strcasecmp(value, "off") || !strcasecmp(value, "false") || !strcmp(value, "0")) {
        result = false;
        return true;
    }
    return false;
}

static bool parse_int(const char* value, int min, int max, int& result) {
    char* end;
    const auto parsed = strtol(value, &end, 10);
    if (end == value || *end || parsed < min || parsed > max) {
        return false;
    }
    result = (int)parsed;
    return true;
}

bool AfeSettings::set(const char* key, const char* value, string& error) {
    if (!strcmp(key, "type")) {
        if (!strcasecmp(value, "vc")) {
            type = AFE_TYPE_VC;
        } else if (!strcasecmp(value, "fd")) {
            type = AFE_TYPE_FD;
        } else {
            error = "type takes vc or fd";
            return false;
        }
    } else if (!strcmp(key, "nlp")) {
        int level = 0;
        while (level < NLP_LEVEL_COUNT && strcasecmp(value, NLP_LEVELS[level])) {
            level++;
        }
        if (level == NLP_LEVEL_COUNT) {
            error = "nlp takes normal, aggr or veryaggr";
            return false;
        }
        nlp_level = (aec_nlp_level_t)level;
    } else if (!strcmp(key, "filter")) {
        // At most 8: esp-sr does not check its allocations, and FD with 16 runs out of PSRAM and panics.
        if (!parse_int(value, 1, 8, filter_length)) {
            error = "filter takes 1 to 8";
            return false;
        }
    } else if (!strcmp(key, "ns")) {
        if (!parse_on_off(value, ns)) {
            error = "ns takes on or off";
            return false;
        }
    } else if (!strcmp(key, "agc")) {
        if (!parse_on_off(value, agc)) {
            error = "agc takes on or off";
            return false;
        }
    } else if (!strcmp(key, "agc_gain")) {
        if (!parse_int(value, 0, 90, agc_gain_db)) {
            error = "agc_gain takes 0 to 90 dB";
            return false;
        }
    } else if (!strcmp(key, "agc_target")) {
        // -3 and 3 both mean -3 dBFS.
        int target;
        if (!parse_int(value, -31, 31, target)) {
            error = "agc_target takes 0 to 31, in -dBFS";
            return false;
        }
        agc_target_dbfs = abs(target);
    } else if (!strcmp(key, "linear_gain")) {
        char* end;
        const auto parsed = strtof(value, &end);
        if (end == value || *end || !(parsed >= 0.1f && parsed <= 10.0f)) {
            error = "linear_gain takes 0.1 to 10";
            return false;
        }
        linear_gain = parsed;
    } else {
        error = strformat("Unknown AFE setting %s", key);
        return false;
    }

    return true;
}

string AfeSettings::format() const {
    const auto level = (int)nlp_level >= 0 && (int)nlp_level < NLP_LEVEL_COUNT ? NLP_LEVELS[nlp_level] : "?";

    return strformat("type %s\nnlp %s\nfilter %d\nns %s\nagc %s\nagc_gain %d\nagc_target %d\nlinear_gain %.2f\n",
                     type == AFE_TYPE_FD ? "fd" : "vc", level, filter_length, ns ? "on" : "off", agc ? "on" : "off",
                     agc_gain_db, agc_target_dbfs, linear_gain);
}
