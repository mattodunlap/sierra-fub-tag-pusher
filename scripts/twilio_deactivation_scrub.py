#!/usr/bin/env python3
"""Twilio Deactivations scrub — FREE.

Pulls last N days of deactivated US phones from Twilio, intersects with
FUB Lead-stage phones, flags matches as Invalid in FUB AND tags them
BAD_PHONE_DEACTIVATED in Sierra (when the lead is mapped to a Sierra ID
via sourceUrl).

Architecture: we never store the full Twilio set (~520K phones/day,
unbounded if we keep history). Instead we load the FUB phone universe
first (~8,300 phones) then for each Twilio daily list, intersect on the
fly and only record matches.

Twilio format: '17655551234' (11-digit, no +). We strip the leading 1
and compare on bare 10-digit US.

Usage:
  python3 twilio_deactivation_scrub.py --lookback-days 90 --dry-run
  python3 twilio_deactivation_scrub.py --lookback-days 365 --live
  python3 twilio_deactivation_scrub.py --lookback-days 2 --live    # daily incremental
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

ROOT = Path(os.environ.get('AUTOMATION_ROOT', '/home/matthew/automation'))
_env_path = ROOT / '.env'
if not _env_path.exists() and Path('.env').exists():
    _env_path = Path('.env')
for _line in _env_path.read_text().splitlines():
    if _line.strip() and not _line.startswith('#') and '=' in _line:
        _k, _, _v = _line.partition('=')
        os.environ.setdefault(_k.strip(), _v.strip())

TWILIO_AUTH = (
    os.environ['TWILIO_API_KEY_SID'],
    os.environ['TWILIO_API_KEY_SECRET'],
)
FUB_AUTH = (os.environ['FUB_API_KEY'], '')
FUB_BASE = 'https://api.followupboss.com/v1'

SIERRA_REST = 'https://api.sierrainteractivedev.com'
SIERRA_HEADERS = {'Sierra-ApiKey': os.environ['SIERRA_API_KEY']}
SIERRA_BAD_PHONE_TAG = 'BAD_PHONE_DEACTIVATED'

MATCHES_FILE = ROOT / 'chatbot' / 'corpus' / 'twilio_deactivation_matches.json'
LOG_FILE = ROOT / 'logs' / 'twilio_deactivation_scrub.log'
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)


def log(msg):
    line = f'[{datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] {msg}'
    print(line, flush=True)
    with LOG_FILE.open('a') as f: f.write(line + '\n')


def normalize_us_digits(phone: str) -> str | None:
    """Returns 10-digit US phone, no country code, no formatting.
    None if not parseable as US."""
    digits = re.sub(r'\D', '', phone or '')
    if len(digits) == 11 and digits.startswith('1'):
        return digits[1:]
    if len(digits) == 10:
        return digits
    return None


SIERRA_ID_RE = re.compile(r'lead-detail\.aspx\?id=(\d+)', re.I)

def extract_sierra_id(person: dict) -> int | None:
    """Parse Sierra lead ID out of FUB person's sourceUrl."""
    for k in ('sourceUrl', 'sourceURL', 'sierraUrl'):
        v = person.get(k)
        if v:
            m = SIERRA_ID_RE.search(str(v))
            if m: return int(m.group(1))
    for k, v in person.items():
        if 'sierra' in k.lower() and v:
            m = SIERRA_ID_RE.search(str(v))
            if m: return int(m.group(1))
            if str(v).isdigit():
                return int(v)
    return None


# ---------- Twilio Deactivations API ----------

def fetch_deactivated_digits_for_day(day_iso: str) -> set[str]:
    """Returns set of 10-digit US phones deactivated on that day."""
    r = requests.get('https://messaging.twilio.com/v1/Deactivations',
                     params={'Date': day_iso},
                     auth=TWILIO_AUTH, timeout=30, allow_redirects=False)
    url = None
    if r.status_code in (302, 307) and r.headers.get('Location'):
        url = r.headers.get('Location')
    elif r.status_code == 200:
        try:
            data = r.json()
            url = data.get('redirect_to') or data.get('redirectTo')
        except Exception:
            txt = r.text.strip()
            if txt and txt.split('\n', 1)[0].strip().isdigit():
                return _parse_twilio_phone_list(txt)
            return set()
    elif r.status_code == 404:
        return set()
    else:
        log(f'  {day_iso}: HTTP {r.status_code}: {r.text[:120]}')
        return set()

    if not url:
        return set()
    try:
        rr = requests.get(url, timeout=60)
        if rr.status_code != 200:
            log(f'  {day_iso}: s3 HTTP {rr.status_code}')
            return set()
        return _parse_twilio_phone_list(rr.text)
    except Exception as e:
        log(f'  {day_iso}: s3 fetch err: {e}')
        return set()


