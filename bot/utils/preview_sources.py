"""Select the file used for automatic post-upload media previews."""

import os
from dataclasses import dataclass
from typing import Any

from bot import LOGS
from bot.utils.file_io import file_io
from bot.utils.intel_settings import DEFAULTS


@dataclass(frozen=True)
class PreviewSources:
    screenshot_path: str
    sheet_path: str
    output_path: str

    @property
    def can_share_frames(self) -> bool:
        return self.screenshot_path == self.sheet_path

    def sheet_metadata(self, output_profile: dict[str, Any] | None):
        """Reuse the output probe only if the sheet actually takes output frames."""
        if self.sheet_path == self.output_path and isinstance(output_profile, dict):
            if float(output_profile.get("duration") or 0) > 0:
                return output_profile
        return None

    def screenshot_duration(self, output_profile: dict[str, Any] | None, input_duration: float) -> float:
        if self.screenshot_path == self.output_path and output_profile:
            return float(output_profile.get("duration") or input_duration or 0)
        return float(input_duration or 0)


async def resolve_preview_sources(
    state, original: str | None, output: str, *, want_sheet: bool
) -> PreviewSources:
    """Use the local original if requested and retained; never re-download it."""
    screens = getattr(state, "screenshot_source", DEFAULTS["screenshot_source"])
    sheet = getattr(state, "contact_sheet_source", DEFAULTS["contact_sheet_source"])
    needs_original = screens != "encoded" or (want_sheet and sheet != "encoded")
    if needs_original and (not original or not await file_io(os.path.isfile, original)):
        LOGS.info("[previews] Original unavailable; using the delivered video for automatic previews.")
        original = None
    return PreviewSources(
        screenshot_path=(original or output) if screens != "encoded" else output,
        sheet_path=(original or output) if sheet != "encoded" else output,
        output_path=output,
    )
