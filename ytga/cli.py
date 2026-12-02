"""Command-line interface:  python -m ytga <command> [options]"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys

from .config import PROJECT_ROOT

log = logging.getLogger("ytga.cli")


def _app():
    from .app import AppContext

    return AppContext()


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


# ------------------------------------------------------------------ commands
def cmd_init(args) -> int:
    from .channels.service import ChannelService

    example = PROJECT_ROOT / "config" / "channels.example.yaml"
    target = PROJECT_ROOT / "config" / "channels.yaml"
    if not target.exists():
        shutil.copy(example, target)
        print(f"Created {target} from the example — edit it for your channels.")
    env = PROJECT_ROOT / ".env"
    if not env.exists():
        shutil.copy(PROJECT_ROOT / ".env.example", env)
        print(f"Created {env} — add your YOUTUBE_API_KEY there.")
    (PROJECT_ROOT / "secrets" / "tokens").mkdir(parents=True, exist_ok=True)
    app = _app()
    with app.db.session() as s:
        chans = ChannelService(s).sync_from_file(app.settings.channels_file)
        print(f"Database ready at {app.settings.database_url}; channels: {', '.join(c.slug for c in chans)}")
    return 0


def cmd_sync(args) -> int:
    from .channels.service import ChannelService

    app = _app()
    with app.db.session() as s:
        chans = ChannelService(s).sync_from_file(app.settings.channels_file)
        print("Synced: " + ", ".join(c.slug for c in chans))
    return 0


def cmd_channels(args) -> int:
    from .channels.service import ChannelService

    app = _app()
    with app.db.session() as s:
        for c in ChannelService(s).list_channels():
            auth = "authorized" if app.oauth.has_token(c.slug) else "not authorized"
            kws = sum(1 for camp in c.campaigns for k in camp.keywords if k.enabled)
            print(f"{c.slug:24} {'enabled ' if c.enabled else 'disabled'}  {auth:15} campaigns={len(c.campaigns)} keywords={kws}  {c.name}")
    return 0


def cmd_auth(args) -> int:
    from .channels.service import ChannelService

    app = _app()
    with app.db.session() as s:
        ch = ChannelService(s).require(args.channel)
    print(f"Authorizing '{ch.name}'. In the browser, sign in and choose the YouTube channel '{ch.name}'.")
    if args.manual:
        app.oauth.authorize_manual(ch.slug)
    else:
        app.oauth.authorize_interactive(ch.slug, port=args.port, timeout_seconds=args.timeout)
    client = app.channel_client(ch)
    yt_id = app.verify_channel_identity(ch, client)
    with app.db.session() as s:
        row = ChannelService(s).require(ch.slug)
        if not row.youtube_channel_id:
            row.youtube_channel_id = yt_id
    print(f"Authorized. Token stored for '{ch.slug}' (YouTube channel id {yt_id}).")
    return 0


def cmd_whoami(args) -> int:
    from .channels.service import ChannelService

    app = _app()
    with app.db.session() as s:
        ch = ChannelService(s).require(args.channel)
    me = app.channel_client(ch).get_my_channel()
    _print(me.model_dump())
    return 0


def cmd_revoke(args) -> int:
    _app().oauth.revoke_local(args.channel)
    print(f"Deleted local token for {args.channel}. Also remove access at https://myaccount.google.com/permissions")
    return 0


def cmd_discover(args) -> int:
    app = _app()
    slugs = [args.channel] if args.channel else _enabled(app)
    for slug in slugs:
        r = app.discovery().run_channel(slug, campaign_id=args.campaign, max_keywords=args.max_keywords)
        _print({"channel": slug, "status": r.status, "keywords": r.keywords_searched, "found": r.videos_found,
                "new": r.videos_new, "near_duplicates": r.duplicates_flagged, "quota_units": r.quota_used, "errors": r.errors})
    return 0


def cmd_score(args) -> int:
    app = _app()
    for slug in ([args.channel] if args.channel else _enabled(app)):
        _print({"channel": slug, **app.relevance().score_channel(slug, rescore=args.rescore)})
    return 0


def cmd_draft(args) -> int:
    app = _app()
    for slug in ([args.channel] if args.channel else _enabled(app)):
        _print({"channel": slug, **app.drafts().draft_channel(slug, include_review=not args.high_only, limit=args.limit)})
    return 0


def cmd_pipeline(args) -> int:
    from .scheduler import run_pipeline

    _print(run_pipeline(_app(), [args.channel] if args.channel else None, max_keywords=args.max_keywords).channels)
    return 0


def cmd_schedule(args) -> int:
    from .scheduler import Scheduler

    app = _app()
    print(f"Running discovery → scoring → drafting every {args.interval_minutes} min. Ctrl+C to stop. (Never publishes.)")
    Scheduler(app, args.interval_minutes, [args.channel] if args.channel else None, args.max_keywords).run_forever(
        max_runs=1 if args.once else None)
    return 0


def cmd_queue(args) -> int:
    app = _app()
    for it in app.review().queue(status=args.status, channel_slug=args.channel):
        print(f"#{it.draft_id:<5} [{it.channel_slug}] score={it.score} {it.status}\n  {it.title}\n  {it.video_url}\n  > {it.final_text}\n")
    return 0


def cmd_review(args) -> int:
    rs = _app().review(reviewer=args.reviewer)
    if args.action == "approve":
        rs.approve(args.draft_id, args.notes)
    elif args.action == "reject":
        rs.reject(args.draft_id, args.notes)
    elif args.action == "reopen":
        rs.reopen(args.draft_id, args.notes)
    elif args.action == "edit":
        problems = rs.edit(args.draft_id, args.text, args.notes)
        if problems:
            print("Saved, but cannot be approved until fixed: " + "; ".join(problems))
    print(f"Draft {args.draft_id}: {args.action} done")
    return 0


def cmd_publish(args) -> int:
    from .youtube.errors import PublishBlockedError

    app = _app()
    items = [i for i in app.review().queue(status="approved") if i.draft_id == args.draft_id]
    if not items:
        print(f"Draft {args.draft_id} is not in the approved queue.")
        return 1
    it = items[0]
    print(f"Channel : {it.channel_name}\nVideo   : {it.title}\n          {it.video_url}\nComment : {it.final_text}")
    if it.resource_url:
        print(f"Link    : {it.resource_url}")
    if not args.yes and input("Publish this comment now? [y/N] ").strip().lower() != "y":
        print("Cancelled.")
        return 1
    try:
        out = app.publisher().publish(args.draft_id)
    except PublishBlockedError as exc:
        print(f"Blocked: {exc}")
        return 2
    _print(out.__dict__)
    return 0 if out.ok else 3


def cmd_metrics(args) -> int:
    app = _app()
    for slug in ([args.channel] if args.channel else _enabled(app)):
        print(f"{slug}: refreshed {app.publisher().refresh_metrics(slug)} comments")
    return 0


def cmd_insights(args) -> int:
    payload = _app().insights().analyze(args.channel, window_days=args.window_days, max_queries=args.max_queries)
    if args.json:
        _print(payload)
    else:
        print(f"Videos analyzed: {payload['videos_analyzed']}  (queries: {', '.join(payload['queries'])})")
        print("\nTop creators:")
        for c in payload["creators"][:10]:
            print(f"  {c['channel_title']:<35} videos={c['videos_in_niche']} median views/day={c['median_views_per_day']}")
        print("\nEmerging topics:")
        for e in payload["emerging_topics"][:10]:
            print(f"  {e['topic']:<30} growth x{e['growth']}  views/day={e['median_views_per_day']}")
        print("\nContent gaps:")
        for g in payload["content_gaps"][:10]:
            print(f"  {g['term']:<30} demand={g['median_views_per_day']} recent supply={g['recent_videos_90d']} covered={g['covered_by_us']}")
        print("\nVideo ideas:")
        for i in payload["video_ideas"]:
            print(f"  - {i['idea']}  ({i['reason']})")
    return 0


def cmd_my_videos(args) -> int:
    app = _app()
    lib = app.own_videos()
    if args.action == "sync":
        _print(lib.sync_uploads(args.channel, max_items=args.max))
    elif args.action == "add":
        if not args.video:
            print("Give the video URL: python -m ytga my-videos add <channel> --video <url> [--summary \"...\"]")
            return 1
        ov = lib.add(args.channel, args.video, args.summary)
        print(f"Added: {ov.title}\n  summary: {ov.summary}")
    elif args.action == "summary":
        lib.update(args.channel, parse_id(args.video), summary=args.summary or "")
        print("Summary updated")
    elif args.action in ("disable", "enable"):
        lib.update(args.channel, parse_id(args.video), enabled=args.action == "enable")
        print(f"{args.action}d")
    elif args.action == "suggest":
        print(f"Added link suggestions to {app.linker().assign(args.channel)} pending drafts")
    else:
        counts = lib.link_counts(args.channel)
        for v in lib.list(args.channel):
            print(f"{'✓' if v.enabled else '✗'} {v.video_id}  linked {counts.get(v.id, 0)}x  {v.title}\n    {v.summary}")
    return 0


def parse_id(text: str | None) -> str:
    from .promotion.library import parse_video_id

    return parse_video_id(text or "")


def cmd_quota(args) -> int:
    app = _app()
    q = app.quota
    _print({"quota_day_pacific": str(q.today()), "daily_limit": q.daily_limit, "used": q.used_today(),
            "remaining_for_discovery": q.remaining("discovery"), "remaining_for_publishing": q.remaining("publish"),
            "breakdown": q.breakdown_today()})
    return 0


def cmd_export(args) -> int:
    import yaml

    from .channels.service import ChannelService

    app = _app()
    with app.db.session() as s:
        print(yaml.safe_dump(ChannelService(s).export_config(), sort_keys=False, allow_unicode=True))
    return 0


def cmd_dashboard(args) -> int:
    import subprocess

    return subprocess.call([sys.executable, "-m", "streamlit", "run", str(PROJECT_ROOT / "dashboard" / "app.py")])


def _enabled(app) -> list[str]:
    from .channels.service import ChannelService

    with app.db.session() as s:
        return [c.slug for c in ChannelService(s).list_channels(enabled_only=True)]


# ------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ytga", description="YouTube Growth Assistant")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create .env, config/channels.yaml and the database").set_defaults(func=cmd_init)
    sub.add_parser("sync-channels", help="load config/channels.yaml into the database").set_defaults(func=cmd_sync)
    sub.add_parser("channels", help="list channels and auth status").set_defaults(func=cmd_channels)

    a = sub.add_parser("auth", help="authorize a channel with Google OAuth (opens a browser)")
    a.add_argument("channel")
    a.add_argument("--port", type=int, default=0)
    a.add_argument("--timeout", type=int, default=300, help="seconds to wait for the browser sign-in")
    a.add_argument("--manual", action="store_true",
                   help="paste the redirected address instead of using a local listener (firewall/antivirus issues)")
    a.set_defaults(func=cmd_auth)
    w = sub.add_parser("whoami", help="show which YouTube channel a stored token belongs to")
    w.add_argument("channel")
    w.set_defaults(func=cmd_whoami)
    r = sub.add_parser("revoke", help="delete the stored token of a channel")
    r.add_argument("channel")
    r.set_defaults(func=cmd_revoke)

    d = sub.add_parser("discover", help="search configured keywords and store new videos")
    d.add_argument("--channel")
    d.add_argument("--campaign", type=int)
    d.add_argument("--max-keywords", type=int, help="limit keywords per run to save quota (100 units each)")
    d.set_defaults(func=cmd_discover)
    sc = sub.add_parser("score", help="score new videos for relevance")
    sc.add_argument("--channel")
    sc.add_argument("--rescore", action="store_true")
    sc.set_defaults(func=cmd_score)
    dr = sub.add_parser("draft", help="create comment drafts for relevant videos (review queue)")
    dr.add_argument("--channel")
    dr.add_argument("--limit", type=int, default=25)
    dr.add_argument("--high-only", action="store_true", help="only draft for 'highly relevant' videos")
    dr.set_defaults(func=cmd_draft)
    pl = sub.add_parser("pipeline", help="discover → score → draft once")
    pl.add_argument("--channel")
    pl.add_argument("--max-keywords", type=int)
    pl.set_defaults(func=cmd_pipeline)
    sh = sub.add_parser("schedule", help="run the pipeline on an interval (never publishes)")
    sh.add_argument("--interval-minutes", type=int, default=360)
    sh.add_argument("--channel")
    sh.add_argument("--max-keywords", type=int)
    sh.add_argument("--once", action="store_true")
    sh.set_defaults(func=cmd_schedule)

    q = sub.add_parser("queue", help="list drafts")
    q.add_argument("--status", default="pending_review")
    q.add_argument("--channel")
    q.set_defaults(func=cmd_queue)
    rv = sub.add_parser("review", help="approve / reject / reopen / edit a draft")
    rv.add_argument("action", choices=["approve", "reject", "reopen", "edit"])
    rv.add_argument("draft_id", type=int)
    rv.add_argument("--text", default="")
    rv.add_argument("--notes", default="")
    rv.add_argument("--reviewer", default="cli-user")
    rv.set_defaults(func=cmd_review)
    pb = sub.add_parser("publish", help="publish ONE approved draft (asks for confirmation)")
    pb.add_argument("draft_id", type=int)
    pb.add_argument("--yes", action="store_true", help="skip the confirmation prompt for this single draft")
    pb.set_defaults(func=cmd_publish)
    m = sub.add_parser("metrics", help="refresh like/reply counts of published comments")
    m.add_argument("--channel")
    m.set_defaults(func=cmd_metrics)

    ins = sub.add_parser("insights", help="competitor & content discovery report")
    ins.add_argument("channel")
    ins.add_argument("--window-days", type=int, default=90)
    ins.add_argument("--max-queries", type=int, default=6)
    ins.add_argument("--json", action="store_true")
    ins.set_defaults(func=cmd_insights)

    mv = sub.add_parser("my-videos", help="your own videos that can be suggested as related links")
    mv.add_argument("action", choices=["list", "sync", "add", "summary", "disable", "enable", "suggest"])
    mv.add_argument("channel")
    mv.add_argument("--video", help="video URL or ID (add/summary/disable/enable)")
    mv.add_argument("--summary", help="one-line summary shown next to the link")
    mv.add_argument("--max", type=int, default=50, help="how many recent uploads to sync")
    mv.set_defaults(func=cmd_my_videos)

    sub.add_parser("quota", help="show today's API quota usage").set_defaults(func=cmd_quota)
    sub.add_parser("export-config", help="print DB channel config as YAML").set_defaults(func=cmd_export)
    sub.add_parser("dashboard", help="start the Streamlit dashboard").set_defaults(func=cmd_dashboard)
    return p


def main(argv: list[str] | None = None) -> int:
    from .youtube.errors import YouTubeError

    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (YouTubeError, ValueError, FileNotFoundError) as exc:
        logging.getLogger("ytga").debug("command failed", exc_info=True)
        print(f"Error: {exc}", file=sys.stderr)
        return 1
