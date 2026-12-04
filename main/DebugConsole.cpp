#include "support.h"

#include "DebugConsole.h"

#include <algorithm>

#include "Signal.h"
#include "defer.h"
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#include "esp_console.h"
#include "esp_heap_caps.h"
#include "freertos/task.h"

LOG_TAG(DebugConsole);

#ifndef CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG
#error The debug console reads the primary console, which must be USB-Serial-JTAG
#endif
#ifndef CONFIG_FREERTOS_GENERATE_RUN_TIME_STATS
#error The tasks command of the debug console needs CONFIG_FREERTOS_GENERATE_RUN_TIME_STATS
#endif
#ifndef CONFIG_FREERTOS_VTASKLIST_INCLUDE_COREID
#error The tasks command of the debug console needs CONFIG_FREERTOS_VTASKLIST_INCLUDE_COREID
#endif

// The console's own task, so that nothing it does lands on the main task's stack, which the boot-time
// update check needs. Its deepest paths are a printf of a float under esp_console_run and esp_restart's
// shutdown handlers, as in ESP-IDF's console examples, which give their task the same 4 KB.
static constexpr uint32_t TASK_STACK_SIZE = 4096;
// Below the audio tasks, beside the app's task on core 0: the echo canceller has core 1.
static constexpr UBaseType_t TASK_PRIORITY = 1;
static constexpr BaseType_t TASK_CORE = 0;
static constexpr size_t MAX_ARGS = 8;
// How long a command waits for the app's task. The task runs the boot-time update check, which can
// keep it busy for longer.
static constexpr uint32_t APP_TASK_TIMEOUT_MS = 5000;
// What tasks measures CPU use over.
static constexpr uint32_t CPU_SAMPLE_MS = 1000;
static constexpr auto PROMPT = "intercom> ";
// Indexed by esp_log_level_t.
static const char* const LOG_LEVELS[] = {"none", "error", "warn", "info", "debug", "verbose"};

// The app's task fills it in. That task's job shares it with the console, so a job that runs after the
// console stopped waiting still has somewhere to put the state, and the last of the two frees it.
struct DebugConsole::StateRequest {
    Signal done;
    cJSON* state{};

    ~StateRequest() {
        if (state) {
            cJSON_Delete(state);
        }
    }
};

// A job for the app's task and the text it answers, shared with that task's job as StateRequest is.
struct DebugConsole::Request {
    Signal done;
    bool started{};
    std::string reply;
};

template <int (DebugConsole::*method)(int, char**)>
static int call_command(void* context, int argc, char** argv) {
    return (static_cast<DebugConsole*>(context)->*method)(argc, argv);
}

void DebugConsole::begin(Handlers handlers) {
    _handlers = std::move(handlers);

    // Not fatal: the intercom works without its console.
    if (xTaskCreatePinnedToCore([](void* param) { ((DebugConsole*)param)->task_loop(); }, "console", TASK_STACK_SIZE,
                                this, TASK_PRIORITY, nullptr, TASK_CORE) != pdPASS) {
        ESP_LOGE(TAG, "Cannot create the console's task");
    }
}

