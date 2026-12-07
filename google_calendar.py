import os
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events",
]
DEFAULT_EVENT_DURATION_MINUTES = 60

def _resolve_local_tz() -> tuple[ZoneInfo, str]:
    tz_name = os.getenv("TIMEZONE", "Europe/London")
    try:
        return ZoneInfo(tz_name), tz_name
    except Exception as e:
        logger.warning("Invalid TIMEZONE %r, falling back to Europe/London: %s", tz_name, e)
        return ZoneInfo("Europe/London"), "Europe/London"


LOCAL_TZ, LOCAL_TZ_NAME = _resolve_local_tz()


def _event_start_raw(e: dict[str, Any]) -> str:
    """Return the start datetime or date string of an event."""
    start = e.get("start") or {}
    return start.get("dateTime") or start.get("date") or ""


class GoogleCalendar:
    def __init__(self, credentials_path: str, token_path: str, calendar_id: str = "primary"):
        self.credentials_path = credentials_path
        self.token_path = token_path
        self.calendar_id = calendar_id
        self.service = None

    def _save_token(self, creds: Credentials) -> None:
        token_dir = os.path.dirname(self.token_path) or "."
        os.makedirs(token_dir, mode=0o700, exist_ok=True)
        try:
            os.chmod(token_dir, 0o700)
        except OSError:
            pass

        tmp = self.token_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with open(fd, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
                f.flush()
                os.fsync(f.fileno())
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        os.rename(tmp, self.token_path)
        try:
            os.chmod(self.token_path, 0o600)
        except OSError:
            pass

    def try_load_token(self) -> bool:
        """Try to load and refresh an existing token. Returns True if successful."""
        if not os.path.exists(self.token_path):
            logger.debug("Google Calendar token file not found: %s", self.token_path)
            return False
        try:
            creds = Credentials.from_authorized_user_file(self.token_path, SCOPES)
        except (ValueError, json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to load Google Calendar token from %s: %s", self.token_path, e)
            return False

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                    self._save_token(creds)
                except Exception as e:
                    logger.warning("Failed to refresh Google Calendar token: %s", e)
                    return False
            else:
                logger.warning(
                    "Google Calendar token at %s is invalid and has no refresh token; "
                    "re-run tools/auth_google_calendar.py",
                    self.token_path,
                )
                return False
        else:
            try:
                os.chmod(self.token_path, 0o600)
            except OSError:
                pass

        self.service = build("calendar", "v3", credentials=creds)
        return True

    def auth_console(
        self,
        login_hint: str | None = None,
        port: int = 0,
        open_browser: bool = False,
        **kwargs: Any,
    ) -> None:
        """Run the interactive OAuth local server flow to obtain a token.

        Args:
            login_hint: Optional email to pre-fill in the Google OAuth page.
                        Useful when signed into multiple accounts.
            port: Port for local redirect server (default: 0 for dynamic ephemeral port).
            open_browser: Whether to automatically launch the default browser.
                          Default: False (prints URL to visit, ideal for headless/SSH).
            **kwargs: Extra parameters passed to flow.run_local_server / authorization_url.
        """
        # Google OAuth returns previously granted scopes (e.g. from existing authorizations)
        # when include_granted_scopes="true" or when consent was previously given.
        # Allow oauthlib to accept superset/extended granted scopes without throwing ScopeChanged.
        os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

        if not os.path.exists(self.credentials_path):
            raise FileNotFoundError(
                f"Google Calendar credentials file not found: {self.credentials_path}. "
                "Download OAuth 2.0 Client ID (Desktop app) JSON from "
                "https://console.cloud.google.com/apis/credentials"
            )

        # Validate credentials file looks like a Desktop app type
        try:
            with open(self.credentials_path) as f:
                cred_data = json.load(f)
            if cred_data.get("installed") is None:
                print(
                    "WARNING: credentials file doesn't look like a 'Desktop app' type.\n"
                    "Make sure you created 'OAuth 2.0 Client ID' with 'Desktop app' type,\n"
                    "not 'Web application' or another type.\n"
                )
        except (json.JSONDecodeError, OSError) as e:
            print(f"WARNING: could not validate credentials file: {e}")

        flow = InstalledAppFlow.from_client_secrets_file(self.credentials_path, SCOPES)

        auth_kwargs: dict[str, Any] = dict(access_type="offline", include_granted_scopes="true")
        if login_hint:
            auth_kwargs["login_hint"] = login_hint
        auth_kwargs.update(kwargs)

        account_hint = f" for {login_hint}" if login_hint else ""
        prompt_message = (
            "\n" + "=" * 60 + "\n"
            f"Google Calendar OAuth — authorize the bot account{account_hint}\n"
            "\n"
            "Please visit this URL to authorize this application:\n"
            "{url}\n"
            + "=" * 60 + "\n"
        )

        try:
            creds = flow.run_local_server(
                port=port,
                open_browser=open_browser,
                authorization_prompt_message=prompt_message,
                **auth_kwargs,
            )
        except Exception as e:
            logger.error("Failed to complete Google Calendar OAuth flow: %s", e)
            print(
                f"\nFailed to authenticate with Google: {e}\n\n"
                "Common causes:\n"
                "  1. Your email isn't added as a test user.\n"
                "     Go to: Google Cloud Console → OAuth consent screen → "
                "Audience → Add your email as a test user.\n"
                "  2. The required scopes ('.../auth/calendar.readonly', '.../auth/calendar.events') aren't added.\n"
                "     Go to: Google Cloud Console → OAuth consent screen → "
                "Scopes → Add them.\n"
                "  3. The credentials file is the wrong type.\n"
                "     Must be 'Desktop app' (look for 'installed' key in the JSON), "
                "not 'Web application'.\n"
                "  4. Wrong Google account — use --email flag to specify which account.\n"
            )
            raise

        self._save_token(creds)
        logger.info("Google Calendar OAuth token saved to %s", self.token_path)
        self.service = build("calendar", "v3", credentials=creds)

    def _require_service(self):
        if self.service is None:
            if not self.try_load_token():
                raise RuntimeError("GoogleCalendar not authenticated. Call auth_console() first.")

    def list_calendars(self) -> list[dict[str, Any]]:
        """List all calendars accessible to the authenticated account."""
        self._require_service()
        try:
            result = self.service.calendarList().list().execute()
            return result.get("items", [])
        except HttpError as e:
            logger.error("Google Calendar API error listing calendars: %s", e)
            raise

    def list_events(
        self,
        time_min: datetime | None = None,
        time_max: datetime | None = None,
        max_results: int = 250,
        calendar_id: str | None = None,
    ) -> list[dict[str, Any]]:
        self._require_service()
        if time_min is None:
            time_min = datetime.now(timezone.utc)
        if time_max is None:
            time_max = time_min + timedelta(days=90)

        cal_id = calendar_id or self.calendar_id
        params = {
            "calendarId": cal_id,
            "timeMin": time_min.isoformat(),
            "timeMax": time_max.isoformat(),
            "maxResults": max_results,
            "singleEvents": True,
            "orderBy": "startTime",
        }
        try:
            events_result = self.service.events().list(**params).execute()
            return events_result.get("items", [])
        except HttpError as e:
            logger.error("Google Calendar API error listing events: %s", e)
            raise

    def list_all_events(
        self,
        time_min: datetime | None = None,
        time_max: datetime | None = None,
        max_results: int = 250,
    ) -> list[dict[str, Any]]:
        """List events from ALL accessible calendars, merged and sorted by start time.

        Each event gets a `_calendar_summary` key with the display name of the
        calendar it came from.
        """
        self._require_service()
        if time_min is None:
            time_min = datetime.now(timezone.utc)
        if time_max is None:
            time_max = time_min + timedelta(days=90)

        calendars = self.list_calendars()
        all_events: list[dict[str, Any]] = []
        for cal in calendars:
            try:
                events = self.list_events(
                    time_min=time_min,
                    time_max=time_max,
                    max_results=max_results,
                    calendar_id=cal["id"],
                )
                cal_name = cal.get("summary", cal["id"])
                for ev in events:
                    ev["_calendar_summary"] = cal_name
                all_events.extend(events)
            except HttpError:
                continue

        all_events.sort(key=_event_start_raw)
        return all_events

    def create_event(
        self,
        summary: str,
        start_iso: str,
        end_iso: str | None = None,
        description: str | None = None,
        source_email_id: int | None = None,
    ) -> dict[str, Any]:
        self._require_service()

        start_dt = _parse_iso(start_iso)
        if end_iso:
            end_dt = _parse_iso(end_iso)
        else:
            end_dt = start_dt + timedelta(minutes=DEFAULT_EVENT_DURATION_MINUTES)

        body = {
            "summary": summary,
            "start": {"dateTime": start_dt.isoformat(), "timeZone": LOCAL_TZ_NAME},
            "end": {"dateTime": end_dt.isoformat(), "timeZone": LOCAL_TZ_NAME},
        }
        if description:
            body["description"] = description

        extended_properties = {}
        if source_email_id is not None:
            extended_properties["private"] = {
                "sourceEmailId": str(source_email_id)
            }
        if extended_properties:
            body["extendedProperties"] = extended_properties

        try:
            event = self.service.events().insert(
                calendarId=self.calendar_id, body=body
            ).execute()
            logger.info("Created Google Calendar event: %s (%s)", event.get("id"), summary)
            return event
        except HttpError as e:
            logger.error("Google Calendar API error creating event: %s", e)
            raise

    def update_event(
        self,
        event_id: str,
        summary: str | None = None,
        start_iso: str | None = None,
        end_iso: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        self._require_service()

        try:
            event = self.service.events().get(
                calendarId=self.calendar_id, eventId=event_id
            ).execute()
        except HttpError as e:
            logger.error("Google Calendar API error fetching event %s: %s", event_id, e)
            raise

        if summary is not None:
            event["summary"] = summary
        if start_iso is not None:
            event["start"] = {"dateTime": _parse_iso(start_iso).isoformat(), "timeZone": LOCAL_TZ_NAME}
        if end_iso is not None:
            event["end"] = {"dateTime": _parse_iso(end_iso).isoformat(), "timeZone": LOCAL_TZ_NAME}
        if description is not None:
            event["description"] = description

        try:
            updated = self.service.events().update(
                calendarId=self.calendar_id, eventId=event_id, body=event
            ).execute()
            logger.info("Updated Google Calendar event: %s", event_id)
            return updated
        except HttpError as e:
            logger.error("Google Calendar API error updating event %s: %s", event_id, e)
            raise

    def delete_event(self, event_id: str) -> None:
        self._require_service()
        try:
            self.service.events().delete(
                calendarId=self.calendar_id, eventId=event_id
            ).execute()
            logger.info("Deleted Google Calendar event: %s", event_id)
        except HttpError as e:
            logger.error("Google Calendar API error deleting event %s: %s", event_id, e)
            raise

    def get_event(self, event_id: str) -> dict[str, Any]:
        self._require_service()
        try:
            return self.service.events().get(
                calendarId=self.calendar_id, eventId=event_id
            ).execute()
        except HttpError as e:
            logger.error("Google Calendar API error fetching event %s: %s", event_id, e)
            raise


def _parse_iso(iso_str: str) -> datetime:
    cleaned = iso_str.replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    return dt


def migrate_from_json(json_path: str, gc: GoogleCalendar) -> int:
    import database
    events = database._read_json(json_path)
    if not events:
        return 0

    migrated = 0
    for ev in events:
        try:
            gc.create_event(
                summary=ev.get("title", "Untitled"),
                start_iso=ev.get("timestamp", ""),
                source_email_id=ev.get("source_email_id"),
            )
            migrated += 1
        except Exception as e:
            logger.error("Failed to migrate event %s: %s", ev.get("id"), e)

    if migrated > 0:
        backup = json_path + ".migrated"
        os.rename(json_path, backup)
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        logger.info("Migrated %d events to Google Calendar; backup at %s", migrated, backup)

    return migrated


if __name__ == "__main__":
    from tools.auth_google_calendar import main

    main()

