from __future__ import annotations

import math
import os
import signal
import struct
import sys
import tempfile
import unittest
import wave
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock, patch

from ite.voice.recorder import SWIFT_RECORDER_SOURCE, VoiceRecorder, VoiceRecorderError


def write_tone_wav(
    path: Path,
    *,
    frames: int = 1600,
    rate: int = 16000,
    channels: int = 1,
    sampwidth: int = 2,
) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(sampwidth)
        wav.setframerate(rate)
        if channels != 1 or sampwidth != 2:
            wav.writeframes(bytes(frames * channels * sampwidth))
            return
        samples = [
            int(8000 * math.sin(2 * math.pi * 440 * index / rate))
            for index in range(frames)
        ]
        wav.writeframes(struct.pack(f"<{frames}h", *samples))


class FakeStdin:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeStderr:
    def __init__(self, data: bytes = b"") -> None:
        self._data = data
        self._offset = 0
        self.read_sizes: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        if size is None or size < 0:
            chunk = self._data[self._offset :]
            self._offset = len(self._data)
            return chunk
        chunk = self._data[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk


class FakeProcess:
    def __init__(
        self,
        *,
        stderr: bytes = b"",
        wait_results: list[str | int] | None = None,
        signal_returncode: int | None = None,
        signal_error: BaseException | None = None,
        terminate_returncode: int | None = None,
        kill_returncode: int | None = None,
        initial_returncode: int | None = None,
    ) -> None:
        self.returncode = initial_returncode
        self.stdin = FakeStdin()
        self.stderr = FakeStderr(stderr)
        self._wait_results = deque(wait_results or [])
        self._signal_returncode = signal_returncode
        self._signal_error = signal_error
        self._terminate_returncode = terminate_returncode
        self._kill_returncode = kill_returncode
        self.signals: list[int] = []
        self.terminate_calls = 0
        self.kill_calls = 0

    async def wait(self) -> int:
        if not self._wait_results:
            raise AssertionError("unexpected process.wait() call")
        result = self._wait_results.popleft()
        if result == "timeout":
            raise TimeoutError
        if result == "current":
            if self.returncode is None:
                raise AssertionError("process has no returncode yet")
            return self.returncode
        assert isinstance(result, int)
        self.returncode = result
        return result

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        if self._signal_error is not None:
            if self._signal_returncode is not None:
                self.returncode = self._signal_returncode
            raise self._signal_error
        if self._signal_returncode is not None:
            self.returncode = self._signal_returncode

    def terminate(self) -> None:
        self.terminate_calls += 1
        if self._terminate_returncode is not None:
            self.returncode = self._terminate_returncode

    def kill(self) -> None:
        self.kill_calls += 1
        if self._kill_returncode is not None:
            self.returncode = self._kill_returncode


class RecorderTestBase(unittest.IsolatedAsyncioTestCase):
    platform = "linux"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.enterContext(patch.object(tempfile, "tempdir", self._tmp.name))
        self.enterContext(patch.object(sys, "platform", self.platform))
        self.enterContext(patch.dict(os.environ, ITE_VOICE_RECORDER_CMD=""))
        self.recorder = VoiceRecorder()
        self.addAsyncCleanup(self.recorder.cancel)

    def leftover_voice_files(self) -> list[Path]:
        return sorted(self.tmp_path.glob("ite-voice-*"))

    async def start_with(
        self,
        process: FakeProcess,
        *,
        which: dict[str, str | None] | None = None,
        recorder: VoiceRecorder | None = None,
    ) -> Path:
        which_map = (
            which
            if which is not None
            else {"arecord": "/usr/bin/arecord", "swift": "/usr/bin/swift"}
        )

        def fake_which(name: str, *args: object, **kwargs: object) -> str | None:
            return which_map.get(name)

        with (
            patch("ite.voice.recorder.shutil.which", side_effect=fake_which) as which_mock,
            patch(
                "ite.voice.recorder.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=process),
            ) as spawn_mock,
            patch("ite.voice.recorder.asyncio.sleep", new=AsyncMock()),
        ):
            self.which = which_mock
            self.spawn = spawn_mock
            return await (recorder or self.recorder).start()


class LinuxArecordRecorderTests(RecorderTestBase):
    platform = "linux"
    banner = b"Recording WAVE '/tmp/voice.wav' : Signed 16 bit Little Endian, Rate 16000 Hz, Mono\n"
    interrupted = b"Aborted by signal Interrupt...\n"

    async def test_intentional_sigint_exit_one_with_tone_wav_is_accepted(self) -> None:
        process = FakeProcess(
            stderr=self.banner + self.interrupted,
            wait_results=["timeout", "current"],
            signal_returncode=1,
        )
        with patch.dict(os.environ, {"LC_ALL": "fr_FR.UTF-8"}):
            output = await self.start_with(process)
            self.assertEqual(
                self.spawn.call_args.kwargs["env"]["LC_ALL"],
                "C",
            )
            self.assertEqual(os.environ["LC_ALL"], "fr_FR.UTF-8")
            write_tone_wav(output)
            result = await self.recorder.stop()

        self.assertEqual(result, output)
        self.assertTrue(output.exists())
        self.assertTrue(process.stdin.closed)
        self.assertEqual(process.signals, [signal.SIGINT])
        self.assertEqual(process.terminate_calls, 0)
        self.assertEqual(process.kill_calls, 0)
        output.unlink()
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_normal_exit_zero_returns_valid_wav_without_signals(self) -> None:
        process = FakeProcess(wait_results=[0])
        output = await self.start_with(process)
        write_tone_wav(output)

        result = await self.recorder.stop()

        self.assertEqual(result, output)
        self.assertTrue(output.exists())
        self.assertTrue(process.stdin.closed)
        self.assertEqual(process.signals, [])
        output.unlink()

    async def test_expected_sigint_termination_returns_valid_wav(self) -> None:
        process = FakeProcess(
            wait_results=["timeout", "current"],
            signal_returncode=-signal.SIGINT,
        )
        output = await self.start_with(process)
        write_tone_wav(output)

        result = await self.recorder.stop()

        self.assertEqual(result, output)
        self.assertTrue(output.exists())
        self.assertEqual(process.signals, [signal.SIGINT])
        output.unlink()

    async def test_exit_one_with_unexpected_diagnostic_is_rejected(self) -> None:
        process = FakeProcess(
            stderr=self.banner
            + b"arecord: main:832: audio open error: No such file or directory\n",
            wait_results=["timeout", "current"],
            signal_returncode=1,
        )
        output = await self.start_with(process)
        write_tone_wav(output)

        with self.assertRaises(VoiceRecorderError) as ctx:
            await self.recorder.stop()

        self.assertEqual(
            ctx.exception.notice,
            "Voice recording failed. Check your input device.",
        )
        self.assertIn("audio open error", str(ctx.exception))
        self.assertFalse(output.exists())
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_exit_one_before_signal_is_rejected_even_with_matching_diagnostic(
        self,
    ) -> None:
        process = FakeProcess(
            stderr=self.banner + self.interrupted,
            wait_results=[1],
        )
        output = await self.start_with(process)
        write_tone_wav(output)

        with self.assertRaises(VoiceRecorderError) as ctx:
            await self.recorder.stop()

        self.assertEqual(
            ctx.exception.notice,
            "Voice recording failed. Check your input device.",
        )
        self.assertEqual(process.signals, [])
        self.assertFalse(output.exists())
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_signal_race_with_exit_one_does_not_mark_success(self) -> None:
        process = FakeProcess(
            stderr=self.banner + self.interrupted,
            wait_results=["timeout", "current"],
            signal_returncode=1,
            signal_error=ProcessLookupError(),
        )
        output = await self.start_with(process)
        write_tone_wav(output)

        with self.assertRaises(VoiceRecorderError) as ctx:
            await self.recorder.stop()

        self.assertEqual(
            ctx.exception.notice,
            "Voice recording failed. Check your input device.",
        )
        self.assertEqual(process.signals, [signal.SIGINT])
        self.assertFalse(output.exists())
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_signal_race_with_clean_exit_accepts_valid_wav(self) -> None:
        process = FakeProcess(
            wait_results=["timeout", "current"],
            signal_returncode=0,
            signal_error=ProcessLookupError(),
        )
        output = await self.start_with(process)
        write_tone_wav(output)

        result = await self.recorder.stop()

        self.assertEqual(result, output)
        self.assertTrue(output.exists())
        self.assertEqual(process.signals, [signal.SIGINT])
        output.unlink()

    async def test_interrupted_exit_one_rejects_bad_or_empty_wav(self) -> None:
        def empty(path: Path) -> None:
            path.touch()

        def header_only(path: Path) -> None:
            write_tone_wav(path)
            path.write_bytes(path.read_bytes()[:44])

        def truncated(path: Path) -> None:
            write_tone_wav(path)
            path.write_bytes(path.read_bytes()[:-100])

        def malformed(path: Path) -> None:
            path.write_bytes(b"not a wave file" * 8)

        def wrong_rate(path: Path) -> None:
            write_tone_wav(path, rate=48000)

        def stereo(path: Path) -> None:
            write_tone_wav(path, frames=800, channels=2)

        def wrong_width(path: Path) -> None:
            write_tone_wav(path, sampwidth=1)

        cases = {
            "empty": empty,
            "header_only": header_only,
            "truncated": truncated,
            "malformed": malformed,
            "wrong_rate": wrong_rate,
            "stereo": stereo,
            "wrong_width": wrong_width,
        }
        for name, make_bad_wav in cases.items():
            with self.subTest(case=name):
                process = FakeProcess(
                    stderr=self.banner + self.interrupted,
                    wait_results=["timeout", "current"],
                    signal_returncode=1,
                )
                output = await self.start_with(process)
                make_bad_wav(output)

                with self.assertRaises(VoiceRecorderError) as ctx:
                    await self.recorder.stop()

                self.assertEqual(ctx.exception.notice, "No audio was recorded.")
                self.assertFalse(output.exists())
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_stop_timeout_cleans_output_and_reaps_child(self) -> None:
        process = FakeProcess(
            stderr=self.banner + self.interrupted,
            wait_results=["timeout", "timeout", "timeout", "current"],
            kill_returncode=-signal.SIGKILL,
        )
        output = await self.start_with(process)
        write_tone_wav(output)

        with self.assertRaises(VoiceRecorderError) as ctx:
            await self.recorder.stop()

        self.assertEqual(ctx.exception.notice, "Voice recorder did not stop cleanly.")
        self.assertEqual(process.signals, [signal.SIGINT])
        self.assertEqual(process.terminate_calls, 1)
        self.assertEqual(process.kill_calls, 1)
        self.assertFalse(output.exists())
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_cancel_terminates_and_removes_output(self) -> None:
        process = FakeProcess(
            wait_results=[-signal.SIGTERM],
            terminate_returncode=-signal.SIGTERM,
        )
        output = await self.start_with(process)

        await self.recorder.cancel()

        self.assertEqual(process.terminate_calls, 1)
        self.assertEqual(process.signals, [])
        self.assertFalse(output.exists())
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_repeat_capture_after_rejected_stop_succeeds(self) -> None:
        first = FakeProcess(
            stderr=self.banner + self.interrupted,
            wait_results=["timeout", "current"],
            signal_returncode=1,
        )
        first_output = await self.start_with(first)
        write_tone_wav(first_output)
        first_output.write_bytes(first_output.read_bytes()[:44])
        with self.assertRaises(VoiceRecorderError):
            await self.recorder.stop()

        second = FakeProcess(
            stderr=self.banner + self.interrupted,
            wait_results=["timeout", "current"],
            signal_returncode=1,
        )
        second_output = await self.start_with(second)
        write_tone_wav(second_output)

        result = await self.recorder.stop()

        self.assertEqual(result, second_output)
        self.assertNotEqual(first_output, second_output)
        self.assertTrue(second_output.exists())
        second_output.unlink()
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_sigint_flag_does_not_persist_between_recordings(self) -> None:
        first = FakeProcess(
            stderr=self.banner + self.interrupted,
            wait_results=["timeout", "current"],
            signal_returncode=1,
        )
        first_output = await self.start_with(first)
        write_tone_wav(first_output)
        self.assertEqual(await self.recorder.stop(), first_output)
        first_output.unlink()
        self.assertEqual(first.signals, [signal.SIGINT])

        second = FakeProcess(wait_results=[-signal.SIGINT])
        with patch.dict(
            os.environ, ITE_VOICE_RECORDER_CMD='custom "{output}"'
        ):
            second_output = await self.start_with(second)
            write_tone_wav(second_output)
            with self.assertRaises(VoiceRecorderError) as ctx:
                await self.recorder.stop()

        self.assertEqual(
            ctx.exception.notice,
            "Voice recording failed. Check your input device.",
        )
        self.assertEqual(second.signals, [])
        self.assertFalse(second_output.exists())
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_missing_arecord_cleans_temp_output_and_keeps_notice(self) -> None:
        process = FakeProcess()

        with self.assertRaises(VoiceRecorderError) as ctx:
            await self.start_with(process, which={})

        self.assertIn("alsa-utils", ctx.exception.notice)
        self.spawn.assert_not_called()
        self.assertEqual(self.leftover_voice_files(), [])


class CustomRecorderCommandTests(RecorderTestBase):
    platform = "linux"

    async def test_custom_command_exit_one_fails_on_linux_and_darwin(self) -> None:
        for platform_name in ("linux", "darwin"):
            with (
                self.subTest(platform=platform_name),
                patch.object(sys, "platform", platform_name),
                patch.dict(
                    os.environ, ITE_VOICE_RECORDER_CMD='custom "{output}"'
                ),
            ):
                process = FakeProcess(wait_results=[1])
                output = await self.start_with(process)
                write_tone_wav(output)

                with self.assertRaises(VoiceRecorderError) as ctx:
                    await self.recorder.stop()

                self.assertEqual(
                    ctx.exception.notice,
                    "Voice recording failed. Check your input device.",
                )
                self.assertFalse(output.exists())
                self.assertEqual(process.signals, [])
                self.assertNotIn("env", self.spawn.call_args.kwargs)
                self.which.assert_not_called()

    async def test_custom_command_keeps_existing_non_alsa_success_contract(self) -> None:
        with patch.dict(
            os.environ, ITE_VOICE_RECORDER_CMD='custom "{output}"'
        ):
            process = FakeProcess(wait_results=[0])
            output = await self.start_with(process)
            write_tone_wav(output, rate=48000)

            result = await self.recorder.stop()

            self.assertEqual(result, output)
            self.assertTrue(output.exists())
            self.assertNotIn("env", self.spawn.call_args.kwargs)
            output.unlink()


class DarwinVoiceRecorderTests(RecorderTestBase):
    platform = "darwin"

    async def test_successful_start_stop_uses_swift_and_closes_stdin_without_signals(
        self,
    ) -> None:
        process = FakeProcess(wait_results=[0])
        output = await self.start_with(process)
        command = self.spawn.call_args.args
        script_path = Path(command[1])

        self.assertEqual(command[0], "/usr/bin/swift")
        self.assertEqual(command[2], str(output))
        self.assertTrue(script_path.exists())
        self.assertEqual(
            script_path.read_text(encoding="utf-8"), SWIFT_RECORDER_SOURCE
        )
        self.assertNotIn("env", self.spawn.call_args.kwargs)
        self.which.assert_called_once_with("swift")

        write_tone_wav(output)
        result = await self.recorder.stop()

        self.assertEqual(result, output)
        self.assertTrue(output.exists())
        self.assertTrue(process.stdin.closed)
        self.assertEqual(process.signals, [])
        self.assertEqual(process.terminate_calls, 0)
        self.assertFalse(script_path.exists())
        output.unlink()
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_missing_swift_cleans_temp_output(self) -> None:
        process = FakeProcess()

        with self.assertRaises(VoiceRecorderError) as ctx:
            await self.start_with(process, which={})

        self.assertIn("Xcode command line tools", ctx.exception.notice)
        self.spawn.assert_not_called()
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_permission_denial_is_reported_and_cleans_script(self) -> None:
        process = FakeProcess(
            wait_results=[77], stderr=b"microphone permission denied\n"
        )
        output = await self.start_with(process)
        script_path = Path(self.spawn.call_args.args[1])
        write_tone_wav(output)

        with self.assertRaises(VoiceRecorderError) as ctx:
            await self.recorder.stop()

        self.assertEqual(
            ctx.exception.notice,
            "Voice recording failed. Check your input device.",
        )
        self.assertIn("permission denied", str(ctx.exception))
        self.assertFalse(output.exists())
        self.assertFalse(script_path.exists())
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_cancel_terminates_and_cleans_script_and_output(self) -> None:
        process = FakeProcess(
            wait_results=[-signal.SIGTERM],
            terminate_returncode=-signal.SIGTERM,
        )
        output = await self.start_with(process)
        script_path = Path(self.spawn.call_args.args[1])

        await self.recorder.cancel()

        self.assertEqual(process.terminate_calls, 1)
        self.assertEqual(process.signals, [])
        self.assertFalse(output.exists())
        self.assertFalse(script_path.exists())
        self.assertEqual(self.leftover_voice_files(), [])

    async def test_second_recording_succeeds_on_same_recorder(self) -> None:
        outputs: list[Path] = []
        for _ in range(2):
            process = FakeProcess(wait_results=[0])
            output = await self.start_with(process)
            script_path = Path(self.spawn.call_args.args[1])
            outputs.append(output)
            write_tone_wav(output)

            self.assertEqual(await self.recorder.stop(), output)

            self.assertTrue(output.exists())
            self.assertFalse(script_path.exists())
            output.unlink()

        self.assertEqual(len(set(outputs)), 2)
        self.assertEqual(self.leftover_voice_files(), [])
