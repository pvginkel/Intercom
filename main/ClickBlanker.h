#pragma once

#include "ButtonEdges.h"
#include "sdkconfig.h"

// The microphone's frames that the read task has read and not processed yet, which the click blanker
// (ClickBlanker) can still blank, and in which it looks for a release's pre-click. While the button is
// down in a recording, the read task holds back its last blocks (I2SRecordingDevice), so these reach
// back to before the edge that releases it.
class HeldFrames {
public:
    // The first of them: the frames before it went to the AFE, or were dropped.
    virtual int64_t first() const = 0;
    // Those of [from, to) that it holds, after the gain and the clamp that processing will apply, into
    // `out` at their frame minus `from`, and the frames it wrote, [start, end), in `start` and `end`:
    // those after the last gap before `to`, where the I2S driver dropped frames, so that one frame
    // follows the other. start equals end when it holds none of them.
    virtual void read(int64_t from, int64_t to, int16_t* out, int64_t& start, int64_t& end) const = 0;

protected:
    ~HeldFrames() = default;
};

// The recording device's click blanker. A ChatGPT call starts on a long press of the push button,
// while it is still down (Controls), so the user lets go of it after the recording has started, and
// the button's click is in the recording: a pop near full scale, which the AFE's AGC reacts to. The
// blanker zeroes the microphone from 5 ms before the release of a long press to 35 ms after it, after
// the gain and before the AFE, with raised-cosine fades of 2 ms at both ends, so the blanking makes no
// click of its own. A short press, as the hang-up, is not blanked.
//
// The release makes a second, smaller click before its contact opens, which the interrupt cannot see:
// in the bench's 12 calls a pre-click 11 to 59 ms before the edge, of -2 to -29 dBFS, which rose 25 to
// 45 dB within 2 ms and decayed within 10 ms, where the main click comes 4 to 8 ms after the edge. The
// read task holds back the microphone while the button is down, so when the release's edge comes in
// the frames before it are still to be processed, and the blanker looks for the pre-click in them:
// over the frames from 80 ms to 5 ms before the edge, in buckets of 1 ms, of the largest step from one
// frame to the next, the largest bucket when it is 20 dB or more over the median bucket and -40 dBFS
// or more, in a window of 5 buckets or more. It blanks from 2 ms before that bucket to 14 ms after its
// start, with the same fades. Tuned offline on those 12 calls, it found all 12 pre-clicks, and fired
// on 1 of 106 stretches of speech away from the button.
//
// It works on the microphone's frames since boot, the time base the read task keeps, and puts each of
// the button's edges (ButtonEdges) on the frame of its time. A window may span blocks. Its part in the
// frames that were processed before the edge came in cannot be blanked; the rest is. The pre-click is
// looked for only in the frames still held (HeldFrames), from the recording's first frame on: when the
// button was down for less than the read task holds back, the window's first frames went to the AFE
// already, and a pre-click in them is neither found nor blanked.
//
// For each of the button's edges during a recording it logs one line once its window has passed, or
// when the recording stops, with the peak of the microphone over the window before the blanking, so
// the bench can check that the click is where it is blanked, and after a release that it blanks, a
// line of what it found of the pre-click (the pre-click's first form is one line, wrapped here):
//
//   Button released at frame <F> of the recording, held <H> ms: blanked frames <A>-<B>, peak <P> dBFS
//   Button release's pre-click at frame <C> of the recording: blanked frames <A>-<B>, peak <P> dBFS,
//     <R> dB over the window
//   Button release's pre-click: none found, the window's peak <P> dBFS, <R> dB over its median
//   Button released at frame <F> of the recording, held <H> ms: not blanked (<reason>), peak <P> dBFS
//   Button pressed at frame <F> of the recording: not blanked, peak <P> dBFS
//
// F, C, A and B count from the recording's first frame, B exclusive; H is whole milliseconds; the
// reason is "short press" or "blanking off"; P is 20 log10(peak / 32768) rounded, -96 for silence. For
// the pre-click, C is the first frame of its bucket, P the bucket's and R how far that is over the
// window's median bucket, in whole dB; when none of the window was held, P is -96 and R 0.
//
// The read task's only.
class ClickBlanker {
    // The windows that can be open at once: a burst comes every 10 ms at the most, and a window stays
    // open from the block read after its edge until its 40 ms have been processed, which may be 160 ms
    // later, what the read task holds back and the block it read.
    static constexpr int WINDOWS = 24;
    // What process() keeps of the microphone, for the part of a window before its edge came in: 16 ms,
    // a power of two.
    static constexpr int64_t HISTORY_FRAMES = 256;
    static constexpr int FADE_FRAMES = 2 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
    // The pre-click's search: over [edge - PRE_CLICK_FROM_FRAMES, edge - PRE_CLICK_TO_FRAMES), in
    // buckets of 1 ms.
    static constexpr int64_t PRE_CLICK_FROM_FRAMES = 80 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
    static constexpr int64_t PRE_CLICK_TO_FRAMES = 5 * CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
    static constexpr int BUCKET_FRAMES = CONFIG_DEVICE_I2S_SAMPLE_RATE / 1000;
    static constexpr int SEARCH_FRAMES = PRE_CLICK_FROM_FRAMES - PRE_CLICK_TO_FRAMES;
    static constexpr int BUCKETS = SEARCH_FRAMES / BUCKET_FRAMES;

