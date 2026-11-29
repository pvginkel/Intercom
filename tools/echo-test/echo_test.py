#!/usr/bin/env python3
"""The bench echo test: plays a known far-end signal through the bench intercom and measures its echo.

    echo_test.py run --label baseline [--volume 0.6]
    echo_test.py analyze <run dir>
    echo_test.py compare <run dir> <run dir>...
    echo_test.py selftest

See README.md for what it measures and the network arrangement.
"""

import argparse
import datetime
import json
import os
import re
import signal
import socket
import sys
import time
from pathlib import Path

import numpy as np

import analysis
import capture
import farend
import listen as listen_mod
from bench import Console, ConsoleError

RUNS_ROOT = Path("/work/scratch/echo-runs")
DEVICE = "10.1.1.85"
DEVICE_PORT = 11106
MIC_PORT = 5101
DUMP_PORT = 5102
# After `recording on`, before the far-end signal: the AFE starts and the mic stream gets going.
SETTLE_S = 1.5
# After the last packet goes out: the sender's 500 ms lead, the device's 200 ms lead and 90 ms of DMA
# play out, then the AFE's latency.
DRAIN_S = 1.2


def public_host():
    """The environment's load-balancer address: the only one at which the intercom reaches this pod."""
    env = os.environ.get("KUBECODER_ENVIRONMENT_ID")
    if not env:
        sys.exit("KUBECODER_ENVIRONMENT_ID is not set; pass --public-host")
    return socket.gethostbyname(f"{env}.home")


def _interrupt(*_):
    raise KeyboardInterrupt


def run(args):
    pcm, segments = farend.build()
    host = args.public_host or public_host()
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(args.out) / f"{stamp}-{args.label}"
    mic_target = f"{host}:{args.mic_port}"
    dump_target = f"{host}:{args.dump_port}"

    console = Console()
    commands = console.commands()
    missing = {"endpoint", "recording"} - commands
    if args.volume is not None:
        missing |= {"volume"} - commands
    if missing:
        sys.exit(f"The firmware's console lacks {', '.join(sorted(missing))}; help lists {', '.join(sorted(commands))}")
    use_dump = "dump" in commands and not args.no_dump
    if not use_dump:
        print("No dump: the analysis has the mic stream only", flush=True)
    if (args.afe or args.fresh) and "afe" not in commands:
        sys.exit("The firmware's console has no afe command")
    afe_settings, fresh = configure_afe(console, args.afe, args.fresh) if "afe" in commands else (None, False)

    mic_rx = capture.Receiver(capture.bind_udp(args.mic_port), "mic")
    dump_rx = capture.Receiver(capture.bind_udp(args.dump_port), "dump") if use_dump else None
    meta = {
        "label": args.label,
        "started_utc": stamp,
        "device": f"{args.device}:{args.device_port}",
        "mic_target": mic_target,
        "dump_target": dump_target if use_dump else None,
        "rate": farend.RATE,
        "segments": segments,
        "commands": sorted(commands),
        "afe": afe_settings,
        "afe_changes": args.afe,
        # Whether the AFE was recreated just before the run, by a change or by `afe reset`.
        "fresh": fresh,
        "warnings": [],
    }

    # A SIGTERM tears down as an interrupt does.
    signal.signal(signal.SIGTERM, _interrupt)

    done = []
    try:
        meta["heap_before"] = console.heap()
        meta["state_before"] = console.state()
        if meta["state_before"].get("recording"):
            meta["warnings"].append("the device was recording before the run")
        mic_rx.start()
        if dump_rx:
            dump_rx.start()
        if args.volume is not None:
            console.run(f"volume {args.volume:g}", expect=r"^Volume ")
            done.append("volume")
        console.run(f"endpoint add {mic_target}", expect=re.escape(mic_target))
        done.append("endpoint")
        if use_dump:
            console.run(f"dump {dump_target}", expect="^Dumping to " + re.escape(dump_target))
            done.append("dump")
        console.run("recording on")
        done.append("recording")

        time.sleep(SETTLE_S)
        if not mic_rx.datagrams:
            raise ConsoleError(f"no mic stream on UDP {args.mic_port} {SETTLE_S} s after recording on")
        if dump_rx and not dump_rx.datagrams:
            raise ConsoleError(f"no dump on UDP {args.dump_port} {SETTLE_S} s after recording on")

        print(f"Playing {len(pcm) / farend.RATE:.1f} s to {args.device}:{args.device_port}", flush=True)
        meta["sender"] = capture.send_stream(pcm, (args.device, args.device_port), farend.RATE)
        time.sleep(DRAIN_S)
        meta["state_after"] = console.state()
    finally:
        teardown(console, done, meta, mic_target)
        mic_rx.stop()
        if dump_rx:
            dump_rx.stop()

    stream, stream_stats = capture.reassemble_stream(mic_rx.datagrams)
    stream_stats["senders"] = dict(mic_rx.senders)
    meta["capture"] = {"stream": stream_stats}
    dump = {}
    if dump_rx:
        dump, dump_stats = capture.reassemble_dump(dump_rx.datagrams)
        dump_stats["senders"] = dict(dump_rx.senders)
        meta["capture"]["dump"] = dump_stats
    try:
        meta["heap_after"] = console.heap()
    except ConsoleError as error:
        meta["warnings"].append(f"heap after: {error}")
    meta["console"] = console.transcript
    analysis.write_run(run_dir, pcm, dump, stream, meta)
    print(f"Saved {run_dir}", flush=True)
    analyze_dir(run_dir)


