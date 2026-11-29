"""Data coordinator for Kreta."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api.client import KretaApiClient
from .api.exceptions import CannotConnectError, InvalidAuthError, KretaApiError
from .api.models import (
    AnnouncedTest,
    Grade,
    HomeworkItem,
    MergedCalendarEvent,
    SchoolYearMilestone,
    StudentProfile,
)
from .const import (
    CONF_LOOKAHEAD_WEEKS,
    CONF_REFRESH_HOURS,
    CONF_USER_ID,
    DEFAULT_LOOKAHEAD_WEEKS,
    DEFAULT_REFRESH_HOURS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class KretaCoordinatorData:
    """Normalized coordinator payload."""

    profile: StudentProfile
    events: list[MergedCalendarEvent]
    lessons_count: int
    tests_count: int
    range_start: datetime
    range_end: datetime
    payload_json: str
    compact_payload_json: str
    grades: list[Grade]
    grades_json: str
    homework: list[HomeworkItem]
    homework_json: str
    school_year_calendar: list[SchoolYearMilestone]
    school_year_json: str
    last_success: datetime


def _start_of_current_week() -> date:
    """Return the Monday of the current week."""
    today = dt_util.now().date()
    return today - timedelta(days=today.weekday())


def _event_sort_key(event: MergedCalendarEvent) -> tuple[datetime, datetime, str]:
    """Sort merged events deterministically."""
    return (event.start, event.end, event.uid)


def merge_lessons_and_tests(
    lessons: list[MergedCalendarEvent],
    tests: list[AnnouncedTest],
) -> list[MergedCalendarEvent]:
    """Merge tests into lessons when a stable correlation exists."""
    merged: list[MergedCalendarEvent] = []
    used_test_indexes: set[int] = set()

    for lesson in lessons:
        matching_test: AnnouncedTest | None = None
        for index, announced_test in enumerate(tests):
            if index in used_test_indexes:
                continue
            if announced_test.test_date != lesson.start.date():
                continue
            if (
                announced_test.lesson_index is not None
                and lesson.lesson_index is not None
                and announced_test.lesson_index != lesson.lesson_index
            ):
                continue
            if (
                announced_test.subject_name
                and lesson.subject_name
                and announced_test.subject_name.casefold() != lesson.subject_name.casefold()
            ):
                continue
            matching_test = announced_test
            used_test_indexes.add(index)
            break

        if matching_test is None:
            merged.append(lesson)
            continue

        description_parts = [lesson.description]
        description_parts.append(
            "\n".join(
                part
                for part in (
                    "Bejelentett szamonkeres",
                    f"Tema: {matching_test.theme}" if matching_test.theme else None,
                    f"Mod: {matching_test.mode}" if matching_test.mode else None,
                    (
                        f"Rogzito tanar: {matching_test.teacher_name}"
                        if matching_test.teacher_name
                        else None
                    ),
                )
                if part
            )
        )
        merged.append(
            MergedCalendarEvent(
                uid=lesson.uid,
                start=lesson.start,
                end=lesson.end,
                summary=lesson.summary,
                description="\n\n".join(part for part in description_parts if part),
                location=lesson.location,
                lesson_index=lesson.lesson_index,
                subject_name=lesson.subject_name,
                exam=matching_test,
                source="lesson_with_exam",
                topic=lesson.topic,
                teacher_name=lesson.teacher_name,
                homework_uid=lesson.homework_uid,
            )
        )

    for index, announced_test in enumerate(tests):
        if index in used_test_indexes:
            continue
        start = dt_util.as_local(
            datetime.combine(
                announced_test.test_date,
                time(hour=0, minute=0, tzinfo=dt_util.DEFAULT_TIME_ZONE),
            )
        )
        end = start + timedelta(days=1)
        description = "\n".join(
            part
            for part in (
                "Onallo szamonkeres esemeny",
                f"Tema: {announced_test.theme}" if announced_test.theme else None,
                f"Mod: {announced_test.mode}" if announced_test.mode else None,
                (
                    f"Rogzito tanar: {announced_test.teacher_name}"
                    if announced_test.teacher_name
                    else None
                ),
            )
            if part
        )
        merged.append(
            MergedCalendarEvent(
                uid=f"exam-{announced_test.test_date.isoformat()}-{index}",
                start=start,
                end=end,
                summary=f"Szamonkeres - {announced_test.subject_name}",
                description=description,
                location=None,
                lesson_index=announced_test.lesson_index,
                subject_name=announced_test.subject_name,
                exam=announced_test,
                source="exam_only",
            )
        )

    merged.sort(key=_event_sort_key)
    return merged


def link_homework_to_lessons(
    homework: list[HomeworkItem],
    lessons: list[MergedCalendarEvent],
) -> list[HomeworkItem]:
    """Attach the lesson a homework item was assigned in.

    Kreta records the link on the lesson side (``HaziFeladatUid``), so a
    homework item is matched to the lesson whose ``homework_uid`` equals the
    homework's ``uid``. Only lessons inside the fetched window can match;
    homework assigned earlier keeps whatever ``lesson_date`` the API gave.
    """
    by_uid = {lesson.homework_uid: lesson for lesson in lessons if lesson.homework_uid}
    for item in homework:
        lesson = by_uid.get(item.uid) if item.uid else None
        if lesson is None:
            continue
        item.lesson_index = lesson.lesson_index
        if item.lesson_date is None:
            item.lesson_date = lesson.start.date()
    return homework


class KretaDataUpdateCoordinator(DataUpdateCoordinator[KretaCoordinatorData]):
    """Coordinator for Kreta data."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: KretaApiClient,
    ) -> None:
        """Initialize the coordinator."""
        self.client = client
        self.config_entry = config_entry
        self.last_error_message: str | None = None
        self.last_error_time: datetime | None = None
        refresh_hours = config_entry.options.get(
            CONF_REFRESH_HOURS,
            config_entry.data.get(CONF_REFRESH_HOURS, DEFAULT_REFRESH_HOURS),
        )
        super().__init__(
            hass,
            logger=_LOGGER,
            name=f"{DOMAIN}_{config_entry.entry_id}",
            update_interval=timedelta(hours=refresh_hours),
            config_entry=config_entry,
        )

    async def _async_update_data(self) -> KretaCoordinatorData:
        """Fetch and normalize Kreta data."""
        lookahead_weeks = self.config_entry.options.get(
            CONF_LOOKAHEAD_WEEKS,
            self.config_entry.data.get(CONF_LOOKAHEAD_WEEKS, DEFAULT_LOOKAHEAD_WEEKS),
        )

        week_start = _start_of_current_week()
        week_end = week_start + timedelta(weeks=lookahead_weeks) - timedelta(days=1)
        range_start = dt_util.as_local(
            datetime.combine(week_start, time.min, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        )
        range_end = dt_util.as_local(
            datetime.combine(week_end, time.max, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        )

        _LOGGER.info(
            "Fetching Kreta data for %s (%s → %s, %d-week lookahead)",
            self.config_entry.data[CONF_USER_ID],
            week_start,
            week_end,
            lookahead_weeks,
        )

        grades_start = week_start - timedelta(weeks=lookahead_weeks)

        try:
            profile = await self.client.async_get_student_profile()
            lessons = await self.client.async_get_lessons(week_start, week_end)
            tests = await self.client.async_get_announced_tests(week_start, week_end)
            homework = await self.client.async_get_homework(week_start, week_end)
            grades = await self.client.async_get_grades(grades_start, week_end)
            school_year_calendar = await self.client.async_get_school_year_calendar()
        except InvalidAuthError as err:
            self.last_error_message = str(err)
            self.last_error_time = dt_util.utcnow()
            raise ConfigEntryAuthFailed("Kreta authentication failed") from err
        except CannotConnectError as err:
            self.last_error_message = str(err)
            self.last_error_time = dt_util.utcnow()
            raise UpdateFailed(str(err)) from err
        except KretaApiError as err:
            self.last_error_message = str(err)
            self.last_error_time = dt_util.utcnow()
            raise UpdateFailed(str(err)) from err

        merged_events = merge_lessons_and_tests(lessons, tests)
        link_homework_to_lessons(homework, lessons)

        _LOGGER.info(
            "Kreta data refreshed: %d lessons, %d announced tests → %d calendar events",
            len(lessons),
            len(tests),
            len(merged_events),
        )
        payload = {
            "student": profile.as_dict(),
            "events": [event.as_dict() for event in merged_events],
            "generated_at": dt_util.utcnow().isoformat(),
            "range_start": range_start.isoformat(),
            "range_end": range_end.isoformat(),
            "counts": {"lessons": len(lessons), "tests": len(tests), "events": len(merged_events)},
            "source": {
                "entry_id": self.config_entry.entry_id,
                "klik_id": self.config_entry.data["klik_id"],
                "user_id": self.config_entry.data[CONF_USER_ID],
            },
        }

        days: dict[str, list] = defaultdict(list)
        for event in merged_events:
            days[event.start.date().isoformat()].append(event.as_compact_dict())
        compact_payload = {
            "student": profile.as_dict(),
            "days": dict(days),
            "generated_at": dt_util.utcnow().isoformat(),
            "range_start": range_start.date().isoformat(),
            "range_end": range_end.date().isoformat(),
            "counts": {"lessons": len(lessons), "tests": len(tests), "events": len(merged_events)},
        }

        grades_payload = {
            "range_start": grades_start.isoformat(),
            "range_end": week_end.isoformat(),
            "grades": [grade.as_dict() for grade in grades],
        }
        homework_payload = {
            "range_start": week_start.isoformat(),
            "range_end": week_end.isoformat(),
            "homework": [item.as_dict() for item in homework],
        }
        school_year_payload = {
            "milestones": [milestone.as_dict() for milestone in school_year_calendar],
        }

        self.last_error_message = None
        self.last_error_time = None
        return KretaCoordinatorData(
            profile=profile,
            events=merged_events,
            lessons_count=len(lessons),
            tests_count=len(tests),
            range_start=range_start,
            range_end=range_end,
            payload_json=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            compact_payload_json=json.dumps(compact_payload, ensure_ascii=False, separators=(",", ":")),
            grades=grades,
            grades_json=json.dumps(grades_payload, ensure_ascii=False, separators=(",", ":")),
            homework=homework,
            homework_json=json.dumps(homework_payload, ensure_ascii=False, separators=(",", ":")),
            school_year_calendar=school_year_calendar,
            school_year_json=json.dumps(school_year_payload, ensure_ascii=False, separators=(",", ":")),
            last_success=dt_util.utcnow(),
        )
