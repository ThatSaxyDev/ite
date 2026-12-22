# Dictate voice input on Linux and Windows

Use this handoff for Ctrl+S microphone capture in the Python iTE terminal. Work on one platform at a time. **Preserve the working macOS recorder.** The report did not establish whether the original user encountered a capture, shortcut or transcription failure.

| Platform | Evidence | Next action |
| --- | --- | --- |
| Linux | Reproduced a valid recording rejected on stop in Debian 12 ARM64 | Add failing ALSA tests, then fix only the built-in arecord stop path |
| Windows | Previously tried Apple Swift. Windows backend now exists in the working tree. Five simulated tests passed on macOS | Verify packaging and real device behavior before making further changes |
| macOS | User reports working capture. No live hardware check in this investigation | Protect existing behavior with tests. No implementation changes |

## Before editing

1. Read the workspace and [iTE instructions](../AGENTS.md). From the workspace root enter `ite/` first. Run all commands below there. Never run Git at the workspace root.
2. Inspect the current files and their diffs. At handoff, [recorder.py](../src/ite/voice/recorder.py) already contains local Windows and shared changes. [windows.py](../src/ite/voice/windows.py), [Windows tests](../tests/test_voice_windows.py) and this document may be untracked. A clean checkout of HEAD may omit them. If the checkout differs, reconcile it before editing. Do not overwrite or recreate missing work blindly.
3. Keep a private copy of every file you intend to edit outside the repository. Record absent files separately. Use this example for the current tree, extending the list if necessary. Keep the printed path for review and rollback.

```sh
git status --short
git diff -- src/ite/voice src/ite/ui/reup/_composer.py tests/test_voice* pyproject.toml uv.lock
git diff --cached --stat
baseline=$(mktemp -d)
printf 'Baseline directory %s\n' "$baseline"
for f in src/ite/voice/recorder.py src/ite/voice/windows.py tests/test_voice_recorder.py tests/test_voice_windows.py; do
  mkdir -p "$baseline/$(dirname "$f")"
  if test -f "$f"; then cp -p "$f" "$baseline/$f"; else echo "$f" >> "$baseline/absent"; fi
done
.venv/bin/python -m pytest -q tests/test_voice.py tests/test_voice_windows.py
```

Check every copy succeeded before editing. The last recorded baseline was 23 passing tests with an unawaited coroutine warning in the combined suite. Record current results independently. Never run a whole-file formatter on a shared dirty file.

## Scope boundaries

- Linux may change the built-in ALSA branch of `VoiceRecorder.stop`, associated signal bookkeeping and focused tests in `tests/test_voice_recorder.py`. Keep helpers in the same module so the isolated Docker test continues to work.
- Windows may change `windows.py`, Windows-only branches in `recorder.py` and `tests/test_voice_windows.py` for a demonstrated defect. Verify dependencies and packaging first. Isolate any necessary packaging correction in its own reviewable change.
- Preserve custom `ITE_VOICE_RECORDER_CMD` precedence on every OS, public start/stop/cancel contracts, WAV ownership and existing error notices. The composer already guards startup and distinguishes recorder notices from transcription failures. Leave UI, remote host, cloud, provider, authentication, build workflows and unrelated repositories untouched.
- No automatic installs into the user's environment, live microphone capture, external transcription, pushes, releases or deployments as part of the offline tests. Use a consented, non-sensitive phrase for a separately approved live test.

## Linux evidence

A virtual microphone supplied a 440 Hz tone. Both Linux command-line recorders produced valid mono 16 kHz, 16-bit WAV files. The original iTE recorder raised `VoiceRecorderError` at [VoiceRecorder.stop](../src/ite/voice/recorder.py) on the same input.

| Capture | Observed after SIGINT | Audio verification |
| --- | --- | --- |
| PulseAudio `parecord` | Exit 0 | 51,511 samples, peak 16,384, tone present |
| ALSA `arecord` | Exit 1, “Aborted by signal Interrupt...” | 81,349 samples, peak 16,384, tone present |
| iTE using `arecord` | Same interruption message, raised during stop | iTE deleted the file before validation |

Sample counts vary with startup latency. These measurements are from the direct controls. The test uses a PulseAudio monitor source, so it covers ALSA through the container's default audio configuration. Physical devices, desktop permissions, native PipeWire, Windows and provider transcription remain untested.

