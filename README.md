# TODO

- BLink lights during startup.
- Blink lights on failure.

# Pin assignment

Pin numbers differ per hardware version and are defined authoritatively in
[`main/board_config.h`](main/board_config.h) (selected by the `HARDWARE_VERSION`
compile definition). Refer to that file rather than duplicating the numbers here;
the wire colours are:

- PB = purple, LR = orange, LG = orange
- Speaker: LRC = green, BCLK = blue, SDI = yellow
- Microphone: WS = green, SCK = blue, SDO = yellow
