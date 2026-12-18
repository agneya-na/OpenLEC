"""PyInstaller entry point for OpenLEC.exe (see scripts/build_windows_exe.ps1)."""
from openlec.desktop.app import main

raise SystemExit(main())
