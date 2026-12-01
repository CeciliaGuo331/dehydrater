"""音频提取与语音识别阶段：多录音逐个提取和识别、各自缓存、超长切段、按顺序拼接。"""

import asyncio
import itertools
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path

import pytest

from dehydrater.domain.lecture import AudioFile, AudioSet, Lecture, SourceFile
from dehydrater.domain.timecode import Moment
from dehydrater.domain.transcript import Transcript, TranscriptSegment
from dehydrater.pipeline.artifacts import AUDIO, LECTURE, RAW_TRANSCRIPT
from dehydrater.pipeline.runner import Runner
from dehydrater.pipeline.stages.extract_audio import ExtractAudioStage
from dehydrater.pipeline.stages.transcribe import PieceTranscriptionError, TranscribeStage
from dehydrater.pipeline.workspace import ArtifactStore, Workspace
from dehydrater.ports import (
    AudioPiece,
    ExtractedAudio,
    Fingerprint,
    MediaInfo,
    TranscriptionHints,
)


class _FakeExtractor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def fingerprint(self) -> Fingerprint:
        return {"extractor": "fake"}

    def probe(self, recording: Path) -> MediaInfo:
        return MediaInfo(duration=60.0, recorded_at=None)

    def extract(self, recording: Path, dest: Path) -> ExtractedAudio:
        self.calls.append(recording.name)
        dest.write_bytes(recording.read_bytes())
        return ExtractedAudio(duration=60.0)


class _FakeSplitter:
    """整段有声，只在 quiet 列出的时间点附近安静；切出的"文件"只记录时间范围。"""

    def __init__(
        self, durations: Mapping[str, float], quiet: Mapping[str, Sequence[float]] | None = None
    ) -> None:
        self._durations = durations
        self._quiet = quiet or {}
        self.cut_calls: list[tuple[str, list[float]]] = []

    def energy_profile(self, audio: Path, frame_seconds: float) -> list[float]:
        duration = self._durations[audio.name]
        quiet = self._quiet.get(audio.name, ())
        frames = round(duration / frame_seconds)
        return [
            0.0 if any(abs(i * frame_seconds - q) < 2 for q in quiet) else 1.0
            for i in range(frames)
        ]

    def cut(self, audio: Path, cuts: Sequence[float], dest_dir: Path) -> list[AudioPiece]:
        self.cut_calls.append((audio.name, list(cuts)))
        duration = self._durations[audio.name]
        bounds = [0.0, *cuts, duration]
        dest_dir.mkdir(parents=True, exist_ok=True)
        pieces: list[AudioPiece] = []
        for number, (start, end) in enumerate(itertools.pairwise(bounds), start=1):
            path = dest_dir / f"part{number}.mp3"
            path.write_text(f"{audio.name}:{start}")
            pieces.append(AudioPiece(path=path, offset=start, duration=end - start))
        return pieces


class _FakeTranscriber:
    """每段返回一句文本，时间相对于该段开头；fail 中的文件名会失败一次。"""

    def __init__(
        self,
        max_duration: float | None,
        fail: Sequence[str] = (),
        delays: Mapping[str, float] | None = None,
    ) -> None:
        self._max_duration = max_duration
        self._fail = set(fail)
        self._delays = delays or {}
        self.calls: list[str] = []

    def fingerprint(self) -> Fingerprint:
        return {"service": "fake"}

    async def verify(self) -> None:
        pass

    def max_duration(self) -> float | None:
        return self._max_duration

    async def transcribe(self, audio: Path, hints: TranscriptionHints) -> Transcript:
        if delay := self._delays.get(audio.name):
            await asyncio.sleep(delay)
        self.calls.append(audio.name)
        if audio.name in self._fail:
            self._fail.discard(audio.name)
            raise ConnectionError("上传失败")
        return Transcript(
            segments=[TranscriptSegment(start=Moment(at=1.0), end=Moment(at=2.0), text=audio.name)]
        )


@pytest.fixture
def workspace(tmp_path: Path) -> Workspace:
    return Workspace(tmp_path)


def _write_audio(workspace: Workspace, *tracks: tuple[str, str, float]) -> None:
    """写入 AUDIO 产物：每项为 (文件名, sha256, 时长)。"""
    audio_dir = workspace.cache_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    files: list[AudioFile] = []
    for name, sha, duration in tracks:
        path = audio_dir / name
        path.write_bytes(name.encode())
        files.append(
            AudioFile(
                source=name,
                path=workspace.portable_path(path),
                sha256=sha,
                duration=duration,
            )
        )
    ArtifactStore(workspace).write(AUDIO, AudioSet(files=files))


async def _run(
    workspace: Workspace, transcriber: _FakeTranscriber, splitter: _FakeSplitter
) -> None:
    stage = TranscribeStage(transcriber, splitter)
    await Runner([stage], workspace, sources=[AUDIO]).run()


async def test_short_recording_is_submitted_whole(workspace: Workspace) -> None:
    _write_audio(workspace, ("audio.mp3", "abc", 3000))
    transcriber = _FakeTranscriber(3600)
    splitter = _FakeSplitter({"audio.mp3": 3000})

    await _run(workspace, transcriber, splitter)

    assert transcriber.calls == ["audio.mp3"]
    assert splitter.cut_calls == []
    assert ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments == [
        TranscriptSegment(
            start=Moment(recording=1, at=1.0), end=Moment(recording=1, at=2.0), text="audio.mp3"
        )
    ]


