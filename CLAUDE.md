# Releases reach every intercom over the air

A push to `main` runs Firmware/Intercom, which releases the firmware to IoT Support. A push that
changes only docs releases too, because the Jenkinsfile has no path filter. Every intercom with
OTA on installs the release when it next boots.

A release that breaks the boot-time update check cannot be fixed over the air, because the check
is what would fetch the fix. Each device then needs a USB flash. On 2026-11-28, Firmware/Intercom
#94 overflowed the main task's stack in that check and left every intercom in a reset loop.

Before you ask the operator to push a change to the firmware, suggest a bench OTA check:

- flash the build onto the bench intercom, with OTA on for it in IoT Support;
- let it get through the update check, install the release over the air, and reach
  `Startup complete`.

A bench test with OTA off never runs the update check.
