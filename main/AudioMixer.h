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
        uint32_t lost;              // packets never seen, counted when a gap is spanned
        uint32_t reordered;         // arrived out of order but still placed in their slot
        uint32_t duplicate;         // index already placed
        uint32_t late_dropped;      // arrived after their slot had already been played
        uint32_t overflow_dropped;  // in order, but no room ahead of the reader
        uint32_t restarts;          // streams re-anchored (source restarted, or away too long)
    };

private:
    using Key = tuple<in_addr_t, in_port_t>;

    // Packets are placed by sequence number, so we tolerate this much reordering before
    // concluding that a backwards jump means the source restarted its counter.
    static constexpr int64_t MAX_REORDER_PACKETS = 8;

    struct WriteOffset {
        size_t offset;       // where the next in-order packet belongs
        int32_t last_index;  // highest packet index placed so far
        size_t payload_len;  // this stream's payload size; only used to size loss gaps
        uint32_t seen_mask;  // bit k set => index (last_index - k) already placed
    };

    size_t _audio_buffer_len;
    uint8_t* _buffer{};
    size_t _buffer_len{};
    size_t _read_offset;
    map<Key, WriteOffset> _write_offsets;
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
    void anchor(const Key& key, int32_t packet_index, const uint8_t* payload, size_t payload_len);
    void mix_at(size_t offset, const uint8_t* payload, size_t payload_len);
    void mix_audio(const int16_t* source, int16_t* target, size_t samples);
};