esp_err_t DebugConsole::setup() {
    const esp_console_config_t config = {
        .max_cmdline_length = MAX_LINE_LENGTH,
        .max_cmdline_args = MAX_ARGS,
        .heap_alloc_caps = MALLOC_CAP_DEFAULT,
        .hint_color = 39,
        .hint_bold = 0,
    };
    ESP_ERROR_RETURN(esp_console_init(&config));

    ESP_ERROR_RETURN(esp_console_register_help_command());

    const esp_console_cmd_t commands[] = {
        {
            .command = "heap",
            .help = "Free, minimum-ever-free and largest free block of internal RAM and PSRAM, in bytes",
            .hint = nullptr,
            .func_w_context = call_command<&DebugConsole::heap_command>,
            .context = this,
        },
        {
            .command = "tasks",
            .help = "Each task's core, priority, minimum-ever-free stack in bytes, and its share of one core over "
                    "the next second",
            .hint = nullptr,
            .func_w_context = call_command<&DebugConsole::tasks_command>,
            .context = this,
        },
        {
            .command = "state",
            .help = "The device state the firmware sends over MQTT, audio_stats included, as JSON",
            .hint = nullptr,
            .func_w_context = call_command<&DebugConsole::state_command>,
            .context = this,
        },
        {
            .command = "audio",
            .help = "Without arguments, the audio configuration. With them, sets one setting as an MQTT "
                    "audio_config does: it is saved to NVS, and applied at once for microphone_gain_bits, "
                    "recording_auto_volume_enabled, recording_smoothing_factor and the playback_notch_ "
                    "settings, or by a restart for the others",
            .hint = "[<name> <value>]",
            .func_w_context = call_command<&DebugConsole::audio_command>,
            .context = this,
        },
        {
            .command = "log",
            .help = "Sets the log level of a tag, or of every tag with *",
            .hint = "<tag|*> <none|error|warn|info|debug|verbose>",
            .func_w_context = call_command<&DebugConsole::log_command>,
            .context = this,
        },
        {
            .command = "restart",
            .help = "Restarts the device",
            .hint = nullptr,
            .func_w_context = call_command<&DebugConsole::restart_command>,
            .context = this,
        },
        {
            .command = "endpoint",
            .help = "Without arguments, the endpoints the microphone goes to. With them, adds or removes one, as "
                    "the MQTT add_endpoint and remove_endpoint do",
            .hint = "[add|remove <IPv4 address>:<port>]",
            .func_w_context = call_command<&DebugConsole::endpoint_command>,
            .context = this,
        },
        {
            .command = "recording",
            .help = "Without arguments, whether the device records. With one, starts or stops recording, as the "
                    "MQTT recording does",
            .hint = "[on|off]",
            .func_w_context = call_command<&DebugConsole::recording_command>,
            .context = this,
        },
        {
            .command = "volume",
            .help = "Without arguments, the volume. With one, sets it, as the MQTT set/volume does: it is saved "
                    "to NVS, with no restart",
            .hint = "[<0..1>]",
            .func_w_context = call_command<&DebugConsole::volume_command>,
            .context = this,
        },
        {
            .command = "notch",
            .help = "Without arguments, the notch on the speaker's resonance. With them, sets it at once, also "
                    "while playing, until the next boot or audio_config, with no NVS write (audio's "
                    "playback_notch_ settings save it): a peaking cut of <dB> (negative) at <Hz>, Q 4 unless "
                    "given, after the tone and before the volume, so the echo canceller's reference has it too; "
                    "off turns it off. A refused setting leaves it as it was",
            .hint = "[<Hz> <dB> [<Q>]|off]",
            .func_w_context = call_command<&DebugConsole::notch_command>,
            .context = this,
        },
        {
            .command = "dump",
            .help = "Without arguments, where the AFE dump goes. With a target, sends the AFE's input and output "
                    "there as UDP datagrams, from frame 0 and sequence number 0; off stops it. Off at boot",
            .hint = "[<IPv4 address>:<port>|off]",
            .func_w_context = call_command<&DebugConsole::dump_command>,
            .context = this,
        },
        {
            .command = "afe",
            .help = "Without arguments, the AFE's settings. With a setting, changes it until the next boot, with "
                    "no NVS write, and recreates the AFE, also while recording: type vc|fd, nlp "
                    "normal|aggr|veryaggr, filter <1..8>, ns on|off, agc on|off, agc_gain <0..90 dB>, agc_target "
                    "<0..31, -dBFS>, linear_gain <0.1..10>; mic_gain_bits <0..16> changes the gain before the "
                    "AFE, with no recreate. reset recreates it as it is, with a fresh echo canceller",
            .hint = "[reset|<setting> <value>]",
            .func_w_context = call_command<&DebugConsole::afe_command>,
            .context = this,
        },
        {
            .command = "click",
            .help = "Without arguments, whether the click blanker is on. With one, turns it on or off until the next "
                    "boot, with no NVS write; on at boot. It zeroes the microphone from 5 ms before to 35 ms after "
                    "the release of a long press during a recording, the start of a ChatGPT call, before the AFE, "
                    "so the button's click does not reach it. The log has a line for each of the button's edges "
                    "during a recording, with the microphone's peak around it",
            .hint = "[on|off]",
            .func_w_context = call_command<&DebugConsole::click_command>,
            .context = this,
        },
        {
            .command = "button",
            .help = "For the bench: an edge of the push button, down or up now, as the click blanker takes it. "
                    "Controls reads the pin itself, so it sees no press and starts no call. A ChatGPT call's "
                    "start is 'button down', 'recording on', then 'button up' while it records",
            .hint = "down|up",
            .func_w_context = call_command<&DebugConsole::button_command>,
            .context = this,
        },
    };

    for (const auto& command : commands) {
        ESP_ERROR_RETURN(esp_console_cmd_register(&command));
    }

    // The driver takes the port's input on an interrupt, so the read in task_loop() blocks instead of
    // polling. The console's output goes through the driver from here on as well: plain writes to the
    // port and the driver's interrupt cannot share it.
    usb_serial_jtag_driver_config_t driver_config = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    ESP_ERROR_RETURN(usb_serial_jtag_driver_install(&driver_config));
    usb_serial_jtag_vfs_use_driver();

    return ESP_OK;
}

