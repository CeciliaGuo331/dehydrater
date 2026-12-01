from pydantic import Field

from dehydrater.domain.base import DomainModel, Seconds


class Moment(DomainModel):
    """课程中的一个时间点：第几个录音（从 1 开始）与该录音内的秒数。"""

    recording: int = Field(default=1, ge=1)
    at: Seconds

    def _key(self) -> tuple[int, Seconds]:
        return (self.recording, self.at)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Moment):
            return NotImplemented
        return self._key() < other._key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Moment):
            return NotImplemented
        return self._key() <= other._key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Moment):
            return NotImplemented
        return self._key() > other._key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Moment):
            return NotImplemented
        return self._key() >= other._key()


def format_timecode(at: Seconds) -> str:
    """把秒数格式化为 mm:ss，超过一小时为 h:mm:ss。"""
    total = int(at)
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def format_moment(moment: Moment, *, multi: bool = False) -> str:
    """单个录音显示 mm:ss（超过一小时为 h:mm:ss）；多个录音时带编号，如 2 - 11:23。"""
    clock = format_timecode(moment.at)
    return f"{moment.recording} - {clock}" if multi else clock
