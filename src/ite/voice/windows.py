from __future__ import annotations

import contextlib
import wave
from pathlib import Path
from typing import Any

from .recorder import VoiceRecorderError


class WindowsMicrophone:
    """Capture mono PCM without writing to disk on the PortAudio callback thread."""

    MAX_BYTES = 24 * 1024 * 1024

    def __init__(self) -> None:
        self.stream: Any = None
        self.samples = bytearray()
        self.limit_reached = False

    def start(self) -> None:
        try:
            import sounddevice as sd
        except (ImportError, OSError) as exc:
            raise VoiceRecorderError(
                "Windows audio support is missing. Reinstall iTE with sounddevice."
            ) from exc

        def capture(data: Any, frames: int, timing: Any, status: Any) -> None:
            if len(self.samples) + len(data) > self.MAX_BYTES:
                self.limit_reached = True
                raise sd.CallbackStop
            self.samples.extend(bytes(data))

        try:
            self.stream = sd.RawInputStream(channels=1, dtype="int16", callback=capture)
            self.stream.start()
        except Exception as exc:
            self.cancel()
            raise VoiceRecorderError(
                "Check the default Windows microphone and allow desktop apps microphone access."
            ) from exc

    def cancel(self) -> None:
        if self.stream is not None:
            with contextlib.suppress(Exception):
                self.stream.close()
        self.samples.clear()

    def finish(self, output: Path) -> None:
        try:
            self.stream.stop()
            if self.limit_reached:
                raise VoiceRecorderError("Recording too long. Try a shorter message.")
            if not any(self.samples):
                raise VoiceRecorderError(
                    "No audio detected. Check the microphone and mute switch."
                )
            with wave.open(str(output), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(round(self.stream.samplerate))
                wav.writeframes(self.samples)
        except VoiceRecorderError:
            raise
        except Exception as exc:
            raise VoiceRecorderError(
                "Could not save the Windows microphone recording."
            ) from exc
        finally:
            self.cancel()
