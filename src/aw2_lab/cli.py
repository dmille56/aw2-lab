"""Command-line entry point for the local backend."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import fields
from pathlib import Path

import uvicorn

from aw2_lab.authorization import AuthorizationError
from aw2_lab.bridge import BridgeError, LuaBridgeClient
from aw2_lab.emulator import EmulatorMode, EmulatorSettings
from aw2_lab.research import (
    ResearchContext,
    capture_memory_dump,
    compare_memory_dumps,
    format_memory_diff,
    format_memory_watch,
    read_memory_dump,
    watch_memory,
    write_memory_dump,
    write_memory_watch,
)
from aw2_lab.rom_profile import UnsupportedRomError


def main() -> None:
    if sys.argv[1:2] == ["play"]:
        from aw2_lab.play import main as play_main

        play_main(sys.argv[2:])
        return
    if sys.argv[1:2] == ["tournament"]:
        from aw2_lab.tournament import main as tournament_main

        tournament_main(sys.argv[2:])
        return
    if sys.argv[1:2] == ["benchmark"]:
        from aw2_lab.benchmark import main as benchmark_main

        benchmark_main(sys.argv[2:])
        return
    if sys.argv[1:2] == ["replay"]:
        from aw2_lab.replay import main as replay_main

        replay_main(sys.argv[2:])
        return
    if sys.argv[1:2] == ["sprite-audit"]:
        from aw2_lab.sprite_audit import main as sprite_audit_main

        sprite_audit_main(sys.argv[2:])
        return
    if sys.argv[1:2] == ["record-cold-boot"]:
        _record_cold_boot(sys.argv[2:])
        return
    if sys.argv[1:2] == ["dump-memory"]:
        _dump_memory(sys.argv[2:])
        return
    if sys.argv[1:2] == ["diff-memory"]:
        _diff_memory(sys.argv[2:])
        return
    if sys.argv[1:2] == ["watch-memory"]:
        _watch_memory(sys.argv[2:])
        return
    parser = argparse.ArgumentParser(
        prog="aw2-lab",
        epilog=(
            "Start a match: aw2-lab play --help. AI tournaments: aw2-lab tournament --help. "
            "Compare AI tactics: aw2-lab benchmark --help. "
            "Review a saved match: aw2-lab replay --help. "
            "Compare rendered ground with the sprite pack: "
            "aw2-lab sprite-audit --help. Research tools: aw2-lab dump-memory --help; "
            "aw2-lab diff-memory --help; aw2-lab watch-memory --help; "
            "aw2-lab record-cold-boot --help"
        ),
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address (default: loopback)")
    parser.add_argument("--port", default=43127, type=int, help="HTTP port (default: %(default)s)")
    parser.add_argument(
        "--rom",
        default=os.environ.get("AW2_ROM_PATH"),
        metavar="PATH",
        help="path to your AW2 ROM (required; default: AW2_ROM_PATH)",
    )
    parser.add_argument(
        "--save-profile",
        default=os.environ.get("AW2_SAVE_PROFILE_PATH"),
        metavar="PATH",
        help=("isolated starting save profile (.sps or .sav; default: AW2_SAVE_PROFILE_PATH)"),
    )
    parser.add_argument(
        "--emulator-mode",
        type=EmulatorMode,
        choices=tuple(EmulatorMode),
        default=None,
        help="mGBA frontend (default: AW2_EMULATOR_MODE or headless)",
    )
    parser.add_argument(
        "--mgba-headless",
        metavar="PATH",
        help="headless mGBA executable (default: mgba-headless)",
    )
    parser.add_argument(
        "--mgba-windowed",
        metavar="PATH",
        help="windowed mGBA executable (default: mgba-qt)",
    )
    parser.add_argument(
        "--lua-bridge",
        metavar="PATH",
        type=Path,
        help="Lua bridge script to load (default: bundled lua/bridge.lua)",
    )
    parser.add_argument(
        "--storage-dir",
        type=Path,
        default=os.environ.get("AW2_STORAGE_DIR"),
        metavar="PATH",
        help="durable local data directory (default: AW2_STORAGE_DIR or per-user data directory)",
    )
    parser.add_argument(
        "--scripting-console",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="show mGBA's scripting console in windowed mode (default: false; "
        "AW2_MGBA_SCRIPTING_CONSOLE)",
    )
    parser.add_argument(
        "--operator-secret-file",
        type=Path,
        default=os.environ.get("AW2_OPERATOR_SECRET_FILE"),
        metavar="PATH",
        help="private operator credential file (default: AW2_OPERATOR_SECRET_FILE)",
    )
    parser.add_argument(
        "--enable-debug-api", action="store_true", help="enable operator debug operations"
    )
    args = parser.parse_args()

    if not args.rom:
        parser.error("an AW2 ROM is required; provide --rom or set AW2_ROM_PATH")
    rom_path = Path(args.rom).expanduser()
    if not rom_path.is_file():
        parser.error(f"ROM path is not a file: {rom_path}")
    rom_path = rom_path.resolve()
    save_profile_path = None
    if args.save_profile:
        save_profile_path = Path(args.save_profile).expanduser().resolve()
        if not save_profile_path.is_file():
            parser.error(f"save profile path is not a file: {save_profile_path}")
        if save_profile_path.suffix.lower() not in {".sav", ".sps"}:
            parser.error("save profile must be an mGBA .sav or GameShark SP .sps file")

    try:
        emulator_mode = args.emulator_mode or EmulatorMode(
            os.environ.get("AW2_EMULATOR_MODE", EmulatorMode.HEADLESS)
        )
    except ValueError:
        parser.error("AW2_EMULATOR_MODE must be 'headless' or 'windowed'")
    console_env = os.environ.get("AW2_MGBA_SCRIPTING_CONSOLE", "false").lower()
    true_values = {"1", "true", "yes", "on"}
    false_values = {"0", "false", "no", "off"}
    if console_env not in true_values | false_values:
        parser.error("AW2_MGBA_SCRIPTING_CONSOLE must be true or false")
    show_scripting_console = (
        args.scripting_console if args.scripting_console is not None else console_env in true_values
    )

    settings = EmulatorSettings(
        rom_path=rom_path,
        save_profile_path=save_profile_path,
        mode=emulator_mode,
        headless_executable=args.mgba_headless,
        windowed_executable=args.mgba_windowed,
        bridge_script=args.lua_bridge.expanduser().resolve() if args.lua_bridge else None,
        show_scripting_console=show_scripting_console,
    )
    print("Emulator settings:")
    for setting in fields(settings):
        print(f"  {setting.name}: {getattr(settings, setting.name)}")

    from aw2_lab.api.app import create_app
    from aw2_lab.mcp_runtime import api_url_for_bind

    try:
        storage_root = args.storage_dir.expanduser().resolve() if args.storage_dir else None
        application = create_app(
            settings=settings,
            storage_root=storage_root,
            operator_secret_file=args.operator_secret_file,
            debug_enabled=args.enable_debug_api,
            api_base_url=api_url_for_bind(args.host, args.port),
        )
    except (UnsupportedRomError, AuthorizationError, ValueError) as error:
        parser.error(str(error))

    uvicorn.run(
        application,
        host=args.host,
        port=args.port,
        # Bound HTTP draining so persistent SSE connections cannot delay lifespan
        # shutdown indefinitely. Controller.stop still drains accepted commands.
        timeout_graceful_shutdown=5,
    )


def _record_cold_boot(arguments: list[str]) -> None:
    from aw2_lab.cold_boot_recorder import recorder_main

    recorder_main(arguments)


def _memory_range(value: str) -> tuple[int, int]:
    try:
        address, length = value.split(":")
        return int(address, 0), int(length, 0)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            "expected ADDRESS:LENGTH in decimal or hexadecimal"
        ) from error


def _dump_memory(arguments: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="aw2-lab dump-memory",
        description="Capture up to 4 KiB from the running local bridge without advancing frames.",
    )
    parser.add_argument("--rom", default=os.environ.get("AW2_ROM_PATH"), metavar="PATH")
    parser.add_argument(
        "--range", dest="ranges", action="append", type=_memory_range, required=True
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--emulator-mode", type=EmulatorMode, choices=tuple(EmulatorMode), required=True
    )
    parser.add_argument("--emulator-build", required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--reproduction", required=True)
    args = parser.parse_args(arguments)
    if not args.rom:
        parser.error("an AW2 ROM is required; provide --rom or set AW2_ROM_PATH")
    context = ResearchContext(
        emulator_mode=args.emulator_mode,
        emulator_build=args.emulator_build,
        checkpoint=args.checkpoint,
        reproduction=args.reproduction,
    )
    try:
        dump = asyncio.run(
            capture_memory_dump(
                LuaBridgeClient(),
                rom_path=Path(args.rom).expanduser(),
                ranges=args.ranges,
                context=context,
            )
        )
        destination = args.output.expanduser()
        write_memory_dump(dump, destination)
    except (ValueError, OSError, BridgeError) as error:
        parser.error(str(error))
    print(f"Saved {len(dump.ranges)} ranges at frame {dump.frame} to {destination}")


def _diff_memory(arguments: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="aw2-lab diff-memory",
        description="Compare two saved memory dumps from a controlled gameplay event.",
    )
    parser.add_argument("before", type=Path, help="dump captured before the event")
    parser.add_argument("after", type=Path, help="dump captured after the event")
    args = parser.parse_args(arguments)
    try:
        diff = compare_memory_dumps(
            read_memory_dump(args.before.expanduser()),
            read_memory_dump(args.after.expanduser()),
        )
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(format_memory_diff(diff))


def _watch_memory(arguments: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="aw2-lab watch-memory",
        description="Watch selected memory ranges across explicit neutral frame steps.",
    )
    parser.add_argument("--rom", default=os.environ.get("AW2_ROM_PATH"), metavar="PATH")
    parser.add_argument(
        "--range", dest="ranges", action="append", type=_memory_range, required=True
    )
    parser.add_argument("--steps", type=int, required=True, help="number of frame steps (1–600)")
    parser.add_argument(
        "--frames-per-step", type=int, required=True, help="neutral frames per step (1–600)"
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--emulator-mode", type=EmulatorMode, choices=tuple(EmulatorMode), required=True
    )
    parser.add_argument("--emulator-build", required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--reproduction", required=True)
    args = parser.parse_args(arguments)
    if not args.rom:
        parser.error("an AW2 ROM is required; provide --rom or set AW2_ROM_PATH")
    context = ResearchContext(
        emulator_mode=args.emulator_mode,
        emulator_build=args.emulator_build,
        checkpoint=args.checkpoint,
        reproduction=args.reproduction,
    )
    try:
        watch = asyncio.run(
            watch_memory(
                LuaBridgeClient(),
                rom_path=Path(args.rom).expanduser(),
                ranges=args.ranges,
                context=context,
                steps=args.steps,
                frames_per_step=args.frames_per_step,
            )
        )
        destination = args.output.expanduser()
        write_memory_watch(watch, destination)
    except (ValueError, OSError, BridgeError) as error:
        parser.error(str(error))
    print(f"Saved {len(watch.samples)} samples to {destination}")
    print(format_memory_watch(watch))
