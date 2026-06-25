#!/usr/bin/env pythonw
"""admin_ui.pyw — double-click launcher for the Jama Query admin console.

A `.pyw` runs under pythonw (no console window). It just delegates to
`admin_ui.__main__:main`. Keep this file minimal so the real entry logic stays
in the package (testable, importable)."""

import sys
from admin_ui.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