void DebugConsole::task_loop() {
    const auto err = setup();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Cannot set up the console: %s", esp_err_to_name(err));
        vTaskDelete(nullptr);
        return;
    }

    ESP_LOGI(TAG, "Console ready on USB-Serial-JTAG; help lists its commands");

    size_t length = 0;
    bool too_long = false;
    char previous = 0;

    while (true) {
        uint8_t buffer[32];
        const auto read = usb_serial_jtag_read_bytes(buffer, sizeof(buffer), portMAX_DELAY);

        for (int i = 0; i < read; i++) {
            const auto c = (char)buffer[i];
            const auto ends_line = c == '\r' || c == '\n';
            // A CR, an LF or a CR LF ends a line.
            const auto ends_empty_line = c == '\n' && previous == '\r';

            if (!ends_line) {
                if (length < sizeof(_line) - 1) {
                    _line[length++] = c;
                } else {
                    too_long = true;
                }
            } else if (!ends_empty_line) {
                if (too_long) {
                    printf("The line is longer than %d characters\n", (int)sizeof(_line) - 1);
                } else {
                    _line[length] = 0;
                    run(_line);
                }

                length = 0;
                too_long = false;

                fputs(PROMPT, stdout);
                fflush(stdout);
            }

            previous = c;
        }
    }
}

void DebugConsole::run(const char* line) {
    int result;
    const auto err = esp_console_run(line, &result);

    // ESP_ERR_INVALID_ARG is an empty line. A command that fails says why itself.
    if (err == ESP_ERR_NOT_FOUND) {
        printf("Unknown command; help lists them\n");
    } else if (err != ESP_OK && err != ESP_ERR_INVALID_ARG) {
        printf("The console failed: %s\n", esp_err_to_name(err));
    }
}

// The state from the app's task, where the device lives; nullptr, having said why, when there is none.
std::shared_ptr<DebugConsole::StateRequest> DebugConsole::fetch_state() {
    auto request = std::make_shared<StateRequest>();

    if (!_queue.try_enqueue([this, request]() {
            request->state = _handlers.get_state();
            request->done.signal();
        })) {
        printf("The app's queue is full\n");
        return nullptr;
    }

    if (!request->done.wait(pdMS_TO_TICKS(APP_TASK_TIMEOUT_MS))) {
        printf("The app's task did not answer within %d ms; at boot it runs the update check\n",
               (int)APP_TASK_TIMEOUT_MS);
        return nullptr;
    }

    if (!request->state) {
        printf("The device has not started yet; it starts once the network is up\n");
        return nullptr;
    }

    return request;
}

// Runs `job` on the app's task once the device has started, and prints what it answers; false, having
// said why, when it did not run.
bool DebugConsole::run_on_device(std::function<std::string()> job) {
    auto request = std::make_shared<Request>();

    if (!_queue.try_enqueue([this, request, job]() {
            request->started = _handlers.is_device_started();
            if (request->started) {
                request->reply = job();
            }
            request->done.signal();
        })) {
        printf("The app's queue is full\n");
        return false;
    }

    if (!request->done.wait(pdMS_TO_TICKS(APP_TASK_TIMEOUT_MS))) {
        printf(
            "The app's task did not answer within %d ms; at boot it runs the update check. The command "
            "still runs once it gets to it\n",
            (int)APP_TASK_TIMEOUT_MS);
        return false;
    }

    if (!request->started) {
        printf("The device has not started yet; it starts once the network is up\n");
        return false;
    }

    fputs(request->reply.c_str(), stdout);

    return true;
}

