"""The kiln controller. Klipper loads it as extras.kiln, so imports inside are relative."""

from typing import Any


def load_config(config: Any) -> Any:
    from .adapter import Controller  # needs Klipper, which the tests of the core don't have

    return Controller(config)
