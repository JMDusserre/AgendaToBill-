"""Rules for identifying calendar lessons and matching them to students."""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

PARIS = ZoneInfo("Europe/Paris")
CALENDAR_CHANGED = "La source de l’agenda a changé ou la sélection est périmée. Sélectionne à nouveau les cours."
ASSIGNED_CLIENT_MISSING = "La fiche client associée a été supprimée. Choisis une autre fiche."
STABLE_KEY_PREFIX = "v2:"


@dataclass(frozen=True)
class CalendarOccurrence:
    key: str
    start: datetime
    end: datetime
    title: str
    calendar_scope: str = ""
    remote_id: str = ""

    def cache_line(self):
        return json.dumps((
            self.key, self.start.isoformat(), self.end.isoformat(), self.title, self.calendar_scope, self.remote_id,
        ), ensure_ascii=False)


@dataclass(frozen=True)
class CalendarRead:
    occurrences: list[CalendarOccurrence]
    notices: list[str] = field(default_factory=list)
    cancelled: set[str] = field(default_factory=set)


def calendar_scope(provider, calendar_id):
    """Identify a calendar without putting its provider ID in the billing UI."""
    return sha256(json.dumps((provider, calendar_id)).encode()).hexdigest()


def missing_occurrences(tracked, seen, scope, window_start):
    """Recheck recent lessons and follow postponements beyond the normal window."""
    for event in tracked:
        if (
            event.calendar_scope == scope and event.remote_id and event.key not in seen
            and as_utc(event.end) > as_utc(window_start)
        ):
            yield event


SELECTION_KEYWORDS = ("cours", "rdv", "coaching", "consultation")