# The afe settings that change the gain before the AFE and do not recreate it.
NO_RECREATE = {"mic_gain_bits"}


def configure_afe(console, changes, fresh):
    """Applies `afe <key> <value>` for each KEY=VALUE, in order, and answers the settings `afe` then lists.

    Each change but mic_gain_bits recreates the AFE, with a fresh echo canceller. With `fresh`, a run
    whose changes recreated nothing gets an `afe reset`, so every fresh run starts unconverged.
    """
    recreated = False
    for change in changes:
        key, _, value = change.partition("=")
        console.run(f"afe {key} {value}")
        recreated |= key not in NO_RECREATE
    if fresh and not recreated:
        console.run("afe reset")
        recreated = True
    settings = {}
    for text in console.run("afe"):
        key, _, value = text.partition(" ")
        if key and value:
            settings[key] = value.strip()
    for change in changes:
        key, _, value = change.partition("=")
        have = settings.get(key)
        same = have == value
        try:
            same |= have is not None and float(have) == float(value)
        except ValueError:
            pass
        if not same:
            raise ConsoleError(f"afe {key} {value} did not take: afe lists {key} {have}")
    print("AFE: " + ", ".join(f"{k} {v}" for k, v in settings.items()), flush=True)
    return settings, recreated


def teardown(console, done, meta, mic_target):
    """Undoes what the run set up, each step on its own, so one that fails leaves the rest to run."""
    steps = {
        "recording": "recording off",
        "dump": "dump off",
        "endpoint": f"endpoint remove {mic_target}",
        "notch": "notch off",
    }
    for key in ("recording", "dump", "endpoint", "notch"):
        if key in done:
            try:
                console.run(steps[key])
            except Exception as error:  # noqa: BLE001 - the rest still has to run
                meta["warnings"].append(f"teardown {steps[key]!r}: {error}")
                print(f"Teardown {steps[key]!r} failed: {error}", file=sys.stderr, flush=True)
    if "volume" in done:
        volume = (meta.get("state_before") or {}).get("volume")
        if volume is not None:
            try:
                console.run(f"volume {volume:.3g}")
            except Exception as error:  # noqa: BLE001
                meta["warnings"].append(f"teardown volume: {error}")
                print(f"Restoring the volume failed: {error}", file=sys.stderr, flush=True)


