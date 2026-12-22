from __future__ import annotations

import os
import sys
import unittest
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

from ite.voice.recorder import VoiceRecorder, VoiceRecorderError


class WindowsVoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sd = MagicMock()
        self.stream = self.sd.RawInputStream.return_value
        self.stream.samplerate = 48000.0
        self.enterContext(patch.dict(sys.modules, sounddevice=self.sd))
        self.enterContext(patch.dict(os.environ, ITE_VOICE_RECORDER_CMD=""))
        self.enterContext(patch.object(sys, "platform", "win32"))
        self.recorder = VoiceRecorder()
        self.addAsyncCleanup(self.recorder.cancel)

    async def test_capture_and_repeat(self) -> None:
        for _ in range(2):
            path = await self.recorder.start()
            self.addCleanup(path.unlink, missing_ok=True)
            settings = self.sd.RawInputStream.call_args.kwargs
            self.assertEqual((settings["channels"], settings["dtype"]), (1, "int16"))
            settings["callback"](memoryview(b"\x01\x00" * 100), 100, None, None)
            self.assertEqual(await self.recorder.stop(), path)
            with wave.open(str(path), "rb") as wav:
                self.assertEqual(wav.getparams()[:4], (1, 2, 48000, 100))
                self.assertEqual(wav.readframes(100), b"\x01\x00" * 100)
        self.assertEqual(self.stream.close.call_count, 2)

    async def test_cancel(self) -> None:
        path = await self.recorder.start()
        await self.recorder.cancel()
        self.stream.close.assert_called_once()
        self.assertFalse(path.exists())

    async def test_denied(self) -> None:
        self.stream.start.side_effect = OSError("driver details")
        with self.assertRaisesRegex(VoiceRecorderError, "microphone access"):
            await self.recorder.start()
        self.stream.close.assert_called_once()

    async def test_silence(self) -> None:
        path = await self.recorder.start()
        self.sd.RawInputStream.call_args.kwargs["callback"](bytes(100), 50, None, None)
        with self.assertRaisesRegex(VoiceRecorderError, "No audio"):
            await self.recorder.stop()
        self.assertFalse(path.exists())
        self.stream.close.assert_called_once()

    async def test_custom_command_takes_priority(self) -> None:
        os.environ["ITE_VOICE_RECORDER_CMD"] = 'custom "{output}"'
        with (
            patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError) as spawn,
            self.assertRaisesRegex(VoiceRecorderError, "command not found"),
        ):
            await self.recorder.start()
        command, output = spawn.call_args.args
        self.assertEqual(command, "custom")
        self.assertFalse(Path(output).exists())
        self.sd.RawInputStream.assert_not_called()
