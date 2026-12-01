from __future__ import annotations

import asyncio
import io
import struct
import threading
import time
from unittest.mock import MagicMock, patch
import wave

import pytest

try:
    import miniaudio  # noqa: F401
except (OSError, ImportError):
    pytest.skip("miniaudio library not available", allow_module_level=True)

from vibe.cli.audio_recorder.audio_recorder import AudioRecorder
from vibe.cli.audio_recorder.audio_recorder_port import (
    AlreadyRecordingError,
    AudioBackendUnavailableError,
    AudioRecording,
    NoAudioInputDeviceError,
    RecordingMode,
)


@pytest.fixture(autouse=True)
def available_input_device(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_devices = MagicMock()
    mock_devices.return_value.get_captures.return_value = [{"name": "test mic"}]
    monkeypatch.setattr(
        "vibe.cli.audio_recorder.audio_recorder.ma.Devices", mock_devices
    )


def _make_pcm_frames(value: int, n_samples: int = 1024) -> bytes:
    """Create raw PCM int16 bytes with all samples set to `value`."""
    return struct.pack(f"<{n_samples}h", *([value] * n_samples))


def _get_generator(mock_device_cls: MagicMock):
    """Extract the generator passed to the mocked CaptureDevice.start()."""
    return mock_device_cls.return_value.start.call_args[0][0]


def _send_audio(mock_device_cls: MagicMock, pcm_data: bytes) -> None:
    """Send a block of PCM bytes to the capture generator."""
    gen = _get_generator(mock_device_cls)
    gen.send(pcm_data)


class TestAudioRecorderInitialState:
    def test_not_recording(self) -> None:
        recorder = AudioRecorder()
        assert recorder.is_recording is False

    def test_peak_is_zero(self) -> None:
        recorder = AudioRecorder()
        assert recorder.peak == 0.0


class TestBufferMode:
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_start_sets_recording_state(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)
        assert recorder.is_recording is True
        mock_device_cls.return_value.start.assert_called_once()

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_start_when_already_recording_raises(
        self, mock_device_cls: MagicMock
    ) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)

        with pytest.raises(AlreadyRecordingError):
            recorder.start(RecordingMode.BUFFER)

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_stop_returns_valid_wav(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)

        _send_audio(mock_device_cls, _make_pcm_frames(5000))

        result = recorder.stop()

        assert recorder.is_recording is False
        assert len(result.data) > 0
        assert result.data[:4] == b"RIFF"

        with wave.open(io.BytesIO(result.data), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == 48_000
            assert wf.getnframes() == 1024

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_stop_returns_positive_duration(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)
        _send_audio(mock_device_cls, _make_pcm_frames(100))

        result = recorder.stop()
        assert result.duration > 0.0

    def test_stop_when_not_recording_returns_empty(self) -> None:
        recorder = AudioRecorder()
        result = recorder.stop()
        assert result.data == b""
        assert result.duration == 0.0

    @pytest.mark.asyncio
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    async def test_buffer_mode_audio_stream_yields_nothing(
        self, mock_device_cls: MagicMock
    ) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)

        _send_audio(mock_device_cls, _make_pcm_frames(5000))

        collected: list[bytes] = []
        async for chunk in recorder.audio_stream():
            collected.append(chunk)

        assert collected == []

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_can_record_multiple_times(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()

        recorder.start(RecordingMode.BUFFER)
        _send_audio(mock_device_cls, _make_pcm_frames(5000))
        result1 = recorder.stop()
        assert len(result1.data) > 0

        recorder.start(RecordingMode.BUFFER)
        _send_audio(mock_device_cls, _make_pcm_frames(3000))
        result2 = recorder.stop()
        assert len(result2.data) > 0

        assert result1.data[:4] == b"RIFF"
        assert result2.data[:4] == b"RIFF"


class TestStreamMode:
    @pytest.mark.asyncio
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    async def test_audio_stream_yields_chunks(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.STREAM)

        gen = _get_generator(mock_device_cls)
        chunk1 = _make_pcm_frames(1000, n_samples=512)
        chunk2 = _make_pcm_frames(2000, n_samples=512)

        collected: list[bytes] = []

        async def consume() -> None:
            async for chunk in recorder.audio_stream():
                collected.append(chunk)

        task = asyncio.create_task(consume())

        gen.send(chunk1)
        gen.send(chunk2)
        await asyncio.sleep(0.05)

        recorder.stop()
        await task

        assert len(collected) == 2
        assert collected[0] == chunk1
        assert collected[1] == chunk2

    @pytest.mark.asyncio
    async def test_audio_stream_without_start_returns_nothing(self) -> None:
        recorder = AudioRecorder()
        collected: list[bytes] = []
        async for chunk in recorder.audio_stream():
            collected.append(chunk)
        assert collected == []

    @pytest.mark.asyncio
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    async def test_stream_audio_does_not_leak_into_buffer_recording(
        self, mock_device_cls: MagicMock
    ) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.STREAM)

        gen = _get_generator(mock_device_cls)
        gen.send(_make_pcm_frames(1000))

        async def consume() -> None:
            async for _ in recorder.audio_stream():
                pass

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.05)

        recorder.stop()
        await task

        recorder.start(RecordingMode.BUFFER)
        result = recorder.stop()

        with wave.open(io.BytesIO(result.data), "rb") as wf:
            assert wf.getnframes() == 0

    @pytest.mark.asyncio
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    async def test_stop_from_event_loop_does_not_block(
        self, mock_device_cls: MagicMock
    ) -> None:
        """stop() called from the event loop thread must not block waiting for drain."""
        recorder = AudioRecorder()
        recorder.start(RecordingMode.STREAM)

        gen = _get_generator(mock_device_cls)
        gen.send(_make_pcm_frames(1000))

        collected: list[bytes] = []

        async def consume() -> None:
            async for chunk in recorder.audio_stream():
                collected.append(chunk)

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.05)

        assert recorder._audio_queue_drained is not None
        with patch.object(recorder._audio_queue_drained, "wait") as drain_wait:
            result = recorder.stop()

        await task

        drain_wait.assert_not_called()
        assert result.data == b""
        assert result.duration > 0.0
        assert len(collected) == 1

    @pytest.mark.asyncio
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    async def test_stop_returns_empty_data_in_stream_mode(
        self, mock_device_cls: MagicMock
    ) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.STREAM)

        async def consume() -> None:
            async for _ in recorder.audio_stream():
                pass

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.01)

        result = recorder.stop()
        await task

        assert result.data == b""
        assert result.duration > 0.0

    @pytest.mark.asyncio
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    async def test_stop_without_drain_returns_promptly(
        self, mock_device_cls: MagicMock
    ) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.STREAM)

        gen = _get_generator(mock_device_cls)
        gen.send(_make_pcm_frames(1000))

        assert recorder._audio_queue_drained is not None
        with patch.object(recorder._audio_queue_drained, "wait") as drain_wait:
            result = recorder.stop(wait_for_queue_drained=False)

        drain_wait.assert_not_called()
        assert result.data == b""
        assert result.duration > 0.0
        assert recorder.is_recording is False


