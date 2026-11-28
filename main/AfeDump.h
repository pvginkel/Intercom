#pragma once

#include <atomic>

#include "Mutex.h"
#include "freertos/FreeRTOS.h"
#include "freertos/ringbuf.h"
#include "freertos/task.h"
#include "lwip/sockets.h"

// The AFE dump, for the bench's echo test: what goes into the echo canceller and what comes out of
// it, as UDP datagrams to a host:port set on the console. It is off at boot and sends nothing while
// off.
//
// A datagram is at most 1472 bytes: a 16-byte header, then PCM16LE samples.
//
//   0-3    "ICD1"
//   4-7    uint32 LE, the datagram's sequence number: one counter over both kinds, +1 per datagram
//          sent, from 0 at start(). A gap is a datagram the network lost.
//   8-11   uint32 LE, the index of its first frame within its kind's stream: frames since start(),
//          a frame being one sample per channel at 16 kHz. An output frame takes the index of the input
//          frame it came from, so the two line up. Every frame counts, sent or dropped, so a gap here
//          is a datagram lost anywhere, on the device (dropped()) or on the network, or input that was
//          read but not fed to the AFE, as while it is recreated.
//   12     kind: 0 the AFE's input, 1 its output
//   13     channel count: 2 for the input, the microphone and the reference interleaved, as fed to
//          the AFE; 1 for the output, the AFE's fetch result before anything after the AFE touches it
//   14-15  zero
//
// write() is on the feed and fetch paths, so it never waits: it puts each datagram in a ring, and a
// task of its own sends them from a socket of its own, so the microphone's port and its lock stay out
// of it. A datagram the ring has no room for, or that the socket refuses, is dropped and counted.
class AfeDump {
public:
    enum class Kind : uint8_t { Input = 0, Output = 1 };

    struct Stats {
        uint32_t sent;
        uint32_t dropped;
    };

    static constexpr size_t MAX_DATAGRAM = 1472;
    static constexpr size_t HEADER_BYTES = 16;

private:
    RingbufHandle_t _ring{};
    TaskHandle_t _task{};
    int _socket{-1};
    // The running dump's number, or 0 while it is off. A datagram carries the number of the dump it
    // was written for, and one from another is not sent.
    std::atomic<uint32_t> _generation{};
    uint32_t _last_generation{};
    // The target, under the lock. start() sets it before the generation.
    Mutex _lock;
    sockaddr_in _target{};
    // The feed's task's: the dump its input frame counter belongs to.
    uint32_t _input_generation{};
    uint32_t _input_next_frame{};
    // From the feed's task to the fetch's: what turns the AFE's frame number into the input's, with the
    // dump it belongs to in the top half.
    std::atomic<uint64_t> _output_offset{};
    // The sender's: the dump its sequence counter belongs to.
    uint32_t _sent_generation{};
    uint32_t _sequence{};
    int64_t _error_logged_us{};
    std::atomic<uint32_t> _sent{};
    std::atomic<uint32_t> _dropped{};

public:
    // From the app's task. The first start allocates the ring and starts the sender's task, which stay
    // until the next boot.
    esp_err_t start(const sockaddr_in& target);
    void stop();
    bool is_started() const { return _generation != 0; }
    sockaddr_in get_target();

    // None of the writes waits.
    //
    // From the feed's task: `frames` frames of the microphone and the reference, interleaved, the first
    // of them the AFE's `afe_frame`th since it was created.
    void write_input(const int16_t* samples, size_t frames, uint32_t afe_frame);
    // From the feed's task: frames read but not fed, as while the AFE is recreated: the gap shows.
    void skip_input(size_t frames);
    // From the fetch's task: the AFE's output from its `afe_frame`th frame since it was created.
    void write_output(const int16_t* samples, size_t frames, uint32_t afe_frame);

    Stats get_stats() const { return {.sent = _sent, .dropped = _dropped}; }

private:
    uint32_t input_generation();
    void enqueue(Kind kind, uint32_t generation, uint32_t first_frame, const int16_t* samples, size_t frames,
                 uint8_t channels);
    void send_task();
    bool send(const uint8_t* datagram, size_t length, const sockaddr_in& target);
};