def _parse_twilio_phone_list(text: str) -> set[str]:
    """Twilio gives '17655551234' per line. Return 10-digit set."""
    out = set()
    for line in text.split('\n'):
        d = normalize_us_digits(line.strip())
        if d:
            out.add(d)
    return out


# ---------- FUB ----------

def get_lead_stage_people(all_stages: bool = False):
    """Paginate FUB by date-window. Default: stageId=2 (Lead). With all_stages=True,
    scrubs every stage (Junk, Deadpool, Cold, etc.). Returns full person dicts."""
    out = []
    import datetime as dt
    start = dt.datetime(2020, 1, 1)
    end = dt.datetime.utcnow() + dt.timedelta(days=1)
    cursor = start
    while cursor < end:
        nxt = cursor + dt.timedelta(days=30)
        off = 0
        while off < 2000:
            params = {
                'createdAfter': cursor.strftime('%Y-%m-%d'),
                'createdBefore': nxt.strftime('%Y-%m-%d'),
                'limit': 100, 'offset': off, 'fields': 'allFields',
            }
            if not all_stages:
                params['stageId'] = 2
            r = requests.get(f'{FUB_BASE}/people', auth=FUB_AUTH, params=params, timeout=30)
            if r.status_code != 200:
                log(f'  FUB people window {cursor.date()}: HTTP {r.status_code}')
                break
            batch = r.json().get('people') or []
            if not batch: break
            out.extend(batch)
            if len(batch) < 100: break
            off += 100
        cursor = nxt
    return out


def update_phone_status_in_fub(pid: int, phones: list, deactivated_digits: set) -> int:
    """Mark matching phones as Invalid. Returns count of phones changed, -1 on failure."""
    new_phones = []
    changed = 0
    for ph in phones or []:
        d = normalize_us_digits(ph.get('value'))
        if d and d in deactivated_digits:
            if (ph.get('status') or '').lower() != 'invalid':
                ph = {**ph, 'status': 'Invalid'}
                changed += 1
        new_phones.append(ph)
    if not changed:
        return 0
    r = requests.put(f'{FUB_BASE}/people/{pid}', auth=FUB_AUTH,
                     json={'phones': new_phones}, timeout=20)
    return changed if r.status_code == 200 else -1


# ---------- Sierra ----------

def set_sierra_phone_status(sierra_id: int, status: str = 'WrongNumber') -> tuple[bool, str]:
    """Set Sierra phoneStatus enum on a lead. PUT is a partial update —
    only the fields we send get modified. Valid enum values include:
    WrongNumber, DoNotCall, TalkingToProspect (and more). For deactivated
    phones we use WrongNumber so Sierra's UI shows the lead as bad-number
    and the dialer skips them."""
    try:
        r = requests.put(
            f'{SIERRA_REST}/leads/{sierra_id}',
            headers={**SIERRA_HEADERS, 'Content-Type': 'application/json'},
            json={'phoneStatus': status},
            timeout=20,
        )
        if r.status_code == 200 and (r.json() or {}).get('success'):
            return True, 'ok'
        return False, f'HTTP {r.status_code}: {r.text[:120]}'
    except Exception as e:
        return False, f'err: {e}'


# Backwards-compat alias for any callers that still expect the old name
add_sierra_tag = set_sierra_phone_status


