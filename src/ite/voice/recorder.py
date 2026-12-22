from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .windows import WindowsMicrophone


class VoiceRecorderError(RuntimeError):
    def __init__(self, message: str, *, diagnostic: str = "") -> None:
        super().__init__(diagnostic or message)
        self.notice = message


SWIFT_RECORDER_SOURCE = r"""
import AVFoundation
import Foundation

guard CommandLine.arguments.count >= 2 else {
    fputs("missing output path\n", stderr)
    exit(64)
}

let outputPath = CommandLine.arguments[1]
let outputURL = URL(fileURLWithPath: outputPath)

let permission = DispatchSemaphore(value: 0)
var granted = false
AVCaptureDevice.requestAccess(for: .audio) { value in
    granted = value
    permission.signal()
}
permission.wait()

guard granted else {
    fputs("microphone permission denied\n", stderr)
    exit(77)
}

let settings: [String: Any] = [
    AVFormatIDKey: kAudioFormatLinearPCM,
    AVSampleRateKey: 16000.0,
    AVNumberOfChannelsKey: 1,
    AVLinearPCMBitDepthKey: 16,
    AVLinearPCMIsFloatKey: false,
    AVLinearPCMIsBigEndianKey: false
]

do {
    let recorder = try AVAudioRecorder(url: outputURL, settings: settings)
    recorder.prepareToRecord()
    guard recorder.record() else {
        fputs("failed to start audio recorder\n", stderr)
        exit(70)
    }
    _ = FileHandle.standardInput.readDataToEndOfFile()
    recorder.stop()
    Thread.sleep(forTimeInterval: 0.15)
} catch {
    fputs("\(error.localizedDescription)\n", stderr)
    exit(70)
}
"""


