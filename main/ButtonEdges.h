#pragma once

#include <atomic>

#include "driver/gpio.h"
#include "freertos/FreeRTOS.h"

// A burst of the push button's edges: its first edge, and the edges that each follow the one before
// within ButtonEdges::BOUNCE_US, which are the contacts bouncing.
struct ButtonBurst {
    // +1 per burst, from 1 on.
    uint32_t sequence;
    // The esp_timer time of its first edge, in microseconds.
    int64_t time_us;
    // Whether it pressed the button: the level the burst before left the pin at was released (high).
    bool pressed;
    // For a release, how long the button was down since the press before it; 0 when the interrupt saw
    // no press since the release before.
    uint32_t held_us;
};

// The push button's edges, timed in a GPIO interrupt, for the recording device's click blanker
// (ClickBlanker). Controls' Bounce2 polls the button every 10 ms and reports a release 50 ms after it
// at the earliest, by which time the read task has fed the click to the AFE; the interrupt has the
// time of the edge itself. Bounce2 goes on reading the pin's level as before.
//
// The interrupt also keeps whether the button is down now, for the read task, which holds back the
// microphone while it is: the release clicks before its contact opens, and the blanker can only blank
// what has not gone to the AFE yet.
//
// The interrupt is the writer and one task the only reader, and the reader never waits for the
// interrupt: the interrupt writes each burst into a ring of slots, each under a sequence lock of its
// own, and then publishes its sequence number. A reader that falls more than the ring behind loses
// the oldest bursts, and is told how many. The bench's console simulates edges too (simulate()), as a
// second writer, which a spinlock keeps from the interrupt.
//
// The object lives in internal RAM: the interrupt runs during flash writes too.
class ButtonEdges {
public:
    // An edge this close to the one before belongs to its burst.
    static constexpr int64_t BOUNCE_US = 10000;

private:
    // A burst comes in every 10 ms at the most, and the reader reads every 32 ms, a block of the
    // microphone.
    static constexpr uint32_t SLOTS = 8;

    // The interrupt sets the sequence number to 0 while it writes the slot, and to the burst's once it
    // has: a reader that sees the burst's number both before and after it reads the rest has read the
    // burst whole. The time is in two halves, because a 64-bit atomic is not lock-free on the ESP32-S3,
    // and its lock is not for an interrupt.
    struct Slot {
        std::atomic<uint32_t> sequence{};
        std::atomic<uint32_t> time_high{};
        std::atomic<uint32_t> time_low{};
        std::atomic<uint32_t> held_us{};
        std::atomic<bool> pressed{};
    };

    gpio_num_t _pin{GPIO_NUM_NC};
    Slot _slots[SLOTS];
    // The last burst written whole, which is the writers' count too.
    std::atomic<uint32_t> _published{};
    // The writers' own: the time of the last edge, and that of the press the button is in, 0 while it
    // is released.
    int64_t _last_edge_time{};
    int64_t _press_time{};
    // The level the interrupt read at the last edge, pressed being low: after a burst, where the pin
    // settled. begin() reads it first. The interrupt sets it after it published the burst of the edge,
    // so that a reader that sees the button up has the burst that released it. A bool is lock-free, so
    // its atomic loads and stores are inline instructions, which the interrupt can run from IRAM.
    std::atomic<bool> _down{};
    // Between the interrupt and simulate(), the writers.
    portMUX_TYPE _writer = portMUX_INITIALIZER_UNLOCKED;

public:
    // From the task that configured the pin as an input: interrupts on each edge of the pin from here
    // on. A failure leaves the button without edges, which Controls does not need, and up for good.
    esp_err_t begin(gpio_num_t pin);

    // From the one reader: the burst after `sequence`, which it moves on to that burst, or false when
    // there is none. The bursts the ring overwrote before they were read are skipped, and added to
    // `lost`.
    bool read(uint32_t& sequence, ButtonBurst& burst, uint32_t& lost) const;

    // From the one reader: whether the button is down now, as the interrupt last read the pin. Once it
    // answers false, read() has the burst of the release.
    bool is_down() const { return _down.load(std::memory_order_acquire); }

    // From a task, for the bench: an edge to `down`, as if the pin had gone there now, which the click
    // blanker takes as the button's. Controls polls the pin itself, so it starts no call. The console's
    // `button`.
    void simulate(bool down);

private:
    esp_err_t install_isr();
    static void isr(void* arg);
    void on_edge(int64_t now, bool down);
};