# ---------- Main ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--lookback-days', type=int, default=90)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--live', action='store_true')
    ap.add_argument('--skip-sierra', action='store_true', help="Only flag FUB, skip Sierra side")
    ap.add_argument('--all-stages', action='store_true', help="Scrub ALL FUB stages, not just Lead")
    args = ap.parse_args()
    write = args.live and not args.dry_run

    log(f'=== Twilio deactivation scrub start '
        f'(lookback={args.lookback_days}d, mode={"LIVE" if write else "DRY"}) ===')

    # Step 1: load FUB phone universe ONCE
    scope = "ALL stages" if args.all_stages else "Lead stage only"
    log(f'Step 1: pulling FUB contacts ({scope})…')
    t0 = time.time()
    people = get_lead_stage_people(all_stages=args.all_stages)
    log(f'  got {len(people)} Lead-stage contacts ({time.time()-t0:.1f}s)')

    # Build phone → person index
    phone_to_people = {}  # digit10 → [(pid, phones, person)]
    for p in people:
        for ph in p.get('phones') or []:
            d = normalize_us_digits(ph.get('value'))
            if d:
                phone_to_people.setdefault(d, []).append(p)
    fub_phone_set = set(phone_to_people.keys())
    log(f'  unique 10-digit phones in Lead stage: {len(fub_phone_set)}')

    # Step 2: walk Twilio deactivations day by day, intersect with FUB set
    log(f'Step 2: scanning Twilio deactivations for last {args.lookback_days} days…')
    today = datetime.date.today()
    matched = {}   # 10-digit phone → date_deactivated_iso (earliest)
    for n in range(1, args.lookback_days + 1):
        day = today - datetime.timedelta(days=n)
        key = day.isoformat()
        t0 = time.time()
        twilio_day_set = fetch_deactivated_digits_for_day(key)
        elapsed = time.time() - t0
        hits = fub_phone_set & twilio_day_set
        for d in hits:
            matched.setdefault(d, key)
        if n % 10 == 0 or hits or n == args.lookback_days:
            log(f'  day {key}: {len(twilio_day_set):>7,} deactivations, '
                f'{len(hits)} hits on our set (running total matched={len(matched)}) '
                f'[{elapsed:.1f}s]')
        time.sleep(0.05)

    if not matched:
        log('  no matches found in Twilio deactivation window — nothing to flag')
        return

    # Save matched set for audit
    MATCHES_FILE.parent.mkdir(parents=True, exist_ok=True)
    MATCHES_FILE.write_text(json.dumps(matched, indent=2))
    log(f'  matched set saved → {MATCHES_FILE}')

    # Step 3: apply flags in FUB + Sierra
    log(f'Step 3: flagging {len(matched)} matched phones in FUB{"" if args.skip_sierra else " and Sierra"}…')
    matched_set = set(matched.keys())
    affected_people = []
    seen_pids = set()
    for d in matched_set:
        for p in phone_to_people.get(d, []):
            if p['id'] not in seen_pids:
                seen_pids.add(p['id'])
                affected_people.append(p)
    log(f'  affected unique people: {len(affected_people)}')

    n_phones_flagged_fub = 0
    n_fub_failed = 0
    n_sierra_tagged = 0
    n_sierra_failed = 0
    n_no_sierra_id = 0
    sierra_err_samples = []

    for i, p in enumerate(affected_people, 1):
        phones = p.get('phones') or []
        if write:
            result = update_phone_status_in_fub(p['id'], phones, matched_set)
            if result > 0:
                n_phones_flagged_fub += result
            elif result < 0:
                n_fub_failed += 1
        else:
            n_phones_flagged_fub += sum(
                1 for ph in phones
                if normalize_us_digits(ph.get('value')) in matched_set
                and (ph.get('status') or '').lower() != 'invalid'
            )

        if not args.skip_sierra:
            sierra_id = extract_sierra_id(p)
            if not sierra_id:
                n_no_sierra_id += 1
            elif write:
                ok, info = add_sierra_tag(sierra_id)
                if ok:
                    n_sierra_tagged += 1
                else:
                    n_sierra_failed += 1
                    if len(sierra_err_samples) < 5:
                        sierra_err_samples.append(f'sid={sierra_id}: {info}')
            else:
                n_sierra_tagged += 1

        if i % 200 == 0:
            log(f'  flagged {i}/{len(affected_people)}… '
                f'fub_phones={n_phones_flagged_fub} sierra_tagged={n_sierra_tagged}')
        if write:
            time.sleep(0.04)

    log(f'\n=== DONE ===')
    log(f'Lookback days: {args.lookback_days}')
    log(f'FUB Lead-stage unique phones scanned: {len(fub_phone_set)}')
    log(f'Matched phones in Twilio deactivation window: {len(matched)}')
    log(f'Affected unique people: {len(affected_people)}')
    log(f'FUB phones flagged Invalid: {n_phones_flagged_fub}'
        f'{" (DRY RUN — no writes)" if not write else ""}')
    if n_fub_failed: log(f'FUB updates failed: {n_fub_failed}')
    if not args.skip_sierra:
        log(f'Sierra leads phoneStatus → WrongNumber: {n_sierra_tagged}'
            f'{" (DRY RUN)" if not write else ""}')
        if n_no_sierra_id:
            log(f'Matched leads with no Sierra ID (FUB-only): {n_no_sierra_id}')
        if n_sierra_failed:
            log(f'Sierra phoneStatus update failed: {n_sierra_failed}')
            for s in sierra_err_samples:
                log(f'   sample: {s}')


if __name__ == '__main__':
    main()
