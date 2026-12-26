# -*- coding: utf-8 -*-
"""TokenStep for Windows - entry point.

Launch with pythonw.exe (no console) for normal use, or python.exe while
developing. Also supports `--collect` for a one-shot data refresh from the CLI.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _collect_once() -> int:
    from tokenstep import collector, settings as settings_mod

    settings = settings_mod.load()
    collector.ensure_pricing_file()
    # Respect the collection checkpoint by default (matching the macOS helper);
    # --force re-reads every log even when nothing on disk has moved.
    data, outcome = collector.run_collection(settings, force="--force" in sys.argv)
    print(f"collection: {outcome}")
    print(f"generated_at: {data['generated_at']}")
    print(f"total_tokens: {collector.human_tokens(data['totals']['tokens'])}")
    print(f"estimated_cost: ${data['totals']['cost']:.2f}")
    print(f"active_days: {data['totals']['active_days']}")
    for row in data["tools"]:
        print(f"  - {row['tool']}: {collector.human_tokens(row['tokens'])} ({row['percent']:.1f}%)")
    from tokenstep import paths

    print(f"dashboard: {paths.DASHBOARD_HTML}")
    return 0


def _screenshot_once() -> int:
    import os

    from tokenstep import collector, paths, sharecard, settings as settings_mod

    settings = settings_mod.load()
    collector.ensure_pricing_file()
    data, _ = collector.run_collection(settings)
    view = collector.build_dashboard_view(data, settings)
    img = sharecard.render_share_card(data, view)

    # Optional explicit path as the argument after --screenshot.
    out = None
    argv = sys.argv
    if "--screenshot" in argv:
        idx = argv.index("--screenshot")
        if idx + 1 < len(argv) and not argv[idx + 1].startswith("-"):
            out = argv[idx + 1]
    if not out:
        pictures = os.path.join(os.path.expanduser("~"), "Pictures")
        base = pictures if os.path.isdir(pictures) else str(paths.ROOT)
        out = os.path.join(base, sharecard.default_filename("today"))
    sharecard.save_card(img, out)
    print(f"screenshot saved: {out}")
    return 0


def _rhythm_screenshot_once() -> int:
    import os

    from tokenstep import collector, paths, sharecard, settings as settings_mod

    settings = settings_mod.load()
    collector.ensure_pricing_file()
    data, _ = collector.run_collection(settings)
    rhythm = collector.yesterday_rhythm(data)
    img = sharecard.render_rhythm_card(rhythm)

    out = None
    argv = sys.argv
    if "--rhythm-screenshot" in argv:
        idx = argv.index("--rhythm-screenshot")
        if idx + 1 < len(argv) and not argv[idx + 1].startswith("-"):
            out = argv[idx + 1]
    if not out:
        pictures = os.path.join(os.path.expanduser("~"), "Pictures")
        base = pictures if os.path.isdir(pictures) else str(paths.ROOT)
        out = os.path.join(base, sharecard.default_filename("rhythm"))
    sharecard.save_card(img, out)
    print(f"rhythm screenshot saved: {out}")
    return 0


def _data_command() -> int:
    """--export FILE / --import FILE... / --report [FILE.csv] / --remove-device ID."""
    from tokenstep import collector, devices, settings as settings_mod

    command = next(a for a in sys.argv[1:] if a in _DATA_COMMANDS)
    values = [a for a in sys.argv[sys.argv.index(command) + 1:] if not a.startswith("--")]
    if command != "--report" and not values:
        print(f"{command} needs an argument")
        return 2
    settings = settings_mod.load()
    collector.configure_timezone(settings.get("timezone"))
    collector.ensure_pricing_file()

    if command == "--import":
        failed = False
        for path in values:
            try:
                for row in devices.import_usage(path):
                    print(
                        f"imported {row['device_name']} ({row['device_id']}): "
                        f"{row['days']} days, {collector.human_tokens(row['tokens'])}"
                    )
            except devices.ImportDataError as exc:
                failed = True
                print(f"{path}: {exc}")
        collector.write_dashboard(collector.load_snapshot_safe(), settings)
        return 1 if failed else 0
    if command == "--remove-device":
        removed = devices.remove_device(values[0])
        collector.write_dashboard(collector.load_snapshot_safe(), settings)
        print("removed" if removed else "no such imported device")
        return 0 if removed else 1

    data, _ = collector.run_collection(settings)
    if command == "--export":
        count = devices.export_usage(data, values[0])
        print(f"exported {count} device(s): {values[0]}")
        return 0

    stats = devices.statistics(data, int(settings.get("daily_goal_tokens", 100_000_000)))
    for device in stats["devices"]:
        print(
            f"device {device['device_name']} ({device['device_id']}) "
            f"{device['first_date']}..{device['last_date']}: "
            f"{collector.human_tokens(device['tokens'])}"
        )
    for title, rows in (("YEAR", stats["years"]), ("MONTH", stats["months"])):
        print(f"{title:8} tokens / cost / active / goal / daily average / peak")
        for p in rows:
            print(
                f"{p['period']:8} {collector.human_tokens(p['tokens'])} / ${p['cost']:.2f} / "
                f"{p['active_days']} / {p['goal_days']} / "
                f"{collector.human_tokens(p['daily_average'])} / "
                f"{p['peak_date']} {collector.human_tokens(p['peak_tokens'])}"
            )
    if values:
        devices.export_report_csv(stats, values[0])
        print(f"report saved: {values[0]}")
    return 0


_DATA_COMMANDS = ("--export", "--import", "--report", "--remove-device")


def main() -> int:
    if any(a in _DATA_COMMANDS for a in sys.argv[1:]):
        return _data_command()
    if "--collect" in sys.argv or "print-summary" in sys.argv:
        return _collect_once()
    if "--rhythm-screenshot" in sys.argv:
        return _rhythm_screenshot_once()
    if "--screenshot" in sys.argv:
        return _screenshot_once()
    from tokenstep.tray import main as tray_main

    return tray_main()


if __name__ == "__main__":
    raise SystemExit(main())
