"""
PopupLeads Hub - Google Sheets Live Synchronizer
Features:
1. Daily Date Tab Resolution:
   Sheet tabs are created as 'DD-mmm-YY' (e.g. '25-nov-26', '24-nov-26', '23-nov-26', etc.).
   Automatically tracks today's date tab by default with manual override option.
2. Simple 1-to-1 Country Campaign ↔ Sheet Column Mapping:
   Each client campaign on the dashboard maps to its individual Google Sheet column (field name).
   Can be locked to prevent accidental changes.
"""

import hashlib
import os
import json
import csv
import io
import re
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from django.conf import settings
from django.utils import timezone
from django.core.cache import cache

SHEET_1_ID = "1xMdCTsAcT2vhr4cP32u2oElzDPN2e7UmoeROroLk3Lc"
SHEET_2_ID = "14BY_Fnfw4f9hmcOGaPqIA6mC0pOkGRTivrimwC4uhmQ"

SETTINGS_FILE_PATH = os.path.join(settings.BASE_DIR, 'sheet_settings.json')

AVAILABLE_SHEET_COLUMNS = [
    'DE pulkit',
    'de anshu',
    'de salm',
    'IT pulkit',
    'AT pulkit',
    'CH pulkit',
    'uk mj',
    'us mj',
    'us maxy',
    'BE ARUN',
    'ms ARUN'
]

FALLBACK_COLUMN_CALLS = {
    'DE pulkit': 0,
    'IT pulkit': 0,
    'us mj': 0,
    'de salm': 0,
    'CH pulkit': 0,
    'AT pulkit': 0,
    'de anshu': 0,
    'ms ARUN': 0,
    'us maxy': 0,
    'uk mj': 0,
    'BE ARUN': 0,
}

DEFAULT_SETTINGS = {
    "active_tab": "4-dec-26",
    "tab_mode": "manual",
    "sheet1_tab_override": "4-dec-26",
    "sheet2_tab_override": "4-dec-26",
    "is_locked": True,
    "client_mappings": {
        "8": "DE pulkit",
        "9": "IT pulkit",
        "10": "CH pulkit",
        "11": "AT pulkit",
        "12": "de anshu",
        "13": "de salm",
        "14": "us mj",
        "15": "us maxy",
        "16": "uk mj",
        "17": "BE ARUN"
    }
}

SUMMARY_CACHE_KEY = "sheet_today_calls_summary_v6"


def format_tab_date(dt):
    """Formats a date as 'D-mmm-yy' without leading zero on day (e.g. '4-dec-26', '27-nov-26')."""
    return f"{dt.day}-{dt.strftime('%b-%y').lower()}"


def get_today_tab_name():
    """Generates today's tab name in 'D-mmm-YY' format in local time, e.g. '4-dec-26'."""
    now = timezone.localtime()
    return format_tab_date(now)


def get_recent_tab_names(limit=10, extra_sheet_tabs=None):
    """Returns recent tab names matching the sheet's format (e.g. '4-dec-26', '3-dec-26', '30-nov-26')."""
    now = timezone.localtime()
    tabs = []
    # Include latest real tabs from Google Sheet in reverse order (newest first)
    if extra_sheet_tabs:
        for name, _gid in reversed(extra_sheet_tabs[-limit:]):
            clean = str(name).strip()
            if clean and clean not in tabs:
                tabs.append(clean)
    # Also include recent calendar days without leading zero
    for i in range(limit):
        d = now - timedelta(days=i)
        formatted = format_tab_date(d)
        if formatted not in tabs:
            tabs.append(formatted)
    return tabs[:limit]


