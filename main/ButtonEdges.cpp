#include "support.h"

#include "ButtonEdges.h"

#include "esp_check.h"
#include "hal/gpio_ll.h"

LOG_TAG(ButtonEdges);

esp_err_t ButtonEdges::begin(gpio_num_t pin) {
    _pin = pin;
    // Where the first burst starts from; the button is released at boot but for a finger on it.
    _down = gpio_get_level(pin) == 0;

    const auto err = install_isr();
    // Without the interrupt the level would stay as read here, and with a finger on the button at boot
    // the read task would hold back the microphone for good.
    if (err != ESP_OK) {
        _down = false;
    }

    return err;
}

esp_err_t ButtonEdges::install_isr() {
    ESP_RETURN_ON_ERROR(gpio_set_intr_type(_pin, GPIO_INTR_ANYEDGE), TAG, "Cannot interrupt on the button's edges");

    // In IRAM, so that an edge during a flash write, as of NVS, is timed when it comes and not once the
    // write is done. Every handler of the service must be in IRAM then, and this is the only one. Another
    // component may have installed the service already, in which case it is as that one installed it.
    const auto err = gpio_install_isr_service(ESP_INTR_FLAG_IRAM);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "Cannot install the GPIO interrupt service");
        return err;
    }

    return gpio_isr_handler_add(_pin, isr, this);
}

bool ButtonEdges::read(uint32_t& sequence, ButtonBurst& burst, uint32_t& lost) const {
    while (true) {
        const auto published = _published.load(std::memory_order_acquire);
        if (sequence == published) {
            return false;
        }

        // The slots of the bursts more than the ring behind hold later ones.
        if (published - sequence > SLOTS) {
            lost += published - SLOTS - sequence;
            sequence = published - SLOTS;
        }

        const auto next = sequence + 1;
        const auto& slot = _slots[next % SLOTS];

        const auto before = slot.sequence.load(std::memory_order_acquire);
        const auto time_high = slot.time_high.load(std::memory_order_relaxed);
        const auto time_low = slot.time_low.load(std::memory_order_relaxed);
        const auto held_us = slot.held_us.load(std::memory_order_relaxed);
        const auto pressed = slot.pressed.load(std::memory_order_relaxed);
        std::atomic_thread_fence(std::memory_order_acquire);
        const auto after = slot.sequence.load(std::memory_order_relaxed);

        sequence = next;

        // The interrupt wrote a later burst into the slot before or while it was read.
        if (before != next || after != next) {
            lost++;
            continue;
        }

        burst = {
            .sequence = next,
            .time_us = (int64_t)(((uint64_t)time_high << 32) | time_low),
            .pressed = pressed,
            .held_us = held_us,
        };

        return true;
    }
}

void IRAM_ATTR ButtonEdges::isr(void* arg) { ((ButtonEdges*)arg)->on_edge(); }

// In the GPIO interrupt, which runs during flash writes too: it calls only what is in IRAM or inline.
void IRAM_ATTR ButtonEdges::on_edge() {
    const auto now = esp_timer_get_time();
    const auto previous = _last_edge_time;
    _last_edge_time = now;

    // Each edge's interrupt reads the level, so the last one of a burst reads where the pin settled.
    // gpio_get_level() is in flash.
    const bool was_down = _down.load(std::memory_order_relaxed);
    const bool down = gpio_ll_get_level(&GPIO, _pin) == 0;

    // A bounce: its burst was published at its first edge.
    if (previous && now - previous < BOUNCE_US) {
        _down.store(down, std::memory_order_release);
        return;
    }

    // A burst takes the button from where the one before left it to the other level. The level read at
    // its own first edge can be a bounce's: on the bench one long press in six read as released there,
    // and its release went unblanked as a short press.
    const bool pressed = !was_down;

    uint32_t held_us = 0;
    if (pressed) {
        _press_time = now;
    } else {
        if (_press_time) {
            const auto held = now - _press_time;
            held_us = held < UINT32_MAX ? (uint32_t)held : UINT32_MAX;
        }
        _press_time = 0;
    }

    // The interrupt is the only writer, so it counts with what it published.
    const auto sequence = _published.load(std::memory_order_relaxed) + 1;
    auto& slot = _slots[sequence % SLOTS];

    slot.sequence.store(0, std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_release);
    slot.time_high.store((uint32_t)((uint64_t)now >> 32), std::memory_order_relaxed);
    slot.time_low.store((uint32_t)now, std::memory_order_relaxed);
    slot.held_us.store(held_us, std::memory_order_relaxed);
    slot.pressed.store(pressed, std::memory_order_relaxed);
    slot.sequence.store(sequence, std::memory_order_release);

    _published.store(sequence, std::memory_order_release);

    // After the burst is out: a reader that sees the button up from here on has its release.
    _down.store(down, std::memory_order_release);
}
