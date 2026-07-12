#include "support.h"

#include "AudioMixer.h"

#include <algorithm>

LOG_TAG(AudioMixer);

AudioMixer::~AudioMixer() { free(_buffer); }

void AudioMixer::initialize(uint32_t buffer_len_ms) {
    _audio_buffer_len = AUDIO_BUFFER_LEN(buffer_len_ms);
    _buffer_len = _audio_buffer_len * 2;
    _buffer = (uint8_t*)heap_caps_malloc(_buffer_len, MALLOC_CAP_INTERNAL);
    ESP_ERROR_ASSERT(_buffer);

    reset();
}

bool AudioMixer::has_data() { return _write_offsets.size() > 0; }

void AudioMixer::reset() {
    _read_offset = 0;
    _write_offsets.clear();

    memset(_buffer, 0, _buffer_len);
}

void AudioMixer::append(sockaddr_in* source_addr, uint8_t* buffer, size_t buffer_len) {
    // Require the header plus an even-length 16-bit-sample payload. An odd payload would
    // advance the stream's byte offset by an odd amount and later force a misaligned int16
    // store into the ring -- a panic on Xtensa -- and the UDP port is reachable by any host.
    // Keeping every payload even keeps every offset and slot even by construction.
    if (buffer_len <= sizeof(uint32_t) || ((buffer_len - sizeof(uint32_t)) % sizeof(int16_t)) != 0) {
        ESP_LOGW(TAG, "Invalid incoming buffer length");
        _stats.invalid++;
        return;
    }

    _stats.received++;

    const auto key = make_tuple(source_addr->sin_addr.s_addr, source_addr->sin_port);
    const auto packet_index = (int32_t)ntohl(*(uint32_t*)buffer);

    const auto payload = buffer + sizeof(uint32_t);
    const auto payload_len = buffer_len - sizeof(uint32_t);

    const auto entry = _write_offsets.find(key);
    if (entry == _write_offsets.end()) {
        anchor(key, packet_index, payload, payload_len);
        return;
    }

    auto& write_offset = entry->second;

    // Place the packet by sequence number rather than appending it back to back. A lost
    // packet then leaves a silence gap of exactly its own duration -- the ring is kept
    // zeroed, so that is gap concealment for free -- instead of pulling the rest of the
    // stream earlier and permanently eroding the jitter margin (finding H2). A packet
    // that merely arrived late still lands in its correct slot.

    const auto delta = (int64_t)packet_index - (int64_t)write_offset.last_index;

    if (delta < -MAX_REORDER_PACKETS) {
        // The index jumped backwards far further than reordering can explain: the source
        // restarted and reset its counter. Start a new stream rather than dropping every
        // packet as stale until the old entry drains (finding L1).

        ESP_LOGI(TAG, "Source restarted its packet counter; re-anchoring stream");

        _stats.restarts++;
        _write_offsets.erase(entry);
        anchor(key, packet_index, payload, payload_len);
        return;
    }

    int64_t slot;

    if (delta <= 0) {
        // Arrived after a newer packet. Its slot is behind the write head.

        const auto behind = (uint32_t)-delta;

        if (write_offset.seen_mask & (1u << behind)) {
            _stats.duplicate++;
            return;
        }

        slot = (int64_t)write_offset.offset - (int64_t)(behind + 1) * (int64_t)write_offset.payload_len;

        if (slot < (int64_t)_read_offset) {
            // Its slot has already been played out; the audio is no longer wanted.
            _stats.late_dropped++;
            return;
        }

        write_offset.seen_mask |= 1u << behind;
        _stats.reordered++;
    } else {
        // At or ahead of the expected slot. Anything skipped is a gap we leave silent.

        slot = (int64_t)write_offset.offset + (delta - 1) * (int64_t)write_offset.payload_len;

        if (slot + (int64_t)payload_len > (int64_t)(_read_offset + _buffer_len)) {
            if (delta > 1) {
                // We missed more audio than the ring can even represent, so the timeline
                // can't be reconstructed. Re-anchor instead of stalling the stream.

                ESP_LOGW(TAG, "Gap of %d packets is too large to bridge; re-anchoring stream", (int)(delta - 1));

                _stats.restarts++;
                _write_offsets.erase(entry);
                anchor(key, packet_index, payload, payload_len);
                return;
            }

            // In order, but there is no room ahead of the reader: the source is running
            // ahead of real time, or the reader has stalled.
            ESP_LOGW(TAG, "Dropping incoming packet; no buffer available");
            _stats.overflow_dropped++;
            return;
        }

        if (delta > 1) {
            _stats.lost += (uint32_t)(delta - 1);
        }

        write_offset.seen_mask = delta >= 32 ? 1u : (write_offset.seen_mask << delta) | 1u;
        write_offset.last_index = packet_index;
        write_offset.offset = (size_t)(slot + (int64_t)payload_len);
    }

    mix_at((size_t)slot, payload, payload_len);
}

