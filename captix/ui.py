#!/usr/bin/env python3
"""
CaptiX Screenshot UI - Interactive overlay for screenshot selection.

This module contains the PyQt6 implementation of the screenshot overlay.
It provides an interactive full-screen overlay with:
- Frozen background with window highlighting
- Area selection with live preview magnifier
- Window detection; window clicks crop the frozen screen
- Real-time dimension display and crosshair guides

This module is imported and used by the captix.cli module.
Main entry point: captix/__main__.py or captix-screenshot wrapper script.

FAILSAFE MECHANISMS (Anti-hang protection):
1. External Watchdog - Separate process force-kills after 5s if frozen
2. Thread Watchdog - Background thread timeout after 5 seconds
"""

import sys
import os
import logging
import time
from typing import Optional
from PyQt6.QtWidgets import QApplication, QWidget
from PyQt6.QtCore import (
    Qt,
    QRect,
    QPropertyAnimation,
    QEasingCurve,
    pyqtProperty,
    QPoint,
    pyqtSignal,
    QTimer,
)
from PyQt6.QtGui import (
    QKeyEvent,
    QPaintEvent,
    QPainter,
    QColor,
    QPixmap,
    QMouseEvent,
    QImage,
)
from PIL import Image
from captix.utils.capture import ScreenCapture
from captix.utils.clipboard import copy_image_to_clipboard
from captix.utils.window_detect import WindowDetector, WindowInfo
from captix.utils.theme import CaptiXColors
from captix.utils.magnifier import MagnifierWidget
from captix.utils.notifications import notify_screenshot_saved, send_notification
from captix.utils.external_watchdog import ExternalWatchdog

# Set up logging
logging.basicConfig(level=logging.DEBUG)  # Enable debug logging
logger = logging.getLogger(__name__)

# Failsafe configuration
FAILSAFE_WATCHDOG_TIMEOUT_SECONDS = 5  # External watchdog timeout for complete freezes


class UIConstants:
    """Configuration constants for screenshot UI overlay.

    These constants control the appearance and behavior of the interactive
    screenshot overlay, including animations, mouse interaction, and UI layout.
    """

    # Animation timing (milliseconds)
    FADE_ANIMATION_DURATION_MS = 250  # Window fade-in duration
    OVERLAY_OPACITY = 0.5  # Dark overlay opacity (50%)

    # Mouse interaction thresholds
    CLICK_THRESHOLD_MS = 200  # Max time for click vs drag (milliseconds)
    DRAG_THRESHOLD_PX = 5  # Min pixel movement to start drag
    WINDOW_DETECTION_MOVEMENT_PX = 10  # Min movement to trigger window detection

    # UI layout (pixels)
    DIMENSIONS_DISPLAY_PADDING = 6  # Padding around dimension text
    DIMENSIONS_DISPLAY_MARGIN = 10  # Margin from selection edge
    HIGHLIGHT_BORDER_WIDTH = 2  # Window highlight border width

    # Timer intervals (milliseconds)
    WATCHDOG_CHECK_INTERVAL_MS = 1000  # How often to check watchdogs
    HEARTBEAT_UPDATE_INTERVAL_MS = 1000  # How often to update external watchdog


