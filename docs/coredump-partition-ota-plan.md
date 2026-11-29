# Coredump partition over the air — plan

**Parked (operator, 2026-11-29): not now.** The audio release ships the partition in
`partitions.csv` only, and each intercom gets it at its next USB flash. Nothing below is built.

Written 2026-11-29. It puts the 64 KB `coredump` partition, which `partitions.csv` gained in
the audio plan's W9 (`aad9f1f`), onto every intercom without a USB flash, and then takes the
code out again.

**The plan in one paragraph.** One release teaches esp-mdm (esp-libs) to add partitions to the
table on flash. At its first boot on that release, each intercom rewrites its table to the
build's own, which adds `coredump`, and restarts. A second release removes the code once every
intercom reports the new table. The rewrite only ever adds partitions, in space no partition
uses, and leaves any other table alone. Both releases go through the bench first, and each push
waits for the operator's go.

## Decision for the operator: ship it as its own release, after the audio release

**Recommendation: release 1 below goes out after W10's audio release, not with it.** W10 waits
only on its bench OTA check. This plan needs its esp-libs code and a bench session first, so
riding along would hold the audio release for it. A release with two changes is also harder to
read if one of them goes wrong.

Riding along would save one OTA install round. That round costs a reboot of every intercom, and
the half-second leak of a fresh canceller on each one's next first call (the audio plan's
symptom 1).

Record: none. W10's push order, esp-libs and then Intercom, each on the operator's go, holds
either way.

## Risk

The worst case is the one the partition needs anyway: a USB flash of each intercom. In the
operator's words (2026-11-29): "Worst case I need to flash all my devices, which I would have to
do anyway." Two things lead there:

- **A power cut in the unsafe window.** The window is one 4 KB sector erase and a 256-byte
  write, about 50 ms, once per intercom. A cut there leaves that intercom unbootable until a USB
  flash. Across a handful of mains-powered units this is negligible.
- **A bug that writes a bad table.** This is the real risk, and the rule, the read-back and the
  bench steps below are there against it. It would hit every intercom on the release at once,
  and each stays dark until it is flashed.

A crash in the new code cannot strand the fleet. The code runs after the boot-time update check,
so a fixed release still installs over the air (the repo's CLAUDE.md, after #94).

## What the code does

It lives in esp-mdm, beside `ApplicationBase`.

- **Opt-in.** A Kconfig option, `MDM_PARTITION_TABLE_UPDATE`, is off by default, so no other
  firmware built on esp-libs changes. With it on, esp-mdm's CMake embeds the build's own
  `partition_table/partition-table.bin`, the bytes a USB flash writes. Intercom turns the option
  on in `sdkconfig.defaults`.
- **Where it runs.** At the end of `ApplicationBase::begin_after_initialization()`, after
  `Startup complete`. That is after the update check, and with MQTT up, so its log lines reach
  Elasticsearch. On a restart, LogManager's shutdown handler flushes the log for up to 5 s.
- **The rule.** It reads the table at 0x8000 into a heap buffer: this runs on the main task,
  whose stack the update check's TLS needs (#94). Then:
  - The table equals the embedded one: it logs `Partition table is current` and returns.
  - Every partition entry on flash is in the embedded table byte for byte, and the embedded table
    only adds entries: it updates the table.
  - Anything else, it logs a warning and leaves the table alone. That covers an entry moved,
    resized or gone; flash encryption or secure boot on; and an embedded table that fails IDF's
    own `esp_partition_table_verify()`.
- **The update.**
  1. Erase each added partition's range, so the new `coredump` starts blank.
  2. Lift the flash write guard for this write only. `sdkconfig` has
     `CONFIG_SPI_FLASH_DANGEROUS_WRITE_ABORTS=y`, so a plain write to 0x8000 calls `abort()`.
     `esp_flash_set_dangerous_write_protection()` (IDF 5.5.3, `esp_flash_internal.h`) lifts it
     around the one write; `CONFIG_SPI_FLASH_DANGEROUS_WRITE_ALLOWED` would lift it for the
     whole firmware, and is not used.
  3. Erase the table's sector, write the embedded table, put the guard back, read the table back
     and compare.
  4. On a mismatch, write again, and do not restart: the running firmware needs no table until
     its next boot. On a match, log `Partition table updated: added coredump; restarting`, and
     restart.
- **After the restart:**
  - the bootloader's partition list shows `coredump`;
  - esp-mdm's uploader logs `No core dump found to upload, error ESP_ERR_INVALID_SIZE`, which
    means a blank partition (on the old table it forwards no line at all);
  - the new code logs `Partition table is current`.

Both hardware versions build from the one `partitions.csv`, so they embed the same table. The
bench is v2. Nothing in the rule depends on the hardware version.

The esp-libs commits go where the notch's esp-libs commit went. The audio plan still asks whether
that is this environment or esp-libs's own.

## Steps

1. **Code.**
   - esp-mdm: the class, the option and the CMake embed.
   - Intercom: the option on, and a `panic` console command for the crash in step 2. The command
     stays after the removal, as the way to check a dump on the bench.
2. **Bench, with OTA off** (intercom_6; OTA off keeps the update check from replacing the build).
   The bench writes only the images `flasher_args.json` names, so each table below goes on from a
   scratch copy of the build directory whose `flasher_args.json` points 0x8000 at it.
   - **A table it must refuse**: the old table plus a partition the build lacks. It logs the
     warning, writes nothing and does not restart.
   - **The old table**, generated from `partitions.csv` before `aad9f1f`: one boot updates it and
     restarts, and the next shows `coredump` and `Partition table is current`.
   - **A crash**: `panic` from the console saves a dump, and the next boot uploads it to IoT
     Support, where it decodes. **This gates release 1.** If the dump does not fit 64 KB, it is
     trimmed by configuration (fewer tasks in it). The partition cannot grow: it sits against the
     end of the flash, and only moving `ota_1` would make room, which the rule refuses.
3. **Bench OTA check**, as the repo's CLAUDE.md asks. OTA goes on for intercom_6, by the
   operator or with their leave through the `kubecoder:iotsupport` skill. Flash the release
   build and let it get through the update check, install the current release over the air and
   reach `Startup complete`.
4. **Release 1.** On the operator's go, push esp-libs, then Intercom. Follow the build with
   `track_build.py Firmware/Intercom --hash <sha>`.
5. **Fleet check.** For every intercom IoT Support lists, Elasticsearch (`logstash-http-*`, by
   `entity_id`) shows `Partition table updated` and then `Partition table is current` on the new
   version.
   - An intercom with OTA off, or offline, goes on a list of stragglers. It keeps the old table
     and gets the partition at its next USB flash.
   - An intercom that goes silent after `Partition table updated` is the worst case. The
     operator hears of it at once.
6. **Release 2, the removal.** It starts once every intercom has passed step 5 or is on the list
   of stragglers.
   - Intercom drops the option; esp-libs drops the class, the option and the embed.
   - A bench OTA check as in step 3, then the push on the operator's go.
   - Every intercom reaches `Startup complete` on the new version. A straggler that skipped
     release 1 runs on as before.
7. **The record.** The audio plan's W9 gets the outcome.

The operator is needed for the decision above, for OTA on the bench (steps 3 and 6) and for each
push (steps 4 and 6). The rest runs without them: about a session for steps 1 to 3, then waiting
on the fleet.