class VoiceRecorder:
    """Voice recorder with platform-specific backends.

    macOS: system Swift toolchain + AVFoundation.
    Windows: sounddevice using the default microphone.
    Linux: arecord from alsa-utils (auto-detected).
    A custom recorder can be supplied via ITE_VOICE_RECORDER_CMD; the command
    must accept an output path and stop cleanly when stdin closes or SIGINT.
    """

    def __init__(self) -> None:
        self._microphone: WindowsMicrophone | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._audio_path: Path | None = None
        self._script_path: Path | None = None
        self._arecord_backend: bool = False
        self._sent_sigint: bool = False

    async def start(self) -> Path:
        if self._process is not None or self._microphone is not None:
            raise VoiceRecorderError("Voice recording is already running.")

        with tempfile.NamedTemporaryFile(
            prefix="ite-voice-", suffix=".wav", delete=False
        ) as tmp:
            output = Path(tmp.name)
        if sys.platform == "win32" and not os.environ.get("ITE_VOICE_RECORDER_CMD"):
            from .windows import WindowsMicrophone

            microphone = WindowsMicrophone()
            try:
                startup = asyncio.create_task(asyncio.to_thread(microphone.start))
                await asyncio.shield(startup)
            except asyncio.CancelledError:
                # Cancelling to_thread cannot interrupt a driver opening the device.
                try:
                    with contextlib.suppress(Exception):
                        await startup
                    microphone.cancel()
                finally:
                    self._cleanup_paths(output)
                raise
            except BaseException:
                self._cleanup_paths(output)
                raise
            self._microphone = microphone
            self._audio_path = output
            return output

        try:
            command = self._recorder_command(output)
        except Exception:
            self._cleanup_paths(output)
            raise
        try:
            self._process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            self._cleanup_paths(output)
            raise VoiceRecorderError("Voice recorder command not found.") from exc

        self._audio_path = output
        await asyncio.sleep(0.35)
        if self._process.returncode is not None:
            stderr = await self._read_stderr()
            self._cleanup_paths(output)
            raise VoiceRecorderError(
                "Check your microphone and recorder settings.", diagnostic=stderr
            )
        return output

    async def stop(self) -> Path:
        process = self._process
        audio_path = self._audio_path
        if self._microphone is not None and audio_path is not None:
            microphone, self._microphone = self._microphone, None
            self._audio_path = None
            try:
                saving = asyncio.create_task(
                    asyncio.to_thread(microphone.finish, audio_path)
                )
                await asyncio.shield(saving)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await saving
                self._cleanup_paths(audio_path)
                raise
            except BaseException:
                self._cleanup_paths(audio_path)
                raise
            return audio_path
        if process is None or audio_path is None:
            raise VoiceRecorderError("Voice recording is not running.")

        arecord = self._arecord_backend
        self._process = None
        self._audio_path = None
        self._arecord_backend = False
        try:
            if process.stdin is not None:
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=1.5)
            except TimeoutError:
                if arecord:
                    process.send_signal(signal.SIGINT)
                    self._sent_sigint = True
                else:
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=4.0)
                except TimeoutError:
                    process.terminate()
                    await process.wait()
                    raise VoiceRecorderError("Voice recorder did not stop cleanly.")
        finally:
            self._cleanup_script()

        if process.returncode not in {0, None} and not (
            self._sent_sigint and process.returncode == -signal.SIGINT
        ):
            stderr = await self._read_stderr(process)
            self._cleanup_paths(audio_path)
            raise VoiceRecorderError(
                "Voice recording failed. Check your input device.", diagnostic=stderr
            )

        if not audio_path.is_file() or audio_path.stat().st_size <= 44:
            self._cleanup_paths(audio_path)
            raise VoiceRecorderError("No audio was recorded.")
        return audio_path

    async def cancel(self) -> None:
        process = self._process
        audio_path = self._audio_path
        self._process = None
        self._audio_path = None
        self._arecord_backend = False
        self._cleanup_script()
        if self._microphone is not None:
            microphone, self._microphone = self._microphone, None
            await asyncio.to_thread(microphone.cancel)
        if process is not None and process.returncode is None:
            process.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), timeout=2.0)
        if audio_path is not None:
            self._cleanup_paths(audio_path)

    def _recorder_command(self, output: Path) -> list[str]:
        self._arecord_backend = False
        custom = os.environ.get("ITE_VOICE_RECORDER_CMD")
        if custom:
            return [part.format(output=str(output)) for part in shlex.split(custom)]

        if sys.platform == "linux":
            arecord = shutil.which("arecord")
            if arecord:
                self._arecord_backend = True
                return [
                    arecord,
                    "-f",
                    "S16_LE",
                    "-r",
                    "16000",
                    "-c",
                    "1",
                    "-t",
                    "wav",
                    str(output),
                ]
            raise VoiceRecorderError(
                "Voice recording is not available. "
                "Install the 'alsa-utils' package to use voice typing on Linux."
            )

        if sys.platform != "darwin":
            raise VoiceRecorderError(
                "Set ITE_VOICE_RECORDER_CMD to use a custom recorder."
            )

        swift = shutil.which("swift")
        if not swift:
            raise VoiceRecorderError(
                "Voice recording is not available. "
                "Install the Xcode command line tools to use voice typing on macOS."
            )
        script = Path(
            tempfile.mkstemp(prefix="ite-voice-recorder-", suffix=".swift")[1]
        )
        script.write_text(SWIFT_RECORDER_SOURCE, encoding="utf-8")
        self._script_path = script
        return [swift, str(script), str(output)]

    async def _read_stderr(
        self,
        process: asyncio.subprocess.Process | None = None,
    ) -> str:
        proc = process or self._process
        if proc is None or proc.stderr is None:
            return ""
        data = await proc.stderr.read()
        return data.decode("utf-8", errors="replace").strip()

    def _cleanup_script(self) -> None:
        if self._script_path is not None:
            self._cleanup_paths(self._script_path)
            self._script_path = None

    @staticmethod
    def _cleanup_paths(*paths: Path) -> None:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
