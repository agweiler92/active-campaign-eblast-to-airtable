"""Fail live newsletter runs on failed writes or read-back mismatches."""
import csv
from collections import Counter
from pathlib import Path
import airtable

def main():
    path = Path("newsletter_reporting/newsletter_aggregation_dry_run.csv")
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    counts = Counter(row["write_status"] for row in rows)
    written = [r for r in rows if r["write_status"].startswith("WRITTEN")]
    failed = sum(n for status, n in counts.items() if status.startswith("WRITE FAILED"))
    held = counts["WRITTEN - CLICKS HELD FOR REVIEW"]
    skipped = len(rows) - len(written) - failed
    print(f"Report rows: {len(rows)}")
    print(f"Records updated: {len(written)}")
    print(f"Complete click totals: {counts['WRITTEN']}")
    print(f"Click totals held for review: {held}")
    print(f"Rows skipped for review: {skipped}")
    print(f"Update failures: {failed}")
    verified_count = 0
    for row in written:
        current = airtable.table.get(row["record_id"]).get("fields", {})
        expected = {
            "Subscribers": int(row["proposed_subscribers"]),
            "Total Opens": int(row["proposed_total_opens"]),
        }
        if row["write_status"] == "WRITTEN":
            expected["Total Clicks"] = int(row["proposed_total_clicks"])
            expected["Click Sync Date"] = row["click_sync_date_proposed"]
        if not all(current.get(key) == value for key, value in expected.items()):
            raise SystemExit("Airtable read-back verification failed")
        verified_count += 1
    print(f"Airtable records verified: {verified_count}")
    if failed:
        raise SystemExit("One or more Airtable updates failed")
    if not rows or not written:
        raise SystemExit("No newsletter records were updated; inspection required")
    if held or skipped:
        print("::warning::Some newsletter metrics require review; uncertain metrics were preserved")

if __name__ == "__main__":
    main()
