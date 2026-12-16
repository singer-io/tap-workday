import copy
import unittest
from unittest.mock import MagicMock, patch

from tap_workday.streams.abstracts import WorkdayTableStream
from tap_workday.streams.checkpoint import CHECKPOINT_KEY, clear_checkpoint, read_checkpoint
from tap_workday.streams.financial_management import Ledgers
from tap_workday.streams.helpers import WorkdayPaginator
from tap_workday.streams.human_resources import JobCategories
from tap_workday.streams.human_resources import Organizations as HROrgs

STREAM_ID = "human_resources_job_categories"


def _record(key):
    if key is None:
        return {}
    return {"Job_Category_Reference": {"ID": [{"type": "WID", "_value_1": key}]}}


class FakeClient:
    """Serves pre-baked pages (lists of keys) through the Response_Filter strategy."""

    def __init__(self, pages, fail_on_page=None):
        self.pages = pages
        self.fail_on_page = fail_on_page
        self.requests = []

    def call(self, _operation, **params):
        response_filter = params["Response_Filter"]
        page = response_filter["Page"]
        self.requests.append(dict(response_filter))
        if page == self.fail_on_page:
            raise RuntimeError("boom")
        return {
            "Response_Data": {"Job_Category": [_record(k) for k in self.pages[page - 1]]},
            "Response_Results": {"Page": page, "Total_Pages": len(self.pages)},
        }


def _make_stream(cls=JobCategories, config=None, selected=True):
    catalog = MagicMock()
    catalog.schema.to_dict.return_value = {}
    catalog.metadata = []
    stream = cls(catalog=catalog)
    stream.client = MagicMock()
    stream.client.config = config or {}
    stream.is_selected = MagicMock(return_value=selected)
    return stream


class CheckpointSyncBase(unittest.TestCase):
    def run_sync(self, pages, state=None, config=None, client=None, mutate_after_first_page=None):
        """Run a sync; return (events, state, client). Events interleave records and STATE."""
        events = []
        client = client or FakeClient(pages)
        stream = _make_stream(config=config)
        stream.get_client = MagicMock(return_value=client)
        state = {} if state is None else state

        def fake_emit(_stream, records):
            count = 0
            for record in records:
                events.append(("rec", record.get("key_value")))
                count += 1
                if mutate_after_first_page and count == 1:
                    mutate_after_first_page(state)
            return count

        def fake_write_state(value):
            events.append(("state", copy.deepcopy(value)))

        with patch("tap_workday.streams.abstracts.emit_full_table", side_effect=fake_emit), \
                patch("tap_workday.streams.abstracts.write_state", side_effect=fake_write_state), \
                patch("tap_workday.streams.checkpoint.write_state", side_effect=fake_write_state):
            stream.sync(state, MagicMock())
        return events, state, client

    @staticmethod
    def records(events):
        return [e[1] for e in events if e[0] == "rec"]

    @staticmethod
    def states(events):
        return [e[1] for e in events if e[0] == "state"]

    @staticmethod
    def checkpoint_of(state):
        return state.get("bookmarks", {}).get(STREAM_ID, {}).get(CHECKPOINT_KEY)


class TestCheckpointing(CheckpointSyncBase):
    def test_state_emitted_after_each_full_page_and_cleared_at_end(self):
        events, state, _ = self.run_sync([["a", "b"], ["c", "d"], ["e"]])

        ckpt = lambda page, last: {"bookmarks": {STREAM_ID: {CHECKPOINT_KEY: {
            "page": page, "page_size": None, "last_key": last}}}}
        self.assertEqual(events, [
            ("rec", "a"), ("rec", "b"), ("state", ckpt(1, "b")),
            ("rec", "c"), ("rec", "d"), ("state", ckpt(2, "d")),
            ("rec", "e"),
            ("state", {}),
        ])
        self.assertEqual(state, {})

    def test_single_page_stream_emits_no_checkpoint(self):
        events, state, _ = self.run_sync([["a", "b"]])

        self.assertEqual(self.states(events), [])
        self.assertEqual(state, {})

    def test_emitted_state_excludes_other_streams_in_memory_changes(self):
        state = {"bookmarks": {"other": {"x": 1}}, "currently_syncing": STREAM_ID}

        def advance_other(live_state):
            live_state["bookmarks"]["other"]["x"] = 99

        events, _, _ = self.run_sync(
            [["a"], ["b"]], state=state, mutate_after_first_page=advance_other
        )

        emitted = self.states(events)[0]
        self.assertEqual(emitted["bookmarks"]["other"], {"x": 1})
        self.assertEqual(emitted["currently_syncing"], STREAM_ID)

    def test_page_size_is_sent_and_stored(self):
        events, _, client = self.run_sync([["a"], ["b"]], config={"page_size": "1"})

        self.assertEqual([r["Count"] for r in client.requests], [1, 1])
        self.assertEqual(self.states(events)[0]["bookmarks"][STREAM_ID][CHECKPOINT_KEY]["page_size"], 1)

    def test_invalid_page_size_is_ignored(self):
        for bad in ("abc", 0, 1000, -5):
            with self.subTest(bad=bad):
                _, _, client = self.run_sync([["a"]], config={"page_size": bad})
                self.assertNotIn("Count", client.requests[0])