def fold_text(value):
    """Normalize text for case- and accent-insensitive comparisons."""
    text = unicodedata.normalize("NFD", value or "")
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    text = text.lower().replace("’", "'").replace("`", "'")
    text = re.sub(r"[^a-z0-9' -]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def fold_name(value):
    """Normalize a student name and strip one leading 'cours' prefix."""
    return re.sub(r"^cours\b\s*", "", fold_text(value)).strip()


def is_all_day(start, end):
    """Treat date-only events and events lasting at least 24 hours as all-day."""
    if not isinstance(start, datetime) or not isinstance(end, datetime):
        return True
    return (as_utc(end) - as_utc(start)) >= timedelta(days=1)


def pre_selected(title, students):
    """Preselect events with a lesson keyword or a known student's name."""
    folded = fold_text(title)
    if any(re.search(rf"\b{keyword}\b", folded) for keyword in SELECTION_KEYWORDS):
        return True
    for key in students or {}:
        name = fold_name(key)
        if name and re.search(rf"\b{re.escape(name)}\b", folded):
            return True
    return False


def ensure_aware(dt):
    """Interpret calendar timestamps without a timezone as Paris local time."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=PARIS)
    return dt


def as_utc(dt):
    return ensure_aware(dt).astimezone(timezone.utc)


def duration_seconds(start, end):
    elapsed = as_utc(end) - as_utc(start)
    return Decimal(elapsed.days * 86400 + elapsed.seconds) + Decimal(elapsed.microseconds).scaleb(-6)


def duration_hours(start, end):
    return float(duration_seconds(start, end)) / 3600


def event_status(start, end, now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    start_utc = as_utc(start)
    end_utc = as_utc(end)
    if end_utc <= now:
        return "terminé"
    if start_utc <= now < end_utc:
        return "en cours"
    return "à venir"


def paris_date(dt):
    return as_utc(dt).astimezone(PARIS).strftime("%d/%m/%Y")


def lesson_time_slot(start, end):
    start, end = as_utc(start).astimezone(PARIS), as_utc(end).astimezone(PARIS)
    end_format = "%H:%M" if end.date() == start.date() else "%d/%m/%Y à %H:%M"
    return f"{start:%d/%m/%Y à %H:%M} – {end.strftime(end_format)}"


def starts_before_day(start, day):
    """Check whether the lesson starts before the given calendar day in Paris."""
    if day is None:
        return False
    return as_utc(start).astimezone(PARIS).date() < day


def expand_occurrences(start, end, rrule_text=None, exdates=None, window_start=None, window_end=None):
    """Expand a recurrence in the requested window, honoring excluded dates."""
    start = ensure_aware(start)
    end = ensure_aware(end)
    duration = end - start
    if duration <= timedelta(0):
        return []

    window_start = ensure_aware(window_start) if window_start is not None else start
    window_end = ensure_aware(window_end) if window_end is not None else end
    excluded = set()
    for item in exdates or []:
        if isinstance(item, datetime):
            excluded.add(as_utc(ensure_aware(item)))

    if not rrule_text:
        if as_utc(start) < as_utc(window_end) and as_utc(end) > as_utc(window_start):
            return [(start, end)]
        return []

    rule = rrulestr(str(rrule_text).removeprefix("RRULE:"), dtstart=start)
    occurrences = []
    for occurrence in rule.between(window_start, window_end, inc=True):
        if occurrence.tzinfo is None:
            occurrence = occurrence.replace(tzinfo=start.tzinfo)
        if as_utc(occurrence) in excluded:
            continue
        occurrences.append((occurrence, occurrence + duration))
    return occurrences


def stable_event_key(provider, calendar_id, event_id, recurrence_id=None):
    """Scope a provider's occurrence identity to its calendar."""
    if not calendar_id or not event_id:
        raise ValueError("Missing calendar or event identifier.")
    if isinstance(recurrence_id, datetime):
        recurrence_id = as_utc(recurrence_id)
    original_start = recurrence_id.isoformat() if recurrence_id is not None else None
    identity = json.dumps((provider, calendar_id, event_id, original_start))
    return STABLE_KEY_PREFIX + sha256(identity.encode()).hexdigest()


def event_key(start, end, raw_name):
    """Reconstruct the billing key used before provider identities were recorded."""
    return f"{as_utc(start).isoformat()}|{as_utc(end).isoformat()}|{fold_name(raw_name)}"


def parse_event_line(line):
    parts = line.split("|")
    if len(parts) < 3 or not parts[0].strip() or not parts[1].strip():
        raise ValueError(f"Ligne d'événement illisible : {line}")
    start = datetime.fromisoformat(parts[0].strip())
    end = datetime.fromisoformat(parts[1].strip())
    raw_name = "|".join(parts[2:]).strip()
    if not raw_name:
        raise ValueError(f"Nom manquant : {line}")
    return start, end, raw_name


def parse_billing_event(line):
    """Read the current queue format or a legacy cached event."""
    if line.startswith("["):
        key, start, end, title, *source = json.loads(line)
        return CalendarOccurrence(key, datetime.fromisoformat(start), datetime.fromisoformat(end), title, *source)
    start, end, title = parse_event_line(line)
    return CalendarOccurrence(event_key(start, end, title), start, end, title)


def match_student(raw_name, students):
    """Return a single matching student or an explanation for the review screen."""
    folded = fold_name(raw_name)
    if not folded:
        return None, "Nom d'élève vide."
    matches = [key for key in students if fold_name(key) == folded]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, f"Plusieurs fiches correspondent à « {folded} »."
    return None, f"Élève inconnu : {folded}."


def match_invoice_client(raw_name, students, assignment):
    """Use a saved choice when present and report one whose client no longer exists."""
    if assignment is None:
        return match_student(raw_name, students)
    if assignment.student_name in students:
        return assignment.student_name, None
    return None, ASSIGNED_CLIENT_MISSING


def display_name(student_key):
    return student_key.strip().title()


def suggested_client_name(title):
    """Suggest an editable name from a person-like part of the course title."""
    for part in re.split(r"\s*[–—:]\s*|\s+-\s+", title):
        name = re.sub(r"^(?:cours|rdv|coaching|consultation)\b\s*", "", part.strip(), flags=re.IGNORECASE)
        name = re.sub(r"^(?:de\s+)?guitare\b\s*", "", name, flags=re.IGNORECASE)
        if re.fullmatch(r"[^\W\d_]+(?:[ '’.-][^\W\d_]+)*", name):
            return name
    return ""


def name_token(name):
    return re.sub(r"\s+", "_", (name or "").strip())


def invoice_basename(client_name, start, end):
    token = name_token(client_name) or "client"
    start_local = as_utc(start).astimezone(PARIS)
    end_local = as_utc(end).astimezone(PARIS)
    return (
        f"Facture_{token}_{start_local.strftime('%d-%m-%Y_%H%M')}"
        f"-{end_local.strftime('%H%M')}.pdf"
    )


def file_matches_person(filename, *names):
    lowered = filename.lower()
    for name in names:
        token = name_token(name).lower()
        if not token:
            continue
        pattern = rf"facture_{re.escape(token)}_\d{{2}}-\d{{2}}-\d{{4}}"
        if re.search(pattern, lowered):
            return True
    return False
