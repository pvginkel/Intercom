#pragma once

#include "ButtonEdges.h"
#include "sdkconfig.h"

// The recording device's click blanker. A ChatGPT call starts on a long press of the push button,
// while it is still down (Controls), so the user lets go of it after the recording has started, and
// the button's click is in the recording: a pop near full scale, which the AFE's AGC reacts to. The
// blanker zeroes the microphone from 5 ms before the release of a long press to 35 ms after it, after
// the gain and before the AFE, with raised-cosine fades of 2 ms at both ends, so the blanking makes no
// click of its own. A short press, as the hang-up, is not blanked.
//
// It works on the microphone's frames since boot, the time base the read task keeps, and puts each of
// the button's edges (ButtonEdges) on the frame of its time. A window may span blocks. Its part in a
// block that was fed before the edge came in cannot be blanked; the rest is.
//
// For each of the button's edges during a recording it logs one line once its window has passed, or
// when the recording stops, with the peak of the microphone over the window before the blanking, so
// the bench can check that the click is where it is blanked:
//
//   Button released at frame <F> of the recording, held <H> ms: blanked frames <A>-<B>, peak <P> dBFS
//   Button released at frame <F> of the recording, held <H> ms: not blanked (<reason>), peak <P> dBFS
//   Button pressed at frame <F> of the recording: not blanked, peak <P> dBFS
//
// F, A and B count from the recording's first frame, B exclusive; H is whole milliseconds; the reason
// is "short press" or "blanking off"; P is 20 log10(peak / 32768) rounded, -96 for silence.
//
// The read task's only.
class ClickBlanker {
    // The windows that can be open at once: a burst comes every 10 ms at the most, a window is 40 ms,
    // and a block takes 32 ms.
    static constexpr int WINDOWS = 8;
    // What process() keeps of the microphone, for the part of a window before its edge came in: 16 ms,
    // a power of two.
    static constexpr int64_t HISTORY_FRAMES = 256;
    static constexpr int FADE_FRAMES = 2 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;

    struct Window {
        bool pressed;
        uint32_t held_us;
        // Whether it blanks, and if not, why for a release.
        bool blank;
        const char* reason;
        // The microphone's frames: the edge, the window [start, end), and the part of it blanked so
        // far, [blank_start, blanked_end).
        int64_t edge;
        int64_t start;
        int64_t end;
        int64_t blank_start;
        int64_t blanked_end;
        // The largest magnitude of the microphone in the window, before the blanking.
        int32_t peak;
    };

    const ButtonEdges& _edges;
    int64_t _mic_start_time;
    float _fade[FADE_FRAMES];
    uint32_t _sequence{};
    bool _ignore_lost{};
    int64_t _first_frame{};
    int64_t _block_start{};
    Window _windows[WINDOWS];
    int _window_count{};
    // The microphone's last frames, before the blanking, at their frame modulo its size: those of
    // [_history_start, _history_end) that it still holds.
    int16_t _history[HISTORY_FRAMES];
    int64_t _history_start{};
    int64_t _history_end{};

public:
    // `mic_start_time` is the esp_timer time of the microphone's first frame.
    ClickBlanker(const ButtonEdges& edges, int64_t mic_start_time);

    // At the recording's first block, before begin_block(): the recording counts its frames from
    // `first_frame`. The button's edges before it are not the recording's.
    void start(int64_t first_frame);
    // Before a block of the recording goes through process(): makes a window of each of the button's
    // edges since the block before. `enabled` is whether a release is blanked.
    void begin_block(int64_t block_start, bool enabled);
    // Each frame of the block, in order: measures `sample` and answers it blanked.
    int16_t process(int64_t frame, int16_t sample) {
        _history[frame & (HISTORY_FRAMES - 1)] = sample;

        return _window_count ? process_windows(frame, sample) : sample;
    }
    // After the block, which was `processed` or dropped: logs the windows that have passed.
    void end_block(int64_t block_end, bool processed);
    // When the recording stops: logs the windows it cut short.
    void stop();

private:
    void add_window(const ButtonBurst& burst, bool enabled);
    int16_t process_windows(int64_t frame, int16_t sample);
    void log_window(const Window& window);
};