class TestCancel:
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_cancel_discards_audio(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)

        _send_audio(mock_device_cls, _make_pcm_frames(5000))

        recorder.cancel()
        assert recorder.is_recording is False
        mock_device_cls.return_value.close.assert_called_once()

    def test_cancel_when_not_recording_is_noop(self) -> None:
        recorder = AudioRecorder()
        recorder.cancel()
        assert recorder.is_recording is False


class TestMaxDuration:
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_auto_stops_after_max_duration(self, mock_device_cls: MagicMock) -> None:
        expired = threading.Event()
        recorder = AudioRecorder()
        recorder.start(
            RecordingMode.BUFFER, max_duration=0.1, on_expire=lambda _: expired.set()
        )

        _send_audio(mock_device_cls, _make_pcm_frames(5000))

        assert expired.wait(timeout=5.0)
        assert recorder.is_recording is False

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_on_expire_receives_audio(self, mock_device_cls: MagicMock) -> None:
        """on_expire callback receives the WAV data when the timer fires."""
        received: list[AudioRecording] = []
        recorder = AudioRecorder()
        recorder.start(
            RecordingMode.BUFFER, max_duration=0.1, on_expire=received.append
        )

        _send_audio(mock_device_cls, _make_pcm_frames(5000))

        time.sleep(0.3)
        assert recorder.is_recording is False
        assert len(received) == 1
        assert received[0].data[:4] == b"RIFF"

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_manual_stop_prevents_on_expire(self, mock_device_cls: MagicMock) -> None:
        expired: list[AudioRecording] = []
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER, max_duration=0.2, on_expire=expired.append)

        _send_audio(mock_device_cls, _make_pcm_frames(5000))

        result = recorder.stop()
        assert recorder.is_recording is False
        assert result.data[:4] == b"RIFF"

        time.sleep(0.35)
        assert expired == []
        assert recorder.is_recording is False


