#!/usr/bin/env python

"""
Thread-based spinner utility with beautiful animations and colors.

Features:
- Unicode braille patterns for smooth animation
- Color support with automatic terminal detection
- Graceful fallback to ASCII for limited terminals
- No-op rendering when stdout is not a TTY

The spinner only owns frame rendering; callers drive it while blocking:

    from siada.support.spinner import Spinner

    spinner = Spinner("Waiting for LLM")
    ...
    spinner.step()  # call from the blocking loop
    spinner.end()
"""

import os
import sys
import time


class Spinner:
    """
    Modern, colorful spinner with smooth unicode animations.

    Features:
    - Uses unicode braille patterns for smooth, professional animation
    - Automatic color detection and beautiful color cycling
    - Graceful fallback to ASCII for limited terminals
    - Optimized rendering with Rich console integration
    """

    last_frame_idx = 0  # Class variable to store the last frame index

    def __init__(self, text: str, text_color: str = "bright_white"):
        self.text = text
        self.text_color = text_color
        self.start_time = time.time()
        self.last_update = 0.0
        self.visible = False
        self.is_tty = sys.stdout.isatty()
        from rich.console import Console

        self.console = Console()
        self.use_colors = self._supports_colors()

        # Modern spinner patterns with better visual appeal
        if self._supports_unicode() and self.use_colors:
            # Beautiful unicode spinner with colors
            self.frames = [
                "⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"
            ]
            self.colors = ["cyan", "bright_cyan", "blue", "bright_blue", "magenta", "bright_magenta"]
        elif self._supports_unicode():
            # Unicode without colors
            self.frames = [
                "⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"
            ]
            self.colors = None
        else:
            # Fallback to ASCII with improved pattern
            self.frames = [
                "|", "/", "-", "\\", "|", "/", "-", "\\"
            ]
            self.colors = None

        self.frame_idx = Spinner.last_frame_idx  # Initialize from class variable
        self.last_display_len = 0  # Length of the last spinner line (frame + text)

    def _supports_unicode(self) -> bool:
        """Check if terminal supports unicode without side effects."""
        if not self.is_tty:
            return False
        try:
            # Test encoding capability without actually writing to stdout
            test_char = "⠋"
            test_char.encode(sys.stdout.encoding or 'utf-8')
            return True
        except (UnicodeEncodeError, AttributeError, LookupError):
            return False
        except Exception:
            return False

    def _supports_colors(self) -> bool:
        """Check if terminal supports colors"""
        if not self.is_tty:
            return False
        # Check environment variables that indicate color support
        term = os.environ.get('TERM', '').lower()
        colorterm = os.environ.get('COLORTERM', '').lower()
        return (
            'color' in term or 
            term in ('xterm', 'xterm-256color', 'screen', 'tmux') or
            colorterm in ('truecolor', '24bit') or
            hasattr(sys.stdout, 'isatty') and sys.stdout.isatty()
        )

    def _next_frame(self) -> str:
        """Get the next frame without applying colors (colors applied in step method)."""
        frame = self.frames[self.frame_idx]
        self.frame_idx = (self.frame_idx + 1) % len(self.frames)
        Spinner.last_frame_idx = self.frame_idx  # Update class variable
        return frame
    
    def _get_current_color(self) -> str:
        """Get the current color for the spinner frame."""
        if self.use_colors and self.colors:
            return self.colors[self.frame_idx % len(self.colors)]
        return "white"
    
    def step(self) -> None:
        """Update the spinner animation."""
        if not self.is_tty:
            return

        try:
            now = time.time()
            if not self.visible and now - self.start_time >= 0.5:
                self.visible = True
                self.last_update = 0.0
                if self.is_tty:
                    self.console.show_cursor(False)

            if not self.visible or now - self.last_update < 0.1:
                return

            self.last_update = now
            frame_str = self._next_frame()
        except Exception:
            # If anything goes wrong, just skip this frame
            return

        # Create the spinner line with consistent formatting
        if self.use_colors and self.colors:
            # For colored output, use rich text formatting
            from rich.text import Text

            current_color = self._get_current_color()
            text_content = Text()
            text_content.append(frame_str, style=f"bold {current_color}")
            text_content.append(f" {self.text}", style=self.text_color)
            
            # Clear the line and print with rich
            sys.stdout.write("\r")
            with self.console.capture() as capture:
                self.console.print(text_content, end="")
            output = capture.get()
            sys.stdout.write(output)
            self.last_display_len = len(frame_str) + 1 + len(self.text)  # Approximate length
        else:
            # Simple output for terminals without color support
            line_to_display = f"{frame_str} {self.text}"
            
            # Determine the maximum width for the spinner line
            max_spinner_width = self.console.width - 2 if self.console.width > 2 else 0
            if max_spinner_width > 0 and len(line_to_display) > max_spinner_width:
                line_to_display = line_to_display[:max_spinner_width]

            # Calculate padding to clear any remnants from a longer previous line
            padding_to_clear = " " * max(0, self.last_display_len - len(line_to_display))

            # Write the spinner frame and text
            sys.stdout.write(f"\r{line_to_display}{padding_to_clear}")
            self.last_display_len = len(line_to_display)

        sys.stdout.flush()

    def end(self) -> None:
        """Stop the spinner and clean up the display."""
        try:
            if self.visible and self.is_tty:
                # Clear the current line more reliably
                sys.stdout.write("\r\033[K")  # \033[K clears from cursor to end of line
                sys.stdout.flush()
                self.console.show_cursor(True)
        except Exception:
            # If cleanup fails, just continue - better than crashing
            pass
        finally:
            self.visible = False