def listen(args):
    """Records a real call beside IntercomServer: see listen.py."""
    host = args.public_host or public_host()
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(args.out) / f"{stamp}-{args.label}"
    mic_target = f"{host}:{args.mic_port}"
    dump_target = f"{host}:{args.dump_port}"

    console = Console()
    commands = console.commands()
    missing = {"endpoint", "dump", "afe"} - commands
    if missing:
        sys.exit(f"The firmware's console lacks {', '.join(sorted(missing))}")
    if any(not change.startswith("mic_gain_bits=") for change in args.afe):
        # Any other change recreates the AFE: a fresh canceller in the middle of the calls.
        sys.exit("listen takes --afe mic_gain_bits=N only")
    afe_settings, _ = configure_afe(console, args.afe, False)

    mic_rx = capture.Receiver(capture.bind_udp(args.mic_port), "mic")
    dump_rx = capture.Receiver(capture.bind_udp(args.dump_port), "dump")
    meta = {
        "label": args.label,
        "kind": "listen",
        "started_utc": stamp,
        "mic_target": mic_target,
        "dump_target": dump_target,
        "rate": farend.RATE,
        "afe": afe_settings,
        "afe_changes": args.afe,
        "warnings": [],
    }
    signal.signal(signal.SIGTERM, _interrupt)
    done = []
    watcher = None
    try:
        meta["state_before"] = console.state()
        meta["log_cursor_before"] = console.log_cursor()
        mic_rx.start()
        dump_rx.start()
        console.run(f"endpoint add {mic_target}", expect=re.escape(mic_target))
        done.append("endpoint")
        console.run(f"dump {dump_target}", expect="^Dumping to " + re.escape(dump_target))
        done.append("dump")
        # The notch's changes, from the device's log: this run's toggle, or switched by hand.
        watcher = listen_mod.NotchWatcher(console)
        watcher.start()
        done.append("notch")
        print(f"Listening for {args.duration:g} s at most; stop with Ctrl-C or SIGTERM", flush=True)
        toggle = None
        if args.toggle_notch:
            # One setting alternates with off; two or more take turns, in the order given.
            settings = [" ".join(s.split()) for s in args.toggle_notch]
            if len(settings) == 1:
                settings.append("off")

            def step(setting):
                if setting == "off":
                    return lambda: console.run("notch off", expect="^The notch is off")
                return lambda: console.run(f"notch {setting}", expect="^Notch at ")

            toggle = (args.toggle_s, [(setting, step(setting)) for setting in settings])
            meta["toggle"] = {
                "what": "notch",
                "settings": settings,
                "period_s": args.toggle_s,
                "on_the_clock": args.toggle_clock,
            }
            if args.toggle_clock:
                print(
                    "Notch on the clock: "
                    + "; ".join(
                        f"{setting} from {i * args.toggle_s:g} s" for i, setting in enumerate(settings)
                    )
                    + f", in each {len(settings) * args.toggle_s:g} s since the Unix epoch",
                    flush=True,
                )
        meta["ended_by"], toggles = listen_mod.wait(args.duration, toggle, args.toggle_clock)
        meta["toggle_times"] = toggles
        meta["state_after"] = console.state()
    finally:
        if watcher:
            watcher.stop()
            meta["notch_changes"] = watcher.changes
            meta["warnings"] += [f"notch watcher: {error}" for error in watcher.errors]
        teardown(console, done, meta, mic_target)
        mic_rx.stop()
        dump_rx.stop()
    meta["log_cursor_after"] = console.log_cursor()

    sessions = listen_mod.split_sessions(mic_rx.datagrams)
    meta["capture"] = {"sessions": []}
    run_dir.mkdir(parents=True, exist_ok=True)
    stream = np.zeros(0, np.int16)
    for index, datagrams in enumerate(sessions):
        samples, stats = capture.reassemble_stream(datagrams)
        meta["capture"]["sessions"].append(stats)
        analysis.write_wav(run_dir / f"mic-stream-{index + 1}.wav", samples)
        stream = np.concatenate([stream, samples])
    dump, dump_stats = capture.reassemble_dump(dump_rx.datagrams)
    dump_stats["senders"] = dict(dump_rx.senders)
    meta["capture"]["dump"] = dump_stats
    meta["dump_session_starts"] = listen_mod.session_starts(dump_rx.datagrams)
    changes = meta.get("notch_changes") or []
    if len({setting for _, setting in changes}) > 1:
        meta["toggles"] = listen_mod.toggle_frames(dump_rx.datagrams, changes)
    meta["console"] = console.transcript
    if not sessions:
        meta["warnings"].append("no mic stream: did a call record?")
    analysis.write_run(run_dir, np.zeros(0, np.int16), dump, stream, meta)
    print(f"Saved {run_dir}", flush=True)
    print(listen_mod.save(run_dir, listen_mod.analyze_call(run_dir)))


def analyze_dir(run_dir):
    result = analysis.analyze(run_dir)
    print(analysis.save(run_dir, result))
    return result


