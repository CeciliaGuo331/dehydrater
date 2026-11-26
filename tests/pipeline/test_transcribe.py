"""语音识别阶段：长录音切段后并发识别、按偏移拼接，失败只重识别失败的段。"""

import itertools
from collections.abc import Sequence
from pathlib import Path

import pytest

from dehydrater.domain.lecture import AudioFile
from dehydrater.domain.transcript import Transcript, TranscriptSegment
from dehydrater.pipeline.artifacts import AUDIO, RAW_TRANSCRIPT
from dehydrater.pipeline.runner import Runner
from dehydrater.pipeline.stages.transcribe import PieceTranscriptionError, TranscribeStage
from dehydrater.pipeline.workspace import ArtifactStore, Workspace
from dehydrater.ports import AudioPiece, Fingerprint, TranscriptionHints

_FRAME = 0.1


class _FakeSplitter:
    """整段有声，只在 quiet 列出的时间点附近安静；切出的"文件"只记录时间范围。"""

    def __init__(self, duration: float, quiet: Sequence[float]) -> None:
        self._duration = duration
        self._quiet = quiet
        self.cut_calls: list[list[float]] = []

    def energy_profile(self, audio: Path, frame_seconds: float) -> list[float]:
        frames = round(self._duration / frame_seconds)
        return [
            0.0 if any(abs(i * frame_seconds - q) < 2 for q in self._quiet) else 1.0
            for i in range(frames)
        ]

    def cut(self, audio: Path, cuts: Sequence[float], dest_dir: Path) -> list[AudioPiece]:
        self.cut_calls.append(list(cuts))
        bounds = [0.0, *cuts, self._duration]
        dest_dir.mkdir(parents=True, exist_ok=True)
        pieces: list[AudioPiece] = []
        for number, (start, end) in enumerate(itertools.pairwise(bounds), start=1):
            path = dest_dir / f"part{number}.mp3"
            path.write_text(f"{start}")
            pieces.append(AudioPiece(path=path, offset=start, duration=end - start))
        return pieces


class _FakeTranscriber:
    """每段返回一句"第 N 段"，时间相对于该段开头；fail 中的文件名会失败一次。"""

    def __init__(self, max_duration: float | None, fail: Sequence[str] = ()) -> None:
        self._max_duration = max_duration
        self._fail = set(fail)
        self.calls: list[str] = []

    def fingerprint(self) -> Fingerprint:
        return {"service": "fake"}

    async def verify(self) -> None:
        pass

    def max_duration(self) -> float | None:
        return self._max_duration

    async def transcribe(self, audio: Path, hints: TranscriptionHints) -> Transcript:
        self.calls.append(audio.name)
        if audio.name in self._fail:
            self._fail.discard(audio.name)
            raise ConnectionError("上传失败")
        return Transcript(segments=[TranscriptSegment(start=1.0, end=2.0, text=audio.name)])


@pytest.fixture
def workspace(tmp_path: Path) -> Workspace:
    return Workspace(tmp_path)


def _write_audio(workspace: Workspace, duration: float) -> None:
    workspace.audio_path.parent.mkdir(parents=True, exist_ok=True)
    workspace.audio_path.write_bytes(b"mp3")
    ArtifactStore(workspace).write(
        AUDIO, AudioFile(path=Path("cache/audio.mp3"), sha256="abc", duration=duration)
    )


async def _run(
    workspace: Workspace, transcriber: _FakeTranscriber, splitter: _FakeSplitter
) -> None:
    stage = TranscribeStage(transcriber, splitter)
    await Runner([stage], workspace, sources=[AUDIO]).run()


async def test_short_recording_is_submitted_whole(workspace: Workspace) -> None:
    _write_audio(workspace, 3000)
    transcriber, splitter = _FakeTranscriber(3600), _FakeSplitter(3000, [])

    await _run(workspace, transcriber, splitter)

    assert transcriber.calls == ["audio.mp3"]
    assert splitter.cut_calls == []


async def test_long_recording_is_cut_and_times_are_shifted(workspace: Workspace) -> None:
    _write_audio(workspace, 7000)
    transcriber, splitter = _FakeTranscriber(3600), _FakeSplitter(7000, [3490])

    await _run(workspace, transcriber, splitter)

    [cuts] = splitter.cut_calls
    assert cuts == [pytest.approx(3490, abs=0.6)]
    segments = ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments
    assert [s.text for s in segments] == ["part1.mp3", "part2.mp3"]
    assert [s.start for s in segments] == [1.0, cuts[0] + 1.0]


async def test_failed_piece_is_the_only_one_retried(workspace: Workspace) -> None:
    _write_audio(workspace, 10800)
    transcriber = _FakeTranscriber(3600, fail=["part2.mp3"])
    splitter = _FakeSplitter(10800, [])

    with pytest.raises(PieceTranscriptionError, match="第 2 段"):
        await _run(workspace, transcriber, splitter)
    assert sorted(transcriber.calls) == ["part1.mp3", "part2.mp3", "part3.mp3", "part4.mp3"]

    transcriber.calls.clear()
    await _run(workspace, transcriber, splitter)

    assert transcriber.calls == ["part2.mp3"]
    assert len(ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments) == 4


async def test_no_limit_means_no_cut(workspace: Workspace) -> None:
    _write_audio(workspace, 20000)
    transcriber, splitter = _FakeTranscriber(None), _FakeSplitter(20000, [])

    await _run(workspace, transcriber, splitter)

    assert transcriber.calls == ["audio.mp3"]