// <IPv4 address>:<port>. The port is checked here: parse_endpoint() takes it with stoi(), which aborts
// on anything but a number in a build without exceptions.
static bool parse_target(const char* value, sockaddr_in& target) {
    const auto colon = strchr(value, ':');
    if (!colon || colon == value) {
        return false;
    }

    // Four parts: lwIP's inet_pton() also takes the shorter forms, such as 1.2.3 for 1.2.0.3.
    if (std::count(value, (const char*)colon, '.') != 3) {
        return false;
    }

    char* end;
    const auto port = strtol(colon + 1, &end, 10);
    if (end == colon + 1 || *end || port < 1 || port > 65535) {
        return false;
    }

    return parse_endpoint(&target, value) == ESP_OK;
}

static std::string format_target(const sockaddr_in& target) {
    const auto ip = ntohl(target.sin_addr.s_addr);
    return strformat("%" PRIu32 ".%" PRIu32 ".%" PRIu32 ".%" PRIu32 ":%d", ip >> 24, (ip >> 16) & 0xff,
                     (ip >> 8) & 0xff, ip & 0xff, ntohs(target.sin_port));
}

static void print_heap(const char* name, uint32_t caps) {
    printf("%-8s  free %7u  min free %7u  largest block %7u\n", name, (unsigned)heap_caps_get_free_size(caps),
           (unsigned)heap_caps_get_minimum_free_size(caps), (unsigned)heap_caps_get_largest_free_block(caps));
}

