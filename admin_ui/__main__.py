"""Entry point:  pythonw -m admin_ui   (or double-click admin_ui.pyw)

Builds the Tk root, ensures the HTTP service is reachable (auto-launching it as
a child process if not), starts the background monitor, and runs the mainloop.
"""

import sys


def main():
    # Late imports so `python -c "import admin_ui"` stays dependency-light and
    # any tkinter import error surfaces with a clear message rather than at
    # package import time.
    try:
        import tkinter as tk
        from tkinter import messagebox
    except ImportError as e:
        sys.stderr.write(
            f"tkinter is unavailable in this Python ({e}).\n"
            "On Windows it ships with the python.org installer (select the tcl/tk "
            "feature); on Linux install python3-tk.\n")
        return 1
    from .app import App

    root = tk.Tk()
    root.title("Jama Query — 管理控制台 / Admin Console")
    root.geometry("1180x760")
    root.minsize(960, 620)
    app = App(root)
    # App.__init__ wires the tabs + monitor; the monitor self-starts once the
    # service is reachable. If the service can't be launched, the banner shows
    # the actionable error instead of crashing.
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
