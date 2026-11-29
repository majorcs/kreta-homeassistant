"""Async client for the Kreta API."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientResponse, ClientSession
from homeassistant.util import dt as dt_util

from ..const import DEFAULT_TIMEOUT_SECONDS
from .auth import extract_authorization_code, extract_request_verification_token
from .diagnostics import AuthDiagnosticsTrace
from .exceptions import (
    ApiResponseError,
    CannotConnectError,
    InvalidAuthError,
    KretaApiError,
)
from .models import (
    AnnouncedTest,
    Grade,
    HomeworkItem,
    MergedCalendarEvent,
    SchoolYearMilestone,
    StudentProfile,
)
from .storage import TokenStore

_LOGGER = logging.getLogger(__name__)
KRETA_TIMEZONE = ZoneInfo("Europe/Budapest")
_ERROR_BODY_MAX_LENGTH = 200


def _summarize_error_body(body: str) -> str:
    """Return a concise summary of an HTTP error response body.

    HTML pages (e.g. maintenance splash screens) are collapsed to a short
    label so they don't flood the HA UI with raw markup.  Plain-text bodies
    are kept verbatim up to _ERROR_BODY_MAX_LENGTH characters.
    """
    stripped = body.lstrip("\ufeff").lstrip()
    if stripped.lower().startswith(("<!doctype", "<html")):
        return "(HTML response)"
    if len(body) <= _ERROR_BODY_MAX_LENGTH:
        return body
    return body[:_ERROR_BODY_MAX_LENGTH] + "…"

AUTHORIZE_PATH = (
    "/Account/Login?ReturnUrl=%2Fconnect%2Fauthorize%2Fcallback%3Fprompt%3Dlogin"
    "%26nonce%3DwylCrqT4oN6PPgQn2yQB0euKei9nJeZ6_ffJ-VpSKZU%26response_type%3Dcode"
    "%26code_challenge_method%3DS256%26scope%3Dopenid%2520email%2520offline_access"
    "%2520kreta-ellenorzo-webapi.public%2520kreta-eugyintezes-webapi.public"
    "%2520kreta-fileservice-webapi.public%2520kreta-mobile-global-webapi.public"
    "%2520kreta-dkt-webapi.public%2520kreta-ier-webapi.public%26code_challenge"
    "%3DHByZRRnPGb-Ko_wTI7ibIba1HQ6lor0ws4bcgReuYSQ%26redirect_uri%3Dhttps%253A"
    "%252F%252Fmobil.e-kreta.hu%252Fellenorzo-student%252Fprod%252Foauthredirect"
    "%26client_id%3Dkreta-ellenorzo-student-mobile-ios%26state%3Dkreten_student_mobile"
    "%26suppressed_prompt%3Dlogin"
)
CALLBACK_QUERY = (
    "prompt=login&nonce=wylCrqT4oN6PPgQn2yQB0euKei9nJeZ6_ffJ-VpSKZU&response_type=code"
    "&code_challenge_method=S256&scope=openid%20email%20offline_access"
    "%20kreta-ellenorzo-webapi.public%20kreta-eugyintezes-webapi.public"
    "%20kreta-fileservice-webapi.public%20kreta-mobile-global-webapi.public"
    "%20kreta-dkt-webapi.public%20kreta-ier-webapi.public&code_challenge"
    "=HByZRRnPGb-Ko_wTI7ibIba1HQ6lor0ws4bcgReuYSQ&redirect_uri=https%3A%2F%2Fmobil.e-kreta.hu"
    "%2Fellenorzo-student%2Fprod%2Foauthredirect&client_id=kreta-ellenorzo-student-mobile-ios"
    "&state=kreten_student_mobile&suppressed_prompt=login"
)
LOGIN_RETURN_URL = (
    "/connect/authorize/callback?prompt=login&nonce=wylCrqT4oN6PPgQn2yQB0euKei9nJeZ6_ffJ-VpSKZU"
    "&response_type=code&code_challenge_method=S256&scope=openid%20email%20offline_access"
    "%20kreta-ellenorzo-webapi.public%20kreta-eugyintezes-webapi.public"
    "%20kreta-fileservice-webapi.public%20kreta-mobile-global-webapi.public"
    "%20kreta-dkt-webapi.public%20kreta-ier-webapi.public&code_challenge"
    "=HByZRRnPGb-Ko_wTI7ibIba1HQ6lor0ws4bcgReuYSQ&redirect_uri=https%3A%2F%2Fmobil.e-kreta.hu"
    "%2Fellenorzo-student%2Fprod%2Foauthredirect&client_id=kreta-ellenorzo-student-mobile-ios"
    "&state=kreten_student_mobile&suppressed_prompt=login"
)
TOKEN_URL = "https://idp.e-kreta.hu/connect/token"
AUTHORIZE_URL = f"https://idp.e-kreta.hu{AUTHORIZE_PATH}"
CALLBACK_URL = f"https://idp.e-kreta.hu/connect/authorize/callback?{CALLBACK_QUERY}"
LOGIN_URL = "https://idp.e-kreta.hu/account/login"
CLIENT_ID = "kreta-ellenorzo-student-mobile-ios"
CODE_VERIFIER = "DSpuqj_HhDX4wzQIbtn8lr8NLE5wEi1iVLMtMK0jY6c"


class KretaApiClient:
    """Kreta API client with refresh-token persistence."""

    def __init__(
        self,
        *,
        session: ClientSession,
        klik_id: str,
        user_id: str,
        password: str,
        token_store: TokenStore,
    ) -> None:
        """Initialize the API client."""
        self._session = session
        self._klik_id = klik_id
        self._user_id = user_id
        # Password is kept for the lifetime of the client: if the refresh token
        # is ever rejected, the full login flow falls back to credential-based
        # auth and needs it again.  This mirrors HA's own config-entry storage
        # where the credential is already persisted on disk.
        self._password = password
        self._token_store = token_store
        self._access_token: str | None = None
        self._auth_lock = asyncio.Lock()

    @property
    def _api_base_url(self) -> str:
        """Return the Kreta API base URL for this institute."""
        return f"https://{self._klik_id}.e-kreta.hu/ellenorzo/v3"

    async def async_authenticate(self, force_login: bool = False) -> None:
        """Authenticate using refresh token first, then interactive login if needed."""
        async with self._auth_lock:
            if self._access_token and not force_login:
                return

            refresh_token = await self._token_store.async_get_refresh_token()
            if refresh_token and not force_login:
                _LOGGER.info("Authenticating with Kreta using stored refresh token")
                try:
                    await self._async_exchange_refresh_token(refresh_token)
                    _LOGGER.info("Kreta authentication successful (refresh token)")
                    return
                except InvalidAuthError:
                    _LOGGER.warning(
                        "Stored refresh token rejected for %s, falling back to full login",
                        self._klik_id,
                    )
            elif not force_login:
                _LOGGER.warning(
                    "No stored refresh token for %s, performing full login",
                    self._klik_id,
                )

            _LOGGER.info("Performing full Kreta login for %s", self._klik_id)
            await self._async_login()
            _LOGGER.info("Kreta authentication successful (full login)")

    async def async_reauthenticate(self) -> None:
        """Reauthenticate explicitly after an auth failure.

        Clears the stale access token and re-runs the normal auth flow so the
        stored refresh token is tried before falling back to a full login.
        """
        async with self._auth_lock:
            self._access_token = None
        await self.async_authenticate()

    async def async_get_student_profile(self) -> StudentProfile:
        """Fetch the pupil profile."""
        _LOGGER.info("Fetching student profile")
        payload = await self._async_get_json("Sajat/TanuloAdatlap")
        birth_date = payload.get("SzuletesiDatum")
        # NOTE: Sajat/TanuloAdatlap does NOT include an education-ID or
        # class-group field (confirmed against a live payload — it only has
        # Uid, IdpUniqueId, IntezmenyAzonosito, name/birth/address/guardian
        # fields, and institute metadata). These are fetched separately below
        # from Sajat/TanuloAdatlap/TovabbiAdatok.
        profile = StudentProfile(
            student_name=payload.get("Nev"),
            birth_name=payload.get("SzuletesiNev"),
            birth_place=payload.get("SzuletesiHely"),
            mother_name=payload.get("AnyjaNeve"),
            phone_number=payload.get("Telefonszam"),
            email=payload.get("EmailCim"),
            school_name=payload.get("Intezmeny", {}).get("TeljesNev"),
            birth_date=birth_date.split("T", 1)[0] if birth_date else None,
        )

        try:
            extra_payload = await self._async_get_json("Sajat/TanuloAdatlap/TovabbiAdatok")
        except KretaApiError as err:
            _LOGGER.warning("Could not fetch student extra data (education ID/class): %s", err)
        else:
            profile.education_id = extra_payload.get("OktatasiAzonosito")
            enrollment = self._pick_current_enrollment(extra_payload.get("Jogviszonyok") or [])
            if enrollment is not None:
                profile.class_name = enrollment.get("OsztalyNev")
                profile.class_master_name = enrollment.get("OsztalyfonokNev")

        _LOGGER.info("Student profile fetched: %s", profile.student_name)
        return profile

    @classmethod
    def _pick_current_enrollment(cls, enrollments: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Return the enrollment with the latest start date, if any."""
        dated_enrollments = []
        for enrollment in enrollments:
            start_date = enrollment.get("Kezdete")
            if not start_date:
                continue
            try:
                parsed = cls._parse_local_date(start_date)
            except ValueError:
                continue
            dated_enrollments.append((parsed, enrollment))

        if dated_enrollments:
            return max(dated_enrollments, key=lambda item: item[0])[1]
        return enrollments[0] if enrollments else None

    async def async_get_lessons(
        self, start_date: date, end_date: date
    ) -> list[MergedCalendarEvent]:
        """Fetch timetable entries and normalize them to lesson events."""
        _LOGGER.info("Fetching lessons %s → %s", start_date, end_date)
        payload = await self._async_get_json(
            "Sajat/OrarendElemek",
            params={"datumTol": start_date.isoformat(), "datumIg": end_date.isoformat()},
        )
        lessons: list[MergedCalendarEvent] = []
        for item in payload:
            lesson_type = item.get("Tipus", {}).get("Nev")
            if lesson_type not in {"TanitasiOra", "OrarendiOra"}:
                continue
            start_raw = item.get("KezdetIdopont")
            end_raw = item.get("VegIdopont")
            if start_raw is None or end_raw is None:
                _LOGGER.warning("Skipping lesson item with missing time fields: %s", item)
                continue
            start = self._parse_datetime(start_raw)
            end = self._parse_datetime(end_raw)
            subject = item.get("Nev") or item.get("Tantargy", {}).get("Nev") or "Ora"
            room = item.get("TeremNeve")
            lesson_index = item.get("Oraszam")
            topic = item.get("Tema")
            teacher = item.get("HelyettesTanarNeve") or item.get("TanarNeve")
            description = "\n".join(
                part
                for part in (
                    f"Tantargy: {subject}",
                    f"Terem: {room}" if room else None,
                    f"Oraszam: {lesson_index}" if lesson_index is not None else None,
                    f"Tema: {topic}" if topic else None,
                )
                if part
            )
            lessons.append(
                MergedCalendarEvent(
                    uid=f"lesson-{start.isoformat()}-{lesson_index or 0}-{subject.casefold()}",
                    start=start,
                    end=end,
                    summary=subject,
                    description=description,
                    location=room,
                    lesson_index=lesson_index,
                    subject_name=subject,
                    exam=None,
                    source="lesson",
                    topic=topic,
                    teacher_name=teacher,
                    homework_uid=item.get("HaziFeladatUid"),
                )
            )
        lessons.sort(key=lambda lesson: (lesson.start, lesson.lesson_index or 0, lesson.uid))
        _LOGGER.info("Lessons fetched: %d entries", len(lessons))
        return lessons

    async def async_get_announced_tests(
        self, start_date: date, end_date: date
    ) -> list[AnnouncedTest]:
        """Fetch announced tests, splitting into month-sized chunks when needed."""
        _LOGGER.info("Fetching announced tests %s → %s", start_date, end_date)
        tests: list[AnnouncedTest] = []
        chunk_start = start_date
        while chunk_start <= end_date:
            month_later = (chunk_start.replace(day=1) + timedelta(days=32)).replace(day=1)
            chunk_end = min(month_later - timedelta(days=1), end_date)
            payload = await self._async_get_json(
                "Sajat/BejelentettSzamonkeresek",
                params={
                    "datumTol": chunk_start.isoformat(),
                    "datumIg": chunk_end.isoformat(),
                },
            )
            for item in payload:
                datum = item.get("Datum")
                if datum is None:
                    _LOGGER.warning("Skipping announced test item with missing Datum field: %s", item)
                    continue
                announced_date = item.get("BejelentesDatuma")
                tests.append(
                    AnnouncedTest(
                        test_date=self._parse_local_date(datum),
                        announced_date=(
                            self._parse_local_date(announced_date)
                            if announced_date
                            else None
                        ),
                        subject_name=item.get("TantargyNeve") or "Ismeretlen tantargy",
                        teacher_name=item.get("RogzitoTanarNeve"),
                        lesson_index=item.get("OrarendiOraOraszama"),
                        theme=item.get("Temaja"),
                        mode=item.get("Modja", {}).get("Leiras"),
                    )
                )
            _LOGGER.debug(
                "Fetched %d announced tests for chunk %s → %s",
                len(payload),
                chunk_start,
                chunk_end,
            )
            chunk_start = chunk_end + timedelta(days=1)
        tests.sort(key=lambda item: (item.test_date, item.lesson_index or 0, item.subject_name))
        _LOGGER.info("Announced tests fetched: %d total", len(tests))
        return tests

    async def async_get_grades(self, start_date: date, end_date: date) -> list[Grade]:
        """Fetch grades recorded within the given date range."""
        _LOGGER.info("Fetching grades %s → %s", start_date, end_date)
        payload = await self._async_get_json(
            "Sajat/Ertekelesek",
            params={"datumTol": start_date.isoformat(), "datumIg": end_date.isoformat()},
        )
        grades: list[Grade] = []
        for item in payload:
            recorded = item.get("RogzitesDatuma")
            if recorded is None:
                _LOGGER.warning("Skipping grade item with missing RogzitesDatuma field: %s", item)
                continue
            grades.append(
                Grade(
                    grade_date=self._parse_local_date(recorded),
                    subject_name=item.get("Tantargy", {}).get("Nev") or "Ismeretlen tantargy",
                    grade_type=item.get("Tipus", {}).get("Leiras"),
                    value=item.get("SzovegesErtek"),
                    topic=item.get("Tema"),
                )
            )
        grades.sort(key=lambda grade: (grade.grade_date, grade.subject_name))
        _LOGGER.info("Grades fetched: %d entries", len(grades))
        return grades

    async def async_get_homework(self, start_date: date, end_date: date) -> list[HomeworkItem]:
        """Fetch homework due within the given date range."""
        _LOGGER.info("Fetching homework %s → %s", start_date, end_date)
        payload = await self._async_get_json(
            "Sajat/HaziFeladatok",
            params={"datumTol": start_date.isoformat(), "datumIg": end_date.isoformat()},
        )
        homework: list[HomeworkItem] = []
        for item in payload:
            deadline = item.get("HataridoDatuma")
            if deadline is None:
                _LOGGER.warning("Skipping homework item with missing HataridoDatuma field: %s", item)
                continue
            assigned = item.get("RogzitesIdopontja")
            lesson_date = item.get("FeladasDatuma")
            homework.append(
                HomeworkItem(
                    subject_name=item.get("TantargyNeve") or "Ismeretlen tantargy",
                    description=item.get("Szoveg"),
                    due_date=self._parse_local_date(deadline),
                    assigned_date=self._parse_local_date(assigned) if assigned else None,
                    uid=item.get("Uid"),
                    teacher_name=item.get("RogzitoTanarNeve"),
                    lesson_date=self._parse_local_date(lesson_date) if lesson_date else None,
                )
            )
        homework.sort(key=lambda item: (item.due_date, item.subject_name))
        _LOGGER.info("Homework fetched: %d entries", len(homework))
        return homework

    async def async_get_school_year_calendar(self) -> list[SchoolYearMilestone]:
        """Fetch the whole school-year calendar (no date range; one call per year)."""
        _LOGGER.info("Fetching school-year calendar")
        payload = await self._async_get_json("Sajat/Intezmenyek/TanevRendjeElemek")
        milestones: list[SchoolYearMilestone] = []
        for item in payload:
            event_date = item.get("Datum")
            if event_date is None:
                _LOGGER.warning("Skipping school-year calendar item with missing Datum field: %s", item)
                continue
            naptipus = item.get("Naptipus", {})
            milestones.append(
                SchoolYearMilestone(
                    event_date=self._parse_local_date(event_date),
                    day_type=naptipus.get("Nev"),
                    description=naptipus.get("Leiras"),
                )
            )
        milestones.sort(key=lambda milestone: milestone.event_date)
        _LOGGER.info("School-year calendar fetched: %d entries", len(milestones))
        return milestones

    async def _async_get_json(
        self, path: str, params: dict[str, Any] | None = None
    ) -> Any:
        """Issue an authenticated GET request and return JSON."""
        response = await self._async_request("get", f"{self._api_base_url}/{path}", params=params)
        try:
            return await response.json()
        except (ClientError, ValueError) as err:
            raise ApiResponseError(f"Invalid JSON received from {path}") from err

    async def _async_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
        retry_on_auth_error: bool = True,
        require_auth: bool = True,
    ) -> ClientResponse:
        """Make an HTTP request with auth handling."""
        if require_auth:
            await self.async_authenticate()
        request_headers = dict(headers or {})
        if require_auth and self._access_token is not None:
            request_headers["Authorization"] = f"Bearer {self._access_token}"

        _LOGGER.debug("→ %s %s", method.upper(), url)
        try:
            response = await self._session.request(
                method,
                url,
                params=params,
                data=data,
                headers=request_headers,
                allow_redirects=allow_redirects,
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
        except ClientError as err:
            raise CannotConnectError(f"Could not reach Kreta endpoint {url}") from err

        _LOGGER.debug("← %s %s %d", method.upper(), url, response.status)
        if response.status in {401, 403}:
            response.release()
            if retry_on_auth_error:
                await self.async_reauthenticate()
                return await self._async_request(
                    method,
                    url,
                    params=params,
                    data=data,
                    headers=headers,
                    allow_redirects=allow_redirects,
                    retry_on_auth_error=False,
                    require_auth=require_auth,
                )
            raise InvalidAuthError(f"Kreta request rejected for {url}")

        if response.status >= 400:
            body = await response.text()
            _LOGGER.debug("Full error response body for %s: %s", url, body)
            raise KretaApiError(
                f"Kreta request failed ({response.status}) for {url}: {_summarize_error_body(body)}"
            )
        return response

    async def _async_exchange_refresh_token(self, refresh_token: str) -> None:
        """Refresh the access token from a stored refresh token."""
        trace = AuthDiagnosticsTrace()
        request_data = {
            "refresh_token": refresh_token,
            "institute_code": self._klik_id,
            "client_id": CLIENT_ID,
            "grant_type": "refresh_token",
        }
        try:
            response = await self._session.post(
                TOKEN_URL,
                data=request_data,
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
        except ClientError as err:
            trace.record_exchange(
                label="POST token (refresh)",
                method="POST",
                url=TOKEN_URL,
                request_data=request_data,
                network_error=str(err),
            )
            trace.log_failure(_LOGGER, self._klik_id)
            raise CannotConnectError("Could not refresh the Kreta access token") from err

        if response.status in {400, 401, 403}:
            body = await response.text()
            trace.record_exchange(
                label="POST token (refresh)",
                method="POST",
                url=TOKEN_URL,
                request_data=request_data,
                response_status=response.status,
                response_body=body,
            )
            trace.log_failure(_LOGGER, self._klik_id)
            # The server has explicitly rejected this refresh token — remove it from
            # persistent storage so it is not retried on the next auth cycle.
            await self._token_store.async_set_refresh_token(None)
            raise InvalidAuthError("Stored refresh token is no longer valid")
        if response.status >= 400:
            body = await response.text()
            _LOGGER.debug("Full error response body for token exchange: %s", body)
            trace.record_exchange(
                label="POST token (refresh)",
                method="POST",
                url=TOKEN_URL,
                request_data=request_data,
                response_status=response.status,
                response_body=body,
            )
            trace.log_failure(_LOGGER, self._klik_id)
            raise KretaApiError(
                f"Refresh-token exchange failed ({response.status}): {_summarize_error_body(body)}"
            )

        payload = await response.json()
        if "access_token" not in payload:
            trace.record_exchange(
                label="POST token (refresh) — unexpected payload",
                method="POST",
                url=TOKEN_URL,
                request_data=request_data,
                response_status=response.status,
                response_body=json.dumps(payload),
            )
            trace.log_failure(_LOGGER, self._klik_id)
            raise InvalidAuthError("Refresh-token exchange did not return an access token")
        self._access_token = payload["access_token"]
        new_refresh = payload.get("refresh_token")
        if new_refresh is not None:
            await self._token_store.async_set_refresh_token(new_refresh)

    async def _async_login(self) -> None:
        """Perform the interactive login flow to obtain a new refresh token."""
        trace = AuthDiagnosticsTrace()
        login_request_data: dict[str, Any] = {
            "ReturnUrl": LOGIN_RETURN_URL,
            "IsTemporaryLogin": False,
            "UserName": self._user_id,
            "Password": self._password,
            "InstituteCode": self._klik_id,
            "loginType": "InstituteLogin",
        }
        try:
            # Step 1: GET the authorize/login page to obtain the CSRF token.
            login_page = await self._session.get(AUTHORIZE_URL, timeout=DEFAULT_TIMEOUT_SECONDS)
            html = await login_page.text()
            trace.record_exchange(
                label="GET authorize page",
                method="GET",
                url=AUTHORIZE_URL,
                response_status=login_page.status,
                response_body=html if login_page.status >= 400 else None,
            )
            if login_page.status >= 400:
                trace.log_failure(_LOGGER, self._klik_id)
                raise InvalidAuthError(
                    f"Login authorize page returned {login_page.status}"
                )
            verification_token = extract_request_verification_token(html)

            # Step 2: POST the login form with credentials.
            full_login_data = {
                **login_request_data,
                "__RequestVerificationToken": verification_token,
            }
            response = await self._session.post(
                LOGIN_URL,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data=full_login_data,
                allow_redirects=False,
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
            if response.status >= 400:
                login_body = await response.text()
                trace.record_exchange(
                    label="POST login form",
                    method="POST",
                    url=LOGIN_URL,
                    request_data=full_login_data,
                    response_status=response.status,
                    response_body=login_body,
                )
                trace.log_failure(_LOGGER, self._klik_id)
                raise InvalidAuthError(
                    f"Login form submission failed with {response.status}"
                )
            trace.record_exchange(
                label="POST login form",
                method="POST",
                url=LOGIN_URL,
                request_data=full_login_data,
                response_status=response.status,
            )

            # Step 3: Follow the callback redirect to obtain the auth code.
            callback = await self._session.get(
                CALLBACK_URL,
                allow_redirects=False,
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
            location = callback.headers.get("location")
            if callback.status not in {302, 303}:
                callback_body = await callback.text()
                trace.record_exchange(
                    label="GET callback",
                    method="GET",
                    url=CALLBACK_URL,
                    response_status=callback.status,
                    response_body=callback_body,
                )
                trace.log_failure(_LOGGER, self._klik_id)
                raise InvalidAuthError(
                    f"Authorization callback did not redirect, got {callback.status}"
                )
            trace.record_exchange(
                label="GET callback",
                method="GET",
                url=CALLBACK_URL,
                response_status=callback.status,
                redirect_location=location,
            )
            if location is None:
                trace.log_failure(_LOGGER, self._klik_id)
                raise InvalidAuthError(
                    "Authorization callback did not return a redirect URL"
                )

            code = extract_authorization_code(location)

            # Step 4: Exchange the auth code for tokens.
            token_request_data: dict[str, Any] = {
                "code": code,
                "code_verifier": CODE_VERIFIER,
                "redirect_uri": (
                    "https://mobil.e-kreta.hu/ellenorzo-student/prod/oauthredirect"
                ),
                "client_id": CLIENT_ID,
                "grant_type": "authorization_code",
            }
            token_response = await self._session.post(
                TOKEN_URL,
                data=token_request_data,
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
            if token_response.status >= 400:
                token_body = await token_response.text()
                trace.record_exchange(
                    label="POST token (auth code)",
                    method="POST",
                    url=TOKEN_URL,
                    request_data=token_request_data,
                    response_status=token_response.status,
                    response_body=token_body,
                )
                trace.log_failure(_LOGGER, self._klik_id)
                raise InvalidAuthError(
                    f"Authorization-code exchange failed with {token_response.status}"
                )
            trace.record_exchange(
                label="POST token (auth code)",
                method="POST",
                url=TOKEN_URL,
                request_data=token_request_data,
                response_status=token_response.status,
            )
        except ClientError as err:
            trace.record_exchange(
                label="Network error",
                method="?",
                url="?",
                network_error=str(err),
            )
            trace.log_failure(_LOGGER, self._klik_id)
            raise CannotConnectError("Could not complete Kreta login flow") from err

        payload = await token_response.json()
        if "access_token" not in payload:
            trace.record_exchange(
                label="POST token (auth code) — unexpected payload",
                method="POST",
                url=TOKEN_URL,
                request_data=token_request_data,
                response_status=token_response.status,
                response_body=json.dumps(payload),
            )
            trace.log_failure(_LOGGER, self._klik_id)
            raise InvalidAuthError("Login response did not include an access token")
        self._access_token = payload["access_token"]
        new_refresh = payload.get("refresh_token")
        if new_refresh is not None:
            await self._token_store.async_set_refresh_token(new_refresh)
        else:
            _LOGGER.warning(
                "Full login for %s did not return a refresh token",
                self._klik_id,
            )

    @staticmethod
    def _parse_datetime(value: str) -> datetime:
        """Parse a Kreta datetime string into a local timezone-aware datetime."""
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt_util.as_local(parsed)

    @staticmethod
    def _parse_local_date(value: str) -> date:
        """Parse a Kreta timestamp into the corresponding Hungary-local date."""
        if "T" not in value:
            return date.fromisoformat(value)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(KRETA_TIMEZONE).date()
