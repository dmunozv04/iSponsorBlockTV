"""YouTube Shopping QR overlay helpers.

YouTube's TV clients can render a QR-code "Shopping" card over a video at
timed points. The TV HTML5 ``next`` response carries that schedule in
``playerOverlays.playerOverlayRenderer.timelyActionRenderers`` as
``TIMELY_ACTION_TYPE_SHOPPING`` entries with ``triggerTimeMs`` and
``timeoutMs``.

iSponsorBlockTV can use the schedule to dismiss the card as soon as it
appears. The close button is reached with the remote's Down key followed by
OK/Enter.
"""

from dataclasses import dataclass
from typing import Any, Optional

SHOPPING_ACTION_TYPE = "TIMELY_ACTION_TYPE_SHOPPING"
DEFAULT_DISMISS_SETTLE_SECONDS = 0.75
DEFAULT_KEY_GAP_SECONDS = 0.2


@dataclass(frozen=True)
class ShoppingOverlay:
    """One YouTube Shopping QR card cue range."""

    trigger_ms: int
    timeout_ms: int = 0
    title: str = ""

    @property
    def trigger_seconds(self) -> float:
        """Cue trigger time in seconds."""
        return self.trigger_ms / 1000.0

    @property
    def end_seconds(self) -> float:
        """Cue end time in seconds."""
        return (self.trigger_ms + max(self.timeout_ms, 0)) / 1000.0


def _as_int(value: Any) -> Optional[int]:
    """Parse an integer value, rejecting booleans and invalid data."""
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text_from_value(value: Any) -> str:
    """Extract plain text from YouTube text/renderer structures."""
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    for key in ("simpleText", "content", "text"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate:
            return candidate
        if isinstance(candidate, dict):
            nested = _text_from_value(candidate)
            if nested:
                return nested
    runs = value.get("runs")
    if isinstance(runs, list):
        return "".join(_text_from_value(run) for run in runs)
    return ""


def _title_text(shopping_renderer: dict) -> str:
    """Return the Shopping card title from its renderer."""
    return _text_from_value(shopping_renderer.get("title"))


def _find_shopping_renderer(action_buttons: Any) -> Optional[dict]:
    """Find the Shopping action renderer inside a button list."""
    if not isinstance(action_buttons, list):
        return None
    for action in action_buttons:
        if not isinstance(action, dict):
            continue
        candidate = action.get("shoppingTimelyActionRenderer")
        if isinstance(candidate, dict):
            return candidate
    return None


def _parse_overlay(item: Any) -> Optional[ShoppingOverlay]:
    """Parse one timely action entry into a Shopping overlay cue."""
    if not isinstance(item, dict):
        return None
    renderer = item.get("timelyActionRenderer")
    if not isinstance(renderer, dict):
        return None
    if renderer.get("type") != SHOPPING_ACTION_TYPE:
        return None
    trigger_ms = _as_int(renderer.get("triggerTimeMs"))
    if trigger_ms is None or trigger_ms < 0:
        return None
    timeout_ms = max(_as_int(renderer.get("timeoutMs")) or 0, 0)
    shopping_renderer = _find_shopping_renderer(renderer.get("actionButtons"))
    if shopping_renderer is None:
        return None
    return ShoppingOverlay(
        trigger_ms=trigger_ms,
        timeout_ms=timeout_ms,
        title=_title_text(shopping_renderer),
    )


def parse_shopping_overlays(response: Any) -> list[ShoppingOverlay]:
    """Extract Shopping QR card cue ranges from a TV ``next`` response."""
    if not isinstance(response, dict):
        return []
    overlays_parent = response.get("playerOverlays")
    if not isinstance(overlays_parent, dict):
        return []
    player_overlay = overlays_parent.get("playerOverlayRenderer")
    if not isinstance(player_overlay, dict):
        return []
    timely_actions = player_overlay.get("timelyActionRenderers")
    if not isinstance(timely_actions, list):
        return []
    overlays = [overlay for item in timely_actions if (overlay := _parse_overlay(item))]
    overlays.sort(key=lambda overlay: overlay.trigger_ms)
    return overlays


def _is_active_or_upcoming(overlay: ShoppingOverlay, position_seconds: float) -> bool:
    """Return whether a cue is active at, or starts after, the position."""
    if overlay.timeout_ms > 0:
        return overlay.end_seconds > position_seconds
    # Without a duration, the cue is still selectable at its trigger instant.
    return overlay.trigger_seconds >= position_seconds


def select_next_overlay(
    overlays: list[ShoppingOverlay], position_seconds: float
) -> Optional[ShoppingOverlay]:
    """Return the current or next Shopping card cue at/after a position."""
    for overlay in overlays:
        if _is_active_or_upcoming(overlay, position_seconds):
            return overlay
    return None


def shopping_dismiss_delay(
    overlay: ShoppingOverlay,
    position_seconds: float,
    elapsed_seconds: float = 0.0,
    playback_speed: float = 1.0,
    settle_seconds: float = DEFAULT_DISMISS_SETTLE_SECONDS,
) -> float:
    """Seconds to wait before pressing Down/Enter for a Shopping card.

    ``position_seconds`` is the reported playback position at the start of
    ``elapsed_seconds``. The effective position at call time is
    ``position_seconds + elapsed_seconds * playback_speed``. If the card has
    not started yet, wait until just after ``triggerTimeMs`` using wall-clock
    seconds; the UI settle time itself is never divided by playback speed. If
    its cue is already active, wait only the short settle delay so a
    seek/start inside the cue does not race the animation.
    """
    if playback_speed <= 0:
        playback_speed = 1.0
    elapsed_seconds = max(0.0, elapsed_seconds)
    effective_position = position_seconds + elapsed_seconds * playback_speed
    if effective_position < overlay.trigger_seconds:
        seconds_until_trigger = (overlay.trigger_seconds - effective_position) / playback_speed
        return seconds_until_trigger + settle_seconds
    return settle_seconds
