"""Scheduling shared by local SQLite and the review service."""

from dataclasses import asdict, dataclass

from learning_assistant.domain.models import ReviewRating


@dataclass(frozen=True, slots=True)
class ReviewSchedule:
    due_at: int
    interval_days: int
    streak: int
    lapses: int
    last_reviewed_at: int | None

    @classmethod
    def from_item(cls, item):
        return cls(item.due_at, item.interval_days, item.streak, item.lapses, item.last_reviewed_at)

    def to_dict(self):
        return asdict(self)


def advance_review(current: ReviewSchedule, rating: ReviewRating, timestamp: int) -> ReviewSchedule:
    streak, lapses = current.streak, current.lapses
    if rating == ReviewRating.AGAIN:
        return ReviewSchedule(timestamp + 600, 0, 0, lapses + 1, timestamp)
    if rating == ReviewRating.HARD:
        days = max(1, round(current.interval_days * 1.5))
    else:
        streak += 1
        intervals = (3, 7, 14, 30, 60, 120)
        days = intervals[min(streak - 1, len(intervals) - 1)]
    return ReviewSchedule(timestamp + days * 86400, days, streak, lapses, timestamp)
