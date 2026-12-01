"""语音识别。每个录音文件单独识别并缓存，超长的录音在静音处切段，最后按录音顺序拼接。

切段只是提交方式，不改变结果的含义，因此切段参数不进入阶段的缓存键：
已经整段识别成功的旧工作区不会因为升级而重新识别。
"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from dehydrater.domain.lecture import AudioFile
from dehydrater.domain.splitting import plan_cuts
from dehydrater.domain.timecode import Moment, format_timecode
from dehydrater.domain.transcript import Transcript, TranscriptSegment
from dehydrater.pipeline.artifacts import AUDIO, RAW_TRANSCRIPT
from dehydrater.pipeline.memo import JsonMemo
from dehydrater.pipeline.stage import Stage, StageContext
from dehydrater.ports import (
    AudioSplitter,
    Fingerprint,
    TokenUsage,
    Transcriber,
    TranscriptionHints,
)

logger = logging.getLogger(__name__)

_FRAME_SECONDS = 0.1
_MAX_CONCURRENCY = 3
_NO_USAGE = TokenUsage(prompt_tokens=0, completion_tokens=0)


class PieceTranscriptionError(Exception):
    pass


def whole_transcript_material(fingerprint: Fingerprint, audio_sha256: str) -> dict[str, object]:
    """未切段的单个录音文件的缓存材料。"""
    return {"fingerprint": dict(fingerprint), "audio": audio_sha256}


@dataclass(frozen=True)
class _Task:
    recording: int
    """1-based 录音编号，严格按用户输入的顺序。"""
    track: AudioFile
    path: Path
    offset: float
    duration: float
    piece_number: int | None
    """若该录音经过切段，为 1-based 段号；整段提交时为 None。"""
    memo_material: dict[str, object]


class TranscribeStage(Stage):
    name = "transcribe"
    inputs = (AUDIO,)
    outputs = (RAW_TRANSCRIPT,)

    def __init__(self, transcriber: Transcriber, splitter: AudioSplitter) -> None:
        self._transcriber = transcriber
        self._splitter = splitter

    def fingerprint(self) -> Fingerprint:
        return self._transcriber.fingerprint()

    async def run(self, ctx: StageContext) -> None:
        audio_set = ctx.read(AUDIO)
        tasks = await self._plan_tasks(ctx, audio_set.files)
        transcripts = await self._run_tasks(ctx, tasks, multi_recording=len(audio_set.files) > 1)
        merged = Transcript(
            segments=[
                TranscriptSegment(
                    start=Moment(recording=task.recording, at=segment.start.at + task.offset),
                    end=Moment(recording=task.recording, at=segment.end.at + task.offset),
                    text=segment.text,
                )
                for task, transcript in zip(tasks, transcripts, strict=True)
                for segment in transcript.segments
            ]
        )
        ctx.record_audio(sum(track.duration for track in audio_set.files))
        ctx.write(RAW_TRANSCRIPT, merged)

    async def _plan_tasks(self, ctx: StageContext, files: list[AudioFile]) -> list[_Task]:
        limit = self._transcriber.max_duration()
        fingerprint = dict(self._transcriber.fingerprint())
        tasks: list[_Task] = []
        for recording, track in enumerate(files, start=1):
            path = ctx.workspace.resolve(track.path)
            if limit is None or track.duration <= limit:
                tasks.append(
                    _Task(
                        recording=recording,
                        track=track,
                        path=path,
                        offset=0.0,
                        duration=track.duration,
                        piece_number=None,
                        memo_material=whole_transcript_material(fingerprint, track.sha256),
                    )
                )
                continue
            energy = await asyncio.to_thread(self._splitter.energy_profile, path, _FRAME_SECONDS)
            cuts = plan_cuts(energy, _FRAME_SECONDS, limit)
            logger.info(
                "录音 %s（%.0f 秒）超过单次上限 %.0f 秒，切成 %d 段，切点 %s",
                track.source,
                track.duration,
                limit,
                len(cuts) + 1,
                ", ".join(format_timecode(cut) for cut in cuts),
            )
            pieces = await asyncio.to_thread(
                self._splitter.cut, path, cuts, ctx.files_dir / "pieces" / track.sha256[:12]
            )
            for piece_number, piece in enumerate(pieces, start=1):
                tasks.append(
                    _Task(
                        recording=recording,
                        track=track,
                        path=piece.path,
                        offset=piece.offset,
                        duration=piece.duration,
                        piece_number=piece_number,
                        # 以原音频和切点定位一段，而不是以切出的文件：重新编码的字节未必逐位相同
                        memo_material={
                            "fingerprint": fingerprint,
                            "audio": track.sha256,
                            "start": piece.offset,
                            "duration": piece.duration,
                        },
                    )
                )
        return tasks

    async def _run_tasks(
        self, ctx: StageContext, tasks: list[_Task], *, multi_recording: bool
    ) -> list[Transcript]:
        memo = JsonMemo(ctx.files_dir / "transcripts")
        slots = asyncio.Semaphore(_MAX_CONCURRENCY)
        done = 0
        if len(tasks) > 1:
            ctx.report_progress(0, len(tasks))

        async def run_one(task: _Task) -> Transcript:
            nonlocal done

            async def compute() -> tuple[Transcript, TokenUsage]:
                async with slots:
                    return await self._transcriber.transcribe(
                        task.path, TranscriptionHints()
                    ), _NO_USAGE

            transcript, _ = await memo.get_or_compute(task.memo_material, Transcript, compute)
            done += 1
            if len(tasks) > 1:
                ctx.report_progress(done, len(tasks))
            return transcript

        # 等所有段都结束再报错：成功的段都已缓存，重新运行只重识别失败的段
        results = await asyncio.gather(*map(run_one, tasks), return_exceptions=True)
        failed = [
            (task, result)
            for task, result in zip(tasks, results, strict=True)
            if isinstance(result, BaseException)
        ]
        if failed:
            task, error = failed[0]
            if len(tasks) == 1:
                raise error
            label = _describe_task(task, multi_recording=multi_recording)
            raise PieceTranscriptionError(
                f"录音共 {len(tasks)} 段，{len(failed)} 段识别失败；"
                f"{label}：{error}。"
                f"已完成的 {len(tasks) - len(failed)} 段已保存，重新运行只会重识别失败的段"
            ) from error
        return [result for result in results if isinstance(result, Transcript)]


def _describe_task(task: _Task, *, multi_recording: bool) -> str:
    span = f"{format_timecode(task.offset)}–{format_timecode(task.offset + task.duration)}"
    if multi_recording:
        prefix = f"录音 {task.recording}（{task.track.source}）"
        if task.piece_number is None:
            return prefix
        return f"{prefix}第 {task.piece_number} 段（{span}）"
    return f"第 {task.piece_number} 段（{span}）"
