"""Match sent dedicated eblasts to existing insertions and verify every write."""
import argparse
from collections import Counter
from datetime import date, datetime, timedelta
import re
from zoneinfo import ZoneInfo

import activecampaign
import airtable

SITE_MAPPING = {
    "Berkeleyside Sponsored Content Emails": "Berkeleyside",
    "Oaklandside Sponsored Content Emails": "The Oaklandside",
    "Richmondside Sponsored Content Emails": "Richmondside",
    "Nosh Sponsored Content Emails": "Nosh",
}


def completed_week(today=None):
    today = today or datetime.now(ZoneInfo("America/Los_Angeles")).date()
    start = today - timedelta(days=today.weekday() + 7)
    return start, start + timedelta(days=6)


def as_list(value):
    return [value] if isinstance(value, str) else (value or [])


def get_list_names(campaign_id):
    data = activecampaign.get_campaign_lists(campaign_id)
    names = []
    for relationship in data.get("campaignLists", []):
        name = relationship.get("name")
        if not name and relationship.get("list"):
            name = activecampaign.get_list(relationship["list"]).get("list", {}).get("name")
        if name:
            names.append(name)
    return list(dict.fromkeys(names))


def find_airtable_match(records, advertiser, send_date, list_names):
    sites = {SITE_MAPPING[name] for name in list_names if name in SITE_MAPPING}
    if len(sites) != 1:
        return [], None
    site = sites.pop()
    matches = []
    for record in records:
        fields = record.get("fields", {})
        if (str(fields.get("Advertiser") or "").strip() == str(advertiser or "").strip()
            and fields.get("Date") == send_date
            and site in as_list(fields.get("Site"))
            and "Dedicated Eblast" in as_list(fields.get("Placement"))):
            matches.append(record)
    return matches, site


def campaign_date(campaign):
    value = activecampaign.get_send_date(campaign)
    try:
        return date.fromisoformat(value) if value else None
    except (ValueError, TypeError):
        return None


def validated_metrics(campaign):
    """Missing fields are unknown, never silently converted into zeroes."""
    raw = [campaign.get(key) for key in ("send_amt", "opens", "linkclicks")]
    if any(value is None or value == "" or isinstance(value, bool) for value in raw):
        return None
    try:
        numbers = [int(value) for value in raw]
    except (ValueError, TypeError):
        return None
    if numbers[0] <= 0 or any(value < 0 for value in numbers):
        return None
    return dict(zip(("Subscribers", "Total Opens", "Total Clicks"), numbers))


def planned_campaign_date(campaign):
    suffix = str(campaign.get("name") or "").split("_", 2)
    match = re.match(r"(\d{1,2})\.(\d{1,2})\.(\d{2}|\d{4})(?!\d)", suffix[2]) if len(suffix) == 3 else None
    if not match:
        return None
    month, day, year = map(int, match.groups())
    try:
        return date(year + 2000 if year < 100 else year, month, day)
    except ValueError:
        return None


def resolve_match(records, campaign, lists):
    actual = campaign_date(campaign)
    advertiser = activecampaign.extract_advertiser(campaign)
    matches, site = find_airtable_match(records, advertiser, actual.isoformat(), lists)
    planned = planned_campaign_date(campaign)
    # A fallback must be close to the actual send and must identify one record.
    # Conflicting actual/planned matches are held rather than choosing one.
    if planned and planned != actual and abs((actual - planned).days) <= 7:
        fallback, _ = find_airtable_match(records, advertiser, planned.isoformat(), lists)
        matches = list({r["id"]: r for r in matches + fallback}.values())
    return matches, site


def metadata_fields(campaign):
    """Return available metadata without blanking existing notes or URLs."""
    message = activecampaign.get_campaign_message(campaign["id"])
    subject = message.get("subject")
    message_id = campaign.get("message_id") or message.get("messageid") or message.get("message")
    fields = {}
    if isinstance(subject, str) and subject.strip():
        fields["Notes"] = subject
    if str(message_id or "").isdigit() and str(campaign["id"]).isdigit():
        fields["URL"] = ("https://cityside.bluelena.io/index.php?action=social"
                         f"&c={campaign['id']}&m={message_id}")
    return fields


