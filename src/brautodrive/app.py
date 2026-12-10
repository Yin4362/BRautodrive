"""Application bootstrap for BRautodrive."""

import argparse
import tkinter as tk
from typing import Optional

from .platform_win import configure_tesseract, setup_windows_environment
from .region_editor import run_region_editor
from .ui import BRMonitorApp


def main(argv: Optional[list[str]] = None):
    parser = argparse.ArgumentParser(description="BRautodrive — British Railway Auto-Drive Assistant")
    parser.add_argument(
        "--regions",
        action="store_true",
        help="Launch the interactive Region Profile Editor GUI instead of the autopilot overlay",
    )
    parser.add_argument("--image", help="Screenshot image to load into the region editor (with --regions)")
    parser.add_argument("--profile", help="Initial region profile name (with --regions)")
    args = parser.parse_args(argv)

    if args.regions:
        run_region_editor(initial_image_path=args.image, initial_profile_name=args.profile)
        return

    setup_windows_environment()
    configure_tesseract()
    root = tk.Tk()
    BRMonitorApp(root)
    root.mainloop()
