"""Host-supplied defaults for an isolated worker's managed browser."""

from dataclasses import dataclass


@dataclass(frozen=True)
class LaunchOptions:
    size: tuple[int, int] = (1280, 900)
    timezone: str | None = None
    locale: str | None = None
    chrome_args: tuple[str, ...] = ()
    stealth: bool = False
    private_cdp: bool = False

    def __post_init__(self):
        if type(self.private_cdp) is not bool:
            raise ValueError("Explicit private CDP mode required")
        width, height = self.size
        if (
            type(width) is not int
            or type(height) is not int
            or not 320 <= width <= 8192
            or not 240 <= height <= 8192
        ):
            raise ValueError("Invalid managed display dimensions")
