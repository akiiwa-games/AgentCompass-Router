"""Why an optional host executable is needed, and how to install it."""

from __future__ import annotations

import os
from pathlib import Path

HINTS = {
    "uv.exe": {
        "tool": "uv",
        "feature": "Dot2API and Muse2API (install and run their Python tools)",
        "install": "Install uv from https://docs.astral.sh/uv/ and put it on PATH.",
    },
    "cloudflared.exe": {
        "tool": "cloudflared",
        "feature": "the Dot2API public quick tunnel",
        "install": "Install cloudflared from https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/ or run: winget install --id Cloudflare.cloudflared",
    },
    "node.exe": {
        "tool": "node",
        "feature": "Paseo worker dispatch and Dot Chrome CDP reconnect",
        "install": "Install Node.js from https://nodejs.org or run: winget install OpenJS.NodeJS.LTS",
    },
}


def known_locations(name: str) -> list[Path]:
    """Where each tool's own installer puts it when it is not on PATH; the tray's runtime_paths looks here too."""
    home = Path.home()
    program_files = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
    program_files_x86 = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"))
    return {
        "uv.exe": [home / ".local/bin/uv.exe"],
        "cloudflared.exe": [program_files_x86 / "cloudflared/cloudflared.exe", program_files / "cloudflared/cloudflared.exe"],
        "node.exe": [program_files / "nodejs/node.exe"],
    }.get(name, [])


def hint(name: str) -> dict[str, str]:
    found = HINTS.get(name)
    if found:
        return found
    stem = name[:-4] if name.lower().endswith(".exe") else name
    return {
        "tool": stem,
        "feature": "an optional local feature",
        "install": f"Install {stem} and put it on PATH.",
    }
