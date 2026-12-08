"""
test_basic.py
"""

import json
import tempfile
import unittest
from typing import Any, override
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.errors import HttpError

from pytubekit.configs import ConfigBudget
from pytubekit.constants import DELETED_TITLE, ITEMS_TOKEN, NEXT_PAGE_TOKEN, PRIVATE_TITLE, QUOTA_UNITS_PER_MUTATION
from pytubekit.util import (
    MutationBudgetError,
    PagedRequest,
    QuotaExceededError,
    RunStats,
    cleanup_items,
    get_playlist_ids_from_names,
    get_playlist_item_count,
    log_progress,
    perform_mutation,
    read_video_ids_from_files,
    retry_execute,
)


def _make_item(video_id: str, title: str = "Title", item_id: str | None = None) -> dict[str, Any]:
    if item_id is None:
        item_id = f"item_{video_id}"
    return {
        "id": item_id,
        "snippet": {
            "title": title,
            "resourceId": {"videoId": video_id},
        },
    }


def _make_playlist_item(playlist_id: str, title: str) -> dict[str, Any]:
    return {
        "id": playlist_id,
        "snippet": {"title": title},
    }


def _make_http_error(status: int, reason: str | None = None) -> HttpError:
    resp = MagicMock()
    resp.status = status
    resp.reason = "error"
    if reason is None:
        content = b"error"
    else:
        payload = {"error": {"message": "boom", "errors": [{"reason": reason, "domain": "youtube.quota"}]}}
        content = json.dumps(payload).encode("utf-8")
    return HttpError(resp, content)


class TestPagedRequestSinglePage(unittest.TestCase):
    def test_single_page(self) -> None:
        items = [_make_item("v1"), _make_item("v2")]
        mock_f = MagicMock(
            return_value=MagicMock(
                execute=MagicMock(return_value={ITEMS_TOKEN: items}),
            )
        )
        pr = PagedRequest(f=mock_f, kwargs={"part": "snippet"})
        result = pr.get_all_items()
        assert result == items
        mock_f.assert_called_once_with(part="snippet")

    def test_multi_page(self) -> None:
        page1_items = [_make_item("v1")]
        page2_items = [_make_item("v2")]
        responses = [
            {ITEMS_TOKEN: page1_items, NEXT_PAGE_TOKEN: "token2"},
            {ITEMS_TOKEN: page2_items},
        ]
        call_count = 0

        def mock_f_call(**_kwargs) -> MagicMock:
            nonlocal call_count
            resp = responses[call_count]
            call_count += 1
            mock_req = MagicMock()
            mock_req.execute.return_value = resp
            return mock_req

        pr = PagedRequest(f=mock_f_call, kwargs={"part": "snippet"})
        result = pr.get_all_items()
        assert len(result) == 2
        assert result[0]["snippet"]["resourceId"]["videoId"] == "v1"
        assert result[1]["snippet"]["resourceId"]["videoId"] == "v2"

    def test_empty_page(self) -> None:
        mock_f = MagicMock(
            return_value=MagicMock(
                execute=MagicMock(return_value={ITEMS_TOKEN: []}),
            )
        )
        pr = PagedRequest(f=mock_f, kwargs={})
        result = pr.get_all_items()
        assert result == []


class TestGetPlaylistIdsFromNames(unittest.TestCase):
    @patch("pytubekit.util.create_playlists_request")
    def test_lookup(self, mock_create: MagicMock) -> None:
        mock_pr = MagicMock()
        mock_pr.get_all_items.return_value = [
            _make_playlist_item("id_a", "Playlist A"),
            _make_playlist_item("id_b", "Playlist B"),
        ]
        mock_create.return_value = mock_pr
        youtube = MagicMock()
        result = get_playlist_ids_from_names(youtube, ["Playlist B", "Playlist A"])
        assert result == ["id_b", "id_a"]

    @patch("pytubekit.util.create_playlists_request")
    def test_missing_name_raises(self, mock_create: MagicMock) -> None:
        mock_pr = MagicMock()
        mock_pr.get_all_items.return_value = [
            _make_playlist_item("id_a", "Playlist A"),
        ]
        mock_create.return_value = mock_pr
        youtube = MagicMock()
        with pytest.raises(KeyError):
            get_playlist_ids_from_names(youtube, ["No Such Playlist"])


