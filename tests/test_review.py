import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import requests

from main import WorkflowConfig, WorkflowStep, get_default_workflow, run_fix_and_verify
from src.fetcher import BaseFetcher, CrossRefFetcher, SemanticScholarFetcher, track_failures
from src.local_db import LocalConferenceDB
from src.review import corrected_copy, load_entries, write_new

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "two-references.bib"
ONE = b"@misc{draft, title={Undiscoverable Sample}, author={Example, A.}, year={2021}}\n"


class ReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = LocalConferenceDB()
        with redirect_stdout(io.StringIO()):
            if not cls.db.load():
                raise RuntimeError("Bundled local index is missing")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.source = self.folder / "in file.bib"
        self.source.write_bytes(SAMPLE.read_bytes())
        self.report = self.folder / "report.json"
        self.output = self.folder / "separate.bib"

    def run_review(self, offline=True, workflow=None, **paths):
        with patch("main.LocalConferenceDB", return_value=self.db), \
             patch.object(self.db, "load", return_value=True), \
             patch.object(BaseFetcher, "_rate_limit", return_value=0), \
             redirect_stdout(io.StringIO()):
            return run_fix_and_verify(self.source, workflow or get_default_workflow(),
                                      offline=offline, **paths)

    def test_offline_matches_local_record_and_keeps_both_keys(self):
        with patch("main.create_fetchers", side_effect=AssertionError("No clients offline")), \
             patch.object(requests.Session, "request") as network:
            self.run_review(output=self.report, write_bib=self.output)
            network.assert_not_called()
        self.assertEqual(self.source.read_bytes(), SAMPLE.read_bytes())
        rows = json.loads(self.report.read_text())["entries"]
        self.assertEqual([row["status"] for row in rows], ["proposed", "not in local index"])
        raw, entries = load_entries(self.output.read_bytes())
        self.assertEqual([e.key for e in entries], ["chen2018qa", "demoDraft"])
        self.assertEqual(entries[0].year, "2018")
        self.assertIn("{QA}", raw.entries[0]["title"])
        self.assertIn("manual review", raw.entries[1]["note"])

    def test_network_failure_cannot_drop_local_or_unresolved_entry(self):
        with patch.object(requests.Session, "request", side_effect=requests.Timeout):
            rows = self.run_review(offline=False, output=self.report, write_bib=self.output)
        self.assertEqual(rows[1].status, "unavailable")
        self.assertIn("CrossRef", rows[1].unavailable)
        self.assertEqual(self.source.read_bytes(), SAMPLE.read_bytes())
        self.assertEqual(len(load_entries(self.output.read_bytes())[1]), 2)

    def test_valid_empty_response_differs_from_outage(self):
        self.source.write_bytes(ONE)
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"message":{"items":[]}}'
        with patch.object(requests.Session, "request", return_value=response):
            rows = self.run_review(False, WorkflowConfig([WorkflowStep("crossref_title")]))
        self.assertEqual(rows[0].status, "no match")
        self.assertEqual(rows[0].unavailable, [])
        self.assertEqual(list(self.folder.iterdir()), [self.source])

    def test_crossref_online_only_year_and_semantic_doi(self):
        record = CrossRefFetcher()._parse({"title": ["Example"], "published": {"date-parts": [[2018]]}})
        self.assertEqual(record.year, "2018")
        with patch("requests.get") as fetch:
            fetch.return_value.json.return_value = {"data": [{"title": "Example", "externalIds": {"DOI": "10.1234/a"}}]}
            self.assertEqual(SemanticScholarFetcher().search_by_title("Example").doi, "10.1234/a")

    def test_bad_server_payload_and_rate_limit_are_not_empty_results(self):
        for code in (200, 429, 503):
            with self.subTest(status=code), patch("requests.get") as fetch, track_failures() as failures:
                response = requests.Response()
                response.status_code = code
                response._content = b'not-json'
                fetch.return_value = response
                self.assertIsNone(CrossRefFetcher().search_by_title("Example"))
                self.assertIn("CrossRef", failures)

    def test_unknown_type_newlines_and_custom_fields_survive(self):
        data = ONE.replace(b"misc", b"dataset").replace(b"\n", b"\r\n")
        self.source.write_bytes(data)
        self.run_review(write_bib=self.output)
        self.assertEqual(self.output.read_bytes(), data)

    def test_changed_copy_keeps_custom_values_and_string_macros(self):
        data = b'@string{project="Keep Me"}\n' + SAMPLE.read_bytes().replace(
            b"@misc{demoDraft,", b"@dataset{demoDraft,\n custom = project,")
        self.source.write_bytes(data)
        self.run_review(write_bib=self.output)
        raw, entries = load_entries(self.output.read_bytes())
        self.assertEqual(raw.strings["project"], "Keep Me")
        self.assertEqual(entries[1].raw_entry["custom"], "Keep Me")
        self.assertEqual(entries[1].entry_type, "dataset")

    def test_same_title_conflicting_doi_is_manual_review(self):
        data = SAMPLE.read_bytes().replace(b"year   = {2019}", b"doi = {10.1234/wrong}, year = {2019}")
        self.source.write_bytes(data)
        rows = self.run_review(write_bib=self.output)
        self.assertEqual(rows[0].status, "review")
        self.assertEqual(self.output.read_bytes(), data)

    def test_duplicate_and_malformed_input_never_produce_partial_copy(self):
        for data in [ONE + ONE, ONE + b"@article{unfinished, title={X}", b"", b"\xff"]:
            with self.subTest(data=data):
                self.source.write_bytes(data)
                with self.assertRaises(ValueError):
                    self.run_review(output=self.report, write_bib=self.output)
                self.assertEqual(self.source.read_bytes(), data)
                self.assertFalse(self.output.exists())
                self.assertFalse(self.report.exists())

    def test_existing_and_aliased_outputs_are_protected(self):
        self.report.write_text("other work")
        alias = self.folder / "link.bib"
        alias.symlink_to(self.source)
        for paths in (dict(output=self.source), dict(write_bib=alias), dict(output=self.report),
                      dict(output=self.output, write_bib=self.output)):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                self.run_review(**paths)
        self.assertEqual(self.source.read_bytes(), SAMPLE.read_bytes())
        self.assertEqual(self.report.read_text(), "other work")
        self.assertFalse(self.output.exists())

    def test_collision_during_lookup_does_not_overwrite_or_leave_partial_outputs(self):
        self.report.write_bytes(b"concurrent result")
        with self.assertRaises(FileExistsError):
            write_new([(self.output, b"new"), (self.report, b"do not overwrite")])
        self.assertFalse(self.output.exists())
        self.assertEqual(self.report.read_bytes(), b"concurrent result")

    def test_repeated_titles_are_reported_without_merging_keys(self):
        self.source.write_bytes(ONE + ONE.replace(b"draft", b"draft2"))
        rows = self.run_review(write_bib=self.output)
        self.assertTrue(all(any("Repeated title" in i for i in row.issues) for row in rows))
        self.assertEqual(self.source.read_bytes(), self.output.read_bytes())

    def test_interactive_cancel_writes_nothing(self):
        self.source.write_bytes(ONE)
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"message":{"items":[{"title":["Unrelated"]}]}}'
        with patch.object(requests.Session, "request", return_value=response), \
             patch("builtins.input", return_value="q"), self.assertRaises(KeyboardInterrupt):
            self.run_review(False, WorkflowConfig([WorkflowStep("crossref_title")]),
                            interactive=True, write_bib=self.output, output=self.report)
        self.assertEqual(self.source.read_bytes(), ONE)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.report.exists())

    def test_changed_key_order_rejected_before_export(self):
        raw, records = load_entries(self.source.read_bytes())
        with self.assertRaises(ValueError):
            corrected_copy(self.source.read_bytes(), raw, records, records[::-1])


if __name__ == "__main__":
    unittest.main()
