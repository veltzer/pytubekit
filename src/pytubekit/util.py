"""
util.py
"""

import json
import logging
import os
import sys
import time
from typing import IO, Any

import googleapiclient.discovery
import yt_dlp
import yt_dlp.utils
from googleapiclient.errors import HttpError
from pygooglehelper import ConfigRequest, get_credentials

from pytubekit.configs import ConfigBudget, ConfigPagination, ConfigPlaylist
from pytubekit.constants import (
    API_SERVICE_NAME,
    API_VERSION,
    DAILY_QUOTA_UNITS,
    DELETED_TITLE,
    GCP_PROJECT,
    ITEMS_TOKEN,
    NEXT_PAGE_TOKEN,
    PAGE_TOKEN,
    PRIVATE_TITLE,
    QUOTA_UNITS_PER_MUTATION,
    SCOPES,
)
from pytubekit.static import APP_NAME

QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded"}
RETRYABLE_403_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}
RETRYABLE_STATUSES = (429, 500, 503)


class QuotaExceededError(Exception):
    """The YouTube API daily quota is exhausted"""


class MutationBudgetError(Exception):
    """The --max_mutations budget for this run was reached"""


class RunStats:
    """Per-run counters for API quota accounting"""

    quota_spent = 0
    mutations_performed = 0

    @classmethod
    def reset(cls) -> None:
        cls.quota_spent = 0
        cls.mutations_performed = 0


def log_progress(logger: logging.Logger, current: int, total: int, interval: int = 100) -> None:
    if current % interval == 0 or current == total:
        logger.info("progress: %s/%s", current, total)


def log_mutation_cost_estimate(logger: logging.Logger, mutations: int) -> None:
    if mutations > 0:
        cost = mutations * QUOTA_UNITS_PER_MUTATION
        logger.info("estimated quota cost to apply: ~%s units (daily budget is %s)", cost, DAILY_QUOTA_UNITS)


def get_error_reasons(e: HttpError) -> set[str]:
    details = getattr(e, "error_details", None)
    if not isinstance(details, list):
        return set()
    return {d.get("reason", "") for d in details if isinstance(d, dict)}


def retry_execute(request: Any, max_retries: int = 5, cost: int = 1) -> dict[str, Any]:
    logger = logging.getLogger()
    last_error = None
    for attempt in range(max_retries):
        try:
            response: dict[str, Any] = request.execute()
            RunStats.quota_spent += cost
        except HttpError as e:
            last_error = e
            reasons = get_error_reasons(e)
            if reasons & QUOTA_REASONS:
                raise QuotaExceededError(
                    "YouTube API daily quota exhausted; it resets at midnight Pacific time. "
                    "Prefer dump + local_* commands to conserve quota."
                ) from e
            retryable = e.resp.status in RETRYABLE_STATUSES or (e.resp.status == 403 and reasons & RETRYABLE_403_REASONS)
            if retryable and attempt < max_retries - 1:
                wait = 2**attempt
                logger.warning("API error %s, retrying in %ss (attempt %s/%s)", e.resp.status, wait, attempt + 1, max_retries)
                time.sleep(wait)
            else:
                raise
        else:
            return response
    if last_error is None:
        raise ValueError(f"max_retries must be at least 1, got {max_retries}")
    raise last_error


def perform_mutation(request: Any) -> dict[str, Any]:
    limit = ConfigBudget.max_mutations
    if limit is not None and RunStats.mutations_performed >= limit:
        raise MutationBudgetError(
            f"stopping cleanly: reached --max_mutations limit of {limit} write operations "
            f"(~{limit * QUOTA_UNITS_PER_MUTATION} quota units)"
        )
    response = retry_execute(request, cost=QUOTA_UNITS_PER_MUTATION)
    RunStats.mutations_performed += 1
    return response