def run_sync(start, end, write=False):
    counts = Counter()
    records = airtable.get_all_records()
    campaigns = activecampaign.get_all_campaigns()
    plan = []
    for campaign in campaigns:
        if not activecampaign.is_dedicated_eblast(campaign):
            continue
        counts["dedicated_campaigns"] += 1
        if str(campaign.get("status")) != "5":
            counts["not_sent"] += 1
            continue
        sent_date = campaign_date(campaign)
        if sent_date is None:
            counts["missing_send_dates"] += 1
            continue
        if not start <= sent_date <= end:
            counts["outside_window"] += 1
            continue
        counts["eligible_campaigns"] += 1
        fields = validated_metrics(campaign)
        if fields is None:
            counts["invalid_metrics"] += 1
            continue
        try:
            lists = get_list_names(campaign["id"])
            matches, site = resolve_match(records, campaign, lists)
            if site is None:
                counts["unknown_sites"] += 1
                continue
            if len(matches) != 1:
                counts["unmatched" if not matches else "multiple_matches"] += 1
                continue
            metadata = metadata_fields(campaign)
            if not metadata.get("Notes") or not metadata.get("URL"):
                counts["metadata_incomplete"] += 1
            plan.append((matches[0], fields, metadata))
        except Exception as exc:
            counts["source_errors"] += 1
            print("Source lookup failed: " + type(exc).__name__)

    targets = Counter(record["id"] for record, _, _ in plan)
    for record, metrics, metadata in plan:
        record_id = record["id"]
        if targets[record_id] != 1:
            counts["conflicting_campaigns"] += 1
            continue
        counts["matched_records"] += 1
        if not write:
            continue
        try:
            current = airtable.table.get(record_id).get("fields", {})
            protected = ("Advertiser", "Date", "Site", "Placement")
            if any(current.get(k) != record["fields"].get(k) for k in protected):
                raise RuntimeError("Insertion changed since matching")
            fields = dict(metrics)
            if metadata.get("URL"):
                fields["URL"] = metadata["URL"]
            if metadata.get("Notes"):
                subject = metadata["Notes"]
                notes = current.get("Notes") or ""
                fields["Notes"] = notes if subject in notes else (
                    notes.rstrip() + "\nSubject: " + subject if notes.strip() else subject)
            airtable.update_record(record_id, fields)
            verified = airtable.table.get(record_id).get("fields", {})
            if not all(verified.get(key) == value for key, value in fields.items()):
                raise RuntimeError("Airtable read-back mismatch")
            if any(verified.get(k) != current.get(k) for k in protected):
                raise RuntimeError("Insertion fields changed during write")
            counts["records_updated"] += 1
            counts["records_verified"] += 1
        except Exception as exc:
            counts["write_or_verification_errors"] += 1
            print("Airtable update/verification failed: " + type(exc).__name__)

    for key in ("dedicated_campaigns", "not_sent", "missing_send_dates", "outside_window",
                "eligible_campaigns", "invalid_metrics", "unknown_sites", "unmatched",
                "multiple_matches", "conflicting_campaigns", "metadata_incomplete", "source_errors",
                "matched_records", "records_updated", "records_verified", "write_or_verification_errors"):
        print(f"{key}: {counts[key]}")
    review = sum(counts[k] for k in ("invalid_metrics", "unknown_sites", "unmatched",
                                    "multiple_matches", "conflicting_campaigns", "metadata_incomplete"))
    if review:
        print(f"::warning::{review} eblast matching/metadata exceptions require review")
    failed = counts["source_errors"] or counts["write_or_verification_errors"]
    if write and counts["eligible_campaigns"] and not counts["records_verified"]:
        failed = True
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", type=date.fromisoformat)
    parser.add_argument("--end-date", type=date.fromisoformat)
    parser.add_argument("--write", action="store_true", help="Enable verified Airtable updates")
    args = parser.parse_args(argv)
    if (args.start_date is None) != (args.end_date is None):
        parser.error("--start-date and --end-date must be supplied together")
    start, end = completed_week() if args.start_date is None else (args.start_date, args.end_date)
    today = datetime.now(ZoneInfo("America/Los_Angeles")).date()
    if start > end or end >= today:
        parser.error("Reporting dates must be ordered and entirely before today")
    print(f"Reporting window: {start} through {end}")
    print("Airtable writes: " + ("ENABLED" if args.write else "DISABLED"))
    return run_sync(start, end, args.write)


if __name__ == "__main__":
    raise SystemExit(main())