class TestResume(CheckpointSyncBase):
    @staticmethod
    def saved_state(page=1, last_key="b", page_size=None):
        return {"bookmarks": {STREAM_ID: {CHECKPOINT_KEY: {
            "page": page, "page_size": page_size, "last_key": last_key}}}}

    def test_resume_reads_only_remaining_records_and_keeps_checkpointing(self):
        pages = [["a", "b"], ["c", "d"], ["e", "f"]]
        events, state, client = self.run_sync(pages, state=self.saved_state(page=1, last_key="b"))

        self.assertEqual(self.records(events), ["c", "d", "e", "f"])
        # Page 1 is re-read once for verification, then paging continues from page 2.
        self.assertEqual([r["Page"] for r in client.requests], [1, 2, 3])
        self.assertEqual(self.states(events)[0]["bookmarks"][STREAM_ID][CHECKPOINT_KEY]["page"], 2)
        self.assertEqual(state, {"bookmarks": {}})

    def test_resume_applies_same_page_size_on_every_request(self):
        pages = [["a"], ["b"], ["c"]]
        _, _, client = self.run_sync(
            pages, state=self.saved_state(page=1, last_key="a", page_size=1), config={"page_size": 1}
        )

        self.assertTrue(all(r["Count"] == 1 for r in client.requests))

    def test_resume_refused_when_checkpoint_page_changed(self):
        pages = [["a", "x"], ["c", "d"], ["e"]]
        events, state, client = self.run_sync(pages, state=self.saved_state(page=1, last_key="b"))

        self.assertEqual(self.records(events), ["a", "x", "c", "d", "e"])
        self.assertEqual([r["Page"] for r in client.requests], [1, 1, 2, 3])
        self.assertIsNone(self.checkpoint_of(state))
        # The stale checkpoint is withdrawn before the full load starts.
        self.assertIsNone(self.checkpoint_of(self.states(events)[0]))

    def test_resume_refused_when_checkpoint_page_is_now_last(self):
        events, _, _ = self.run_sync([["a", "b"]], state=self.saved_state(page=1, last_key="b"))

        self.assertEqual(self.records(events), ["a", "b"])

    def test_resume_check_error_falls_back_to_full_load_and_clears_checkpoint(self):
        pages = [["a", "b"], ["c"]]
        client = FakeClient(pages)
        original_call = client.call
        calls = []

        def flaky(operation, **params):
            calls.append(params["Response_Filter"]["Page"])
            if len(calls) == 1:
                raise RuntimeError("boom")
            return original_call(operation, **params)

        client.call = flaky
        events, state, _ = self.run_sync(pages, state=self.saved_state(), client=client)

        self.assertEqual(self.records(events), ["a", "b", "c"])
        self.assertIsNone(self.checkpoint_of(state))

    def test_invalid_saved_state_is_ignored_without_verification_request(self):
        bad_values = [
            "not-a-dict",
            {},
            {"page": "1", "page_size": None, "last_key": "b"},
            {"page": True, "page_size": None, "last_key": "b"},
            {"page": 0, "page_size": None, "last_key": "b"},
            {"page": 1, "page_size": None, "last_key": ""},
            {"page": 1, "page_size": None, "last_key": 5},
            {"page": 1, "page_size": 50, "last_key": "b"},  # tied to a different page size
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                state = {"bookmarks": {STREAM_ID: {CHECKPOINT_KEY: bad}}}
                events, final_state, client = self.run_sync([["a", "b"], ["c"]], state=state)

                self.assertEqual(self.records(events), ["a", "b", "c"])
                self.assertEqual([r["Page"] for r in client.requests], [1, 2])
                self.assertIsNone(self.checkpoint_of(final_state))

    def test_malformed_bookmarks_do_not_crash(self):
        for state in ({"bookmarks": None}, {"bookmarks": {STREAM_ID: None}}, {"bookmarks": []}):
            with self.subTest(state=state):
                events, _, _ = self.run_sync([["a"]], state=copy.deepcopy(state))
                self.assertEqual(self.records(events), ["a"])


class TestOrderGuards(CheckpointSyncBase):
    def assert_checkpointing_stopped(self, pages, expected_records):
        events, state, _ = self.run_sync(pages)

        self.assertEqual(self.records(events), expected_records)
        self.assertIsNone(self.checkpoint_of(state))
        # Any checkpoint that was written is withdrawn before the run ends.
        self.assertTrue(all(self.checkpoint_of(s) is None for s in self.states(events)[-1:]))
        return events

    def test_duplicate_key_across_pages_withdraws_checkpoint(self):
        events = self.assert_checkpointing_stopped([["a", "b"], ["b", "c"], ["d"]], ["a", "b", "b", "c", "d"])

        self.assertEqual(len(self.states(events)), 2)  # page 1 checkpoint, then withdrawal
        self.assertIsNotNone(self.checkpoint_of(self.states(events)[0]))

    def test_duplicate_key_within_page_stops_checkpointing(self):
        events = self.assert_checkpointing_stopped([["a", "a"], ["b"]], ["a", "a", "b"])

        self.assertEqual(self.states(events), [])

    def test_missing_key_stops_checkpointing(self):
        events = self.assert_checkpointing_stopped([["a", None], ["b"]], ["a", None, "b"])

        self.assertEqual(self.states(events), [])

    def test_empty_page_before_last_stops_checkpointing(self):
        self.assert_checkpointing_stopped([["a"], [], ["b"]], ["a", "b"])

    def test_page_not_advancing_stops_checkpointing(self):
        class StuckClient(FakeClient):
            def call(self, operation, **params):
                response = super().call(operation, **params)
                response["Response_Results"]["Page"] = 1 if params["Response_Filter"]["Page"] == 2 else params["Response_Filter"]["Page"]
                return response

        events, state, _ = self.run_sync(None, client=StuckClient([["a"], ["b"], ["c"]]))

        self.assertIsNone(self.checkpoint_of(state))
        self.assertTrue(all(self.checkpoint_of(s) is None for s in self.states(events)[1:]))


class TestIneligibleStreams(CheckpointSyncBase):
    def test_unselected_stream_does_not_checkpoint(self):
        stream = _make_stream(selected=False)
        self.assertFalse(stream._is_checkpoint_eligible())

    def test_incremental_stream_is_ineligible(self):
        self.assertFalse(_make_stream(cls=HROrgs)._is_checkpoint_eligible())

    def test_stream_with_children_is_ineligible(self):
        stream = _make_stream()
        stream.child_to_sync = [MagicMock()]
        self.assertFalse(stream._is_checkpoint_eligible())

    def test_stream_with_parent_is_ineligible(self):
        stream = _make_stream()
        stream.parent = "some_parent"
        self.assertFalse(stream._is_checkpoint_eligible())

    def test_ledgers_uses_its_own_sync(self):
        self.assertIsNot(Ledgers.sync, WorkdayTableStream.sync)

    def test_ineligible_sync_uses_legacy_path_and_drops_stale_checkpoint(self):
        stream = _make_stream(cls=HROrgs, config={"start_date": "2019-01-01T00:00:00Z"})
        stream.get_client = MagicMock(return_value=MagicMock())
        state = {"bookmarks": {"human_resources_organizations": {CHECKPOINT_KEY: {"page": 1}}}}

        with patch("tap_workday.streams.abstracts.call_workday_operation", return_value=[]) as legacy, \
                patch("tap_workday.streams.abstracts.emit_full_table", return_value=0), \
                patch("tap_workday.streams.abstracts.write_state"):
            stream.sync(state, MagicMock())

        legacy.assert_called_once()
        self.assertNotIn(CHECKPOINT_KEY, state["bookmarks"]["human_resources_organizations"])

    def test_eligible_stream_does_not_use_legacy_path(self):
        stream = _make_stream()
        stream.get_client = MagicMock(return_value=FakeClient([["a"]]))

        with patch("tap_workday.streams.abstracts.call_workday_operation") as legacy, \
                patch("tap_workday.streams.abstracts.emit_full_table", side_effect=lambda s, r: len(list(r))), \
                patch("tap_workday.streams.abstracts.write_state"):
            stream.sync({}, MagicMock())

        legacy.assert_not_called()


class TestCheckpointHelpers(unittest.TestCase):
    def test_clear_removes_only_checkpoint_and_empty_bookmark(self):
        state = {"bookmarks": {"a": {CHECKPOINT_KEY: {"page": 1}}, "b": {"k": 1, CHECKPOINT_KEY: {"page": 2}}}}

        self.assertTrue(clear_checkpoint("a", state))
        self.assertTrue(clear_checkpoint("b", state))
        self.assertFalse(clear_checkpoint("c", state))
        self.assertEqual(state, {"bookmarks": {"b": {"k": 1}}})

    def test_read_checkpoint_returns_valid_state(self):
        saved = {"page": 2, "page_size": 10, "last_key": "k"}
        state = {"bookmarks": {"s": {CHECKPOINT_KEY: saved}}}

        self.assertEqual(read_checkpoint(state, "s", 10), saved)
        self.assertIsNone(read_checkpoint(state, "s", None))
        self.assertIsNone(read_checkpoint({}, "s", 10))


class TestPaginatorPages(unittest.TestCase):
    def test_iter_pages_starts_at_requested_page(self):
        client = FakeClient([["a"], ["b"], ["c"]])
        pages = list(WorkdayPaginator(client, "Get_Job_Categories").iter_pages("Job_Category", start_page=2))

        self.assertEqual([(p, t, len(r)) for p, t, r in pages], [(2, 3, 1), (3, 3, 1)])
        self.assertEqual([r["Page"] for r in client.requests], [2, 3])

    def test_default_page_size_sends_no_count(self):
        client = FakeClient([["a"]])
        WorkdayPaginator(client, "Get_Job_Categories").paginate_operation("Job_Category")

        self.assertEqual(client.requests, [{"Page": 1}])


if __name__ == "__main__":
    unittest.main()