void AudioMixer::anchor(const Key& key, int32_t packet_index, const uint8_t* payload, size_t payload_len) {
    // A new stream starts writing a full jitter lead ahead of the reader. That lead is
    // the buffer that absorbs network jitter.

    if (_audio_buffer_len + payload_len > _buffer_len) {
        ESP_LOGW(TAG, "Dropping incoming packet; jitter lead too small to hold it");
        _stats.overflow_dropped++;
        return;
    }

    const auto slot = _read_offset + _audio_buffer_len;

    _write_offsets[key] = {
        .offset = slot + payload_len,
        .last_index = packet_index,
        .payload_len = payload_len,
        .seen_mask = 1u,
    };

    mix_at(slot, payload, payload_len);
}

void AudioMixer::mix_at(size_t offset, const uint8_t* payload, size_t payload_len) {
    const auto offset_mod = offset % _buffer_len;
    const auto chunk1 = min(_buffer_len - offset_mod, payload_len);

    ESP_ERROR_ASSERT(payload_len <= _buffer_len);

    mix_audio((const int16_t*)payload, (int16_t*)(_buffer + offset_mod), chunk1 / sizeof(int16_t));

    if (chunk1 < payload_len) {
        const auto chunk2 = payload_len - chunk1;

        mix_audio((const int16_t*)(payload + chunk1), (int16_t*)_buffer, chunk2 / sizeof(int16_t));
    }
}

void AudioMixer::mix_audio(const int16_t* source, int16_t* target, size_t samples) {
    for (size_t i = 0; i < samples; i++) {
        const auto source_sample = (int32_t)source[i];
        const auto target_sample = (int32_t)target[i];

        target[i] = clamp<int32_t>(target_sample + source_sample, INT16_MIN, INT16_MAX);
    }
}

void AudioMixer::take(uint8_t* buffer, size_t buffer_len) {
    ESP_ERROR_ASSERT(buffer_len <= _buffer_len);

    auto read_offset_mod = (int)(_read_offset % _buffer_len);
    auto chunk1 = min(_buffer_len - read_offset_mod, buffer_len);

    ESP_ERROR_ASSERT(read_offset_mod >= 0 && read_offset_mod < _buffer_len);
    ESP_ERROR_ASSERT(chunk1 <= buffer_len);
    ESP_ERROR_ASSERT(chunk1 + read_offset_mod <= _buffer_len);

    memcpy(buffer, _buffer + read_offset_mod, chunk1);
    memset(_buffer + read_offset_mod, 0, chunk1);

    if (chunk1 < buffer_len) {
        auto chunk2 = buffer_len - chunk1;

        ESP_ERROR_ASSERT(chunk2 > 0 && chunk2 <= buffer_len && chunk2 <= _buffer_len);

        memcpy(buffer + chunk1, _buffer, chunk2);
        memset(_buffer, 0, chunk2);
    }

    _read_offset += buffer_len;

    // A stream whose write head has fallen behind the reader has nothing buffered left.
    // Drop it; the next packet from that source anchors a fresh stream.

    erase_if(_write_offsets, [this](const auto& pair) { return pair.second.offset < _read_offset; });
}