[VoiceRecorder.stop](../src/ite/voice/recorder.py) closes stdin, waits 1.5 seconds, then sends SIGINT to arecord. It accepts 0 or a signal termination reported as -2. Here arecord handled the signal itself and returned **positive 1**. The subsequent error check runs before the file size check.

## Linux implementation and tests

1. Reproduce below before editing. If the controls fail, diagnose the fixture first. If iTE passes already, inspect the current backend and exit code before changing anything.
2. Write a failing fake-process test for an intentional stop with a valid tone WAV, the normal arecord banner, the observed interruption diagnostic and exit 1. Force Linux and clear the custom override only within the test. Stub subprocess creation and executable discovery.
3. Use the existing built-in arecord marker. Replace persistent `_sent_sigint` state with a per-stop flag. Send SIGINT only to a running built-in arecord on intentional stop. Handle exit races and never mark a failed signal attempt successful. Keep the existing non-ALSA stdin close, wait and termination behavior intact.
4. Preserve success on normal exit and expected SIGINT termination. Accept **positive 1** only for this intentional ALSA interruption with matching diagnostic and a valid WAV. If matching English text, scope a stable message locale to the arecord child alone. Allow its normal banner, reject other failure diagnostics. Never accept every exit 1 or infer success from file size. Verify uncompressed 16 kHz mono 16-bit PCM, nonempty complete frames and actual readable data. Bound reads and reject truncated or malformed files.
5. Test genuine exit 1 with a partial or valid file, unexpected exit before signaling, signal race, missing tool, corrupt or empty WAV, timeout, cancel and repeat capture. On ALSA failure clean temporary output and reap the child with bounded waits. Successful stop returns the file for the caller to consume. Cancellation must never transcribe.
6. Run the offline tone test again. Require both controls and iTE to pass. Record the actual exit codes and tone checks. A successful container run covers the reproduced defect only.

## Windows verification and repair

The Windows branch lazily loads `WindowsMicrophone` through `asyncio.to_thread`. It uses sounddevice RawInputStream, mono int16 at the device rate, and a 24 MiB memory limit. The Python dependency must stay gated by `sys_platform == 'win32'`. Do not apply ALSA signal handling or a fixed 16 kHz validation rule here.

1. Read the existing five tests for repeated capture, cancel, permission failure, silence and override precedence. Add cases for missing PortAudio, device disconnect, overflow, the size limit and cancellation while opening or saving. Assert stream closure, buffer release, file cleanup and a successful retry. Check that backend exceptions do not leak private details to the UI.
2. On a Windows x64 runner with the project and pytest installed, run the following from PowerShell. These commands enumerate devices without opening a stream. A headless runner can verify imports and loading even if no microphone exists.

```powershell
python -m pytest -q tests/test_voice.py tests/test_voice_windows.py
python -c "import sounddevice as sd; print(sd.get_portaudio_version()); print(len(sd.query_devices()))"
```

3. Check the Windows wheel and the [PyInstaller build](../scripts/build_runtime.py) separately. Inspect the packaged executable for the Windows backend and PortAudio DLL. Use a local build or existing test artifact. Do not trigger the publishing workflow. A Python import alone cannot verify the packaged app.
4. With consent, test both installed and packaged builds on Windows with the default mic. Check two Ctrl+S recordings, prompt insertion, cancellation, muted input and denied desktop microphone access. Confirm the input is released and a retry works. Restore changed device settings. If only simulated tests are possible, explicitly record the hardware and packaging gaps.

## macOS regression gate for both changes

Compare the candidate to the saved working files. Preserve `SWIFT_RECORDER_SOURCE` byte for byte, Swift lookup and invocation, permission handling, AVFoundation settings, stdin EOF stop, script cleanup and cancellation. Keep Windows dependencies lazy. Do not change microphone permissions or install audio drivers.

Add hardware-free tests in `tests/test_voice_recorder.py` before implementation. Patch the platform to Darwin, stub Swift lookup and process creation, and use temporary files. Check successful start, normal stop by closing stdin without signals, missing Swift, permission denial, cancellation and a second recording. Assert no Windows audio import or Linux tool launch. Also test a custom command on each OS, including an exit 1 that must remain a failure. Run these tests before and after each patch. If a baseline case already fails, record it separately.

