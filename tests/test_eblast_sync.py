import importlib.util
import io
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
ac = types.ModuleType("activecampaign")
at = types.ModuleType("airtable")
with patch.dict(sys.modules, {"activecampaign": ac, "airtable": at}):
    spec = importlib.util.spec_from_file_location("eblast_under_test", ROOT / "sync_campaigns.py")
    sync = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync)


class EblastSyncTests(unittest.TestCase):
    def setUp(self):
        self.record = {"id": "record1", "fields": {
            "Advertiser": "Example ", "Date": "2026-12-01", "Site": ["Berkeleyside"],
            "Placement": ["Dedicated Eblast"], "Notes": "Keep these notes"}}
        self.campaign = {"id": "42", "status": "5", "sdate": "2026-12-01T10:00:00-08:00",
                         "name": "Dedicated Eblast_Example_12.1.26", "send_amt": "100", "opens": "50", "linkclicks": "0"}
        ac.get_all_campaigns = Mock(return_value=[self.campaign])
        ac.is_dedicated_eblast = lambda c: c["name"].startswith("Dedicated Eblast_")
        ac.extract_advertiser = lambda c: c["name"].split("_", 2)[1]
        ac.get_send_date = lambda c: c.get("sdate", "")[:10] or None
        ac.get_campaign_lists = Mock(return_value={"campaignLists": [{"name": "Berkeleyside Sponsored Content Emails"}]})
        ac.get_campaign_message = Mock(return_value={"subject": "The subject", "messageid": "7"})
        ac.get_list = Mock(return_value={"list": {"name": "Berkeleyside Sponsored Content Emails"}})
        at.get_all_records = Mock(return_value=[self.record])
        self.fields = dict(self.record["fields"])
        at.table = types.SimpleNamespace(get=Mock(side_effect=lambda _: {"fields": dict(self.fields)}))
        at.update_record = Mock(side_effect=lambda _, fields: self.fields.update(fields))

    def run_sync(self, write=True):
        with redirect_stdout(io.StringIO()):
            return sync.run_sync(date(2026, 11, 30), date(2026, 12, 6), write)

    def test_completed_week_stable_across_late_run_and_year_boundary(self):
        for day in (7, 8, 13):
            self.assertEqual(sync.completed_week(date(2026, 12, day)), (date(2026, 11, 30), date(2026, 12, 6)))
        self.assertEqual(sync.completed_week(date(2027, 1, 4)), (date(2026, 12, 28), date(2027, 1, 3)))

    def test_draft_does_not_write_even_with_send_date_and_metrics(self):
        self.campaign["status"] = "1"
        self.assertEqual(self.run_sync(), 0)
        at.update_record.assert_not_called()
        ac.get_campaign_message.assert_not_called()

    def test_zero_sends_held_instead_of_overwriting(self):
        self.campaign["send_amt"] = "0"
        self.assertEqual(self.run_sync(), 1)
        at.update_record.assert_not_called()

    def test_missing_or_negative_metrics_held(self):
        for key in ("send_amt", "opens", "linkclicks"):
            with self.subTest(key=key):
                original = self.campaign.pop(key)
                self.assertEqual(self.run_sync(), 1)
                self.campaign[key] = original
        self.campaign["opens"] = "-1"
        self.assertEqual(self.run_sync(), 1)
        at.update_record.assert_not_called()

    def test_outside_window_and_invalid_dates_do_not_write(self):
        for value in ("2026-11-29", "2026-12-07", "0000-00-00", ""):
            self.campaign["sdate"] = value
            self.assertEqual(self.run_sync(), 0)
        at.update_record.assert_not_called()

    def test_verified_write_keeps_insertion_and_notes(self):
        self.assertEqual(self.run_sync(), 0)
        written = at.update_record.call_args.args[1]
        self.assertEqual(written["Subscribers"], 100)
        self.assertEqual(written["Total Clicks"], 0)
        self.assertEqual(written["Notes"], "Keep these notes\nSubject: The subject")
        self.assertNotIn("Date", written)
        self.assertGreaterEqual(at.table.get.call_count, 2)

    def test_dry_run_never_writes(self):
        self.assertEqual(self.run_sync(False), 0)
        at.update_record.assert_not_called()

    def test_readback_mismatch_fails_run(self):
        at.update_record.side_effect = None
        self.assertEqual(self.run_sync(), 1)

    def test_airtable_error_fails_run(self):
        at.update_record.side_effect = RuntimeError("network")
        self.assertEqual(self.run_sync(), 1)

    def test_duplicate_records_are_not_chosen(self):
        at.get_all_records.return_value.append({"id": "record2", "fields": dict(self.record["fields"])})
        self.assertEqual(self.run_sync(), 1)
        at.update_record.assert_not_called()

    def test_same_record_in_multiple_campaigns_is_held(self):
        ac.get_all_campaigns.return_value.append(dict(self.campaign, id="43"))
        self.assertEqual(self.run_sync(), 1)
        at.update_record.assert_not_called()

    def test_planned_date_fallback_only_if_unique_and_close(self):
        self.record["fields"]["Date"] = "2026-11-30"
        self.campaign["name"] = "Dedicated Eblast_Example_11.30.26"
        matches, _ = sync.resolve_match([self.record], self.campaign, ["Berkeleyside Sponsored Content Emails"])
        self.assertEqual(len(matches), 1)
        self.campaign["name"] = "Dedicated Eblast_Example_11.1.26"
        matches, _ = sync.resolve_match([self.record], self.campaign, ["Berkeleyside Sponsored Content Emails"])
        self.assertEqual(matches, [])

    def test_actual_and_planned_match_conflict_is_held(self):
        other = {"id": "record2", "fields": dict(self.record["fields"], Date="2026-11-30")}
        self.campaign["name"] = "Dedicated Eblast_Example_11.30.26"
        matches, _ = sync.resolve_match([self.record, other], self.campaign, ["Berkeleyside Sponsored Content Emails"])
        self.assertEqual(len(matches), 2)

    def test_multiple_publications_are_not_silently_picked(self):
        matches, site = sync.find_airtable_match([self.record], "Example", "2026-12-01", list(sync.SITE_MAPPING)[:2])
        self.assertIsNone(site)
        self.assertEqual(matches, [])

    def test_list_relationship_without_name_resolves_list(self):
        ac.get_campaign_lists.return_value = {"campaignLists": [{"list": "3"}]}
        self.assertEqual(sync.get_list_names("42"), ["Berkeleyside Sponsored Content Emails"])

    def test_metadata_failure_prevents_partial_write(self):
        ac.get_campaign_message.side_effect = RuntimeError("unavailable")
        self.assertEqual(self.run_sync(), 1)
        at.update_record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
