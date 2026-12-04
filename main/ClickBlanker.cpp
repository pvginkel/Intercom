#include "support.h"

#include "ClickBlanker.h"

#include <algorithm>

// Its lines are the recording's, and the bench's tools find them under the recording device's tag.
LOG_TAG(I2SRecordingDevice);

// Before the edge, for a click that comes before the contacts part and for a time base that is off by
// a little; after it, for the click and its ring.
static constexpr int64_t BEFORE_EDGE_FRAMES = 5 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
static constexpr int64_t AFTER_EDGE_FRAMES = 35 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
// Controls' long press, which starts a call while the button is down.
static constexpr uint32_t LONG_PRESS_US = CONFIG_DEVICE_LONG_PRESS_MS * 1000;
// What a peak of 0 logs, below the quietest sample a 16-bit stream has.
static constexpr int SILENCE_DBFS = -96;
// What the pre-click's bucket takes over the window's median, and at the least, and the buckets the
// window takes, which tell a click from speech: tuned offline on the bench's calls.
static constexpr float PRE_CLICK_OVER_DB = 20;
static constexpr float PRE_CLICK_MIN_DBFS = -40;
static constexpr int PRE_CLICK_MIN_BUCKETS = 5;
// What is blanked around the pre-click's bucket: from before its start, for a rise that begins in the
// bucket before, to after it, for its decay.
static constexpr int64_t PRE_CLICK_BEFORE_FRAMES = 2 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
static constexpr int64_t PRE_CLICK_AFTER_FRAMES = 14 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;

static int to_whole_db(float db) { return (int)lroundf(db); }

ClickBlanker::ClickBlanker(const ButtonEdges& edges, int64_t mic_start_time)
    : _edges(edges), _mic_start_time(mic_start_time) {
    // From just under 1 to just over 0: the fade out at the start of the blanking. The fade in at its
    // end is the same, backwards.
    for (int i = 0; i < FADE_FRAMES; i++) {
        _fade[i] = 0.5f * (1 + cosf((float)M_PI * (i + 1) / (FADE_FRAMES + 1)));
    }
}

void ClickBlanker::start(int64_t first_frame) {
    _first_frame = first_frame;
    _window_count = 0;
    _history_start = first_frame;
    _history_end = first_frame;
    // What the ring overwrote between recordings was not this recording's.
    _ignore_lost = true;
}

void ClickBlanker::read_edges(const HeldFrames& held, bool enabled) {
    uint32_t lost = 0;
    ButtonBurst burst;
    while (_edges.read(_sequence, burst, lost)) {
        add_window(burst, enabled, held);
    }

    if (lost && !_ignore_lost) {
        ESP_LOGW(TAG, "Lost %" PRIu32 " of the button's edges, which came in faster than they were read", lost);
    }
    _ignore_lost = false;
}

void ClickBlanker::add_window(const ButtonBurst& burst, bool enabled, const HeldFrames& held) {
    const auto edge = (burst.time_us - _mic_start_time) * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000000;
    // Before the recording.
    if (burst.time_us < _mic_start_time || edge < _first_frame) {
        return;
    }

    if (_window_count == WINDOWS) {
        ESP_LOGW(TAG,
                 "No room for the button's edge at frame %" PRId64 " of the recording; it is not blanked or logged",
                 edge - _first_frame);
        return;
    }

    auto& window = _windows[_window_count++];
    window = {
        .pressed = burst.pressed,
        .held_us = burst.held_us,
        .blank = false,
        .reason = nullptr,
        .edge = edge,
        .stretch = {.start = edge - BEFORE_EDGE_FRAMES, .end = edge + AFTER_EDGE_FRAMES},
    };
    auto& stretch = window.stretch;

    if (!burst.pressed) {
        if (burst.held_us < LONG_PRESS_US) {
            window.reason = "short press";
        } else if (!enabled) {
            window.reason = "blanking off";
        } else {
            window.blank = true;
        }
    }

    // The frames before those held went to the AFE before the edge came in.
    stretch.blank_start = min(max(stretch.start, held.first()), stretch.end);
    stretch.blanked_end = stretch.blank_start;

    // Their part of the window, as far as the history holds it.
    const auto from = max({stretch.start, _history_start, _history_end - HISTORY_FRAMES});
    const auto to = min(stretch.end, _history_end);
    for (auto frame = from; frame < to; frame++) {
        const int32_t magnitude = abs((int32_t)_history[frame & (HISTORY_FRAMES - 1)]);
        window.peak = max(window.peak, magnitude);
    }

    if (window.blank) {
        search_pre_click(window, held);
    }
}

