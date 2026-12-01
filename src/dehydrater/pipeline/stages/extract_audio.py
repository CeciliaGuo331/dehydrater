import asyncio
import hashlib
import json
from pathlib import Path

from dehydrater.domain.lecture import AudioFile, AudioSet, SourceFile
from dehydrater.pipeline.artifacts import AUDIO, LECTURE
from dehydrater.pipeline.memo import JsonMemo
from dehydrater.pipeline.stage import Stage, StageContext
from dehydrater.pipeline.workspace import sha256_of
from dehydrater.ports import AudioExtractor, Fingerprint


def track_cache_material(
    fingerprint: Fingerprint, recording: Path, source: SourceFile
) -> dict[str, object]:
    """单个录音提取结果的缓存材料：同一文件增删重排时不会重复提取。"""
    return {
        "fingerprint": dict(fingerprint),
        "path": str(recording.resolve()),
        "size": source.size,
        "mtime_ns": source.mtime_ns,
    }


class ExtractAudioStage(Stage):
    name = "extract_audio"
    inputs = (LECTURE,)
    outputs = (AUDIO,)

    def __init__(self, extractor: AudioExtractor) -> None:
        self._extractor = extractor

    def fingerprint(self) -> Fingerprint:
        return self._extractor.fingerprint()

    async def run(self, ctx: StageContext) -> None:
        lecture = ctx.read(LECTURE)
        memo = JsonMemo(ctx.files_dir / "tracks")
        total = len(lecture.recordings)
        if total > 1:
            ctx.report_progress(0, total)
        files: list[AudioFile] = []
        for index, source in enumerate(lecture.recordings, start=1):
            files.append(await self._extract_one(ctx, memo, source))
            if total > 1:
                ctx.report_progress(index, total)
        ctx.write(AUDIO, AudioSet(files=files))

    async def _extract_one(
        self, ctx: StageContext, memo: JsonMemo, source: SourceFile
    ) -> AudioFile:
        recording = ctx.workspace.resolve(source.path)
        material = track_cache_material(self._extractor.fingerprint(), recording, source)
        if (cached := memo.get(material, AudioFile)) is not None:
            track, _ = cached
            if ctx.workspace.resolve(track.path).is_file():
                return track
        key = hashlib.sha256(
            json.dumps(material, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()[:16]
        dest = ctx.files_dir / f"{key}.mp3"
        dest.parent.mkdir(parents=True, exist_ok=True)
        extracted = await asyncio.to_thread(self._extractor.extract, recording, dest)
        track = AudioFile(
            source=source.path.name,
            path=ctx.workspace.portable_path(dest),
            sha256=sha256_of(dest),
            duration=extracted.duration,
        )
        memo.put(material, track)
        return track
