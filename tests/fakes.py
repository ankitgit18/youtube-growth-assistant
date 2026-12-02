"""In-memory fake of the googleapiclient YouTube resource used by tests."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httplib2
from googleapiclient.errors import HttpError


def http_error(status: int, reason: str, message: str = "error") -> HttpError:
    resp = httplib2.Response({"status": status})
    resp.reason = message
    content = json.dumps({"error": {"code": status, "message": message, "errors": [{"reason": reason, "message": message}]}}).encode()
    return HttpError(resp, content)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_video(vid: str, title: str, description: str = "", channel_id: str = "UC" + "a" * 22,
               channel_title: str = "Some Creator", days_old: int = 3, views: int = 1000,
               comments: int | None = 10, tags=None, lang: str | None = "en", kids: bool = False) -> dict:
    published = datetime.now(timezone.utc) - timedelta(days=days_old)
    stats = {"viewCount": str(views), "likeCount": str(views // 20)}
    if comments is not None:
        stats["commentCount"] = str(comments)
    return {
        "kind": "youtube#video",
        "id": vid,
        "snippet": {
            "title": title, "description": description, "channelId": channel_id, "channelTitle": channel_title,
            "publishedAt": iso(published), "tags": tags or [], "categoryId": "28", "defaultAudioLanguage": lang,
        },
        "statistics": stats,
        "contentDetails": {"duration": "PT10M"},
        "status": {"madeForKids": kids},
    }


class _Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, num_retries=0):
        return self.fn()


class FakeYouTube:
    """Supports search, videos, channels, playlistItems, commentThreads."""

    def __init__(self, videos: list[dict] | None = None, search_map: dict[str, list[str]] | None = None):
        self.videos_db: dict[str, dict] = {v["id"]: v for v in (videos or [])}
        self.search_map = search_map or {}
        self.calls: list[tuple[str, dict]] = []
        self.fail_queue: dict[str, list[Exception]] = {}
        self.inserted: list[dict] = []
        self.threads: dict[str, dict] = {}
        self.my_channel = {"id": "UC" + "m" * 22, "snippet": {"title": "My Channel"}, "statistics": {"subscriberCount": "10"},
                           "contentDetails": {"relatedPlaylists": {"uploads": "UU" + "m" * 22}}}
        self.channels_db: dict[str, dict] = {}
        self.uploads: dict[str, list[str]] = {}

    def fail_next(self, op: str, exc: Exception, times: int = 1):
        self.fail_queue.setdefault(op, []).extend([exc] * times)

    def _maybe_fail(self, op):
        q = self.fail_queue.get(op)
        if q:
            raise q.pop(0)

    # --- resources
    def search(self):
        fake = self

        class R:
            def list(self, **params):
                def run():
                    fake.calls.append(("search.list", params))
                    fake._maybe_fail("search.list")
                    ids = fake.search_map.get(params["q"], [])
                    items = []
                    for vid in ids[: params.get("maxResults", 5)]:
                        v = fake.videos_db[vid]
                        items.append({"kind": "youtube#searchResult", "id": {"kind": "youtube#video", "videoId": vid},
                                      "snippet": {k: v["snippet"][k] for k in ("title", "description", "channelId", "channelTitle", "publishedAt")}})
                    # one malformed item to prove validation
                    items.append({"kind": "youtube#searchResult", "id": {"kind": "youtube#channel", "channelId": "x"}})
                    return {"items": items}
                return _Req(run)
        return R()

    def videos(self):
        fake = self

        class R:
            def list(self, **params):
                def run():
                    fake.calls.append(("videos.list", params))
                    fake._maybe_fail("videos.list")
                    ids = params["id"].split(",")
                    return {"items": [fake.videos_db[i] for i in ids if i in fake.videos_db]}
                return _Req(run)
        return R()

    def channels(self):
        fake = self

        class R:
            def list(self, **params):
                def run():
                    fake.calls.append(("channels.list", params))
                    if params.get("mine"):
                        return {"items": [fake.my_channel]}
                    ids = params["id"].split(",")
                    return {"items": [fake.channels_db[i] for i in ids if i in fake.channels_db]}
                return _Req(run)
        return R()

    def playlistItems(self):
        fake = self

        class R:
            def list(self, **params):
                def run():
                    fake.calls.append(("playlistItems.list", params))
                    ids = fake.uploads.get(params["playlistId"], [])
                    return {"items": [{"contentDetails": {"videoId": v}} for v in ids]}
                return _Req(run)
        return R()

    def commentThreads(self):
        fake = self

        class R:
            def insert(self, part, body):
                def run():
                    fake.calls.append(("commentThreads.insert", body))
                    fake._maybe_fail("commentThreads.insert")
                    tid = f"Ug{len(fake.inserted):020d}"
                    item = {"kind": "youtube#commentThread", "id": tid,
                            "snippet": {"videoId": body["snippet"]["videoId"], "totalReplyCount": 0,
                                        "topLevelComment": {"snippet": {"textOriginal": body["snippet"]["topLevelComment"]["snippet"]["textOriginal"],
                                                                        "likeCount": 0, "authorChannelId": {"value": fake.my_channel["id"]}}}}}
                    fake.inserted.append(item)
                    fake.threads[tid] = item
                    return item
                return _Req(run)

            def list(self, **params):
                def run():
                    fake.calls.append(("commentThreads.list", params))
                    ids = params["id"].split(",")
                    return {"items": [fake.threads[i] for i in ids if i in fake.threads]}
                return _Req(run)
        return R()
