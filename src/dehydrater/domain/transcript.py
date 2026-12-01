from dehydrater.domain.base import DomainModel
from dehydrater.domain.timecode import Moment


class TranscriptSegment(DomainModel):
    start: Moment
    end: Moment
    text: str


class Transcript(DomainModel):
    segments: list[TranscriptSegment]