int DebugConsole::heap_command(int argc, char** argv) {
    print_heap("internal", MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    print_heap("psram", MALLOC_CAP_SPIRAM);

    return 0;
}

int DebugConsole::tasks_command(int argc, char** argv) {
    // With room for the tasks created while it measures.
    const auto capacity = uxTaskGetNumberOfTasks() + 8;
    const auto before = (TaskStatus_t*)calloc(capacity, sizeof(TaskStatus_t));
    const auto after = (TaskStatus_t*)calloc(capacity, sizeof(TaskStatus_t));
    DEFER(free(before); free(after));

    if (!before || !after) {
        printf("Out of memory\n");
        return 1;
    }

    configRUN_TIME_COUNTER_TYPE time_before;
    configRUN_TIME_COUNTER_TYPE time_after;
    const auto count_before = uxTaskGetSystemState(before, capacity, &time_before);
    vTaskDelay(pdMS_TO_TICKS(CPU_SAMPLE_MS));
    const auto count_after = uxTaskGetSystemState(after, capacity, &time_after);
    // The run-time clock is the esp_timer's microseconds, so a core has this much time to give.
    const auto elapsed = time_after - time_before;

    std::sort(after, after + count_after,
              [](const TaskStatus_t& a, const TaskStatus_t& b) { return a.xTaskNumber < b.xTaskNumber; });

    printf("%-16s %4s %4s %8s %6s\n", "task", "core", "prio", "min free", "cpu%");

    for (UBaseType_t i = 0; i < count_after; i++) {
        const auto& task = after[i];
        const auto earlier = std::find_if(before, before + count_before, [&task](const TaskStatus_t& other) {
            return other.xTaskNumber == task.xTaskNumber;
        });

        char core[12] = "-";
        if (task.xCoreID != tskNO_AFFINITY) {
            snprintf(core, sizeof(core), "%d", (int)task.xCoreID);
        }

        printf("%-16s %4s %4u %8u ", task.pcTaskName, core, (unsigned)task.uxCurrentPriority,
               (unsigned)task.usStackHighWaterMark);

        if (earlier != before + count_before && elapsed > 0) {
            printf("%6.1f\n", 100.0 * (task.ulRunTimeCounter - earlier->ulRunTimeCounter) / elapsed);
        } else {
            printf("%6s\n", "-");
        }
    }

    printf("cpu%% is a share of one core over %d ms; IDLE0 and IDLE1 are what each core had spare\n",
           (int)CPU_SAMPLE_MS);

    return 0;
}

int DebugConsole::state_command(int argc, char** argv) {
    const auto request = fetch_state();
    if (!request) {
        return 1;
    }

    const auto json = cJSON_PrintUnformatted(request->state);
    if (!json) {
        printf("Out of memory\n");
        return 1;
    }

    puts(json);
    cJSON_free(json);

    return 0;
}

static bool parse_bool(const char* value, bool& result) {
    if (!strcmp(value, "true") || !strcmp(value, "on") || !strcmp(value, "1")) {
        result = true;
        return true;
    }
    if (!strcmp(value, "false") || !strcmp(value, "off") || !strcmp(value, "0")) {
        result = false;
        return true;
    }
    return false;
}

// The configuration is the audio_config of the state, whose names and types are those of an MQTT
// audio_config, so a change is that document with one value changed, applied as MQTT applies it.
int DebugConsole::audio_command(int argc, char** argv) {
    if (argc != 1 && argc != 3) {
        printf("Usage: audio [<name> <value>]\n");
        return 1;
    }

    const auto request = fetch_state();
    if (!request) {
        return 1;
    }

    const auto config = cJSON_GetObjectItemCaseSensitive(request->state, "audio_config");
    if (!cJSON_IsObject(config)) {
        printf("The state has no audio_config\n");
        return 1;
    }

    if (argc == 1) {
        const cJSON* item;
        cJSON_ArrayForEach(item, config) {
            if (cJSON_IsBool(item)) {
                printf("%s %s\n", item->string, cJSON_IsTrue(item) ? "true" : "false");
            } else {
                printf("%s %g\n", item->string, item->valuedouble);
            }
        }

        return 0;
    }

    const auto name = argv[1];
    const auto value = argv[2];

    const auto item = cJSON_GetObjectItemCaseSensitive(config, name);
    if (!item) {
        printf("Unknown setting %s; audio lists them\n", name);
        return 1;
    }

    if (cJSON_IsBool(item)) {
        bool parsed;
        if (!parse_bool(value, parsed)) {
            printf("%s takes true or false\n", name);
            return 1;
        }
        (void)cJSON_SetBoolValue(item, parsed);
    } else {
        char* end;
        const auto parsed = strtod(value, &end);
        if (end == value || *end) {
            printf("%s takes a number\n", name);
            return 1;
        }
        (void)cJSON_SetNumberValue(item, parsed);
    }

    const auto json = cJSON_PrintUnformatted(config);
    if (!json) {
        printf("Out of memory\n");
        return 1;
    }
    const string document = json;
    cJSON_free(json);

    if (!_queue.try_enqueue([this, document]() { _handlers.apply_audio_configuration(document); })) {
        printf("The app's queue is full\n");
        return 1;
    }

    printf("Applying %s: the device saves it, and restarts unless %s applies at once\n", document.c_str(), name);

    return 0;
}

int DebugConsole::log_command(int argc, char** argv) {
    constexpr int level_count = sizeof(LOG_LEVELS) / sizeof(LOG_LEVELS[0]);

    int level = level_count;
    if (argc == 3) {
        level = std::find_if(LOG_LEVELS, LOG_LEVELS + level_count,
                             [argv](const char* name) { return !strcmp(name, argv[2]); }) -
                LOG_LEVELS;
    }
    if (level == level_count) {
        printf("Usage: log <tag|*> <none|error|warn|info|debug|verbose>\n");
        return 1;
    }

    esp_log_level_set(argv[1], (esp_log_level_t)level);

    printf("Log level of %s is %s\n", argv[1], LOG_LEVELS[level]);
    if (level > CONFIG_LOG_MAXIMUM_LEVEL) {
        printf("This build leaves out the messages above %s (CONFIG_LOG_MAXIMUM_LEVEL)\n",
               LOG_LEVELS[CONFIG_LOG_MAXIMUM_LEVEL]);
    }

    return 0;
}

int DebugConsole::restart_command(int argc, char** argv) {
    printf("Restarting\n");
    fflush(stdout);

    esp_restart();
}

int DebugConsole::endpoint_command(int argc, char** argv) {
    const auto list = [this]() {
        const auto endpoints = _handlers.get_endpoints();
        if (endpoints.empty()) {
            return std::string("No endpoints\n");
        }

        std::string reply;
        for (const auto& endpoint : endpoints) {
            reply += endpoint + "\n";
        }
        return reply;
    };

    if (argc == 1) {
        return run_on_device(list) ? 0 : 1;
    }

    const auto add = argc == 3 && !strcmp(argv[1], "add");
    const auto remove = argc == 3 && !strcmp(argv[1], "remove");
    if (!add && !remove) {
        printf("Usage: endpoint [add|remove <IPv4 address>:<port>]\n");
        return 1;
    }

    sockaddr_in target;
    if (!parse_target(argv[2], target)) {
        printf("An endpoint is <IPv4 address>:<port>\n");
        return 1;
    }

    const std::string endpoint = argv[2];

    return run_on_device([this, add, endpoint, list]() {
        if (add) {
            _handlers.add_endpoint(endpoint);
        } else {
            _handlers.remove_endpoint(endpoint);
        }
        return list();
    })
               ? 0
               : 1;
}

int DebugConsole::recording_command(int argc, char** argv) {
    bool recording = false;
    if (argc > 2 || (argc == 2 && !parse_bool(argv[1], recording))) {
        printf("Usage: recording [on|off]\n");
        return 1;
    }

    const auto set = argc == 2;

    return run_on_device([this, set, recording]() {
        if (set) {
            _handlers.set_recording(recording);
        }
        return std::string(_handlers.is_recording() ? "Recording\n" : "Not recording\n");
    })
               ? 0
               : 1;
}

int DebugConsole::volume_command(int argc, char** argv) {
    float volume = 0;
    if (argc == 2) {
        char* end;
        volume = strtof(argv[1], &end);
        if (end == argv[1] || *end || !isfinite(volume)) {
            printf("Usage: volume [<0..1>]\n");
            return 1;
        }
    } else if (argc != 1) {
        printf("Usage: volume [<0..1>]\n");
        return 1;
    }

    const auto set = argc == 2;

    return run_on_device([this, set, volume]() {
        const auto result = set ? _handlers.set_volume(volume) : _handlers.get_volume();
        return strformat("Volume %.2f\n", result);
    })
               ? 0
               : 1;
}

int DebugConsole::notch_command(int argc, char** argv) {
    static const char* usage = "Usage: notch [<Hz> <dB> [<Q>]|off]\n";

    const auto describe = [this]() {
        float frequency_hz, gain_db, q;
        _handlers.get_notch(frequency_hz, gain_db, q);
        if (gain_db == 0.0f) {
            return std::string("The notch is off\n");
        }
        return strformat("Notch at %.1f Hz, %.1f dB, Q %.2f\n", frequency_hz, gain_db, q);
    };

    if (argc == 1) {
        return run_on_device(describe) ? 0 : 1;
    }

    float frequency_hz = 0, gain_db = 0, q = 4;
    if (argc == 2 && !strcmp(argv[1], "off")) {
        // A gain of 0 dB turns it off.
    } else if (argc == 3 || argc == 4) {
        float* values[] = {&frequency_hz, &gain_db, &q};
        for (int i = 1; i < argc; i++) {
            char* end;
            *values[i - 1] = strtof(argv[i], &end);
            if (end == argv[i] || *end || !isfinite(*values[i - 1])) {
                printf("%s", usage);
                return 1;
            }
        }
        if (gain_db == 0.0f) {
            printf("A gain of 0 dB is off; use notch off\n");
            return 1;
        }
    } else {
        printf("%s", usage);
        return 1;
    }

    return run_on_device([this, frequency_hz, gain_db, q, describe]() {
        if (!_handlers.set_notch(frequency_hz, gain_db, q)) {
            return std::string("Refused: the frequency must be between 0 and half the sample rate, Q above 0\n") +
                   describe();
        }
        return describe();
    })
               ? 0
               : 1;
}

int DebugConsole::dump_command(int argc, char** argv) {
    if (argc == 1) {
        return run_on_device([this]() {
            sockaddr_in target;
            if (!_handlers.get_dump_target(target)) {
                return std::string("The dump is off\n");
            }
            return strformat("Dumping to %s\n", format_target(target).c_str());
        })
                   ? 0
                   : 1;
    }

    if (argc != 2) {
        printf("Usage: dump [<IPv4 address>:<port>|off]\n");
        return 1;
    }

    if (!strcmp(argv[1], "off")) {
        return run_on_device([this]() {
            (void)_handlers.set_dump_target(nullptr);
            return std::string("The dump is off\n");
        })
                   ? 0
                   : 1;
    }

    sockaddr_in target;
    if (!parse_target(argv[1], target)) {
        printf("Usage: dump [<IPv4 address>:<port>|off]\n");
        return 1;
    }

    return run_on_device([this, target]() {
        const auto err = _handlers.set_dump_target(&target);
        if (err != ESP_OK) {
            return strformat("Cannot start the dump: %s\n", esp_err_to_name(err));
        }
        std::string reply = strformat("Dumping to %s\n", format_target(target).c_str());
        if (!_handlers.is_recording()) {
            reply += "Not recording: the AFE runs, and the dump sends, once recording is on\n";
        }
        return reply;
    })
               ? 0
               : 1;
}

int DebugConsole::afe_command(int argc, char** argv) {
    AfeSettings settings;
    uint8_t microphone_gain_bits;
    if (_handlers.get_afe_settings(settings, microphone_gain_bits) != ESP_OK) {
        printf("The device has not started yet; it starts once the network is up\n");
        return 1;
    }

    const auto print = [](const AfeSettings& settings, uint8_t microphone_gain_bits) {
        fputs(settings.format().c_str(), stdout);
        printf("mic_gain_bits %d\n", microphone_gain_bits);
    };

    if (argc == 1) {
        print(settings, microphone_gain_bits);
        return 0;
    }

    if (argc == 3 && !strcmp(argv[1], "mic_gain_bits")) {
        char* end;
        const auto bits = strtol(argv[2], &end, 10);
        if (end == argv[2] || *end || bits < 0 || bits > 16) {
            printf("mic_gain_bits takes 0 to 16\n");
            return 1;
        }

        _handlers.set_microphone_gain_bits((uint8_t)bits);
        print(settings, (uint8_t)bits);
        return 0;
    }

    // reset recreates it with the settings it has.
    if (argc == 3) {
        std::string error;
        if (!settings.set(argv[1], argv[2], error)) {
            printf("%s\n", error.c_str());
            return 1;
        }
    } else if (argc != 2 || strcmp(argv[1], "reset")) {
        printf("Usage: afe [reset|<setting> <value>], the settings being %s and mic_gain_bits <0..16>\n",
               AfeSettings::USAGE);
        return 1;
    }

    const auto start = esp_timer_get_time();
    const auto err = _handlers.set_afe_settings(settings);
    if (err != ESP_OK) {
        if (err == ESP_ERR_TIMEOUT) {
            printf("The AFE was not recreated in time; it still may be\n");
        } else {
            printf("Cannot recreate the AFE: %s. It has the settings it had\n", esp_err_to_name(err));
        }
        return 1;
    }

    printf("Recreated the AFE in %d ms; the log has its pipeline\n", (int)((esp_timer_get_time() - start) / 1000));
    print(settings, microphone_gain_bits);

    return 0;
}

int DebugConsole::click_command(int argc, char** argv) {
    bool on = false;
    if (argc > 2 || (argc == 2 && !parse_bool(argv[1], on))) {
        printf("Usage: click [on|off]\n");
        return 1;
    }

    if (argc == 2) {
        _handlers.set_click_blanking(on);
    }

    printf("%s\n", _handlers.is_click_blanking() ? "on" : "off");

    return 0;
}

int DebugConsole::button_command(int argc, char** argv) {
    if (argc != 2 || (strcmp(argv[1], "down") != 0 && strcmp(argv[1], "up") != 0)) {
        printf("Usage: button down|up\n");
        return 1;
    }

    _handlers.simulate_button(strcmp(argv[1], "down") == 0);

    return 0;
}