    // A stretch of the microphone's frames that a window blanks, [start, end), and the part of it
    // blanked so far, [blank_start, blanked_end).
    struct Stretch {
        int64_t start;
        int64_t end;
        int64_t blank_start;
        int64_t blanked_end;
    };

    // A release's pre-click, as the search for it found it, for a release that is blanked.
    struct PreClick {
        bool found;
        // The first frame of its bucket.
        int64_t frame;
        // The largest bucket of the window, and how far it is over the median bucket.
        float peak_dbfs;
        float over_db;
        Stretch stretch;
    };

    struct Window {
        bool pressed;
        uint32_t held_us;
        // Whether it blanks, and if not, why for a release.
        bool blank;
        const char* reason;
        // The microphone's frame of the edge, and the window around it, which it blanks if `blank`.
        int64_t edge;
        Stretch stretch;
        // The largest magnitude of the microphone in the window, before the blanking.
        int32_t peak;
        PreClick pre_click;
    };

    const ButtonEdges& _edges;
    int64_t _mic_start_time;
    float _fade[FADE_FRAMES];
    uint32_t _sequence{};
    bool _ignore_lost{};
    int64_t _first_frame{};
    Window _windows[WINDOWS];
    int _window_count{};
    // The microphone's last frames, before the blanking, at their frame modulo its size: those of
    // [_history_start, _history_end) that it still holds.
    int16_t _history[HISTORY_FRAMES];
    int64_t _history_start{};
    int64_t _history_end{};
    // The pre-click's search: the frames it looks in, its buckets, and those sorted, for the median.
    int16_t _search[SEARCH_FRAMES];
    float _buckets[BUCKETS];
    float _sorted[BUCKETS];

public:
    // `mic_start_time` is the esp_timer time of the microphone's first frame.
    ClickBlanker(const ButtonEdges& edges, int64_t mic_start_time);

    // At the recording's first block, before read_edges(): the recording counts its frames from
    // `first_frame`. The button's edges before it are not the recording's.
    void start(int64_t first_frame);
    // At each block read in the recording, before any of `held` is processed: makes a window of each
    // of the button's edges since the last time, and looks for a release's pre-click in `held`.
    // `enabled` is whether a release is blanked.
    void read_edges(const HeldFrames& held, bool enabled);
    // Each frame of the recording, in order: measures `sample` and answers it blanked.
    int16_t process(int64_t frame, int16_t sample) {
        _history[frame & (HISTORY_FRAMES - 1)] = sample;

        return _window_count ? process_windows(frame, sample) : sample;
    }
    // After a block, [block_start, block_end), which was `processed` or dropped: logs the windows that
    // have passed.
    void end_block(int64_t block_start, int64_t block_end, bool processed);
    // When the recording stops: logs the windows it cut short.
    void stop();

private:
    void add_window(const ButtonBurst& burst, bool enabled, const HeldFrames& held);
    void search_pre_click(Window& window, const HeldFrames& held);
    int16_t process_windows(int64_t frame, int16_t sample);
    float blank(Stretch& stretch, int64_t frame);
    void log_window(const Window& window);
};
