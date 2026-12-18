from __future__ import annotations

from dataclasses import replace
from math import exp
from time import monotonic

from textual import constants, events
from textual.containers import VerticalScroll
from textual.geometry import Offset, Region, Size
from textual.layout import DockArrangeResult
from textual.screen import Screen
from textual.widget import Widget

_WINDOW_THRESHOLD = 40


class ConversationScroll(VerticalScroll):
    """Follow new messages until the user scrolls away from the bottom."""

    _following: bool = True
    _follow_initialized: bool = False
    _following_update: bool = False
    _follow_active: bool = False

    def arrange(self, size: Size, optimal: bool = False) -> DockArrangeResult:
        """Keep the full scroll extent but compose only nearby messages."""
        layout = super().arrange(size, optimal)
        if optimal or len(layout.placements) < _WINDOW_THRESHOLD or not size.height:
            return layout
        # Textual already uses this spatial index on scroll-only frames. Reuse
        # it during full layout too, when a live block changes height. Keep
        # one screen on either side for short jumps and keyboard navigation.
        if self.screen.selections or (self.has_focus_within and not self.has_focus):
            return layout
        bottom = max(0, layout.total_region.bottom - size.height)
        y = min(self.scroll_offset.y, bottom)
        window = Region(0, y - size.height, size.width, size.height * 3)
        nearby = layout.get_visible_placements(window)
        # Share the original spatial map and widget set. Offscreen widgets
        # stay mounted, retain their state, and contribute to scrollbar size.
        return replace(layout, placements=nearby)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        # A keyboard jump may target a button beyond the composed window.
        target = event.widget
        if not target.region and len(self.children) >= _WINDOW_THRESHOLD:
            self.refresh(layout=True)
            self.call_after_refresh(self._reveal_focused, target)

    def _reveal_focused(self, target: Widget) -> None:
        if self.screen.focused is target:
            target.scroll_visible(animate=False)

    def on_mount(self) -> None:
        self._last_follow_frame = monotonic()
        self._follow_timer = self.set_interval(
            1 / min(120, constants.MAX_FPS), self._advance_follow, pause=True
        )
        self.screen.screen_layout_refresh_signal.subscribe(self, self._follow_content)
        self.call_after_refresh(self._follow_content, self.screen)

    def _follow_content(self, screen: Screen) -> None:
        """Follow layout growth without restarting an animation for every chunk."""
        if not self._following:
            return
        if not self._follow_initialized or self.app.animation_level == "none":
            self._follow_initialized = True
            self._set_follow_position(self.max_scroll_y)
        elif self.scroll_y < self.max_scroll_y:
            # The target is read on each tick so bursts of new text extend the
            # same motion rather than queuing or restarting scroll animations.
            if not self._follow_active:
                self._last_follow_frame = monotonic()
            self._follow_active = True
            self._follow_timer.resume()

    def _set_follow_position(self, position: float) -> None:
        self._following_update = True
        try:
            # Wheel/key input should start at the visible position, even while
            # automatic following is still catching up with a burst of output.
            self.scroll_target_y = position
            self.scroll_y = position
        finally:
            self._following_update = False

    def _advance_follow(self) -> None:
        if not self._following:
            self._follow_active = False
            self._follow_timer.pause()
            return
        now = monotonic()
        elapsed = now - self._last_follow_frame
        self._last_follow_frame = now
        distance = self.max_scroll_y - self.scroll_y
        if distance <= 0.25 or self.app.animation_level == "none":
            self._set_follow_position(self.max_scroll_y)
            self._follow_active = False
            self._follow_timer.pause()
        else:
            self._set_follow_position(
                self.scroll_y + distance * (1 - exp(-elapsed / 0.045))
            )

    def release_anchor(self) -> None:
        super().release_anchor()
        self._following = False

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if not self._following_update:
            if new_value >= self.max_scroll_y:
                self._following = True
            elif new_value < old_value:
                self._following = False

    # Textual dispatches to base handlers too. stop() only prevents bubbling,
    # so suppress the second, instant scroll that would cancel our animation.
    # Leave modified wheel events to the base horizontal scroll handler.
    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._scroll_wheel(event, -1)

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._scroll_wheel(event, 1)

    def _scroll_wheel(self, event: events.MouseEvent, direction: int) -> None:
        if event.ctrl or event.shift:
            return
        event.prevent_default()
        if not self.allow_vertical_scroll:
            return
        target = self.validate_scroll_target_y(
            self.scroll_target_y + direction * self.app.scroll_sensitivity_y
        )
        if target == self.scroll_target_y:
            return
        # Move the first row on input, without waiting for an animation tick.
        # Subsequent events accumulate against the destination of the burst.
        if self.scroll_y == self.scroll_target_y and abs(target - self.scroll_y) > 1:
            self.scroll_y += direction
        self._scroll_to(
            y=target,
            animate=self.app.animation_level != "none",
            duration=0.06,
            easing="out_cubic",
            release_anchor=direction < 0,
        )
        event.stop()

    @property
    def scroll_offset(self) -> Offset:
        # Keep short conversations at the top, including after content removal.
        offset = super().scroll_offset
        return Offset(offset.x, max(0, offset.y))
