"""YouTube Growth Assistant — Streamlit dashboard.

Run:  streamlit run dashboard/app.py      (or: python -m ytga dashboard)
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import altair as alt  # noqa: E402  (bundled with Streamlit)
import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402
import yaml  # noqa: E402
from sqlalchemy import select  # noqa: E402

from ytga.analytics import reports  # noqa: E402
from ytga.app import AppContext  # noqa: E402
from ytga.channels.config_schema import CampaignConfig, ChannelConfig  # noqa: E402
from ytga.channels.service import ChannelService  # noqa: E402
from ytga.db.models import Campaign, Channel, DiscoveredVideo, DiscoveryRun, RelevanceScore  # noqa: E402
from ytga.youtube.errors import PublishBlockedError, YouTubeError  # noqa: E402
from ytga.workflow.review import ReviewError  # noqa: E402

st.set_page_config(page_title="YouTube Growth Assistant", page_icon="📈", layout="wide")

# Validated categorical order (fixed per channel, never by rank) and status colours.
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
OTHER = "#8a8a8a"
CLASS_COLORS = {"highly_relevant": "#0aac23", "needs_review": "#fbb315", "discard": "#dc3c3d"}
CLASS_LABELS = {"highly_relevant": "✅ Highly relevant", "needs_review": "🟡 Needs review", "discard": "⛔ Discard"}


@st.cache_resource
def get_app() -> AppContext:
    app = AppContext()
    with app.db.session() as s:
        if not ChannelService(s).list_channels() and app.settings.channels_file.exists():
            ChannelService(s).sync_from_file(app.settings.channels_file)
    return app


app = get_app()


def channels(enabled_only: bool = False) -> list[Channel]:
    with app.db.session() as s:
        return ChannelService(s).list_channels(enabled_only)


def channel_colors() -> dict[str, str]:
    with app.db.session() as s:
        names = [c.name for c in s.scalars(select(Channel).order_by(Channel.id))]
    return {n: (SERIES[i] if i < len(SERIES) else OTHER) for i, n in enumerate(names)}


def color_scale(field: str, mapping: dict[str, str]):
    return alt.Color(f"{field}:N", scale=alt.Scale(domain=list(mapping), range=list(mapping.values())),
                     legend=alt.Legend(title=None, orient="top"))


def channel_picker(key: str, allow_all: bool = True, enabled_only: bool = False) -> Channel | None:
    chans = channels(enabled_only)
    if not chans:
        st.info("No channels configured yet. Add one under **Channel Management**.")
        return None
    opts = (["All channels"] if allow_all else []) + [c.name for c in chans]
    choice = st.selectbox("Channel", opts, key=key)
    return next((c for c in chans if c.name == choice), None)


def show_error(exc: Exception) -> None:
    code = getattr(exc, "code", None)
    st.error(f"{type(exc).__name__}{f' ({code})' if code else ''}: {exc}")


def lines(text: str) -> list[str]:
    return [l.strip() for l in (text or "").splitlines() if l.strip()]


# =============================================================== pages
def page_overview():
    st.title("📈 Overview")
    ov = reports.overview(app.db)
    c = st.columns(5)
    c[0].metric("Configured channels", ov["channels"], help=f"{ov['channels_enabled']} enabled")
    c[1].metric("Videos discovered", ov["videos_discovered"])
    c[2].metric("Relevant videos", ov["relevant_videos"], help=f"{ov['highly_relevant']} highly relevant")
    c[3].metric("Pending reviews", ov["pending_reviews"])
    c[4].metric("Published comments", ov["published_comments"],
                help=f"{ov['failed_publications']} failed" if ov["failed_publications"] else None)

    st.subheader("Channels")
    rows = []
    for ch in channels():
        o = reports.overview(app.db, ch.id)
        rows.append({"Channel": ch.name, "Enabled": ch.enabled,
                     "OAuth": "authorized" if app.oauth.has_token(ch.slug) else "not authorized",
                     "Discovered": o["videos_discovered"], "Relevant": o["relevant_videos"],
                     "Pending review": o["pending_reviews"], "Approved": o["approved"],
                     "Published": o["published_comments"], "Channel URL": ch.channel_url})
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True,
                     column_config={"Channel URL": st.column_config.LinkColumn()})

    q = app.quota
    st.subheader("API quota today (resets midnight Pacific)")
    used = q.used_today()
    st.progress(min(1.0, used / max(1, q.daily_limit)),
                text=f"{used:,} / {q.daily_limit:,} units used · {q.remaining('discovery'):,} left for discovery · "
                     f"{q.remaining('publish'):,} left for publishing (reserve {q.publish_reserve:,})")

    st.subheader("Recent discovery runs")
    with app.db.session() as s:
        runs = s.execute(select(Channel.name, DiscoveryRun.started_at, DiscoveryRun.status, DiscoveryRun.keywords_searched,
                                DiscoveryRun.videos_found, DiscoveryRun.videos_new, DiscoveryRun.quota_used, DiscoveryRun.error)
                         .join(Channel, DiscoveryRun.channel_id == Channel.id)
                         .order_by(DiscoveryRun.started_at.desc()).limit(15)).all()
    if runs:
        st.dataframe(pd.DataFrame(runs, columns=["Channel", "Started", "Status", "Keywords", "Found", "New", "Quota", "Error"]),
                     hide_index=True, use_container_width=True)
    else:
        st.caption("No discovery runs yet — start one under **Video Discovery**.")


def page_channels():
    st.title("🛠️ Channel Management")
    tab_edit, tab_campaigns, tab_auth, tab_io = st.tabs(["Channel settings", "Campaigns & keywords", "Authorization", "Import / export"])

    chans = channels()
    names = ["➕ New channel"] + [c.name for c in chans]
    with tab_edit:
        choice = st.selectbox("Select channel", names, index=1 if chans else 0)
        ch = next((c for c in chans if c.name == choice), None)
        with st.form("channel_form"):
            col1, col2 = st.columns(2)
            slug = col1.text_input("Slug (unique id, lowercase-dashes)", value=ch.slug if ch else "", disabled=ch is not None)
            name = col2.text_input("Display name", value=ch.name if ch else "")
            url = col1.text_input("Channel URL (https)", value=(ch.channel_url or "") if ch else "")
            ycid = col2.text_input("YouTube channel ID (UC…)", value=(ch.youtube_channel_id or "") if ch else "")
            desc = st.text_area("Channel description", value=ch.description if ch else "", height=80)
            col1, col2 = st.columns(2)
            tone = col1.text_input("Tone", value=ch.tone if ch else "")
            tsets = ["analytical", "cultural", "default"]
            tset = col2.selectbox("Comment template set", tsets,
                                  index=tsets.index(ch.template_set) if ch and ch.template_set in tsets else 2)
            guide = st.text_area("Tone guidelines (also given to the LLM drafter)", value=ch.tone_guidelines if ch else "", height=80)
            col1, col2 = st.columns(2)
            topics = col1.text_area("Topics (one per line)", value="\n".join(ch.topics) if ch else "", height=150)
            concepts = col2.text_area("Concept vocabulary (YAML: topic: [terms])",
                                      value=yaml.safe_dump(ch.concepts, allow_unicode=True, sort_keys=False) if ch and ch.concepts else "",
                                      height=150, help="Related terms per topic. Capitalise proper nouns (e.g. Diwali).")
            aud = (ch.audience if ch else {}) or {}
            col1, col2, col3 = st.columns(3)
            langs = col1.text_input("Audience languages (comma)", value=",".join(aud.get("languages", ["en"])))
            signals = col2.text_area("Audience signal terms (one per line)", value="\n".join(aud.get("signal_terms", [])), height=100)
            negs = col3.text_area("Negative keywords (one per line)", value="\n".join(ch.negative_keywords) if ch else "", height=100)
            aud_desc = st.text_input("Audience description", value=aud.get("description", ""))
            col1, col2, col3 = st.columns(3)
            allow_links = col1.checkbox("Allow optional resource links", value=ch.allow_links if ch else False,
                                        help="Even when enabled, a reviewer must add a link per comment and confirm it is relevant.")
            utm = col2.text_input("UTM campaign (tracking)", value=(ch.utm_campaign or "") if ch else "")
            enabled = col3.checkbox("Enabled", value=ch.enabled if ch else True)
            if st.form_submit_button("💾 Save channel", type="primary"):
                try:
                    cfg = ChannelConfig(
                        slug=slug.strip(), name=name.strip(), youtube_channel_id=ycid, channel_url=url, description=desc,
                        tone=tone, tone_guidelines=guide, template_set=tset, allow_links=allow_links, utm_campaign=utm or None,
                        enabled=enabled, topics=lines(topics), concepts=yaml.safe_load(concepts) or {} if concepts.strip() else {},
                        audience={"description": aud_desc, "languages": [l.strip() for l in langs.split(",") if l.strip()],
                                  "signal_terms": lines(signals)},
                        negative_keywords=lines(negs))
                    with app.db.session() as s:
                        ChannelService(s).upsert_channel(cfg)
                    st.success(f"Saved {cfg.name}")
                    st.rerun()
                except Exception as exc:
                    show_error(exc)
        if ch:
            label = "⏸️ Disable channel" if ch.enabled else "▶️ Enable channel"
            if st.button(label):
                with app.db.session() as s:
                    ChannelService(s).set_enabled(ch.slug, not ch.enabled)
                st.rerun()

    with tab_campaigns:
        ch = channel_picker("camp_channel", allow_all=False)
        if ch:
            with app.db.session() as s:
                camps = list(s.scalars(select(Campaign).where(Campaign.channel_id == ch.id)))
                data = [(c.id, c.name, c.description, c.enabled, c.search_limit, c.max_age_days, c.region_code,
                         c.relevance_language, c.search_order, [k.term for k in c.keywords if k.enabled]) for c in camps]
            for cid, cname, cdesc, cen, lim, age, region, lang, order, kws in data:
                with st.expander(f"{'🟢' if cen else '⚪'} {cname} — {len(kws)} keywords"):
                    with st.form(f"camp_{cid}"):
                        d = st.text_input("Description", value=cdesc)
                        c1, c2, c3, c4 = st.columns(4)
                        lim_v = c1.number_input("Search limit / keyword", 1, 50, lim)
                        age_v = c2.number_input("Max video age (days)", 1, 3650, age)
                        order_v = c3.selectbox("Order", ["relevance", "date", "viewCount", "rating"],
                                               index=["relevance", "date", "viewCount", "rating"].index(order))
                        en_v = c4.checkbox("Enabled", value=cen)
                        c1, c2 = st.columns(2)
                        region_v = c1.text_input("Region code (e.g. IN, US)", value=region or "")
                        lang_v = c2.text_input("Relevance language (e.g. en)", value=lang or "")
                        kw_v = st.text_area("Keywords (one per line)", value="\n".join(kws), height=140)
                        if st.form_submit_button("Save campaign"):
                            try:
                                cfg = CampaignConfig(name=cname, description=d, enabled=en_v, search_limit=int(lim_v),
                                                     max_age_days=int(age_v), region_code=region_v or None,
                                                     relevance_language=lang_v or None, search_order=order_v, keywords=lines(kw_v))
                                with app.db.session() as s:
                                    svc = ChannelService(s)
                                    camp = svc.upsert_campaign(svc.require(ch.slug), cfg)
                                    svc.set_keywords(camp, cfg.keywords, replace=True)
                                st.success("Saved")
                                st.rerun()
                            except Exception as exc:
                                show_error(exc)
            with st.form("new_campaign"):
                st.markdown("**Add campaign**")
                n = st.text_input("Campaign name")
                kw = st.text_area("Keywords (one per line)")
                if st.form_submit_button("Create campaign") and n.strip():
                    try:
                        with app.db.session() as s:
                            svc = ChannelService(s)
                            svc.upsert_campaign(svc.require(ch.slug), CampaignConfig(name=n.strip(), keywords=lines(kw)))
                        st.rerun()
                    except Exception as exc:
                        show_error(exc)

    with tab_auth:
        st.markdown(
            "Each channel has its **own** OAuth token (scope `youtube.force-ssl`), stored outside the database in "
            f"`{app.settings.token_dir}` (or the OS keyring). Tokens refresh automatically.")
        for c in channels():
            col1, col2, col3 = st.columns([3, 2, 2])
            col1.write(f"**{c.name}** · `{c.slug}` · {c.youtube_channel_id or 'channel id not set'}")
            has = app.oauth.has_token(c.slug)
            col2.write("🔐 authorized" if has else "⚠️ not authorized")
            if col3.button("Authorize in browser" if not has else "Re-authorize", key=f"auth_{c.slug}"):
                try:
                    with st.spinner("Complete sign-in in the browser window that opened…"):
                        app.oauth.authorize_interactive(c.slug)
                        client = app.channel_client(c)
                        yt = app.verify_channel_identity(c, client)
                        with app.db.session() as s:
                            row = ChannelService(s).require(c.slug)
                            row.youtube_channel_id = row.youtube_channel_id or yt
                    st.success(f"Authorized as {yt}")
                except Exception as exc:
                    show_error(exc)
        st.caption("Alternatively run `python -m ytga auth <slug>` in a terminal.")

    with tab_io:
        if st.button(f"🔄 Sync from {app.settings.channels_file.name}"):
            try:
                with app.db.session() as s:
                    ChannelService(s).sync_from_file(app.settings.channels_file)
                st.success("Synced")
            except Exception as exc:
                show_error(exc)
        with app.db.session() as s:
            export = yaml.safe_dump(ChannelService(s).export_config(), sort_keys=False, allow_unicode=True)
        st.download_button("⬇️ Export current configuration (YAML)", export, file_name="channels.yaml")


def page_discovery():
    st.title("🔎 Video Discovery")
    ch = channel_picker("disc_channel", allow_all=True)

    with st.expander("Run discovery", expanded=False):
        target = [ch] if ch else channels(enabled_only=True)
        n_kw = 0
        with app.db.session() as s:
            for c in target:
                n_kw += sum(1 for camp in s.get(Channel, c.id).campaigns if camp.enabled for k in camp.keywords if k.enabled)
        max_kw = st.number_input("Max keywords this run (each search costs 100 quota units)", 1, max(1, n_kw), min(n_kw or 1, 10))
        st.caption(f"Estimated cost ≈ {int(max_kw) * 100 * len(target)} units · {app.quota.remaining('discovery'):,} available for discovery today")
        if st.button("▶️ Discover, score and draft", type="primary"):
            from ytga.scheduler import run_pipeline
            with st.spinner("Searching YouTube…"):
                try:
                    rep = run_pipeline(app, [c.slug for c in target], max_keywords=int(max_kw))
                    st.json(rep.channels)
                except Exception as exc:
                    show_error(exc)
        st.divider()
        if ch:
            with app.db.session() as s:
                camps = {c.name: c.id for c in s.scalars(select(Campaign).where(Campaign.channel_id == ch.id))}
            c1, c2, c3 = st.columns([2, 3, 1])
            camp_name = c1.selectbox("Campaign", list(camps)) if camps else None
            term = c2.text_input("Search keyword")
            lim = c3.number_input("Limit", 1, 50, 15)
            if st.button("🔍 Search keyword") and term.strip() and camp_name:
                try:
                    r = app.discovery().search_keyword(ch.slug, camps[camp_name], term, int(lim))
                    app.relevance().score_channel(ch.slug)
                    st.success(f"{r.videos_found} found, {r.videos_new} new ({r.quota_used} quota units)")
                except Exception as exc:
                    show_error(exc)
        else:
            st.caption("Select a single channel to run an ad-hoc keyword search.")

    with app.db.session() as s:
        q = (select(DiscoveredVideo.id, Channel.name, DiscoveredVideo.title, DiscoveredVideo.yt_channel_title,
                    DiscoveredVideo.published_at, DiscoveredVideo.view_count, RelevanceScore.total,
                    RelevanceScore.classification, DiscoveredVideo.status, DiscoveredVideo.url, Campaign.name)
             .join(Channel, DiscoveredVideo.channel_id == Channel.id)
             .join(Campaign, DiscoveredVideo.campaign_id == Campaign.id)
             .outerjoin(RelevanceScore, RelevanceScore.discovered_video_id == DiscoveredVideo.id))
        if ch:
            q = q.where(DiscoveredVideo.channel_id == ch.id)
        df = pd.DataFrame(s.execute(q).all(), columns=["id", "Channel", "Title", "Creator", "Published", "Views", "Score",
                                                        "Classification", "Status", "URL", "Campaign"])
    if df.empty:
        st.info("No videos discovered yet.")
        return
    c1, c2, c3, c4 = st.columns([2, 2, 1, 1])
    classes = c1.multiselect("Classification", list(CLASS_LABELS), default=["highly_relevant", "needs_review"],
                             format_func=CLASS_LABELS.get)
    text = c2.text_input("Filter title / creator")
    min_score = c3.slider("Min score", 0, 100, 0)
    sort = c4.selectbox("Sort by", ["Score", "Published", "Views"])
    f = df[df["Classification"].isin(classes) | (df["Classification"].isna() & (len(classes) == 0))] if classes else df
    f = f[f["Score"].fillna(0) >= min_score]
    if text:
        f = f[f["Title"].str.contains(text, case=False) | f["Creator"].str.contains(text, case=False)]
    f = f.sort_values(sort, ascending=False, na_position="last")
    f = f.assign(Classification=f["Classification"].map(CLASS_LABELS).fillna("not scored"))
    st.caption(f"{len(f)} of {len(df)} videos")
    event = st.dataframe(f.drop(columns=["id"]), hide_index=True, use_container_width=True, on_select="rerun",
                         selection_mode="single-row",
                         column_config={"URL": st.column_config.LinkColumn("Open", display_text="▶ YouTube"),
                                        "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.0f"),
                                        "Views": st.column_config.NumberColumn(format="%d")})
    sel = event.selection.rows if event and hasattr(event, "selection") else []
    if sel:
        vid_id = int(f.iloc[sel[0]]["id"])
        video_detail(vid_id)


def video_detail(vid_id: int):
    with app.db.session() as s:
        v = s.get(DiscoveredVideo, vid_id)
        sc = v.score
        has_draft = v.draft is not None
        info = dict(title=v.title, url=v.url, desc=v.description, creator=v.yt_channel_title, comments=v.comments_enabled)
        breakdown = None if sc is None else {"Topic (40)": sc.topic_score, "Title (20)": sc.title_score,
                                             "Description (15)": sc.description_score, "Audience (15)": sc.audience_score,
                                             "Freshness (10)": sc.freshness_score}
        rationale = sc.rationale if sc else {}
        total = sc.total if sc else None
    st.subheader(info["title"])
    c1, c2 = st.columns([3, 2])
    with c1:
        st.video(info["url"])
        st.markdown(f"[Open on YouTube]({info['url']}) · by **{info['creator']}**")
        with st.expander("Description"):
            st.text(info["desc"] or "(no description)")
    with c2:
        if breakdown:
            st.metric("Relevance score", f"{total:.0f} / 100")
            bdf = pd.DataFrame({"Component": list(breakdown), "Points": list(breakdown.values()),
                                "Max": [40, 20, 15, 15, 10]})
            bar = alt.Chart(bdf).mark_bar(cornerRadiusEnd=4, color=SERIES[0], size=14).encode(
                x=alt.X("Points:Q", scale=alt.Scale(domain=[0, 40]), title=None),
                y=alt.Y("Component:N", sort=None, title=None),
                tooltip=["Component", "Points", "Max"])
            st.altair_chart(bar, use_container_width=True)
            with st.expander("Why this score?"):
                st.json(rationale)
        if not info["comments"]:
            st.warning("Comments are disabled on this video.")
        elif not has_draft and st.button("✍️ Create comment draft", key=f"draft_{vid_id}"):
            did = app.drafts().draft_video(vid_id)
            st.success("Draft added to review queue" if did else "No acceptable draft could be generated for this video.")


def page_review():
    st.title("📝 Comment Review")
    ch = channel_picker("rev_channel")
    status = st.radio("Status", ["pending_review", "approved", "rejected", "failed", "published"], horizontal=True,
                      format_func=lambda s: s.replace("_", " ").title())
    items = app.review().queue(status=status, channel_slug=ch.slug if ch else None)
    if not items:
        st.info("Nothing here.")
        return
    page_size = 5
    pages = (len(items) - 1) // page_size + 1
    page = st.number_input(f"Page (of {pages})", 1, pages, 1) if pages > 1 else 1
    rs = app.review()
    for it in items[(page - 1) * page_size: page * page_size]:
        with st.container(border=True):
            c1, c2 = st.columns([2, 3])
            with c1:
                st.markdown(f"**{it.title}**  \n[▶ Open on YouTube]({it.video_url}) · {it.creator}")
                st.caption(f"{it.channel_name} · {CLASS_LABELS.get(it.classification, '')} · score {it.score:.0f} · "
                           f"source: {it.source}")
                if st.toggle("Embed video", key=f"emb_{it.draft_id}"):
                    st.video(it.video_url)
                with st.expander("Video description"):
                    st.text(it.description or "(no description)")
                with st.expander("Relevance rationale"):
                    st.json(it.rationale)
            with c2:
                if it.edited_text:
                    st.caption("Original suggestion:")
                    st.markdown(f"> {it.suggested_text}")
                text = st.text_area("Comment", value=it.final_text, key=f"txt_{it.draft_id}", height=110,
                                    disabled=status in ("published",))
                st.caption(f"{len(text)} characters")
                if status != "published":
                    actions = ["save"]
                    if status == "pending_review":
                        actions.append("approve")
                    if status in ("pending_review", "approved", "failed"):
                        actions.append("reject")
                    if status in ("rejected", "approved", "failed"):
                        actions.append("reopen")
                    if status in ("pending_review", "rejected"):
                        actions.append("regenerate")
                    labels = {"save": "💾 Save", "approve": "✅ Approve", "reject": "❌ Reject",
                              "reopen": "↩️ Reopen", "regenerate": "🔁 New draft"}
                    clicked = None
                    for col, act in zip(st.columns(len(actions)), actions):
                        if col.button(labels[act], key=f"{act}_{it.draft_id}", use_container_width=True,
                                      type="primary" if act == "approve" else "secondary"):
                            clicked = act
                    try:
                        if clicked == "save":
                            probs = rs.edit(it.draft_id, text)
                            (st.warning("Saved with issues: " + "; ".join(probs)) if probs else st.success("Saved"))
                        elif clicked == "approve":
                            if text.strip() != it.final_text:
                                rs.edit(it.draft_id, text)
                            rs.approve(it.draft_id)
                            st.rerun()
                        elif clicked == "reject":
                            rs.reject(it.draft_id)
                            st.rerun()
                        elif clicked == "reopen":
                            rs.reopen(it.draft_id)
                            st.rerun()
                        elif clicked == "regenerate":
                            from ytga.db.models import CommentDraft
                            with app.db.session() as s:
                                vid = s.get(CommentDraft, it.draft_id).discovered_video_id
                            if app.drafts().draft_video(vid, regenerate=True) is None:
                                st.warning("No alternative draft passed the quality checks.")
                            else:
                                st.rerun()
                    except (ReviewError, ValueError) as exc:
                        show_error(exc)
                    link_section(rs, it)
                elif it.resource_url:
                    st.caption(f"{it.resource_note or ''} {it.resource_url}")


def link_section(rs, it):
    """Link to one of your own videos (suggested automatically, or chosen here)."""
    label = "🔗 Link to your video — suggested" if it.own_video_id else "🔗 Link to your video"
    with st.expander(label, expanded=bool(it.own_video_id)):
        if not it.allow_links:
            st.caption("Links are off for this channel. Turn on *Allow optional resource links* (Channel Management, "
                       "and `allow_links: true` in channels.yaml) to get suggestions from **My Videos**.")
            return
        if it.classification != "highly_relevant":
            st.caption("Links are only offered on highly relevant videos.")
            return
        options = rs.link_options(it.draft_id)
        if not options and not it.own_video_id:
            st.caption("None of your videos match this one closely enough (or this week's limits are reached). "
                       "Add videos under **My Videos**.")
            return
        labels = ["No link"] + [f"{o['title']}" + (f"  · match {o['score']:.2f}" if o["score"] else "") for o in options]
        ids = [None] + [o["own_video_id"] for o in options]
        current = ids.index(it.own_video_id) if it.own_video_id in ids else 0
        pick = st.selectbox("Your video", labels, index=current, key=f"ov_{it.draft_id}")
        note = st.text_area("Line shown before the link", value=it.resource_note or "", key=f"note_{it.draft_id}", height=70,
                             help="Keep it short and honest; the link goes on the next line.")
        if it.resource_url:
            st.caption(f"Link: {it.resource_url}")
        if st.button("Save link", key=f"savelink_{it.draft_id}"):
            try:
                chosen = ids[labels.index(pick)]
                if chosen != it.own_video_id or chosen is None:
                    rs.set_own_video(it.draft_id, chosen, note if chosen else None)
                elif note != (it.resource_note or ""):
                    rs.set_resource_note(it.draft_id, note)
                st.rerun()
            except ReviewError as exc:
                show_error(exc)
        st.caption("Viewers see your comment, then this line and the link. YouTube sometimes holds comments with "
                   "links for the creator to review.")


def page_my_videos():
    st.title("🎬 My Videos")
    st.caption("Your own videos that can be suggested as a related link — only on highly relevant videos, at most "
               f"{int(app.settings.max_link_share * 100)}% of a channel's comments per week, and each one needs your approval.")
    ch = channel_picker("mv_channel", allow_all=False)
    if not ch:
        return
    lib = app.own_videos()
    if not ch.allow_links:
        st.warning("Links are currently **off** for this channel. Set `allow_links: true` for it in "
                   "`config/channels.yaml` and run `python -m ytga sync-channels` (or tick *Allow optional resource "
                   "links* in Channel Management).")
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**Import from your channel**")
        n = st.number_input("Recent uploads to import", 5, 200, 50, step=5)
        if st.button("🔄 Sync my uploads", disabled=not ch.youtube_channel_id,
                     help=None if ch.youtube_channel_id else "Authorize the channel first so its ID is known"):
            try:
                st.success(f"{lib.sync_uploads(ch.slug, int(n))}")
            except Exception as exc:
                show_error(exc)
        if not ch.youtube_channel_id:
            st.caption(f"Channel ID unknown — run `python -m ytga auth {ch.slug}` first.")
    with c2:
        st.markdown("**Add one video**")
        url = st.text_input("Video URL", key="mv_url")
        summ = st.text_input("One-line summary (optional)", key="mv_summary")
        if st.button("➕ Add video") and url.strip():
            try:
                ov = lib.add(ch.slug, url, summ or None)
                st.success(f"Added {ov.title}")
            except Exception as exc:
                show_error(exc)

    vids = lib.list(ch.slug)
    if not vids:
        st.info("No videos yet.")
        return
    counts = lib.link_counts(ch.slug)
    df = pd.DataFrame([{"video_id": v.video_id, "Use": v.enabled, "Title": v.title, "Summary shown with link": v.summary,
                        "Linked in drafts": counts.get(v.id, 0), "Views": v.view_count, "URL": v.url} for v in vids])
    st.markdown("**Your library** — edit summaries, untick videos you never want suggested, then save.")
    edited = st.data_editor(df, hide_index=True, use_container_width=True, key="mv_editor",
                            disabled=["video_id", "Title", "Linked in drafts", "Views", "URL"],
                            column_config={"URL": st.column_config.LinkColumn(display_text="▶ open"),
                                           "video_id": None})
    if st.button("💾 Save changes", type="primary"):
        try:
            for (_, old), (_, new) in zip(df.iterrows(), edited.iterrows()):
                if old["Summary shown with link"] != new["Summary shown with link"] or old["Use"] != new["Use"]:
                    lib.update(ch.slug, old["video_id"], summary=new["Summary shown with link"], enabled=bool(new["Use"]))
            st.success("Saved")
        except Exception as exc:
            show_error(exc)
    if st.button("✨ Suggest links on pending drafts now"):
        st.success(f"Added suggestions to {app.linker().assign(ch.slug)} drafts — see Comment Review.")


def page_publishing():
    st.title("🚀 Publishing")
    st.markdown(
        f"Approved comments are published **one at a time** by you. Limits: max "
        f"**{app.settings.max_comments_per_channel_per_day}** per channel per 24h, at least "
        f"**{app.settings.min_seconds_between_comments}s** between comments, one comment per video per channel. "
        "Failed publishes are never retried automatically.")
    ch = channel_picker("pub_channel")
    pub = app.publisher()
    items = app.review().queue(status="approved", channel_slug=ch.slug if ch else None)
    st.subheader(f"Approved and ready ({len(items)})")
    for it in items:
        with st.container(border=True):
            st.markdown(f"**{it.channel_name}** → [{it.title}]({it.video_url})")
            st.markdown(f"> {it.final_text}")
            if it.resource_url:
                st.caption(f"+ link: {it.resource_url}")
            problems = pub.preflight(it.draft_id)
            if not app.oauth.has_token(it.channel_slug):
                problems.append(f"channel not authorized — run `python -m ytga auth {it.channel_slug}`")
            if problems:
                st.warning("Cannot publish yet: " + "; ".join(problems))
                continue
            c1, c2 = st.columns([3, 1])
            confirm = c1.checkbox("I have reviewed this comment and want to post it publicly", key=f"conf_{it.draft_id}")
            if c2.button("Publish", key=f"pub_{it.draft_id}", type="primary", disabled=not confirm):
                try:
                    with st.spinner("Publishing…"):
                        out = pub.publish(it.draft_id)
                    if out.ok:
                        st.success(f"Published (thread {out.thread_id})")
                    else:
                        st.error(f"Failed: {out.error_code}: {out.error_message}")
                except (PublishBlockedError, YouTubeError) as exc:
                    show_error(exc)

    st.subheader("Publication status")
    log = reports.publication_log(app.db, ch.id if ch else None)
    if log.empty:
        st.caption("Nothing published yet.")
    else:
        st.dataframe(log, hide_index=True, use_container_width=True,
                     column_config={"url": st.column_config.LinkColumn("Video", display_text="▶ open")})
    if st.button("🔄 Refresh engagement metrics (likes / replies)"):
        for c in ([ch] if ch else channels()):
            try:
                n = pub.refresh_metrics(c.slug)
                st.write(f"{c.name}: {n} comments refreshed")
            except Exception as exc:
                show_error(exc)


def page_analytics():
    st.title("📊 Analytics")
    colors = channel_colors()
    t1, t2, t3, t4 = st.tabs(["Discovery", "Relevance", "Campaign performance", "Content opportunities"])
    with t1:
        st.dataframe(reports.discovery_stats(app.db), hide_index=True, use_container_width=True)
        per_day = reports.discoveries_per_day(app.db)
        if not per_day.empty:
            long = per_day.reset_index().melt(id_vars="day", var_name="channel", value_name="videos")
            long["day"] = pd.to_datetime(long["day"]).dt.strftime("%Y-%m-%d")
            chart = alt.Chart(long).mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4, size=28,
                                             stroke="white", strokeWidth=2).encode(
                x=alt.X("day:O", title=None, axis=alt.Axis(labelAngle=0)),
                y=alt.Y("videos:Q", title="Videos discovered", stack=True),
                color=color_scale("channel", {k: v for k, v in colors.items() if k in set(long["channel"])}),
                tooltip=["day:O", "channel:N", "videos:Q"]).properties(height=280)
            st.altair_chart(chart, use_container_width=True)
    with t2:
        dist = reports.relevance_distribution(app.db)
        if dist.empty:
            st.caption("No scores yet.")
        else:
            c1, c2, c3 = st.columns(3)
            for col, cls in zip((c1, c2, c3), CLASS_LABELS):
                col.metric(CLASS_LABELS[cls], int((dist["classification"] == cls).sum()))
            dist["label"] = dist["classification"].map(CLASS_LABELS)
            hist = alt.Chart(dist).mark_bar(cornerRadiusTopLeft=3, cornerRadiusTopRight=3).encode(
                x=alt.X("total:Q", bin=alt.Bin(step=10, extent=[0, 100]), title="Relevance score"),
                y=alt.Y("count():Q", title="Videos"),
                color=alt.Color("label:N", scale=alt.Scale(domain=[CLASS_LABELS[k] for k in CLASS_COLORS],
                                                           range=list(CLASS_COLORS.values())),
                                legend=alt.Legend(title=None, orient="top")),
                tooltip=["label:N", "count():Q"]).properties(height=260)
            st.altair_chart(hist, use_container_width=True)
            st.caption("Thresholds: ≥80 highly relevant · 60–79 needs review · <60 discard")
            comp = dist.groupby("channel")[["topic", "title", "description", "audience", "freshness"]].mean().round(1)
            st.markdown("**Average component scores** (max 40 / 20 / 15 / 15 / 10)")
            st.dataframe(comp, use_container_width=True)
    with t3:
        camp = reports.campaign_performance(app.db)
        st.dataframe(camp, hide_index=True, use_container_width=True)
        st.caption("relevance_rate = relevant ÷ discovered · approval_rate = approved ÷ reviewed (0–1)")
        st.markdown("**Keyword performance** — yield = relevant ÷ discovered")
        st.dataframe(reports.keyword_performance(app.db), hide_index=True, use_container_width=True)
    with t4:
        opp = reports.content_opportunities(app.db)
        st.markdown("**Relevant videos not yet engaged with**")
        st.dataframe(opp["open_videos"], hide_index=True, use_container_width=True,
                     column_config={"url": st.column_config.LinkColumn("Video", display_text="▶ open")})
        st.markdown("**Creators repeatedly publishing in your niche**")
        st.dataframe(opp["creators"], hide_index=True, use_container_width=True,
                     column_config={"url": st.column_config.LinkColumn("Channel", display_text="open")})


def page_insights():
    st.title("🧭 Competitor & Content Discovery")
    st.caption("Independent of the commenting workflow — finds creators, popular videos, emerging topics, "
               "content gaps and video ideas for your own channels.")
    ch = channel_picker("ins_channel", allow_all=False)
    if not ch:
        return
    c1, c2 = st.columns(2)
    window = c1.slider("Look-back window (days)", 7, 365, 90)
    nq = c2.slider("Search queries (100 units each)", 1, 15, 6)
    if st.button("Run analysis", type="primary"):
        with st.spinner("Analysing niche…"):
            try:
                app.insights().analyze(ch.slug, window_days=window, max_queries=nq)
            except Exception as exc:
                show_error(exc)
    rep = app.insights().latest(ch.slug)
    if rep is None:
        st.info("No report yet for this channel.")
        return
    p = rep.payload
    st.caption(f"Report from {rep.created_at:%Y-%m-%d %H:%M} UTC · {p['videos_analyzed']} videos · "
               f"queries: {', '.join(p['queries'])} · own uploads compared: {p['own_uploads_considered']}")
    if p.get("errors"):
        st.warning("; ".join(p["errors"]))
    t1, t2, t3, t4, t5 = st.tabs(["💡 Video ideas", "🕳️ Content gaps", "🌱 Emerging topics", "🔥 Popular videos", "👥 Creators"])
    with t1:
        st.dataframe(pd.DataFrame(p["video_ideas"]), hide_index=True, use_container_width=True)
    with t2:
        st.dataframe(pd.DataFrame(p["content_gaps"]), hide_index=True, use_container_width=True)
        st.caption("High demand (median views/day) with few recent videos scores highest; topics you already cover are down-weighted.")
    with t3:
        st.dataframe(pd.DataFrame(p["emerging_topics"]), hide_index=True, use_container_width=True)
    with t4:
        st.dataframe(pd.DataFrame(p["popular_videos"]), hide_index=True, use_container_width=True,
                     column_config={"url": st.column_config.LinkColumn("Video", display_text="▶ open")})
    with t5:
        st.dataframe(pd.DataFrame(p["creators"]), hide_index=True, use_container_width=True,
                     column_config={"url": st.column_config.LinkColumn("Channel", display_text="open")})


def page_settings():
    st.title("⚙️ Settings & API status")
    s = app.settings
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**YouTube API**")
        st.write(f"API key for discovery: {'✅ set' if s.youtube_api_key else '⚠️ not set (OAuth used)'}")
        st.write(f"OAuth client secrets: {'✅ found' if s.oauth_client_secrets.exists() else '⚠️ missing'} (`{s.oauth_client_secrets}`)")
        st.write(f"Token storage: `{s.token_backend}` · `{s.token_dir}`")
        st.markdown("**Comment drafting**")
        st.write(f"LLM drafting: {'✅ enabled' if s.llm_enabled else 'off (templates only)'} · model `{s.llm_model}` · "
                 f"Anthropic key: {'✅' if s.anthropic_key_present else '—'}")
        st.write(f"Templates: `{s.templates_file}`")
    with c2:
        st.markdown("**Quota today**")
        q = app.quota
        st.write(f"Day (Pacific): {q.today()} · used {q.used_today():,} / {q.daily_limit:,}")
        bd = q.breakdown_today()
        if bd:
            st.dataframe(pd.DataFrame(bd).T, use_container_width=True)
        st.markdown("**Safety limits**")
        st.write(f"Max comments / channel / 24h: {s.max_comments_per_channel_per_day}")
        st.write(f"Min seconds between comments: {s.min_seconds_between_comments}")
        st.write(f"Database: `{s.database_url}`")
    st.caption("Change these values in `.env` and restart the dashboard.")


PAGES = {
    "Overview": page_overview,
    "Channel Management": page_channels,
    "Video Discovery": page_discovery,
    "Comment Review": page_review,
    "Publishing": page_publishing,
    "My Videos": page_my_videos,
    "Analytics": page_analytics,
    "Competitor & Content": page_insights,
    "Settings & API": page_settings,
}

with st.sidebar:
    st.markdown("## YouTube Growth Assistant")
    choice = st.radio("Navigate", list(PAGES), label_visibility="collapsed")
    ov = reports.overview(app.db)
    st.divider()
    st.caption(f"📝 {ov['pending_reviews']} pending review · ✅ {ov['approved']} approved")

PAGES[choice]()