def get_sheet_settings():
    """Reads persistent configuration from sheet_settings.json."""
    if os.path.exists(SETTINGS_FILE_PATH):
        try:
            with open(SETTINGS_FILE_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return {**DEFAULT_SETTINGS, **data}
        except Exception:
            pass
    return DEFAULT_SETTINGS.copy()


def save_sheet_settings(data):
    """Saves updated settings to sheet_settings.json and invalidates sync cache."""
    current = get_sheet_settings()
    current.update(data)
    try:
        with open(SETTINGS_FILE_PATH, 'w', encoding='utf-8') as f:
            json.dump(current, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"Error saving sheet_settings.json: {e}")
        return False

    cache.delete(SUMMARY_CACHE_KEY)
    cache.delete("sheet_today_calls_summary_v5")
    cache.delete("sheet_today_calls_summary_v4")
    cache.delete("cached_column_calls_v4")
    cache.delete(f"sheet_tabs_meta_{SHEET_1_ID}")
    cache.delete(f"sheet_tabs_meta_{SHEET_2_ID}")
    return True


def _normalize_tab_key(name):
    """Normalizes tab names for comparison: lowercase, collapsed spaces, strips leading zeros from numbers (04-dec-26 -> 4-dec-26)."""
    s = str(name or '').strip().lower()
    s = re.sub(r'\b0+(\d+)', r'\1', s)
    s = re.sub(r'\s+', ' ', s)
    return s


def _build_tab_candidates(tab_name):
    """Generates normalized candidate strings for matching a requested tab name (handling 04-dec-26 vs 4-dec-26, missing -26, etc.)."""
    raw = str(tab_name or '').strip()
    norm = _normalize_tab_key(raw)
    candidates = [norm]

    # Strip / add '-26' (or current 2-digit year suffix)
    no_year = re.sub(r'-\d{2}$', '', norm)
    if no_year != norm:
        candidates.append(no_year)
    else:
        yr = timezone.localtime().strftime('%y')
        candidates.append(f"{norm}-{yr}")

    # Day/month permutations (e.g. '4-dec' -> 'dec 4', '4 dec', 'dec-4')
    parts = no_year.split('-')
    if len(parts) == 2:
        d, m = parts[0].strip(), parts[1].strip()
        candidates.extend([
            f"{m} {d}",
            f"{d} {m}",
            f"{m}-{d}",
            f"{d}-{m}",
        ])

    seen = set()
    return [c for c in candidates if c and not (c in seen or seen.add(c))]


def fetch_sheet_tabs(sheet_id, timeout=12, force=False):
    """
    Fetches the list of (tab_name, gid) tuples from Google Sheets /htmlview.
    Cached for 60 seconds unless force=True, with a 1-hour backup cache on transient errors.
    """
    meta_cache_key = f"sheet_tabs_meta_{sheet_id}"
    backup_cache_key = f"sheet_tabs_backup_{sheet_id}"
    if not force:
        cached_tabs = cache.get(meta_cache_key)
        if cached_tabs is not None:
            return cached_tabs

    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/htmlview"
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                }
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                html = response.read().decode('utf-8', errors='ignore')
            tabs = re.findall(
                r'items\.push\(\{name:\s*"([^"]+)",\s*pageUrl:\s*"[^"]+",\s*gid:\s*"([^"]+)"',
                html
            )
            if tabs:
                cache.set(meta_cache_key, tabs, 60)
                cache.set(backup_cache_key, tabs, 3600)
                return tabs
        except Exception:
            continue

    return cache.get(backup_cache_key) or []


def resolve_tab_gid(sheet_id, tab_name, timeout=12, force=False):
    """
    Resolves a tab name (e.g. '04-dec-26' or '4-dec-26') to its exact (actual_name, gid)
    using the real Google Sheet tab list so gviz/tq never silently falls back to tab 0.
    """
    tabs = fetch_sheet_tabs(sheet_id, timeout=timeout, force=force)
    if not tabs:
        return None, None, []

    candidates = _build_tab_candidates(tab_name)
    norm_map = {}
    for actual_name, gid in tabs:
        key = _normalize_tab_key(actual_name)
        norm_map[key] = (actual_name, gid)

    for cand in candidates:
        if cand in norm_map:
            matched_name, matched_gid = norm_map[cand]
            return matched_name, matched_gid, tabs

    # If not found in cached tab list, force-refresh once in case a new tab was just added
    if not force:
        fresh_tabs = fetch_sheet_tabs(sheet_id, timeout=timeout, force=True)
        if fresh_tabs:
            fresh_map = {_normalize_tab_key(n): (n, g) for n, g in fresh_tabs}
            for cand in candidates:
                if cand in fresh_map:
                    matched_name, matched_gid = fresh_map[cand]
                    return matched_name, matched_gid, fresh_tabs
            return None, None, fresh_tabs

    return None, None, tabs


