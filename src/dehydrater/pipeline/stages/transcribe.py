"""语音识别。超过服务单次上限的长录音在静音处切段，各段并发识别后按偏移拼接。

切段只是提交方式，不改变结果的含义，因此切段参数不进入阶段的缓存键：
已经整段识别成功的旧工作区不会因为升级而重新识别。
"""

import asyncio
import logging

from dehydrater.domain.lecture import AudioFile
from dehydrater.domain.splitting import plan_cuts
from dehydrater.domain.timecode import format_timecode
from dehydrater.domain.transcript import Transcript, TranscriptSegment
from dehydrater.pipeline.artifacts import AUDIO, RAW_TRANSCRIPT
from dehydrater.pipeline.memo import JsonMemo
from dehydrater.pipeline.stage import Stage, StageContext
from dehydrater.ports import (
    AudioPiece,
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
        audio = ctx.read(AUDIO)
        path = ctx.workspace.resolve(audio.path)
        limit = self._transcriber.max_duration()
        if limit is None or audio.duration <= limit:
            transcript = await self._transcriber.transcribe(path, TranscriptionHints())
        else:
            transcript = await self._transcribe_in_pieces(ctx, audio, limit)
        ctx.record_audio(audio.duration)
        ctx.write(RAW_TRANSCRIPT, transcript)

    async def _transcribe_in_pieces(
        self, ctx: StageContext, audio: AudioFile, limit: float
    ) -> Transcript:
        path = ctx.workspace.resolve(audio.path)
        energy = await asyncio.to_thread(self._splitter.energy_profile, path, _FRAME_SECONDS)
        cuts = plan_cuts(energy, _FRAME_SECONDS, limit)
        logger.info(
            "录音 %.0f 秒超过单次上限 %.0f 秒，切成 %d 段，切点 %s",
            audio.duration,
            limit,
            len(cuts) + 1,
            ", ".join(format_timecode(cut) for cut in cuts),
        )
        pieces = await asyncio.to_thread(self._splitter.cut, path, cuts, ctx.files_dir / "pieces")
        memo = JsonMemo(ctx.files_dir / "transcripts")
        slots = asyncio.Semaphore(_MAX_CONCURRENCY)
        done = 0
        ctx.report_progress(0, len(pieces))

        async def transcribe(piece: AudioPiece) -> Transcript:
            nonlocal done

            async def compute() -> tuple[Transcript, TokenUsage]:
                async with slots:
                    return await self._transcriber.transcribe(
                        piece.path, TranscriptionHints()
                    ), _NO_USAGE

            # 以原音频和切点定位一段，而不是以切出的文件：重新编码的字节未必逐位相同
            transcript, _ = await memo.get_or_compute(
                {
                    "fingerprint": dict(self._transcriber.fingerprint()),
                    "audio": audio.sha256,
                    "start": piece.offset,
                    "duration": piece.duration,
                },
                Transcript,
                compute,
            )
            done += 1
            ctx.report_progress(done, len(pieces))
            return transcript

        # 等所有段都结束再报错：成功的段都已缓存，重新运行只重识别失败的段
        results = await asyncio.gather(*map(transcribe, pieces), return_exceptions=True)
        failed = [
            (number, piece, result)
            for number, (piece, result) in enumerate(zip(pieces, results, strict=True), start=1)
            if isinstance(result, BaseException)
        ]
        if failed:
            number, piece, error = failed[0]
            end = format_timecode(piece.offset + piece.duration)
            raise PieceTranscriptionError(
                f"录音共 {len(pieces)} 段，{len(failed)} 段识别失败；"
                f"第 {number} 段（{format_timecode(piece.offset)}–{end}）：{error}。"
                f"已完成的 {len(pieces) - len(failed)} 段已保存，重新运行只会重识别失败的段"
            ) from error
        return Transcript(
            segments=[
                TranscriptSegment(
                    start=segment.start + piece.offset,
                    end=segment.end + piece.offset,
                    text=segment.text,
                )
                for piece, result in zip(pieces, results, strict=True)
                if isinstance(result, Transcript)
                for segment in result.segments
            ]
        )