async def test_long_recording_is_cut_and_times_are_shifted(workspace: Workspace) -> None:
    _write_audio(workspace, ("audio.mp3", "abc", 7000))
    transcriber = _FakeTranscriber(3600)
    splitter = _FakeSplitter({"audio.mp3": 7000}, {"audio.mp3": [3490]})

    await _run(workspace, transcriber, splitter)

    [(_, cuts)] = splitter.cut_calls
    assert cuts == [pytest.approx(3490, abs=0.6)]
    segments = ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments
    assert [s.text for s in segments] == ["part1.mp3", "part2.mp3"]
    assert [s.start for s in segments] == [
        Moment(recording=1, at=1.0),
        Moment(recording=1, at=cuts[0] + 1.0),
    ]


async def test_failed_piece_is_the_only_one_retried(workspace: Workspace) -> None:
    _write_audio(workspace, ("audio.mp3", "abc", 10800))
    transcriber = _FakeTranscriber(3600, fail=["part2.mp3"])
    splitter = _FakeSplitter({"audio.mp3": 10800})

    with pytest.raises(PieceTranscriptionError, match="第 2 段"):
        await _run(workspace, transcriber, splitter)
    assert sorted(transcriber.calls) == ["part1.mp3", "part2.mp3", "part3.mp3", "part4.mp3"]

    transcriber.calls.clear()
    await _run(workspace, transcriber, splitter)

    assert transcriber.calls == ["part2.mp3"]
    assert len(ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments) == 4


async def test_no_limit_means_no_cut(workspace: Workspace) -> None:
    _write_audio(workspace, ("audio.mp3", "abc", 20000))
    transcriber = _FakeTranscriber(None)
    splitter = _FakeSplitter({"audio.mp3": 20000})

    await _run(workspace, transcriber, splitter)

    assert transcriber.calls == ["audio.mp3"]


async def test_multiple_recordings_preserve_user_order_and_cache_individually(
    workspace: Workspace,
) -> None:
    _write_audio(workspace, ("b.mp3", "sha-b", 1200), ("a.mp3", "sha-a", 1500))
    # 让第一个录音比第二个慢完成，验证拼接顺序绝不按完成先后
    transcriber = _FakeTranscriber(3600, delays={"b.mp3": 0.05})
    splitter = _FakeSplitter({"b.mp3": 1200, "a.mp3": 1500})

    await _run(workspace, transcriber, splitter)

    segments = ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments
    assert [(s.start.recording, s.start.at, s.text) for s in segments] == [
        (1, 1.0, "b.mp3"),
        (2, 1.0, "a.mp3"),
    ]

    # 调换顺序：两段都命中单文件缓存，不再调用转写服务，编号随新顺序更新
    transcriber.calls.clear()
    _write_audio(workspace, ("a.mp3", "sha-a", 1500), ("b.mp3", "sha-b", 1200))
    await _run(workspace, transcriber, splitter)

    assert transcriber.calls == []
    reordered = ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments
    assert [(s.start.recording, s.text) for s in reordered] == [(1, "a.mp3"), (2, "b.mp3")]

    # 追加第三个录音：只识别新增的 c.mp3
    _write_audio(
        workspace, ("a.mp3", "sha-a", 1500), ("b.mp3", "sha-b", 1200), ("c.mp3", "sha-c", 900)
    )
    await _run(workspace, transcriber, splitter)

    assert transcriber.calls == ["c.mp3"]
    added = ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments
    assert [(s.start.recording, s.text) for s in added] == [
        (1, "a.mp3"),
        (2, "b.mp3"),
        (3, "c.mp3"),
    ]


async def test_multiple_long_recordings_do_not_collide_on_piece_files(
    workspace: Workspace,
) -> None:
    _write_audio(
        workspace, ("part1.mp3", "sha111111111111", 7000), ("part2.mp3", "sha222222222222", 7000)
    )
    transcriber = _FakeTranscriber(3600)
    splitter = _FakeSplitter({"part1.mp3": 7000, "part2.mp3": 7000})

    await _run(workspace, transcriber, splitter)

    segments = ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments
    assert len(segments) == 4
    assert [s.start.recording for s in segments] == [1, 1, 2, 2]
    assert segments[0].start.at < segments[1].start.at
    assert segments[2].start.at < segments[3].start.at


async def test_extract_audio_caches_each_recording_independently(tmp_path: Path) -> None:
    r1 = tmp_path / "r1.mp4"
    r2 = tmp_path / "r2.mp4"
    r1.write_bytes(b"audio-1")
    r2.write_bytes(b"audio-2")
    workspace = Workspace(tmp_path / "out")
    store = ArtifactStore(workspace)
    extractor = _FakeExtractor()
    stage = ExtractAudioStage(extractor)

    def write_lecture(*paths: Path) -> None:
        store.write(
            LECTURE,
            Lecture(
                title="课",
                date=date(2026, 9, 30),
                recordings=[
                    SourceFile(path=p, size=p.stat().st_size, mtime_ns=p.stat().st_mtime_ns)
                    for p in paths
                ],
                slides=[],
            ),
        )

    write_lecture(r1)
    await Runner([stage], workspace, sources=[LECTURE]).run()
    assert extractor.calls == ["r1.mp4"]

    # 追加第二个录音：第一个直接沿用缓存，只提取 r2.mp4
    write_lecture(r1, r2)
    await Runner([stage], workspace, sources=[LECTURE]).run()
    assert extractor.calls == ["r1.mp4", "r2.mp4"]
    audio_set = store.read(AUDIO)
    assert [f.source for f in audio_set.files] == ["r1.mp4", "r2.mp4"]