class TestCleanupItems(unittest.TestCase):
    def _run_cleanup(
        self,
        items: list[dict[str, Any]],
        *,
        dedup: bool = False,
        check_deleted: bool = False,
        check_privatized: bool = False,
        do_delete: bool = True,
    ) -> MagicMock:
        youtube = MagicMock()
        cleanup_items(
            youtube,
            items,
            dedup=dedup,
            check_deleted=check_deleted,
            check_privatized=check_privatized,
            do_delete=do_delete,
        )
        return youtube

    def test_dedup_removes_second_occurrence(self) -> None:
        items = [_make_item("v1", item_id="i1"), _make_item("v1", item_id="i2")]
        youtube = self._run_cleanup(items, dedup=True)
        youtube.playlistItems().delete.assert_called_once_with(id="i2")

    def test_dedup_keeps_unique(self) -> None:
        items = [_make_item("v1", item_id="i1"), _make_item("v2", item_id="i2")]
        youtube = self._run_cleanup(items, dedup=True)
        youtube.playlistItems().delete.assert_not_called()

    def test_deleted_detection(self) -> None:
        items = [_make_item("v1", title=DELETED_TITLE, item_id="i1"), _make_item("v2", item_id="i2")]
        youtube = self._run_cleanup(items, check_deleted=True)
        youtube.playlistItems().delete.assert_called_once_with(id="i1")

    def test_private_detection(self) -> None:
        items = [_make_item("v1", title=PRIVATE_TITLE, item_id="i1")]
        youtube = self._run_cleanup(items, check_privatized=True)
        youtube.playlistItems().delete.assert_called_once_with(id="i1")

    def test_do_delete_false_skips_api_call(self) -> None:
        items = [_make_item("v1", title=DELETED_TITLE, item_id="i1")]
        youtube = self._run_cleanup(items, check_deleted=True, do_delete=False)
        youtube.playlistItems().delete.assert_not_called()

    def test_no_flags_deletes_nothing(self) -> None:
        items = [_make_item("v1", title=DELETED_TITLE, item_id="i1")]
        youtube = self._run_cleanup(items)
        youtube.playlistItems().delete.assert_not_called()


class TestRetryExecute(unittest.TestCase):
    def test_success_first_try(self) -> None:
        request = MagicMock()
        request.execute.return_value = {"ok": True}
        result = retry_execute(request)
        assert result == {"ok": True}
        request.execute.assert_called_once()

    @patch("pytubekit.util.time.sleep")
    def test_retry_on_429(self, mock_sleep: MagicMock) -> None:
        resp = MagicMock()
        resp.status = 429
        error = HttpError(resp, b"rate limited")
        request = MagicMock()
        request.execute.side_effect = [error, {"ok": True}]
        result = retry_execute(request, max_retries=3)
        assert result == {"ok": True}
        assert request.execute.call_count == 2
        mock_sleep.assert_called_once_with(1)

    @patch("pytubekit.util.time.sleep")
    def test_non_retryable_error_raises_immediately(self, mock_sleep: MagicMock) -> None:
        resp = MagicMock()
        resp.status = 404
        error = HttpError(resp, b"not found")
        request = MagicMock()
        request.execute.side_effect = error
        with pytest.raises(HttpError):
            retry_execute(request, max_retries=3)
        request.execute.assert_called_once()
        mock_sleep.assert_not_called()

    @patch("pytubekit.util.time.sleep", new=MagicMock())
    def test_all_retries_exhausted(self) -> None:
        resp = MagicMock()
        resp.status = 503
        error = HttpError(resp, b"service unavailable")
        request = MagicMock()
        request.execute.side_effect = error
        with pytest.raises(HttpError):
            retry_execute(request, max_retries=3)
        assert request.execute.call_count == 3

    @patch("pytubekit.util.time.sleep")
    def test_quota_exceeded_fails_fast(self, mock_sleep: MagicMock) -> None:
        error = _make_http_error(403, "quotaExceeded")
        request = MagicMock()
        request.execute.side_effect = error
        with pytest.raises(QuotaExceededError):
            retry_execute(request, max_retries=5)
        request.execute.assert_called_once()
        mock_sleep.assert_not_called()

    @patch("pytubekit.util.time.sleep", new=MagicMock())
    def test_rate_limit_403_retries(self) -> None:
        error = _make_http_error(403, "rateLimitExceeded")
        request = MagicMock()
        request.execute.side_effect = [error, {"ok": True}]
        result = retry_execute(request, max_retries=3)
        assert result == {"ok": True}
        assert request.execute.call_count == 2

    @patch("pytubekit.util.time.sleep")
    def test_plain_403_fails_fast(self, mock_sleep: MagicMock) -> None:
        error = _make_http_error(403, "forbidden")
        request = MagicMock()
        request.execute.side_effect = error
        with pytest.raises(HttpError):
            retry_execute(request, max_retries=3)
        request.execute.assert_called_once()
        mock_sleep.assert_not_called()


