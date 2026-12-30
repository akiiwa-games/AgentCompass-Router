"""Desktop shortcut hook for the hosted Usage Float window."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _show() -> None:
    import local_controls

    if local_controls.read_snapshot("usage-float") is not None:
        try:
            local_controls.send_action("usage-float", "show")
            return
        except Exception:
            pass
    import services

    services.component_action("usage-float", "show")


try:
    _show()
except Exception:
    import traceback
    import services

    services.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (services.STATE_DIR / "usage-float-launch.log").open("a", encoding="utf-8") as log:
        traceback.print_exc(file=log)