class ScreenshotOverlay(QWidget):
    """Full-screen transparent overlay for screenshot selection."""

    # Signal emitted when recording area is selected (video mode)
    # Parameters: (x, y, width, height, is_fullscreen, window_id, track_window)
    recording_area_selected = pyqtSignal(int, int, int, int, bool, int, bool)

    def __init__(self, video_mode: bool = False):
        """Initialize screenshot overlay.

        Args:
            video_mode: If True, overlay selects recording area instead of capturing
        """
        super().__init__()
        self.video_mode = video_mode
        self.pending_recording_params = None  # Store recording params to emit after close
        self.frozen_screen: Optional[QPixmap] = None
        self.capture_system: Optional[ScreenCapture] = None
        self.window_detector: Optional[WindowDetector] = None
        self._overlay_opacity: float = 0.0  # Start with no opacity
        self.fade_animation: Optional[QPropertyAnimation] = None

        # PIL version of the frozen screen, used for area and window cropping
        self.frozen_full_image: Optional[Image.Image] = (
            None  # PIL version for area cutting
        )

        # Window highlighting state
        self.highlighted_window: Optional[WindowInfo] = None
        self.cursor_x: int = 0
        self.cursor_y: int = 0
        self.last_detection_pos: tuple = (-1, -1)  # Track last detection position

        # Mouse click tracking state
        self.mouse_pressed: bool = False
        self.press_start_time: float = 0.0
        self.press_position: tuple = (
            0,
            0,
        )  # Global coordinates where mouse was pressed
        self.click_threshold_ms: int = UIConstants.CLICK_THRESHOLD_MS  # Max time for click vs drag (milliseconds)
        self.drag_threshold_px: int = UIConstants.DRAG_THRESHOLD_PX  # Min pixel movement to start drag

        # Selection rectangle state
        self.is_dragging: bool = False
        self.current_drag_pos: tuple = (0, 0)  # Current mouse position during drag
        self.selection_rect: Optional[QRect] = None  # Current selection rectangle

        # Crosshair guideline state (QoL Feature)
        self.last_crosshair_pos: tuple = (-1, -1)  # Track last crosshair position

        # Magnifier widget state
        self.magnifier: Optional[MagnifierWidget] = None

        # Failsafe timers
        self.heartbeat_timer: Optional[QTimer] = None  # For external watchdog

        # External watchdog (works even if Qt event loop freezes)
        self.external_watchdog: Optional[ExternalWatchdog] = None

        self.setup_window()
        self.setup_failsafe_timers()

        # Initialize window detection BEFORE screen capture for proper filtering
        self.setup_window_detection()

        # Setup geometry and animation before captures for instant display
        self.setup_geometry()
        self.setup_animation()
        self.setup_magnifier()

        # Frozen screen is captured in showEvent, once the overlay is visible
        self._captures_complete = False

    def setup_window(self):
        """Configure the overlay window properties."""
        # Make window frameless and always on top
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )

        # Set window to be transparent
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        # Accept focus to receive key events
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        # Enable mouse tracking to receive mouse move events
        self.setMouseTracking(True)

        # Set crosshair cursor for precision targeting
        self.setCursor(Qt.CursorShape.CrossCursor)

        # Set window title for debugging
        self.setWindowTitle("CaptiX Screenshot Overlay")

        # Start with window opacity at 0 for fade-in effect
        self.setWindowOpacity(0.0)

        logger.debug("Overlay window configured")

    def capture_frozen_screen(self):
        """Capture the current screen state to use as frozen background (immediate, not in thread)."""
        try:
            logger.debug("Capturing frozen screen background...")

            # Initialize capture system
            self.capture_system = ScreenCapture()

            # Capture full screen with cursor (immediate)
            screen_image = self.capture_system.capture_full_screen(include_cursor=True)

            if screen_image:
                # Store the PIL version for area cutting
                self.frozen_full_image = screen_image

                # Convert PIL Image to QPixmap for background display
                # First convert PIL image to RGB if it's in RGBA mode
                if screen_image.mode == "RGBA":
                    # Create a white background and paste the image on it
                    background = Image.new("RGB", screen_image.size, (255, 255, 255))
                    background.paste(
                        screen_image, mask=screen_image.split()[-1]
                    )  # Use alpha channel as mask
                    screen_image = background
                elif screen_image.mode != "RGB":
                    screen_image = screen_image.convert("RGB")

                # Convert PIL image to bytes
                image_bytes = screen_image.tobytes()
                width, height = screen_image.size

                # Create QPixmap from image data
                # QImage format: RGB888 for 24-bit RGB
                qimage = QImage(image_bytes, width, height, width * 3, QImage.Format.Format_RGB888)
                self.frozen_screen = QPixmap.fromImage(qimage)

                logger.info(f"Frozen screen captured: {width}x{height}")
            else:
                logger.error("Failed to capture screen for frozen background")

        except Exception as e:
            # Screen capture via PyQt6/X11 can fail for various reasons (display issues,
            # compositor problems, resource constraints). UI continues with degraded functionality.
            logger.error(f"Error capturing frozen screen: {e}")
            self.frozen_screen = None
            self.frozen_full_image = None

    def setup_geometry(self):
        """Prepare window for fullscreen mode."""
        app = QApplication.instance()
        if not app:
            logger.error("No QApplication instance found")
            return

        # Get all screens for logging purposes
        screens = app.screens()
        if screens:
            # Calculate combined geometry of all screens for logging
            combined_rect = QRect()
            for screen in screens:
                screen_geometry = screen.geometry()
                logger.info(
                    f"Screen found: {screen_geometry.width()}x{screen_geometry.height()} at ({screen_geometry.x()}, {screen_geometry.y()})"
                )
                combined_rect = combined_rect.united(screen_geometry)

            logger.info(
                f"Overlay prepared for fullscreen mode covering: {combined_rect.width()}x{combined_rect.height()}"
            )
        else:
            logger.error("No screens found")

    def setup_animation(self):
        """Set up the fade-in animation for the window and dark overlay."""
        # Create animation for the window opacity (entire window fades in)
        self.fade_animation = QPropertyAnimation(self, b"windowOpacity")
        self.fade_animation.setDuration(UIConstants.FADE_ANIMATION_DURATION_MS)  # 0.25 seconds
        self.fade_animation.setStartValue(0.0)  # Start transparent
        self.fade_animation.setEndValue(1.0)  # End fully visible
        self.fade_animation.setEasingCurve(QEasingCurve.Type.OutCubic)

        # Set the dark overlay to target opacity immediately (no separate animation)
        self._overlay_opacity = UIConstants.OVERLAY_OPACITY

        logger.debug("Fade animation configured (0.25s, window opacity 0% to 100%)")

    def setup_window_detection(self):
        """Initialize window detection system."""
        try:
            self.window_detector = WindowDetector()
            # Get our overlay window ID to exclude it from detection
            self.overlay_window_id = int(self.winId())
            logger.info(
                f"Window detection system initialized, overlay window ID: {self.overlay_window_id}"
            )
        except Exception as e:
            # Window detection initialization can fail due to X11 errors, missing libraries,
            # or incompatible window managers. App continues without window detection features.
            logger.error(f"Failed to initialize window detection: {e}")
            self.window_detector = None
            self.overlay_window_id = None

    def setup_magnifier(self):
        """Initialize the magnifier widget."""
        try:
            self.magnifier = MagnifierWidget()
            logger.info(f"Magnifier widget initialized ({MagnifierWidget.MAGNIFIER_SIZE}x{MagnifierWidget.MAGNIFIER_SIZE}px)")
        except Exception as e:
            logger.error(f"Failed to initialize magnifier widget: {e}")
            self.magnifier = None

    def setup_failsafe_timers(self):
        """Initialize all failsafe timers and watchdogs."""
        # External watchdog - CRITICAL: This works even if Qt event loop freezes
        try:
            self.external_watchdog = ExternalWatchdog(timeout_seconds=FAILSAFE_WATCHDOG_TIMEOUT_SECONDS)
            self.external_watchdog.start_watchdog(pid_to_monitor=os.getpid())

            # Heartbeat timer - updates external watchdog that we're still alive
            self.heartbeat_timer = QTimer(self)
            self.heartbeat_timer.timeout.connect(self._update_external_watchdog_heartbeat)
            self.heartbeat_timer.start(UIConstants.HEARTBEAT_UPDATE_INTERVAL_MS)  # Update every 1 second
            logger.info(f"External watchdog failsafe enabled: {FAILSAFE_WATCHDOG_TIMEOUT_SECONDS}s freeze detection")
        except Exception as e:
            logger.error(f"Failed to start external watchdog: {e}")

    def _update_external_watchdog_heartbeat(self):
        """Update the external watchdog heartbeat to signal we're still responsive."""
        if self.external_watchdog:
            try:
                heartbeat_start = time.perf_counter()
                self.external_watchdog.update_heartbeat()
                heartbeat_time = time.perf_counter() - heartbeat_start

                # Log heartbeat updates (at debug level) to track event loop health
                logger.debug(f"[HEARTBEAT] Watchdog heartbeat updated ({heartbeat_time*1000:.1f}ms)")

                # Warn if heartbeat update itself is slow (file I/O should be fast)
                if heartbeat_time > 0.010:
                    logger.warning(
                        f"[HEARTBEAT] Heartbeat update took {heartbeat_time*1000:.1f}ms - I/O may be slow"
                    )
            except (OSError, IOError) as e:
                logger.warning(f"[HEARTBEAT] Failed to update watchdog heartbeat: {e}")



    def update_window_highlight(self, x: int, y: int):
        """Update window highlighting based on cursor position."""
        if not self.window_detector:
            return

        # Store cursor position
        self.cursor_x = x
        self.cursor_y = y

        # Only update detection if cursor moved significantly (reduce frequency)
        distance_moved = abs(x - self.last_detection_pos[0]) + abs(
            y - self.last_detection_pos[1]
        )
        if distance_moved < UIConstants.WINDOW_DETECTION_MOVEMENT_PX:  # Only detect every 10 pixels of movement
            return

        self.last_detection_pos = (x, y)

        try:
            # Get window beneath our overlay using stack walking
            # Add timing to detect if X11 calls are blocking
            detection_start = time.perf_counter()
            window_info = self.window_detector.get_window_at_position_excluding(
                x, y, exclude_window_id=getattr(self, "overlay_window_id", None)
            )
            detection_time = time.perf_counter() - detection_start

            # Log if window detection is slow (>100ms could freeze event loop)
            if detection_time > 0.100:
                logger.warning(
                    f"[PERF] Window detection at ({x},{y}) took {detection_time*1000:.1f}ms - potential hang risk!"
                )
            elif detection_time > 0.050:
                logger.debug(
                    f"[PERF] Window detection at ({x},{y}) took {detection_time*1000:.1f}ms"
                )

            # Debug: Log the detected window information (only when it changes)
            if window_info != self.highlighted_window:
                if window_info:
                    logger.info(
                        f"Detected window at {x},{y}: {window_info.title} ({window_info.class_name}) "
                        f"size: {window_info.width}x{window_info.height} at {window_info.x},{window_info.y} "
                        f"is_root: {window_info.is_root}"
                    )
                else:
                    logger.info(f"No window detected at {x},{y}")

            # Only update if the window changed
            if window_info != self.highlighted_window:
                self.highlighted_window = window_info

                if window_info and not window_info.is_root:
                    logger.debug(
                        f"Highlighting window: {window_info.title} ({window_info.class_name}) "
                        f"at {window_info.x},{window_info.y} {window_info.width}x{window_info.height}"
                    )
                else:
                    logger.debug("Cursor on desktop - clearing highlight")

                # Trigger repaint to update highlight
                self.update()

        except Exception as e:
            logger.error(f"Error updating window highlight: {e}")
            self.highlighted_window = None

    def update_selection_rectangle(self):
        """Update the selection rectangle based on current drag positions."""
        if not self.is_dragging:
            self.selection_rect = None
            return

        # Calculate rectangle from press position to current drag position
        x1, y1 = self.press_position
        x2, y2 = self.current_drag_pos

        # Create rectangle with top-left and bottom-right coordinates
        left = min(x1, x2)
        top = min(y1, y2)
        right = max(x1, x2)
        bottom = max(y1, y2)

        # Convert to global screen coordinates to QRect
        self.selection_rect = QRect(left, top, right - left, bottom - top)

        logger.debug(
            f"Selection rectangle updated: {self.selection_rect.width()}x{self.selection_rect.height()} "
            f"at ({self.selection_rect.x()}, {self.selection_rect.y()})"
        )

    @pyqtProperty(float)
    def overlay_opacity(self) -> float:
        """Get the current overlay opacity (0.0 to 1.0)."""
        return self._overlay_opacity

    @overlay_opacity.setter
    def overlay_opacity(self, value: float):
        """Set the overlay opacity and trigger a repaint."""
        self._overlay_opacity = value
        self.update()  # Trigger paintEvent

    def keyPressEvent(self, event: QKeyEvent):
        """Handle key press events."""
        if event.key() == Qt.Key.Key_Escape:
            logger.info("Escape key pressed - closing overlay")
            # Exit the application when overlay is closed
            app = QApplication.instance()
            if app:
                app.quit()
            self.close()
        else:
            # Pass other keys to parent
            super().keyPressEvent(event)

    def mouseMoveEvent(self, event):
        """Handle mouse move events for window highlighting and drag selection."""
        # Performance timing to detect slow mouse handlers
        mouse_start = time.perf_counter()

        # Convert local coordinates to global screen coordinates
        global_pos = self.mapToGlobal(event.position().toPoint())

        # Always update cursor position for crosshair guidelines
        self.cursor_x = global_pos.x()
        self.cursor_y = global_pos.y()

        logger.debug(f"[MOUSE] Move event at ({self.cursor_x}, {self.cursor_y}), pressed={self.mouse_pressed}, dragging={self.is_dragging}")

        # Check if this might be the start of a drag operation
        if self.mouse_pressed and not self.is_dragging:
            current_pos = (global_pos.x(), global_pos.y())
            distance_moved = abs(current_pos[0] - self.press_position[0]) + abs(
                current_pos[1] - self.press_position[1]
            )

            if distance_moved >= self.drag_threshold_px:
                logger.info(
                    f"Drag started: moved {distance_moved}px from press position"
                )
                self.is_dragging = True
                # Clear window highlighting when dragging starts
                self.highlighted_window = None

        # Always update magnifier position during cursor movement
        if self.magnifier and self.frozen_screen:
            self.magnifier.set_source_image(self.frozen_screen)
            self.magnifier.update_cursor_position(global_pos.x(), global_pos.y())
            self.magnifier.show_magnifier()

        # Handle active dragging
        if self.is_dragging:
            current_pos = (global_pos.x(), global_pos.y())
            self.current_drag_pos = current_pos

            # Update selection rectangle
            self.update_selection_rectangle()

            # Trigger repaint to show selection rectangle and crosshair guidelines
            self.update()
        else:
            # Update window highlighting when not dragging
            self.update_window_highlight(global_pos.x(), global_pos.y())

        # Update crosshair guidelines if cursor moved (reduce repaint frequency)
        current_crosshair_pos = (self.cursor_x, self.cursor_y)
        if current_crosshair_pos != self.last_crosshair_pos:
            self.last_crosshair_pos = current_crosshair_pos
            self.update()  # Repaint for crosshair guidelines

        # Log if mouse event handling was slow
        mouse_time = time.perf_counter() - mouse_start
        if mouse_time > 0.050:
            logger.warning(f"[PERF] mouseMoveEvent took {mouse_time*1000:.1f}ms - potential hang risk!")
        elif mouse_time > 0.016:
            logger.debug(f"[PERF] mouseMoveEvent took {mouse_time*1000:.1f}ms")

        super().mouseMoveEvent(event)

    def mousePressEvent(self, event: QMouseEvent):
        """Handle mouse press events - start of click or drag."""
        logger.debug(f"[MOUSE] Press event: button={event.button()}")

        if event.button() == Qt.MouseButton.LeftButton:
            # Convert to global coordinates
            global_pos = self.mapToGlobal(event.position().toPoint())

            # Record press details
            self.mouse_pressed = True
            self.press_start_time = time.time()
            self.press_position = (global_pos.x(), global_pos.y())

            logger.debug(f"[MOUSE] Left button pressed at global position: {self.press_position}")

            # Check what's under the cursor at press time
            if self.highlighted_window:
                if self.highlighted_window.is_root:
                    logger.debug("Mouse pressed on desktop/root window")
                else:
                    logger.debug(
                        f"Mouse pressed on window: {self.highlighted_window.title} ({self.highlighted_window.class_name})"
                    )
            else:
                logger.debug("Mouse pressed with no window detected")

        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        """Handle mouse release events - complete click or end drag."""
        # Handle left-click events (existing logic)
        if event.button() == Qt.MouseButton.LeftButton and self.mouse_pressed:
            # Convert to global coordinates
            global_pos = self.mapToGlobal(event.position().toPoint())
            current_pos = (global_pos.x(), global_pos.y())

            # Calculate click duration and movement
            click_duration_ms = (time.time() - self.press_start_time) * 1000
            distance_moved = abs(current_pos[0] - self.press_position[0]) + abs(
                current_pos[1] - self.press_position[1]
            )

            # Reset mouse state
            self.mouse_pressed = False
            self.is_dragging = False
            self.selection_rect = None

            # Hide magnifier on mouse release
            if self.magnifier:
                self.magnifier.hide_magnifier()

            logger.debug(
                f"Mouse released at {current_pos}, duration: {click_duration_ms:.1f}ms, moved: {distance_moved}px"
            )

            # Determine click type and handle accordingly
            # It's a click if EITHER duration is quick OR movement is minimal
            if (
                click_duration_ms <= self.click_threshold_ms
                or distance_moved < self.drag_threshold_px
            ):
                # This is a single click - convert position to QPoint
                click_pos = QPoint(self.press_position[0], self.press_position[1])
                self.handle_single_click(click_pos)
            else:
                # This was a drag operation
                self.handle_drag_complete(self.press_position, current_pos)

        super().mouseReleaseEvent(event)

    def handle_single_click(self, pos: QPoint):
        """Handle single click for window or desktop capture using pre-captured content."""
        try:
            # Use the window that was detected during mouse press
            if self.highlighted_window and not self.highlighted_window.is_root:
                # Window was clicked
                target_window_id = self.highlighted_window.window_id

                # In video mode, use content geometry (excludes window borders)
                if self.video_mode:
                    window_info = self.highlighted_window
                    content_rect = self._get_window_content_geometry(window_info)
                    logger.info(f"Video mode: Selected window '{window_info.title}' for recording at {content_rect.x()},{content_rect.y()} {content_rect.width()}x{content_rect.height()}")

                    # Store parameters to emit after overlay closes naturally
                    self.pending_recording_params = (
                        content_rect.x(),
                        content_rect.y(),
                        content_rect.width(),
                        content_rect.height(),
                        False,  # not fullscreen
                        target_window_id,  # window ID for tracking
                        True  # track window movement
                    )
                    self.close()
                else:
                    # Screenshot mode: crop window content from the frozen screen
                    self._capture_window_from_frozen(self.highlighted_window)
            else:
                # No window clicked or desktop clicked - capture full desktop using frozen image
                self._capture_desktop()

            self.close()

        except Exception as e:
            logger.error(f"Error in handle_single_click: {e}")
            self.close()

    def _hide_immediately(self):
        """Unmap the overlay right away so the user isn't left waiting on PNG save/clipboard."""
        self.hide()
        QApplication.processEvents()

    def _capture_window_from_frozen(self, window_info: WindowInfo):
        """Crop the window's content area (borders excluded) out of the frozen screen and save it."""
        if not self.frozen_full_image:
            logger.error("No frozen desktop image available for window capture")
            return

        content_rect = self._get_window_content_geometry(window_info)
        img_w, img_h = self.frozen_full_image.size
        left = max(0, content_rect.x())
        top = max(0, content_rect.y())
        right = min(img_w, content_rect.x() + content_rect.width())
        bottom = min(img_h, content_rect.y() + content_rect.height())

        if right <= left or bottom <= top:
            logger.warning(f"Window '{window_info.title}' is off-screen - capturing full desktop")
            self._capture_desktop()
            return

        try:
            cropped_image = self.frozen_full_image.crop((left, top, right, bottom))
            self._hide_immediately()
            filepath, file_size = self.capture_system.save_screenshot(
                cropped_image, capture_type="win"
            )
            if copy_image_to_clipboard(filepath):
                logger.info(
                    f"Window capture completed: {window_info.title} "
                    f"{right - left}x{bottom - top} ({file_size} bytes)"
                )
            else:
                logger.warning("Failed to copy window capture to clipboard")
            try:
                notify_screenshot_saved(filepath, file_size)
            except Exception as e:
                logger.warning(f"Failed to show notification: {e}")
        except (OSError, IOError, PermissionError) as e:
            logger.error(f"Failed to save window capture for '{window_info.title}': {e}")

    def _capture_desktop(self):
        """Helper method to capture desktop using frozen image."""
        if self.video_mode:
            # Video mode: store params and close overlay
            logger.info("Video mode: Selected fullscreen for recording")
            geom = self.capture_system.get_screen_geometry()

            # Store parameters to emit after overlay closes naturally
            self.pending_recording_params = (
                geom[0], geom[1], geom[2], geom[3],
                True,  # is fullscreen
                0,  # no window ID
                False  # no tracking
            )
            self.close()
        else:
            # Screenshot mode: capture desktop
            logger.info("Desktop click detected - capturing full screen")
            if self.frozen_full_image:
                # Use pre-captured desktop content and existing save infrastructure
                try:
                    self._hide_immediately()
                    filepath, file_size = self.capture_system.save_screenshot(
                        self.frozen_full_image, capture_type="full"
                    )
                    # Copy to clipboard
                    if copy_image_to_clipboard(filepath):
                        logger.info(f"Full desktop capture completed ({file_size} bytes)")
                    else:
                        logger.warning("Failed to copy desktop capture to clipboard")
                    # Show notification with sound
                    try:
                        notify_screenshot_saved(filepath, file_size)
                    except Exception as e:
                        logger.warning(f"Failed to show notification: {e}")
                except (OSError, IOError, PermissionError) as e:
                    logger.error(f"Failed to save desktop capture: {e}")
            else:
                logger.error("No frozen desktop image available")

    def handle_drag_complete(self, start_pos: tuple, end_pos: tuple):
        """Handle completed drag selection for area capture using pre-captured content."""
        try:
            x1, y1 = start_pos
            x2, y2 = end_pos

            # Calculate selection rectangle
            left = min(x1, x2)
            top = min(y1, y2)
            right = max(x1, x2)
            bottom = max(y1, y2)

            width = right - left
            height = bottom - top

            # Validate selection area
            if width <= 0 or height <= 0:
                logger.warning("Invalid selection area - no capture performed")
                self.close()
                return

            logger.info(
                f"Area selection: ({left}, {top}) to ({right}, {bottom}) - {width}x{height}"
            )

            if self.video_mode:
                # Video mode: store params and close overlay
                logger.info(f"Video mode: Selected custom area {width}x{height} for recording")

                # Store parameters to emit after overlay closes naturally
                self.pending_recording_params = (
                    left, top, width, height,
                    False,  # not fullscreen
                    0,  # no window ID
                    False  # no tracking
                )
                self.close()
            else:
                # Screenshot mode: capture and save
                # Use pre-captured desktop content for cropping
                if self.frozen_full_image:
                    # Crop the selected area from frozen image
                    # Add 1 pixel to right and bottom to include the current selected pixel
                    try:
                        cropped_image = self.frozen_full_image.crop(
                            (left, top, right + 1, bottom + 1)
                        )
                        # Use existing save infrastructure
                        self._hide_immediately()
                        filepath, file_size = self.capture_system.save_screenshot(
                            cropped_image, capture_type="area"
                        )
                        # Copy to clipboard
                        if copy_image_to_clipboard(filepath):
                            logger.info(
                                f"Area capture completed: {width}x{height} pixels ({file_size} bytes)"
                            )
                        else:
                            logger.warning("Failed to copy area capture to clipboard")
                        # Show notification with sound
                        try:
                            notify_screenshot_saved(filepath, file_size)
                        except Exception as e:
                            logger.warning(f"Failed to show notification: {e}")
                    except (OSError, IOError, PermissionError) as e:
                        logger.error(f"Failed to save area capture ({width}x{height} pixels): {e}")
                else:
                    logger.error("No frozen desktop image available for area capture")

            self.close()

        except Exception as e:
            logger.error(f"Error in handle_drag_complete: {e}")
            self.close()

    def _draw_background(self, painter: QPainter):
        """Draw the overlay background (frozen screenshot, transparent, or fallback)."""
        if self.frozen_screen:
            painter.drawPixmap(self.rect(), self.frozen_screen, self.frozen_screen.rect())
            logger.debug("Frozen screen background drawn")
        elif self.video_mode:
            # Video mode: fully transparent background to show live desktop
            painter.fillRect(self.rect(), QColor(0, 0, 0, 0))
        else:
            painter.fillRect(self.rect(), QColor(128, 128, 128, 50))
            logger.warning("No frozen screen available, using fallback background")

    def _calculate_exclusion_rect(self) -> Optional[QRect]:
        """Calculate area to exclude from dark overlay (selection or highlighted window)."""
        if self.selection_rect and self.is_dragging:
            return self.selection_rect
        elif self.highlighted_window and not self.highlighted_window.is_root and not self.is_dragging:
            window_geometry = self._get_window_content_geometry(self.highlighted_window)
            return window_geometry.intersected(self.rect())
        return None

    def _draw_overlay_around_exclusion(self, painter: QPainter, color: QColor, exclusion_rect: QRect):
        """Draw overlay in 4 regions around the exclusion rectangle."""
        screen_rect = self.rect()

        # Top region (above exclusion)
        if exclusion_rect.top() > screen_rect.top():
            top_rect = QRect(
                screen_rect.left(),
                screen_rect.top(),
                screen_rect.width(),
                exclusion_rect.top() - screen_rect.top(),
            )
            painter.fillRect(top_rect, color)

        # Bottom region (below exclusion)
        if exclusion_rect.bottom() < screen_rect.bottom():
            bottom_rect = QRect(
                screen_rect.left(),
                exclusion_rect.bottom(),
                screen_rect.width(),
                screen_rect.bottom() - exclusion_rect.bottom(),
            )
            painter.fillRect(bottom_rect, color)

        # Left region (left of exclusion)
        if exclusion_rect.left() > screen_rect.left():
            left_rect = QRect(
                screen_rect.left(),
                max(screen_rect.top(), exclusion_rect.top()),
                exclusion_rect.left() - screen_rect.left(),
                min(screen_rect.bottom(), exclusion_rect.bottom())
                - max(screen_rect.top(), exclusion_rect.top()),
            )
            painter.fillRect(left_rect, color)

        # Right region (right of exclusion)
        if exclusion_rect.right() < screen_rect.right():
            right_rect = QRect(
                exclusion_rect.right(),
                max(screen_rect.top(), exclusion_rect.top()),
                screen_rect.right() - exclusion_rect.right(),
                min(screen_rect.bottom(), exclusion_rect.bottom())
                - max(screen_rect.top(), exclusion_rect.top()),
            )
            painter.fillRect(right_rect, color)

    def _draw_selection_border(self, painter: QPainter):
        """Draw selection border based on drag direction."""
        pen = painter.pen()
        pen.setColor(CaptiXColors.THEME_BLUE)
        pen.setWidth(UIConstants.HIGHLIGHT_BORDER_WIDTH)
        pen.setStyle(Qt.PenStyle.DashDotLine)
        painter.setPen(pen)

        # Get selection rectangle bounds
        left = self.selection_rect.left()
        right = self.selection_rect.right()
        top = self.selection_rect.top()
        bottom = self.selection_rect.bottom()

        # Get drag origin and current cursor position
        origin_x, origin_y = self.press_position
        cursor_x, cursor_y = self.cursor_x, self.cursor_y

        # Draw borders based on drag direction
        if cursor_y < origin_y:
            painter.drawLine(left, bottom, right, bottom)
        if cursor_y > origin_y:
            painter.drawLine(left, top, right, top)
        if cursor_x < origin_x:
            painter.drawLine(right, top, right, bottom)
        if cursor_x > origin_x:
            painter.drawLine(left, top, left, bottom)

        # Draw dimensions display
        self.draw_selection_dimensions(painter)

        logger.debug(
            f"Selection rectangle drawn: {self.selection_rect.width()}x{self.selection_rect.height()} "
            f"at ({self.selection_rect.x()}, {self.selection_rect.y()})"
        )

    def _draw_dark_overlay_with_selection(self, painter: QPainter):
        """Draw dark overlay everywhere except selection/highlighted window, and draw selection border."""
        # Calculate alpha and color
        alpha_value = int(self._overlay_opacity * 255)
        dark_overlay_color = CaptiXColors.DARK_OVERLAY_BLACK
        dark_overlay_color.setAlpha(alpha_value)

        # Determine exclusion rectangle
        exclusion_rect = self._calculate_exclusion_rect()

        if exclusion_rect and not exclusion_rect.isEmpty():
            # Draw overlay in 4 regions around exclusion
            self._draw_overlay_around_exclusion(painter, dark_overlay_color, exclusion_rect)

            # Draw selection border if dragging
            if self.selection_rect and self.is_dragging:
                self._draw_selection_border(painter)
        else:
            # No exclusion - draw overlay over entire screen
            painter.fillRect(self.rect(), dark_overlay_color)

        if alpha_value > 0:
            logger.debug(f"Dark overlay layer drawn ({self._overlay_opacity:.1%} opacity, alpha={alpha_value})")

    def paintEvent(self, event: QPaintEvent):
        """Paint the overlay with background, dark overlay, selection rectangle, and window highlight."""
        # Performance timing for hang diagnosis
        paint_start = time.perf_counter()

        painter = QPainter(self)

        # Draw background
        bg_start = time.perf_counter()
        self._draw_background(painter)
        bg_time = time.perf_counter() - bg_start

        # Draw dark overlay with exclusion logic
        overlay_start = time.perf_counter()
        self._draw_dark_overlay_with_selection(painter)
        overlay_time = time.perf_counter() - overlay_start

        # Draw window highlight (only when not dragging)
        alpha_value = int(self._overlay_opacity * 255)
        highlight_time = 0
        if (
            self.highlighted_window
            and not self.highlighted_window.is_root
            and alpha_value > 0
            and not self.is_dragging
        ):
            highlight_start = time.perf_counter()
            self.draw_window_highlight(painter)
            highlight_time = time.perf_counter() - highlight_start

        # Draw crosshair guidelines
        crosshair_start = time.perf_counter()
        self.draw_crosshair_guidelines(painter)
        crosshair_time = time.perf_counter() - crosshair_start

        # Log performance if paint took too long (>50ms could indicate issues)
        total_time = time.perf_counter() - paint_start
        if total_time > 0.050:
            logger.warning(
                f"[PERF] paintEvent took {total_time*1000:.1f}ms "
                f"(bg:{bg_time*1000:.1f}ms, overlay:{overlay_time*1000:.1f}ms, "
                f"highlight:{highlight_time*1000:.1f}ms, crosshair:{crosshair_time*1000:.1f}ms)"
            )
        elif total_time > 0.016:  # More than one frame at 60fps
            logger.debug(
                f"[PERF] paintEvent took {total_time*1000:.1f}ms "
                f"(bg:{bg_time*1000:.1f}ms, overlay:{overlay_time*1000:.1f}ms, "
                f"highlight:{highlight_time*1000:.1f}ms, crosshair:{crosshair_time*1000:.1f}ms)"
            )

    def draw_window_highlight(self, painter: QPainter):
        """Draw highlight overlay over the currently highlighted window."""
        window = self.highlighted_window
        if not window:
            return

        original_window_rect = self._get_window_content_geometry(window)

        # Calculate visible portion within screen bounds
        screen_rect = self.rect()
        visible_window_rect = original_window_rect.intersected(screen_rect)

        if visible_window_rect.isEmpty():
            return

        # Draw border around the window content area
        pen = painter.pen()
        pen.setColor(CaptiXColors.THEME_BLUE)  # Blue border that stands out better
        pen.setWidth(UIConstants.HIGHLIGHT_BORDER_WIDTH)  # 2 pixel width for better visibility over any content
        pen.setStyle(Qt.PenStyle.DashDotLine)  # Dash-dot style to match guidelines
        painter.setPen(pen)
        painter.drawRect(visible_window_rect)

        logger.debug(
            f"Window border highlight drawn: "
            f"{visible_window_rect.width()}x{visible_window_rect.height()} "
            f"at ({visible_window_rect.x()}, {visible_window_rect.y()}) - {window.title}"
        )

    def draw_crosshair_guidelines(self, painter: QPainter):
        """Draw dash-dot guidelines from cursor to screen edges for precision targeting.

        The actual crosshair cursor is provided by Qt.CursorShape.CrossCursor.
        This method only draws the guideline extensions to screen edges.
        """
        # Only draw guidelines if we have cursor position and overlay is visible
        if self._overlay_opacity <= 0:
            return

        screen_rect = self.rect()
        cursor_x = self.cursor_x
        cursor_y = self.cursor_y

        # Configure pen for dash-dot guidelines
        pen = painter.pen()
        pen.setColor(CaptiXColors.THEME_BLUE)  # Same blue as window highlight
        pen.setWidth(
            UIConstants.HIGHLIGHT_BORDER_WIDTH
        )  # Thicker lines for better visibility (matches window border width)
        pen.setStyle(Qt.PenStyle.DashDotLine)  # Dash-dot style
        painter.setPen(pen)

        # Draw horizontal guideline (left to right across full screen)
        painter.drawLine(screen_rect.left(), cursor_y, screen_rect.right(), cursor_y)

        # Draw vertical guideline (top to bottom across full screen)
        painter.drawLine(cursor_x, screen_rect.top(), cursor_x, screen_rect.bottom())

        logger.debug(
            f"Crosshair guidelines drawn at cursor position ({cursor_x}, {cursor_y})"
        )

    def draw_selection_dimensions(self, painter: QPainter):
        """Draw selection dimensions anchored to bottom-right corner of selection."""
        if not self.selection_rect or self.selection_rect.isEmpty():
            return

        # Get selection dimensions
        width = self.selection_rect.width()
        height = self.selection_rect.height()

        # Format dimensions text
        dimensions_text = f"{width} × {height}"

        # Set up font and calculate text size
        from PyQt6.QtGui import QFont, QFontMetrics

        font = QFont("Arial", 12, QFont.Weight.Bold)  # Smaller font size
        painter.setFont(font)
        font_metrics = QFontMetrics(font)
        text_rect = font_metrics.boundingRect(dimensions_text)

        # Add padding around text
        padding = UIConstants.DIMENSIONS_DISPLAY_PADDING  # Smaller padding
        text_bg_width = text_rect.width() + (padding * 2)
        text_bg_height = text_rect.height() + (padding * 2)

        # Position at bottom-right corner of selection, inside the selection area
        selection_bottom_right_x = self.selection_rect.right()
        selection_bottom_right_y = self.selection_rect.bottom()

        # Anchor to bottom-right, inside selection
        bg_x = selection_bottom_right_x - text_bg_width - UIConstants.DIMENSIONS_DISPLAY_MARGIN  # 10px margin from edge
        bg_y = selection_bottom_right_y - text_bg_height - UIConstants.DIMENSIONS_DISPLAY_MARGIN  # 10px margin from edge

        # Create background rectangle
        bg_rect = QRect(bg_x, bg_y, text_bg_width, text_bg_height)

        # Draw semi-transparent background
        painter.fillRect(bg_rect, CaptiXColors.SEMI_TRANSPARENT_BLACK)  # Dark background

        # Draw the dimensions text (no border)
        text_pen = painter.pen()
        text_pen.setColor(CaptiXColors.WHITE_TEXT)  # White text
        text_pen.setWidth(1)
        painter.setPen(text_pen)

        # Center text within background rectangle
        text_x = bg_x + padding
        text_y = bg_y + padding + font_metrics.ascent()
        painter.drawText(text_x, text_y, dimensions_text)

        logger.debug(
            f"Selection dimensions displayed: {dimensions_text} at ({bg_x}, {bg_y})"
        )

    def _get_window_content_geometry(self, window_info: WindowInfo) -> QRect:
        """
        Calculate the content-only geometry for a window by detecting and excluding borders.

        This provides immediate border detection without waiting for window capture to complete.
        Uses the same border detection logic as capture_window_pure_content.

        Args:
            window_info: WindowInfo object containing window details

        Returns:
            QRect representing the content area (borders excluded)
        """
        try:
            # Get the window object for border detection
            if self.window_detector:
                window_obj = self.window_detector.display.create_resource_object(
                    "window", window_info.window_id
                )

                # Detect border sizes using the same method as capture
                left_border, right_border, top_border, bottom_border = (
                    self.window_detector.get_window_frame_extents(window_obj)
                )

                # Calculate content-only geometry
                content_x = window_info.x + left_border
                content_y = window_info.y + top_border
                content_width = window_info.width - left_border - right_border
                content_height = window_info.height - top_border - bottom_border

                # Ensure positive dimensions
                content_width = max(1, content_width)
                content_height = max(1, content_height)

                logger.debug(
                    f"Window content geometry calculated: borders L={left_border} R={right_border} "
                    f"T={top_border} B={bottom_border}, content {content_width}x{content_height} "
                    f"at ({content_x}, {content_y})"
                )

                return QRect(content_x, content_y, content_width, content_height)

        except Exception as e:
            logger.warning(f"Failed to calculate content geometry, using full window: {e}")

        # Fallback: use full window bounds if border detection fails
        return QRect(window_info.x, window_info.y, window_info.width, window_info.height)

    def showEvent(self, event):
        """Handle window show event."""
        logger.info("[OVERLAY] showEvent triggered - overlay is being displayed")
        show_start = time.perf_counter()

        super().showEvent(event)

        # Ensure window has focus to receive key events
        self.setFocus()
        self.activateWindow()
        self.raise_()

        # In video mode, skip screen/window captures - we only need selection overlay
        if self.video_mode:
            logger.info("[OVERLAY] Video mode: Skipping screen capture, showing transparent selection overlay")
            # Initialize capture system for geometry queries only
            self.capture_system = ScreenCapture()
            # Initialize window detector for window selection
            if not self.window_detector:
                self.window_detector = WindowDetector()
            self._captures_complete = True  # No captures needed in video mode
        else:
            # Screenshot mode: Capture full screenshot IMMEDIATELY for instant display
            if not self._captures_complete and not self.frozen_screen:
                logger.info("[OVERLAY] Capturing full screenshot immediately...")
                capture_start = time.perf_counter()
                self.capture_frozen_screen()
                capture_time = time.perf_counter() - capture_start
                logger.info(f"[OVERLAY] Full screenshot captured in {capture_time*1000:.1f}ms")

                # Trigger repaint to show frozen screen right away
                self.update()
            self._captures_complete = True

        # Start the fade-in animation now that the window is visible
        if self.fade_animation and self.fade_animation.state() != QPropertyAnimation.State.Running:
            self.fade_animation.start()
            logger.info("Fade-in animation started")

        show_time = time.perf_counter() - show_start
        logger.info(f"[OVERLAY] showEvent completed in {show_time*1000:.1f}ms - overlay ready for interaction")

    def closeEvent(self, event):
        """Handle window close event."""
        logger.info("Overlay window closing")

        # Stop failsafe timers first
        if self.heartbeat_timer:
            self.heartbeat_timer.stop()
            self.heartbeat_timer = None

        # Stop external watchdog
        if self.external_watchdog:
            self.external_watchdog.stop_watchdog()
            self.external_watchdog = None

        # Stop and clean up animation
        if self.fade_animation:
            self.fade_animation.stop()
            self.fade_animation = None

        # Clean up capture system
        if self.capture_system:
            self.capture_system.cleanup()
            self.capture_system = None

        # Clean up window detector
        if self.window_detector:
            self.window_detector.cleanup()
            self.window_detector = None

        # Clean up frozen screen pixmap
        self.frozen_screen = None

        # Clean up enhanced capture data
        self.frozen_full_image = None

        # Clean up magnifier widget
        if self.magnifier:
            self.magnifier.hide_magnifier()
            self.magnifier.close()
            self.magnifier = None

        # Clear highlighting state
        self.highlighted_window = None

        # In video mode, emit pending recording signal AFTER event loop processes the close
        if self.video_mode and self.pending_recording_params:
            logger.info("Overlay closed, scheduling recording signal")

            # Hide immediately to ensure window is gone
            self.hide()

            # Use QTimer.singleShot with 0ms to defer emission to next event loop iteration
            # This ensures closeEvent completes and X11 redraws before FFmpeg starts
            params = self.pending_recording_params
            self.pending_recording_params = None
            QTimer.singleShot(0, lambda: self.recording_area_selected.emit(*params))

            # Schedule widget destruction
            self.deleteLater()

        # Ensure application exits when window is closed
        # BUT only in screenshot mode - in video mode, keep app running for control panel
        if not self.video_mode:
            app = QApplication.instance()
            if app:
                app.quit()
        super().closeEvent(event)


