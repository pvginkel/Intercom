#pragma once

#include <map>
#include <tuple>

class AudioMixer {
public:
    // Cumulative diagnostic counters since boot. Read under the playback lock;
    // deliberately not cleared by reset() so the totals survive stream restarts.
    struct Stats {
        uint32_t received;          // well-formed packets handed to the mixer
        uint32_t invalid;           // packets too short to hold the 4-byte header
        uint32_t stale_dropped;     // dropped: index < last seen (loss / reorder)
        uint32_t overflow_dropped;  // dropped whole: no room ahead of the reader
        uint32_t partial_dropped;   // dropped tail: only part fit in the buffer
    };

private:
    struct WriteOffset {
        size_t offset;
        int32_t packet_index;
    };

    size_t _audio_buffer_len;
    uint8_t* _buffer{};
    size_t _buffer_len{};
    size_t _read_offset;
    map<tuple<in_addr_t, in_port_t>, WriteOffset> _write_offsets;
    Stats _stats{};

public:
    AudioMixer() {}
    ~AudioMixer();

    void initialize(uint32_t buffer_len_ms);
    bool has_data();
    void reset();
    void append(sockaddr_in* source_addr, uint8_t* buffer, size_t buffer_len);
    void take(uint8_t* buffer, size_t buffer_len);
    Stats get_stats() { return _stats; }

private:
    void mix_audio(int16_t* source, int16_t* target, size_t samples);
};
