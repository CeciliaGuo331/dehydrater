"""音频提取阶段：每个录音单独提取并缓存，增删或重排时复用已有提取结果。"""

from datetime import date
from pathlib import Path

from dehydrater.domain.lecture import Lecture, SourceFile
from dehydrater.pipeline.artifacts import AUDIO, LECTURE
from dehydrater.pipeline.runner import Runner
from dehydrater.pipeline.stages.extract_audio import ExtractAudioStage
from dehydrater.pipeline.workspace import ArtifactStore, Workspace
from dehydrater.ports import ExtractedAudio, Fingerprint, MediaInfo


class _FakeExtractor:
    def __init__(self, durations: dict[str, float]) -> None:
        self._durations = durations
        self.calls: list[str] = []

    def fingerprint(self) -> Fingerprint:
        return {"extractor": "fake"}

    def probe(self, recording: Path) -> MediaInfo:
        return MediaInfo(duration=self._durations[recording.name], recorded_at=None)

    def extract(self, recording: Path, dest: Path) -> ExtractedAudio:
        self.calls.append(recording.name)
        dest.write_bytes(recording.read_bytes())
        return ExtractedAudio(duration=self._durations[recording.name])


def _source(path: Path) -> SourceFile:
    stat = path.stat()
    return SourceFile(path=path, size=stat.st_size, mtime_ns=stat.st_mtime_ns)


async def test_extracts_each_recording_and_reuses_cache_on_add_or_reorder(tmp_path: Path) -> None:
    r1 = tmp_path / "上半节.mp4"
    r2 = tmp_path / "下半节.mp4"
    r1.write_bytes(b"audio-1")
    r2.write_bytes(b"audio-2")

    workspace = Workspace(tmp_path / "out")
    store = ArtifactStore(workspace)
    extractor = _FakeExtractor({"上半节.mp4": 3100.0, "下半节.mp4": 2900.0})
    stage = ExtractAudioStage(extractor)

    store.write(
        LECTURE,
        Lecture(title="OS", date=date(2026, 9, 30), recordings=[_source(r1)], slides=[]),
    )
    await Runner([stage], workspace, sources=[LECTURE]).run()
    assert extractor.calls == ["上半节.mp4"]
    audio = store.read(AUDIO)
    assert [(f.source, f.duration) for f in audio.files] == [("上半节.mp4", 3100.0)]

    # 追加第二个录音：第一个不重新提取
    extractor.calls.clear()
    store.write(
        LECTURE,
        Lecture(
            title="OS", date=date(2026, 9, 30), recordings=[_source(r1), _source(r2)], slides=[]
        ),
    )
    await Runner([stage], workspace, sources=[LECTURE]).run()
    assert extractor.calls == ["下半节.mp4"]
    audio = store.read(AUDIO)
    assert [(f.source, f.duration) for f in audio.files] == [
        ("上半节.mp4", 3100.0),
        ("下半节.mp4", 2900.0),
    ]

    # 对调顺序：两个都复用缓存，顺序与输入一致
    extractor.calls.clear()
    store.write(
        LECTURE,
        Lecture(
            title="OS", date=date(2026, 9, 30), recordings=[_source(r2), _source(r1)], slides=[]
        ),
    )
    await Runner([stage], workspace, sources=[LECTURE]).run()
    assert extractor.calls == []
    audio = store.read(AUDIO)
    assert [(f.source, f.duration) for f in audio.files] == [
        ("下半节.mp4", 2900.0),
        ("上半节.mp4", 3100.0),
    ]