def load_result(run_dir):
    path = Path(run_dir) / "analysis.json"
    if path.exists():
        return json.loads(path.read_text())
    result = analysis.analyze(run_dir)
    analysis.save(run_dir, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="set up the device, play, record, tear down and analyse")
    p.add_argument("--label", required=True, help="the run's name, in its directory and the table")
    p.add_argument("--volume", type=float, help="the device volume for the run, 0 to 1; restored after it")
    p.add_argument("--device", default=DEVICE, help=f"the intercom's address ({DEVICE})")
    p.add_argument("--device-port", type=int, default=DEVICE_PORT)
    p.add_argument("--public-host", help="the address the intercom sends to (<env-id>.home, resolved)")
    p.add_argument("--mic-port", type=int, default=MIC_PORT)
    p.add_argument("--dump-port", type=int, default=DUMP_PORT)
    p.add_argument("--no-dump", action="store_true", help="leave the AFE dump off")
    p.add_argument(
        "--afe",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="an afe setting to apply before the run, such as type=fd or mic_gain_bits=2; repeatable, in order. "
        "It lasts until the device's next boot",
    )
    p.add_argument(
        "--fresh",
        action="store_true",
        help="start with a fresh echo canceller: `afe reset`, unless an --afe change recreated the AFE already",
    )
    p.add_argument("--out", default=str(RUNS_ROOT), help=f"where run directories go ({RUNS_ROOT})")

    p = sub.add_parser("listen", help="record a real call beside the server: mic stream and AFE dump; plays nothing")
    p.add_argument("--label", required=True, help="the recording's name, in its directory")
    p.add_argument("--duration", type=float, default=900, help="stop after this many seconds (900)")
    p.add_argument("--public-host", help="the address the intercom sends to (<env-id>.home, resolved)")
    p.add_argument("--mic-port", type=int, default=MIC_PORT)
    p.add_argument("--dump-port", type=int, default=DUMP_PORT)
    p.add_argument(
        "--afe",
        action="append",
        default=[],
        metavar="mic_gain_bits=N",
        help="the mic gain to set first; it lasts until the device's next boot",
    )
    p.add_argument(
        "--toggle-notch",
        action="append",
        metavar="'HZ DB [Q]'|off",
        help="switch the notch on with these settings and off again, in turn, every --toggle-s; given more "
        "than once, the settings take turns instead (off is one); off at the end",
    )
    p.add_argument("--toggle-s", type=float, default=15.0, help="the toggle's period (15 s)")
    p.add_argument(
        "--toggle-clock",
        action="store_true",
        help="switch on the wall clock's multiples of --toggle-s, so the listener knows which setting "
        "plays by their own clock: with 60 and two settings, the first on even minutes",
    )
    p.add_argument("--out", default=str(RUNS_ROOT), help=f"where recordings go ({RUNS_ROOT})")

    p = sub.add_parser("notch", help="set the bench intercom's notch, as listen records by hand")
    p.add_argument("setting", nargs="*", metavar="HZ DB [Q] | off", help="nothing: show it")

    p = sub.add_parser("analyze-call", help="analyse a listen recording again")
    p.add_argument("dir")

    p = sub.add_parser("analyze", help="analyse a run directory again")
    p.add_argument("dir")

    p = sub.add_parser("compare", help="one table, a column per run")
    p.add_argument("dirs", nargs="+")
    p.add_argument("--reanalyze", action="store_true", help="analyse each again rather than read analysis.json")
    p.add_argument("--only", action="append", metavar="GLOB", help="only the rows whose key matches; repeatable")

    sub.add_parser("selftest", help="check the capture and the analysis against a synthetic run")

    args = parser.parse_args()
    if args.command == "run":
        if args.volume is not None and not 0 <= args.volume <= 1:
            parser.error("--volume is from 0 to 1")
        try:
            run(args)
        except ConsoleError as error:
            sys.exit(f"Console: {error}")
    elif args.command == "listen":
        try:
            listen(args)
        except ConsoleError as error:
            sys.exit(f"Console: {error}")
    elif args.command == "notch":
        line = " ".join(["notch"] + args.setting)
        print("\n".join(Console().run(line, expect=listen_mod.NOTCH_REPLY)), flush=True)
    elif args.command == "analyze-call":
        print(listen_mod.save(args.dir, listen_mod.analyze_call(args.dir)))
    elif args.command == "analyze":
        analyze_dir(args.dir)
    elif args.command == "compare":
        results = [analysis.analyze(d) if args.reanalyze else load_result(d) for d in args.dirs]
        print(analysis.table(results, args.only))
    elif args.command == "selftest":
        import synth

        sys.exit(0 if synth.selftest() else 1)


if __name__ == "__main__":
    main()
