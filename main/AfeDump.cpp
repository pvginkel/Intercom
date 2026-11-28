#include "support.h"

#include "AfeDump.h"

#include <algorithm>

LOG_TAG(AfeDump);

// About 300 ms of both kinds at 16 kHz, in PSRAM: the ring takes up the network's hiccups, and internal
// RAM goes to the AFE.
static constexpr size_t RING_BYTES = 32 * 1024;
// Below the audio tasks (5), on core 0 beside the network's: the echo canceller has core 1.
static constexpr UBaseType_t TASK_PRIORITY = 4;
static constexpr BaseType_t TASK_CORE = 0;
// sendto() and a log line.
static constexpr uint32_t TASK_STACK_SIZE = 3072;
// A ring item: the dump's generation, then the datagram.
static constexpr size_t ITEM_PREFIX_BYTES = sizeof(uint32_t);
// A failed send logs at most once in this time: esp-mdm ships every log line over MQTT.
static constexpr int64_t ERROR_LOG_INTERVAL_US = 10'000'000;

static void put_u32(uint8_t* buffer, uint32_t value) {
    // The chip is little-endian, as the format is.
    memcpy(buffer, &value, sizeof(value));
}

esp_err_t AfeDump::start(const sockaddr_in& target) {
    if (!_ring) {
        _ring = xRingbufferCreateWithCaps(RING_BYTES, RINGBUF_TYPE_NOSPLIT, MALLOC_CAP_SPIRAM);
        if (!_ring) {
            ESP_LOGE(TAG, "Cannot allocate the dump's ring");
            return ESP_ERR_NO_MEM;
        }
    }

    if (!_task) {
        if (xTaskCreatePinnedToCore([](void* param) { ((AfeDump*)param)->send_task(); }, "afe_dump", TASK_STACK_SIZE,
                                    this, TASK_PRIORITY, &_task, TASK_CORE) != pdPASS) {
            ESP_LOGE(TAG, "Cannot create the dump's task");
            _task = nullptr;
            return ESP_ERR_NO_MEM;
        }
    }

    auto lock = _lock.take();

    _target = target;
    // Never 0, which is off.
    if (++_last_generation == 0) {
        _last_generation = 1;
    }
    _generation = _last_generation;

    const auto ip = ntohl(target.sin_addr.s_addr);
    ESP_LOGI(TAG, "Dumping the AFE's input and output to %" PRIu32 ".%" PRIu32 ".%" PRIu32 ".%" PRIu32 ":%d", ip >> 24,
             (ip >> 16) & 0xff, (ip >> 8) & 0xff, ip & 0xff, ntohs(target.sin_port));

    return ESP_OK;
}

void AfeDump::stop() {
    auto lock = _lock.take();

    if (_generation) {
        ESP_LOGI(TAG, "Dump stopped");
    }

    _generation = 0;
}

sockaddr_in AfeDump::get_target() {
    auto lock = _lock.take();

    return _target;
}

// The input's stream for the running dump, which starts at frame 0.
uint32_t AfeDump::input_generation() {
    const uint32_t generation = _generation;

    if (generation && _input_generation != generation) {
        _input_generation = generation;
        _input_next_frame = 0;
    }

    return generation;
}

void AfeDump::write_input(const int16_t* samples, size_t frames, uint32_t afe_frame) {
    const auto generation = input_generation();
    if (!generation) {
        return;
    }

    const auto first_frame = _input_next_frame;
    _input_next_frame += frames;

    // What the output adds to the AFE's frame number to get the input frame it came from.
    _output_offset = (uint64_t)generation << 32 | (uint32_t)(first_frame - afe_frame);

    enqueue(Kind::Input, generation, first_frame, samples, frames, 2);
}

void AfeDump::skip_input(size_t frames) {
    if (input_generation()) {
        _input_next_frame += frames;
    }
}

void AfeDump::write_output(const int16_t* samples, size_t frames, uint32_t afe_frame) {
    const uint32_t generation = _generation;
    if (!generation) {
        return;
    }

    // Before any input of this dump, the output came from input before it.
    const uint64_t output_offset = _output_offset;
    if ((uint32_t)(output_offset >> 32) != generation) {
        return;
    }

    auto first_frame = (int64_t)afe_frame + (int32_t)(uint32_t)output_offset;

    // The part from input before the dump is left out.
    if (first_frame < 0) {
        const auto before = (size_t)-first_frame;
        if (before >= frames) {
            return;
        }
        samples += before;
        frames -= before;
        first_frame = 0;
    }

    enqueue(Kind::Output, generation, (uint32_t)first_frame, samples, frames, 1);
}

void AfeDump::enqueue(Kind kind, uint32_t generation, uint32_t first_frame, const int16_t* samples, size_t frames,
                      uint8_t channels) {
    const size_t frame_bytes = channels * sizeof(int16_t);
    const size_t max_frames = (MAX_DATAGRAM - HEADER_BYTES) / frame_bytes;

    for (size_t offset = 0; offset < frames; offset += max_frames, first_frame += max_frames) {
        const auto count = min(max_frames, frames - offset);

        void* item;
        if (xRingbufferSendAcquire(_ring, &item, ITEM_PREFIX_BYTES + HEADER_BYTES + count * frame_bytes, 0) != pdTRUE) {
            _dropped++;
            continue;
        }

        const auto prefix = (uint8_t*)item;
        put_u32(prefix, generation);

        const auto header = prefix + ITEM_PREFIX_BYTES;
        memcpy(header, "ICD1", 4);
        // The sender numbers it.
        put_u32(header + 4, 0);
        put_u32(header + 8, first_frame);
        header[12] = (uint8_t)kind;
        header[13] = channels;
        header[14] = 0;
        header[15] = 0;

        memcpy(header + HEADER_BYTES, samples + offset * channels, count * frame_bytes);

        xRingbufferSendComplete(_ring, item);
    }
}

void AfeDump::send_task() {
    while (true) {
        size_t size;
        const auto item = (uint8_t*)xRingbufferReceive(_ring, &size, portMAX_DELAY);
        if (!item) {
            continue;
        }

        uint32_t generation;
        memcpy(&generation, item, sizeof(generation));

        sockaddr_in target;
        bool current;
        {
            auto lock = _lock.take();

            current = generation == _generation;
            target = _target;
        }

        // A datagram of a dump that stopped, or that another has replaced, is left out.
        if (current) {
            if (_sent_generation != generation) {
                _sent_generation = generation;
                _sequence = 0;
            }

            const auto datagram = item + ITEM_PREFIX_BYTES;
            put_u32(datagram + 4, _sequence);

            if (send(datagram, size - ITEM_PREFIX_BYTES, target)) {
                _sequence++;
                _sent++;
            } else {
                _dropped++;
            }
        }

        vRingbufferReturnItem(_ring, item);
    }
}

bool AfeDump::send(const uint8_t* datagram, size_t length, const sockaddr_in& target) {
    if (_socket < 0) {
        _socket = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    }

    auto error = 0;
    if (_socket < 0) {
        error = errno;
    } else if (sendto(_socket, datagram, length, MSG_DONTWAIT, (const sockaddr*)&target, sizeof(target)) < 0) {
        error = errno;
    }

    if (!error) {
        return true;
    }

    const auto now = esp_timer_get_time();
    if (!_error_logged_us || now - _error_logged_us >= ERROR_LOG_INTERVAL_US) {
        _error_logged_us = now;
        ESP_LOGW(TAG, "Sending a dump datagram failed: errno %d; %" PRIu32 " dropped so far", error,
                 (uint32_t)_dropped + 1);
    }

    return false;
}