// Over what is held of the frames from 80 ms to 5 ms before the edge: in the frames processed already
// it could neither be found nor blanked. Those before the recording's first frame are not held, and
// not the recording's either.
void ClickBlanker::search_pre_click(Window& window, const HeldFrames& held) {
    auto& pre_click = window.pre_click;
    const auto from = window.edge - PRE_CLICK_FROM_FRAMES;
    int64_t start;
    int64_t end;
    held.read(from, window.edge - PRE_CLICK_TO_FRAMES, _search, start, end);

    // In buckets of 1 ms from the first frame held, the largest step from one frame to the next, in
    // dBFS: the click rises within 2 ms, where speech moves on gradually. The first frame has no step,
    // and a bucket of 0 counts as 1, as in the offline tuning.
    const auto offset = (int)(start - from);
    const auto buckets = (int)((end - start) / BUCKET_FRAMES);
    for (int bucket = 0; bucket < buckets; bucket++) {
        int32_t largest = 1;
        for (int i = 0; i < BUCKET_FRAMES; i++) {
            const auto n = offset + bucket * BUCKET_FRAMES + i;
            if (n > offset) {
                largest = max(largest, abs((int32_t)_search[n] - (int32_t)_search[n - 1]));
            }
        }
        _buckets[bucket] = 20 * log10f(largest / 32768.0f);
    }

    if (!buckets) {
        pre_click.peak_dbfs = SILENCE_DBFS;
        pre_click.over_db = 0;
        return;
    }

    // The first of the largest.
    int peak = 0;
    for (int bucket = 1; bucket < buckets; bucket++) {
        if (_buckets[bucket] > _buckets[peak]) {
            peak = bucket;
        }
    }

    copy(_buckets, _buckets + buckets, _sorted);
    sort(_sorted, _sorted + buckets);
    const auto median = buckets % 2 ? _sorted[buckets / 2] : (_sorted[buckets / 2 - 1] + _sorted[buckets / 2]) / 2;

    pre_click.peak_dbfs = _buckets[peak];
    pre_click.over_db = _buckets[peak] - median;

    if (buckets < PRE_CLICK_MIN_BUCKETS || pre_click.over_db < PRE_CLICK_OVER_DB ||
        pre_click.peak_dbfs < PRE_CLICK_MIN_DBFS) {
        return;
    }

    pre_click.found = true;
    pre_click.frame = start + peak * BUCKET_FRAMES;

    auto& stretch = pre_click.stretch;
    stretch = {.start = pre_click.frame - PRE_CLICK_BEFORE_FRAMES, .end = pre_click.frame + PRE_CLICK_AFTER_FRAMES};
    stretch.blank_start = min(max(stretch.start, held.first()), stretch.end);
    stretch.blanked_end = stretch.blank_start;
}

int16_t ClickBlanker::process_windows(int64_t frame, int16_t sample) {
    const int32_t magnitude = abs((int32_t)sample);
    auto gain = 1.0f;

    for (int i = 0; i < _window_count; i++) {
        auto& window = _windows[i];

        // Before the window, whose start it may overlap.
        if (window.pre_click.found) {
            gain = min(gain, blank(window.pre_click.stretch, frame));
        }

        if (frame < window.stretch.start || frame >= window.stretch.end) {
            continue;
        }

        window.peak = max(window.peak, magnitude);

        if (window.blank) {
            gain = min(gain, blank(window.stretch, frame));
        }
    }

    return gain < 1.0f ? (int16_t)(sample * gain) : sample;
}

// The gain of `stretch` at `frame`: 0 in what it blanks, but for the fades at both ends, which keep the
// blanking from clicking itself, and 1 outside it.
float ClickBlanker::blank(Stretch& stretch, int64_t frame) {
    if (frame < stretch.blank_start || frame >= stretch.end) {
        return 1.0f;
    }

    stretch.blanked_end = frame + 1;

    const auto from_ends = min(frame - stretch.blank_start, stretch.end - 1 - frame);
    return from_ends < FADE_FRAMES ? _fade[from_ends] : 0.0f;
}

void ClickBlanker::end_block(int64_t block_start, int64_t block_end, bool processed) {
    // A dropped block leaves a gap in the history.
    if (processed) {
        if (block_start != _history_end) {
            _history_start = block_start;
        }
        _history_end = block_end;
    }

    // In the order of their edges. A window's pre-click ends before the window does.
    int kept = 0;
    for (int i = 0; i < _window_count; i++) {
        if (_windows[i].stretch.end <= block_end) {
            log_window(_windows[i]);
        } else {
            _windows[kept++] = _windows[i];
        }
    }
    _window_count = kept;
}

void ClickBlanker::stop() {
    for (int i = 0; i < _window_count; i++) {
        log_window(_windows[i]);
    }
    _window_count = 0;
}

void ClickBlanker::log_window(const Window& window) {
    const auto frame = window.edge - _first_frame;
    const auto peak_dbfs = window.peak ? (int)lroundf(20 * log10f(window.peak / 32768.0f)) : SILENCE_DBFS;

    if (window.pressed) {
        ESP_LOGI(TAG, "Button pressed at frame %" PRId64 " of the recording: not blanked, peak %d dBFS", frame,
                 peak_dbfs);
    } else if (window.blank) {
        ESP_LOGI(TAG,
                 "Button released at frame %" PRId64 " of the recording, held %" PRIu32 " ms: blanked frames %" PRId64
                 "-%" PRId64 ", peak %d dBFS",
                 frame, window.held_us / 1000, window.stretch.blank_start - _first_frame,
                 window.stretch.blanked_end - _first_frame, peak_dbfs);

        const auto& pre_click = window.pre_click;
        if (pre_click.found) {
            ESP_LOGI(TAG,
                     "Button release's pre-click at frame %" PRId64 " of the recording: blanked frames %" PRId64
                     "-%" PRId64 ", peak %d dBFS, %d dB over the window",
                     pre_click.frame - _first_frame, pre_click.stretch.blank_start - _first_frame,
                     pre_click.stretch.blanked_end - _first_frame, to_whole_db(pre_click.peak_dbfs),
                     to_whole_db(pre_click.over_db));
        } else {
            ESP_LOGI(TAG, "Button release's pre-click: none found, the window's peak %d dBFS, %d dB over its median",
                     to_whole_db(pre_click.peak_dbfs), to_whole_db(pre_click.over_db));
        }
    } else {
        ESP_LOGI(TAG,
                 "Button released at frame %" PRId64 " of the recording, held %" PRIu32
                 " ms: not blanked (%s), peak %d dBFS",
                 frame, window.held_us / 1000, window.reason, peak_dbfs);
    }
}
