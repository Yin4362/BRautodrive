"""Application bootstrap for BRautodrive."""

import argparse
import signal
import sys
from typing import Optional

from .input_backend import close_key_sender
from .platform_win import configure_tesseract, setup_windows_environment
from .pointer_backend import close_pointer_sender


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
        from .region_editor import run_region_editor

        run_region_editor(initial_image_path=args.image, initial_profile_name=args.profile)
        return

    if args.image or args.profile:
        print(
            "Warning: --image and --profile only apply with --regions; ignoring.",
            file=sys.stderr,
        )

    import tkinter as tk
    from .ui import BRMonitorApp

    setup_windows_environment()
    configure_tesseract()
    root = tk.Tk()
    app = BRMonitorApp(root)

    def _handle_signal(_signum, _frame):
        try:
            app._enqueue_ui(app._close)
        except Exception:
            try:
                root.quit()
            except Exception:
                pass

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass

    try:
        root.mainloop()
    finally:
        try:
            close_key_sender()
        finally:
            close_pointer_sender()
