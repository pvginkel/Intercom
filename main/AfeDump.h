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
//          a frame being one sample per channel at 16 kHz. Every frame counts, sent or dropped, so a
//          gap here is a datagram lost anywhere, on the device (dropped()) or on the network.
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
    // What one kind's writer keeps: which dump its frame counter belongs to.
    struct Stream {
        uint32_t generation;
        uint32_t next_frame;
    };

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
    // One writer each: the feed's task for the input, the fetch's for the output.
    Stream _streams[2]{};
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

    // From the feed's or the fetch's task, one task per kind: `frames` frames of `channels` samples.
    // It never waits.
    void write(Kind kind, const int16_t* samples, size_t frames, uint8_t channels);

    Stats get_stats() const { return {.sent = _sent, .dropped = _dropped}; }

private:
    void send_task();
    bool send(const uint8_t* datagram, size_t length, const sockaddr_in& target);
};