class TestPerformMutation(unittest.TestCase):
    @override
    def setUp(self) -> None:
        RunStats.reset()
        ConfigBudget.max_mutations = None

    @override
    def tearDown(self) -> None:
        RunStats.reset()
        ConfigBudget.max_mutations = None

    def test_counts_mutations_and_quota(self) -> None:
        request = MagicMock()
        request.execute.return_value = {"ok": True}
        perform_mutation(request)
        assert RunStats.mutations_performed == 1
        assert RunStats.quota_spent == QUOTA_UNITS_PER_MUTATION

    def test_budget_enforced(self) -> None:
        ConfigBudget.max_mutations = 2
        request = MagicMock()
        request.execute.return_value = {"ok": True}
        perform_mutation(request)
        perform_mutation(request)
        with pytest.raises(MutationBudgetError):
            perform_mutation(request)
        assert request.execute.call_count == 2
        assert RunStats.mutations_performed == 2

    def test_no_budget_is_unlimited(self) -> None:
        request = MagicMock()
        request.execute.return_value = {"ok": True}
        for _ in range(5):
            perform_mutation(request)
        assert RunStats.mutations_performed == 5


class TestGetPlaylistItemCount(unittest.TestCase):
    def test_uses_content_details_item_count(self) -> None:
        youtube = MagicMock()
        youtube.playlists().list.return_value.execute.return_value = {
            ITEMS_TOKEN: [{"contentDetails": {"itemCount": 42}}],
        }
        assert get_playlist_item_count(youtube, "plid") == 42
        youtube.playlistItems.assert_not_called()
        _, kwargs = youtube.playlists().list.call_args
        assert kwargs["part"] == "contentDetails"
        assert kwargs["id"] == "plid"


class TestReadVideoIdsFromFiles(unittest.TestCase):
    def test_reads_ids(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("abc123\n\ndef456\nabc123\n")
            path = f.name
        result = read_video_ids_from_files([path])
        assert result == {"abc123", "def456"}

    def test_multiple_files(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f1:
            f1.write("id1\n")
            path1 = f1.name
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f2:
            f2.write("id2\n")
            path2 = f2.name
        result = read_video_ids_from_files([path1, path2])
        assert result == {"id1", "id2"}

    def test_empty_file(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("")
            path = f.name
        result = read_video_ids_from_files([path])
        assert result == set()


class TestLogProgress(unittest.TestCase):
    def test_logs_at_interval(self) -> None:
        logger = MagicMock()
        log_progress(logger, 100, 500, interval=100)
        logger.info.assert_called_once()

    def test_logs_at_total(self) -> None:
        logger = MagicMock()
        log_progress(logger, 500, 500, interval=100)
        logger.info.assert_called_once()

    def test_skips_non_interval(self) -> None:
        logger = MagicMock()
        log_progress(logger, 50, 500, interval=100)
        logger.info.assert_not_called()