class ScreenshotUI:
    """Main screenshot UI controller."""
    
    def __init__(self):
        self.app: Optional[QApplication] = None
        self.overlay: Optional[ScreenshotOverlay] = None
        
    def run(self):
        """Launch the screenshot UI."""
        try:
            # Create QApplication if it doesn't exist
            self.app = QApplication.instance()
            if not self.app:
                self.app = QApplication(sys.argv)
                
            logger.info("Starting screenshot UI...")

            # Create and show overlay in fullscreen mode
            self.overlay = ScreenshotOverlay()
            self.overlay.showFullScreen()  # Use true fullscreen instead of show()

            # Run the application
            return self.app.exec()
            
        except Exception as e:
            logger.error(f"Error running screenshot UI: {e}")
            return 1
        finally:
            self.cleanup()
            
    def cleanup(self):
        """Clean up resources."""
        if self.overlay:
            self.overlay.close()
            self.overlay = None
            
        logger.info("Screenshot UI cleanup completed")


def main():
    """Main entry point for screenshot UI."""
    # Check if another instance is already running
    from captix.utils.single_instance import SingleInstanceManager

    instance_manager = SingleInstanceManager()
    if not instance_manager.acquire():
        # Another instance is running - exit silently
        logger.info("Another screenshot UI instance is already running, exiting")
        return 0

    # Keep instance_manager alive for the lifetime of the UI
    ui = ScreenshotUI()
    ui.instance_manager = instance_manager
    return ui.run()