def fetch_sheet_csv_by_gid(sheet_id, gid, timeout=10):
    """Downloads CSV data directly by exact GID so Google Sheets never returns a wrong fallback tab."""
    try:
        gid_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
        req = urllib.request.Request(
            gid_url,
            headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Accept': 'text/csv,text/plain,*/*'
            }
        )
        with urllib.request.urlopen(req, timeout=timeout) as response:
            content = response.read().decode('utf-8', errors='ignore')
            reader = list(csv.reader(io.StringIO(content)))
            if reader and len(reader) > 0:
                return reader
    except Exception:
        pass
    return []


def fetch_sheet_csv_by_tab_name(sheet_id, tab_name, timeout=12, custom_gid=None, force=False):
    """
    Downloads CSV data for a specific tab name from Google Sheet.
    Resolves the real GID from the sheet's tab list (handling '04-dec-26' <-> '4-dec-26')
    so Google Sheets never silently returns tab 0 ('Nov 13-25' / 'Feb 9-26') when a tab is missing.
    """
    if custom_gid:
        rows = fetch_sheet_csv_by_gid(sheet_id, custom_gid, timeout=timeout)
        if rows:
            return rows

    _matched_name, matched_gid, _tabs = resolve_tab_gid(sheet_id, tab_name, timeout=timeout, force=force)
    if matched_gid:
        return fetch_sheet_csv_by_gid(sheet_id, matched_gid, timeout=timeout)

    return []


def lookup_column_value(column_map, field_name, default=None):
    """Looks up a value in a column-keyed dict, with case-insensitive whitespace-trimmed fallback."""
    if not field_name or not column_map:
        return default
    if field_name in column_map:
        return column_map[field_name]
    target = str(field_name).strip().lower()
    for col, val in column_map.items():
        if str(col).strip().lower() == target:
            return val
    return default


def lookup_column_calls(column_counts, field_name):
    """Looks up call count for a mapped field name, with case-insensitive whitespace-trimmed fallback."""
    return lookup_column_value(column_counts, field_name, default=0)


def parse_raw_column_calls_detailed(rows):
    """
    Counts non-empty phone rows under each column in Row 1 and computes a
    compact digest of the column's entries to detect any new number added at top or bottom.
    """
    if not rows or len(rows) < 1:
        return {}, [], {}

    header_row = rows[0]
    raw_counts = {}
    ordered_headers = []
    last_values = {}

    for col_idx, header in enumerate(header_row):
        header_str = str(header).strip()
        if not header_str:
            continue

        ordered_headers.append(header_str)
        entries = []
        for row in rows[1:]:
            if col_idx < len(row):
                val = str(row[col_idx]).strip()
                if val and val not in ('-', 'N/A', 'NONE', 'NULL', header_str):
                    entries.append(val)

        raw_counts[header_str] = len(entries)
        if entries:
            digest = hashlib.md5('\n'.join(entries).encode('utf-8')).hexdigest()
            last_values[header_str] = f"md5:{digest}"
        else:
            last_values[header_str] = ''

    return raw_counts, ordered_headers, last_values


def parse_raw_column_calls(rows):
    """Counts non-empty phone rows under each column in Row 1."""
    raw_counts, ordered_headers, _last_values = parse_raw_column_calls_detailed(rows)
    return raw_counts, ordered_headers


def update_column_activity_timestamps(tab_name, raw_counts, last_values):
    """
    Compares freshly fetched sheet column counts/values against PostgreSQL baseline.
    - First time a column is seen on a tab: stores baseline with last_entry_at=None (no fake timestamp).
    - Whenever a new mobile number is entered (count increases or latest entry changes): stamps last_entry_at=now.
    """
    if not raw_counts:
        return
    try:
        from .models import SheetColumnActivity
        tab_key = _normalize_tab_key(tab_name)
        now = timezone.now()
        existing = {
            obj.column_name: obj
            for obj in SheetColumnActivity.objects.filter(tab_name=tab_key)
        }

        to_create = []
        to_update = []

        for col, cnt in raw_counts.items():
            col_key = str(col).strip().lower()
            if not col_key:
                continue
            latest_val = str(last_values.get(col, '') or '').strip()[:150]
            obj = existing.get(col_key)

            if obj is None:
                to_create.append(SheetColumnActivity(
                    tab_name=tab_key,
                    column_name=col_key,
                    last_count=cnt,
                    last_value=latest_val,
                    last_entry_at=None,
                ))
            else:
                changed = False
                if cnt == 0:
                    if obj.last_count != 0 or obj.last_value != '' or obj.last_entry_at is not None:
                        obj.last_count = 0
                        obj.last_value = ''
                        obj.last_entry_at = None
                        changed = True
                elif cnt > obj.last_count or (
                    cnt == obj.last_count and latest_val and obj.last_value.startswith('md5:') and latest_val != obj.last_value
                ):
                    obj.last_count = cnt
                    obj.last_value = latest_val
                    obj.last_entry_at = now
                    changed = True
                elif cnt < obj.last_count or (not obj.last_value.startswith('md5:') and latest_val):
                    obj.last_count = cnt
                    obj.last_value = latest_val
                    changed = True

                if changed:
                    to_update.append(obj)

        if to_create:
            SheetColumnActivity.objects.bulk_create(to_create, ignore_conflicts=True)
        if to_update:
            SheetColumnActivity.objects.bulk_update(to_update, ['last_count', 'last_value', 'last_entry_at'])
    except Exception as e:
        print(f"SheetColumnActivity update skipped: {e}")


def get_saved_column_entry_times(tab_name, column_names=None):
    """Returns dict of {column_name: iso_timestamp} for columns with recorded new entries on this tab."""
    result = {}
    try:
        from .models import SheetColumnActivity
        tab_key = _normalize_tab_key(tab_name)
        db_times = {
            obj.column_name: obj.last_entry_at.isoformat()
            for obj in SheetColumnActivity.objects.filter(tab_name=tab_key, last_entry_at__isnull=False)
        }
        if column_names:
            for col in column_names:
                iso = db_times.get(str(col).strip().lower())
                if iso:
                    result[col] = iso
        else:
            result.update(db_times)
    except Exception:
        pass
    return result


def get_column_call_counts():
    """Returns raw call counts dictionary for all known sheet columns."""
    summary = sync_today_calls_from_sheets(force=False)
    return summary.get('column_call_counts', FALLBACK_COLUMN_CALLS)


def sync_today_calls_from_sheets(force=False, quick=False):
    """
    Main sync engine:
    1. Reads active tab name (e.g. '25-nov-26').
    2. Downloads and counts calls for each column.
    3. Resolves each client campaign's calls directly from its mapped sheet field.
    """
    cache_key = SUMMARY_CACHE_KEY
    if not force:
        cached = cache.get(cache_key)
        if cached:
            return cached
        if quick:
            # Fast return for initial page render: load immediately without blocking HTTP calls
            settings_data = get_sheet_settings()
            active_tab_name = (
                settings_data.get('active_tab') or
                settings_data.get('sheet1_tab_override') or
                settings_data.get('today_tab') or
                get_today_tab_name()
            ).strip()
            return {
                'active_tab_name': active_tab_name,
                'today_tab': active_tab_name,
                'tab_mode': 'manual',
                'sheet_connected': False,
                'available_columns': [
                    'DE pulkit', 'de anshu', 'de salm',
                    'AT pulkit', 'IT pulkit', 'CH pulkit',
                    'uk mj', 'us mj', 'us maxy',
                    'BE ARUN', 'ms ARUN'
                ],
                'column_call_counts': FALLBACK_COLUMN_CALLS.copy(),
                'column_entry_times': get_saved_column_entry_times(active_tab_name),
                'client_mappings': settings_data.get('client_mappings', {}),
                'is_locked': settings_data.get('is_locked', True),
                'recent_tabs': get_recent_tab_names(10)
            }

    settings_data = get_sheet_settings()
    active_tab_name = (
        settings_data.get('active_tab') or
        settings_data.get('sheet1_tab_override') or
        settings_data.get('today_tab') or
        get_today_tab_name()
    ).strip()
    tab_mode = settings_data.get('tab_mode', 'manual')
    today_tab = active_tab_name

    is_locked = settings_data.get('is_locked', True)
    client_mappings = settings_data.get('client_mappings', {})

    # Resolve real GIDs once so we fetch the exact tab (e.g. '04-dec-26' -> '4-dec-26') and get actual recent tabs
    matched_name1, matched_gid1, tabs1 = resolve_tab_gid(SHEET_1_ID, active_tab_name, force=force)
    matched_name2, matched_gid2, tabs2 = resolve_tab_gid(SHEET_2_ID, active_tab_name, force=force)

    rows_sheet1 = fetch_sheet_csv_by_gid(SHEET_1_ID, matched_gid1, timeout=10) if matched_gid1 else []
    rows_sheet2 = fetch_sheet_csv_by_gid(SHEET_2_ID, matched_gid2, timeout=10) if matched_gid2 else []

    sheet1_connected = len(rows_sheet1) > 0
    sheet2_connected = len(rows_sheet2) > 0
    sheet_connected = sheet1_connected or sheet2_connected

    # Parse columns and latest entries
    raw_counts1, headers1, last_vals1 = parse_raw_column_calls_detailed(rows_sheet1)
    raw_counts2, headers2, last_vals2 = parse_raw_column_calls_detailed(rows_sheet2)

    resolved_display_tab = matched_name1 or matched_name2 or active_tab_name

    # Update DB entry timestamps ONLY for sheets that actually connected cleanly
    if sheet1_connected:
        update_column_activity_timestamps(resolved_display_tab, raw_counts1, last_vals1)
    if sheet2_connected:
        update_column_activity_timestamps(resolved_display_tab, raw_counts2, last_vals2)

    # Combined column call counts
    combined_column_counts = {col: 0 for col in AVAILABLE_SHEET_COLUMNS}
    if sheet_connected:
        if sheet1_connected:
            for col, cnt in raw_counts1.items():
                combined_column_counts[col] = combined_column_counts.get(col, 0) + cnt
        else:
            for col in ['DE pulkit', 'CH pulkit', 'AT pulkit', 'IT pulkit']:
                combined_column_counts[col] = FALLBACK_COLUMN_CALLS.get(col, 0)

        if sheet2_connected:
            for col, cnt in raw_counts2.items():
                combined_column_counts[col] = combined_column_counts.get(col, 0) + cnt
        else:
            for col in ['us mj', 'de anshu', 'ms ARUN', 'us maxy', 'uk mj', 'BE ARUN', 'de salm']:
                combined_column_counts[col] = FALLBACK_COLUMN_CALLS.get(col, 0)
    else:
        combined_column_counts = FALLBACK_COLUMN_CALLS.copy()

    all_available_columns = list(dict.fromkeys(headers1 + headers2 + AVAILABLE_SHEET_COLUMNS))
    column_entry_times = get_saved_column_entry_times(resolved_display_tab, all_available_columns)

    # Build per-campaign calls using client_mappings (with case-insensitive fallback)
    campaign_calls = {}
    for country_id, field_name in client_mappings.items():
        campaign_calls[country_id] = lookup_column_calls(combined_column_counts, field_name)

    summary = {
        'sheet_connected': sheet_connected,
        'tab_mode': tab_mode,
        'active_tab_name': resolved_display_tab,
        'today_tab': resolved_display_tab,
        'sheet1_gid': matched_gid1 or '0',
        'sheet2_gid': matched_gid2 or '0',
        'recent_tabs': get_recent_tab_names(10, extra_sheet_tabs=tabs1 or tabs2),
        'available_columns': all_available_columns,
        'column_call_counts': combined_column_counts,
        'column_entry_times': column_entry_times,
        'client_mappings': client_mappings,
        'campaign_calls': campaign_calls,
        'is_locked': is_locked,
    }

    cache.set(cache_key, summary, 30)
    return summary