class TestPeak:
    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_peak_updates_from_callback(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)

        _send_audio(mock_device_cls, _make_pcm_frames(16_384))

        assert recorder.peak == pytest.approx(16_384 / 32_768, abs=0.01)

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_peak_clamps_to_one(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)

        _send_audio(mock_device_cls, _make_pcm_frames(32_767))

        assert recorder.peak <= 1.0

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_silent_audio_has_zero_peak(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)

        _send_audio(mock_device_cls, _make_pcm_frames(0))

        assert recorder.peak == 0.0


class TestHasSignal:
    def test_has_signal_false_before_recording(self) -> None:
        recorder = AudioRecorder()
        assert recorder.has_signal is False

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_has_signal_true_after_loud_block(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)

        _send_audio(mock_device_cls, _make_pcm_frames(16_384))

        assert recorder.has_signal is True

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_has_signal_false_for_pure_silence(
        self, mock_device_cls: MagicMock
    ) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)

        _send_audio(mock_device_cls, _make_pcm_frames(0))

        assert recorder.has_signal is False

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_has_signal_resets_on_restart(self, mock_device_cls: MagicMock) -> None:
        recorder = AudioRecorder()
        recorder.start(RecordingMode.BUFFER)
        _send_audio(mock_device_cls, _make_pcm_frames(16_384))
        recorder.stop()

        recorder.start(RecordingMode.BUFFER)
        assert recorder.has_signal is False


class TestGuardAudioInput:
    def test_guard_succeeds_when_devices_available(self) -> None:
        recorder = AudioRecorder()
        recorder._guard_audio_input()  # should not raise

    def test_guard_raises_when_no_input_device(self) -> None:
        with patch(
            "vibe.cli.audio_recorder.audio_recorder.ma.Devices"
        ) as mock_devices_cls:
            mock_devices_cls.return_value.get_captures.return_value = []
            recorder = AudioRecorder()
            with pytest.raises(NoAudioInputDeviceError):
                recorder._guard_audio_input()

    def test_guard_raises_when_devices_query_fails(self) -> None:
        with patch(
            "vibe.cli.audio_recorder.audio_recorder.ma.Devices"
        ) as mock_devices_cls:
            mock_devices_cls.return_value.get_captures.side_effect = Exception(
                "backend error"
            )
            recorder = AudioRecorder()
            with pytest.raises(NoAudioInputDeviceError):
                recorder._guard_audio_input()

    def test_start_raises_when_no_miniaudio(self) -> None:
        with patch("vibe.cli.audio_recorder.audio_recorder.ma", None):
            recorder = AudioRecorder()
            with pytest.raises(AudioBackendUnavailableError):
                recorder.start(RecordingMode.BUFFER)

    def test_start_surfaces_import_error_reason(self) -> None:
        import_error = OSError("cannot load miniaudio C extension")
        with (
            patch("vibe.cli.audio_recorder.audio_recorder.ma", None),
            patch(
                "vibe.cli.audio_recorder.audio_recorder._MA_IMPORT_ERROR", import_error
            ),
        ):
            recorder = AudioRecorder()
            with pytest.raises(AudioBackendUnavailableError) as exc_info:
                recorder.start(RecordingMode.BUFFER)
            assert "cannot load miniaudio C extension" in str(exc_info.value)
            assert exc_info.value.__cause__ is import_error

    def test_start_surfaces_missing_module_error(self) -> None:
        import_error = ModuleNotFoundError("No module named 'miniaudio'")
        with (
            patch("vibe.cli.audio_recorder.audio_recorder.ma", None),
            patch(
                "vibe.cli.audio_recorder.audio_recorder._MA_IMPORT_ERROR", import_error
            ),
        ):
            recorder = AudioRecorder()
            with pytest.raises(AudioBackendUnavailableError) as exc_info:
                recorder.start(RecordingMode.BUFFER)
            assert "No module named 'miniaudio'" in str(exc_info.value)

    @patch("vibe.cli.audio_recorder.audio_recorder.ma.CaptureDevice")
    def test_start_raises_when_no_device(self, mock_device_cls: MagicMock) -> None:
        with patch(
            "vibe.cli.audio_recorder.audio_recorder.ma.Devices"
        ) as mock_devices_cls:
            mock_devices_cls.return_value.get_captures.return_value = []
            recorder = AudioRecorder()
            with pytest.raises(NoAudioInputDeviceError):
                recorder.start(RecordingMode.BUFFER)
            assert recorder.is_recording is False
            mock_device_cls.assert_not_called()