class PagedRequest:
    def __init__(self, f: Any, kwargs: dict[str, Any]) -> None:
        self.f = f
        self.next_page_token: str | None = None
        self.kwargs = kwargs

    def get_next_page(self) -> tuple[bool, dict[str, Any]]:
        if self.next_page_token is not None:
            self.kwargs[PAGE_TOKEN] = self.next_page_token
        request = self.f(**self.kwargs)
        response = retry_execute(request)
        if NEXT_PAGE_TOKEN in response:
            self.next_page_token = response[NEXT_PAGE_TOKEN]
            over = False
        else:
            over = True
        return over, response

    def get_all_items(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            over, response = self.get_next_page()
            items.extend(response[ITEMS_TOKEN])
            if over:
                break
        return items


def create_playlists_request(youtube: Any) -> PagedRequest:
    kwargs = {
        "part": "snippet,contentDetails",
        "maxResults": ConfigPagination.page_size,
        "mine": True,
    }
    return PagedRequest(f=youtube.playlists().list, kwargs=kwargs)


def create_playlist_request(youtube: Any, playlist_id: str) -> PagedRequest:
    kwargs = {
        "part": "snippet,id",
        "playlistId": playlist_id,
        "maxResults": ConfigPagination.page_size,
    }
    return PagedRequest(f=youtube.playlistItems().list, kwargs=kwargs)


def get_playlist_ids_from_names(youtube: Any, playlist_names: list[str]) -> list[str]:
    r = create_playlists_request(youtube)
    items = r.get_all_items()
    name_to_id = {item["snippet"]["title"]: item["id"] for item in items}
    return [name_to_id[playlist_name] for playlist_name in playlist_names]


def get_all_items(youtube: Any) -> list[dict[str, Any]]:
    if ConfigPlaylist.name is not None:
        playlist_id = get_playlist_ids_from_names(youtube, [ConfigPlaylist.name])[0]
    else:
        playlist_id = ConfigPlaylist.playlist_id
    if playlist_id is None:
        raise ValueError("either a playlist name or a playlist id is required")
    return get_all_items_from_playlist_id(youtube, playlist_id)


def get_all_items_from_playlist_id(youtube: Any, playlist_id: str) -> list[dict[str, Any]]:
    return create_playlist_request(youtube, playlist_id=playlist_id).get_all_items()


def get_all_items_from_playlist_ids(youtube: Any, playlist_ids: list[str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for playlist_id in playlist_ids:
        items.extend(get_all_items_from_playlist_id(youtube, playlist_id))
    return items


def delete_playlist_item_by_id(youtube: Any, playlist_item_id: str) -> None:
    logger = logging.getLogger()
    logger.info("deleting playlist item [%s]", playlist_item_id)
    request = youtube.playlistItems().delete(
        id=playlist_item_id,
    )
    perform_mutation(request)


def cleanup_items(
    youtube: Any, items: list[dict[str, Any]], *, dedup: bool, check_deleted: bool, check_privatized: bool, do_delete: bool
) -> None:
    logger = logging.getLogger()
    seen: set[str] = set()
    saw = 0
    found_duplicates = 0
    found_deleted = 0
    found_private = 0
    wanted_to_delete = 0
    deleted = 0
    total = len(items)
    for item in items:
        to_delete = False
        saw += 1
        log_progress(logger, saw, total)
        if dedup:
            f_video_id = item["snippet"]["resourceId"]["videoId"]
            if f_video_id in seen:
                found_duplicates += 1
                to_delete = True
            else:
                seen.add(f_video_id)
        if check_deleted:
            f_title = item["snippet"]["title"]
            if f_title == DELETED_TITLE:
                found_deleted += 1
                to_delete = True
        if check_privatized:
            f_title = item["snippet"]["title"]
            if f_title == PRIVATE_TITLE:
                found_private += 1
                to_delete = True
        if to_delete:
            wanted_to_delete += 1
            if do_delete:
                delete_playlist_item_by_id(youtube, item["id"])
                deleted += 1
    logger.info("saw %s items", saw)
    if dedup:
        logger.info("found_duplicates %s items", found_duplicates)
    logger.info("found_deleted %s items", found_deleted)
    logger.info("found_private %s items", found_private)
    logger.info("wanted_to_delete %s items", wanted_to_delete)
    logger.info("deleted %s items", deleted)
    if not do_delete:
        log_mutation_cost_estimate(logger, wanted_to_delete)


def get_youtube() -> Any:
    ConfigRequest.scopes = SCOPES
    ConfigRequest.gcp_project = GCP_PROJECT
    ConfigRequest.app_name = APP_NAME
    credentials = get_credentials()
    return googleapiclient.discovery.build(
        serviceName=API_SERVICE_NAME,
        version=API_VERSION,
        credentials=credentials,
        cache_discovery=False,
    )


def get_video_info(youtube: Any, youtube_id: str) -> dict[str, Any]:
    request = youtube.videos().list(
        part="snippet,status,snippet,contentDetails",
        id=youtube_id,
    )
    return retry_execute(request)


def pretty_print(data: Any, fp: IO[str] = sys.stdout) -> None:
    json.dump(data, fp, indent=4)


def get_youtube_channels(youtube: Any) -> Any:
    return youtube.channels()


def get_youtube_playlists(youtube: Any) -> Any:
    return youtube.playlists()


def get_my_playlists_ids(youtube: Any) -> list[str]:
    r = create_playlists_request(youtube)
    items = r.get_all_items()
    return [item["id"] for item in items]


def get_playlist_item_ids_from_names(youtube: Any, playlist_names: list[str]) -> set[str]:
    playlist_ids = get_playlist_ids_from_names(youtube, playlist_names)
    items = get_all_items_from_playlist_ids(youtube, playlist_ids)
    return {item["id"] for item in items}


def read_video_ids_from_files(file_paths: list[str]) -> set[str]:
    video_ids = set()
    for file_path in file_paths:
        with open(file_path) as f:
            for raw_line in f:
                line = raw_line.strip()
                if line:
                    video_ids.add(line)
    return video_ids


def get_video_ids_from_playlist_names(youtube: Any, names: list[str]) -> set[str]:
    playlist_ids = get_playlist_ids_from_names(youtube, names)
    items = get_all_items_from_playlist_ids(youtube, playlist_ids)
    return {item["snippet"]["resourceId"]["videoId"] for item in items}


def get_items_from_playlist_names(youtube: Any, names: list[str]) -> list[dict[str, Any]]:
    playlist_ids = get_playlist_ids_from_names(youtube, names)
    return get_all_items_from_playlist_ids(youtube, playlist_ids)


METADATA_FIELDNAMES = [
    "video_id",
    "title",
    "description",
    "duration",
    "upload_date",
    "uploader",
    "uploader_id",
    "channel",
    "channel_id",
    "view_count",
    "like_count",
    "comment_count",
    "average_rating",
    "age_limit",
    "categories",
    "tags",
    "is_live",
    "was_live",
    "live_status",
    "resolution",
    "fps",
    "vcodec",
    "acodec",
    "width",
    "height",
    "thumbnail",
    "webpage_url",
    "availability",
    "playable_in_embed",
    "channel_follower_count",
    "language",
    "subtitles_available",
    "automatic_captions_available",
]


def add_video_to_playlist(youtube: Any, playlist_id: str, video_id: str) -> None:
    logger = logging.getLogger()
    logger.info("adding video [%s] to playlist [%s]", video_id, playlist_id)
    request = youtube.playlistItems().insert(
        part="snippet",
        body={
            "snippet": {
                "playlistId": playlist_id,
                "resourceId": {
                    "kind": "youtube#video",
                    "videoId": video_id,
                },
            },
        },
    )
    perform_mutation(request)


def move_playlist_item(youtube: Any, playlist_id: str, item: dict[str, Any], position: int) -> None:
    logger = logging.getLogger()
    item_id = item["id"]
    logger.info("moving playlist item [%s] to position %s", item_id, position)
    request = youtube.playlistItems().update(
        part="snippet",
        body={
            "id": item_id,
            "snippet": {
                "playlistId": playlist_id,
                "resourceId": item["snippet"]["resourceId"],
                "position": position,
            },
        },
    )
    perform_mutation(request)


def get_playlist_item_count(youtube: Any, playlist_id: str) -> int:
    request = youtube.playlists().list(
        part="contentDetails",
        id=playlist_id,
        maxResults=1,
    )
    response = retry_execute(request)
    return int(response[ITEMS_TOKEN][0]["contentDetails"]["itemCount"])


def get_video_metadata(video_id: str) -> dict[str, Any] | None:
    logger = logging.getLogger()
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        logger.info("Fetching data for ID: %s...", video_id)
        with yt_dlp.YoutubeDL(
            {
                "quiet": True,
                "no_warnings": True,
                "ignore_no_formats_error": True,
            }
        ) as ydl:
            info_dict = ydl.extract_info(video_url, download=False)
        if not info_dict:
            return None
        metadata: dict[str, Any] = {
            "video_id": video_id,
            "title": info_dict.get("title", ""),
            "description": info_dict.get("description", ""),
            "duration": info_dict.get("duration", ""),
            "upload_date": info_dict.get("upload_date", ""),
            "uploader": info_dict.get("uploader", ""),
            "uploader_id": info_dict.get("uploader_id", ""),
            "channel": info_dict.get("channel", ""),
            "channel_id": info_dict.get("channel_id", ""),
            "view_count": info_dict.get("view_count", ""),
            "like_count": info_dict.get("like_count", ""),
            "comment_count": info_dict.get("comment_count", ""),
            "average_rating": info_dict.get("average_rating", ""),
            "age_limit": info_dict.get("age_limit", ""),
            "categories": ", ".join(info_dict.get("categories") or []),
            "tags": ", ".join(info_dict.get("tags") or []),
            "is_live": info_dict.get("is_live", ""),
            "was_live": info_dict.get("was_live", ""),
            "live_status": info_dict.get("live_status", ""),
            "resolution": info_dict.get("resolution", ""),
            "fps": info_dict.get("fps", ""),
            "vcodec": info_dict.get("vcodec", ""),
            "acodec": info_dict.get("acodec", ""),
            "width": info_dict.get("width", ""),
            "height": info_dict.get("height", ""),
            "thumbnail": info_dict.get("thumbnail", ""),
            "webpage_url": info_dict.get("webpage_url", ""),
            "availability": info_dict.get("availability", ""),
            "playable_in_embed": info_dict.get("playable_in_embed", ""),
            "channel_follower_count": info_dict.get("channel_follower_count", ""),
            "language": info_dict.get("language", ""),
            "subtitles_available": ", ".join(info_dict.get("subtitles", {}).keys()) if info_dict.get("subtitles") else "",
            "automatic_captions_available": ", ".join(info_dict.get("automatic_captions", {}).keys())
            if info_dict.get("automatic_captions")
            else "",
        }
    except (yt_dlp.utils.YoutubeDLError, OSError) as e:
        logger.warning("An unexpected error occurred for ID %s: %s", video_id, e)
        return None
    else:
        return metadata


def read_all_dump_files(dump_folder: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for filename in sorted(os.listdir(dump_folder)):
        filepath = os.path.join(dump_folder, filename)
        if not os.path.isfile(filepath):
            continue
        with open(filepath) as f:
            result[filename] = [line.strip() for line in f if line.strip()]
    return result


def read_video_ids_from_path(path: str) -> set[str]:
    if os.path.isdir(path):
        data = read_all_dump_files(path)
        ids: set[str] = set()
        for lines in data.values():
            ids.update(lines)
        return ids
    return read_video_ids_from_files([path])