For release confidence, use an approved Mac smoke test with two short Ctrl+S captures, cancellation and prompt insertion. Without a live check, report the macOS result as simulated only. Stop and isolate any regression before shipping.

## Reproduce from a Mac

Run from the **ite** repository with Docker Desktop running. No host microphone, account, API key or Linux VM setup is needed. Build once if `ite-voice-check` is absent.

```sh
docker build -t ite-voice-check - <<'EOF'
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends pulseaudio pulseaudio-utils alsa-utils pipewire pipewire-bin wireplumber dbus-daemon && useradd -m tester
USER tester
ENV XDG_RUNTIME_DIR=/tmp/runtime-tester
EOF
```

The following test mounts only the recorder source read-only. It runs offline and removes the container after exit. The last assertion should fail before the fix and pass afterward. If either control fails, inspect the virtual source and allow more warm-up time before drawing conclusions about iTE.

```sh
docker run --rm -i --network none \
  -v "$PWD/src/ite/voice/recorder.py:/tmp/recorder.py:ro" \
  -w /tmp ite-voice-check bash -se <<'SH'
mkdir -m 700 "$XDG_RUNTIME_DIR"
pulseaudio --start --exit-idle-time=-1
pactl load-module module-null-sink sink_name=virtual
pactl set-default-source virtual.monitor
pactl load-module module-sine sink=virtual frequency=440
python - <<'PY'
import asyncio, signal, subprocess, time, wave, struct
from recorder import VoiceRecorder, VoiceRecorderError

async def test_app():
    recorder = VoiceRecorder()
    try:
        await recorder.start()
        await asyncio.sleep(4)
        verify(await recorder.stop())
    except VoiceRecorderError as exc:
        raise AssertionError(f"iTE rejected capture: {exc}") from exc
    finally:
        await recorder.cancel()

def verify(path):
    with wave.open(str(path), "rb") as f:
        assert (f.getframerate(), f.getnchannels(), f.getsampwidth()) == (16000, 1, 2)
        data = f.readframes(f.getnframes())
    samples = [v for v, in struct.iter_unpack("<h", data)]
    print(path, len(samples), "samples, peak", max(map(abs, samples)))
    assert len(samples) >= 16000 and max(map(abs, samples)) > 100
    assert any(425 <= sum(a <= 0 < b for a,b in zip(samples[i:i+16000], samples[i+1:i+16001])) <= 455
               for i in range(0, len(samples)-15999, 4000))

p = subprocess.Popen(["parecord", "--file-format=wav", "--format=s16le",
                      "--rate=16000", "--channels=1", "--latency-msec=50", "control.wav"])
time.sleep(5)
p.send_signal(signal.SIGINT)
print("parecord exit", p.wait(timeout=5))
verify("control.wav")
p = subprocess.Popen(["arecord", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav", "alsa.wav"])
time.sleep(5)
p.send_signal(signal.SIGINT)
print("arecord exit", p.wait(timeout=5))
verify("alsa.wav")
asyncio.run(test_app())
PY
SH
```

## Review, rollback and handoff

Run from the same shell after adding the recorder tests. Repeat the baseline suite separately if the new test file does not yet exist.

```sh
.venv/bin/python -m pytest -q tests/test_voice.py tests/test_voice_recorder.py tests/test_voice_windows.py
git diff --check
git status --short
diff -u "$baseline/src/ite/voice/recorder.py" src/ite/voice/recorder.py
```

A diff exit code of 1 means differences were found. Compare every touched file to its own saved copy, including untracked files. Review each new file in full. Verify no unrelated hunks, dependency churn or changes to protected paths. Run Windows and Linux checks independently and report which were simulated, run on target, failed or skipped.

If a check regresses, reverse only the hunks introduced in that step. Compare the baseline, your patch and the current file first. Preserve any concurrent edits. Remove a newly created file only if it was absent at baseline and still contains solely your changes. Never reset, clean, stash or restore the whole working tree. Rerun baseline tests and inspect status again.

Keep native PipeWire, PulseAudio fallback and CI expansion as separate follow-ups. The PulseAudio control proves the fixture works. It does not implement backend selection. For the original report, request only distro, iTE version, failure stage and sanitized notice. Do not collect recordings, keys or transcripts.
