# YouTube Growth Assistant

A multi-channel tool for growing YouTube channels through **relevant, human-reviewed community engagement** and
**content research**, built on the official YouTube Data API v3 and Google OAuth 2.0.

It finds videos in your niche by keyword, scores how relevant each one is for each of your channels, drafts a
contextual comment in that channel's tone, and puts every draft in a review queue. You read the video, edit the
comment, approve or reject it, and publish approved comments one at a time. A separate module researches
competitors, popular videos, emerging topics, content gaps and video ideas for your own uploads.

Two channels ship as the sample configuration:

| Channel | Topics | Comment tone |
|---|---|---|
| **Beyond Your Screen** | technology, AI, software development, digital innovation, tech trends, automation | analytical, informative, technology-oriented |
| **Culture of India** | Indian traditions, festivals, heritage, history, mythology, culture | informative, respectful, culturally sensitive |

To add more channels, edit the YAML or use the dashboard. No code changes are needed.

---

## Contents

- [How it works](#how-it-works)
- [Responsible use: built-in guardrails](#responsible-use-built-in-guardrails)
- [Quick start](#quick-start)
- [Project structure](#project-structure)
- [Configuration](#configuration)
- [Relevance engine](#relevance-engine)
- [Comment generation](#comment-generation)
- [Review, approval and publishing](#review-approval-and-publishing)
- [Competitor & content discovery](#competitor--content-discovery)
- [Dashboard](#dashboard)
- [CLI reference](#cli-reference)
- [Security](#security)
- [Error handling & logging](#error-handling--logging)
- [Testing](#testing)
- Docs: [Google Cloud & OAuth setup](docs/GOOGLE_CLOUD_SETUP.md) · [Windows install](docs/WINDOWS_INSTALL.md) · [Database schema](docs/DATABASE_SCHEMA.md)

---

## How it works

```
 channels.yaml ──► channels / campaigns / keywords (SQLite)
                         │
   ┌─────────────────────▼─────────────────────┐
   │ 1. Discovery   search.list + videos.list   │  quota-budgeted, deduplicated
   │ 2. Relevance   0–100 score per channel     │  ≥80 high · 60–79 review · <60 discard
   │ 3. Drafting    templates or Claude (opt.)  │  grounded in title/description, safety-checked
   └─────────────────────┬─────────────────────┘
                         ▼
               Review queue (dashboard / CLI)
        view video · read description · edit · approve / reject
                         ▼
          Publish ONE approved comment (OAuth, per channel)
         daily cap · spacing · 1 per video · identity check
                         ▼
         Status, errors, likes/replies → Analytics

 Independent: Competitor & content discovery → creators, popular videos,
              emerging topics, content gaps, video ideas
```

Steps 1–3 can run on a schedule. **Publishing never runs on a schedule.**

## Responsible use: built-in guardrails

YouTube's [spam policies](https://support.google.com/youtube/answer/2801973) and
[Developer Policies](https://developers.google.com/youtube/terms/developer-policies) prohibit repetitive,
untargeted or automated mass commenting. The application enforces these rules in code (not only in the UI):

* **Human in the loop.** Every comment is a draft until a person approves it. Approved comments are published
  individually, with an explicit confirmation per comment. The scheduler and the pipeline can't publish.
* **Relevance gate.** Drafts are created only for videos scoring ≥ 60 for that specific channel, with comments
  enabled and not made for kids.
* **No fabrication.** Templates and the LLM only use concepts found in the video's own title and description.
  Drafts that claim personal experiences ("when I visited…"), credentials, or numbers that don't appear in the video
  are rejected automatically.
* **No spam patterns.** URLs, "subscribe", "check out my channel", hashtag stuffing and shouting are blocked. A new
  draft must differ from every earlier draft of the same channel (shingle similarity ≤ 0.45).
* **Links are opt-in, per comment.** A resource URL can only be attached when the channel has `allow_links: true`,
  the video is *highly relevant*, and the reviewer confirms the link adds value to that discussion. The tool never
  inserts a link on its own.
* **Rate limits.** Each channel can post at most `YTGA_MAX_COMMENTS_PER_CHANNEL_PER_DAY` comments per 24 h (default
  10), at least `YTGA_MIN_SECONDS_BETWEEN_COMMENTS` apart (default 180 s), and only one comment per video. The last rule
  is a database constraint.
* **Correct identity.** Before posting, the OAuth token is checked against the configured YouTube channel ID.
* **No duplicate posts.** Comment inserts are never retried automatically, because a timeout can still have created
  the comment. Failures go to the reviewer instead.

## Quick start

Requires Python 3.11+. For Windows instructions, see [docs/WINDOWS_INSTALL.md](docs/WINDOWS_INSTALL.md).

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

python -m ytga init                 # creates .env, config/channels.yaml, data/ytga.db
# 1. put your YOUTUBE_API_KEY into .env
# 2. save the OAuth Desktop client JSON as secrets/client_secret.json   (docs/GOOGLE_CLOUD_SETUP.md)
# 3. edit config/channels.yaml, then: python -m ytga sync-channels

python -m ytga auth beyond-your-screen     # browser sign-in; choose the matching channel
python -m ytga auth culture-of-india

python -m ytga pipeline --max-keywords 5   # discover → score → draft
python -m ytga dashboard                   # review, approve and publish at http://localhost:8501
```

## Project structure

```
youtube-growth-assistant/
├── .env.example                 # all settings; copy to .env (git-ignored)
├── .gitignore                   # excludes .env, secrets/, tokens, data/, logs/
├── requirements.txt
├── config/
│   ├── channels.example.yaml    # sample multi-channel configuration
│   └── comment_templates.yaml   # tone-specific templates + question banks
├── dashboard/
│   └── app.py                   # Streamlit dashboard (8 pages)
├── docs/
│   ├── GOOGLE_CLOUD_SETUP.md    # API key, OAuth consent screen, Desktop client, quota
│   ├── WINDOWS_INSTALL.md       # venv, Task Scheduler, troubleshooting
│   └── DATABASE_SCHEMA.md       # relationships, constraints, generated DDL
├── ytga/
│   ├── __main__.py / cli.py     # `python -m ytga …`
│   ├── app.py                   # AppContext: settings, DB, quota, OAuth, service factories
│   ├── config.py                # environment-based settings (no secrets in code)
│   ├── logging_setup.py         # console + rotating file logs with secret redaction
│   ├── scheduler.py             # pipeline + interval scheduler (never publishes)
│   ├── channels/                # YAML schema (pydantic) + channel/campaign/keyword CRUD
│   ├── db/                      # SQLAlchemy models + session management
│   ├── youtube/                 # OAuth & token storage, API client, quota manager,
│   │                            #   error classification, response validation
│   ├── discovery/               # keyword discovery engine + duplicate detection
│   ├── relevance/               # text processing (TF-IDF, concepts) + scoring engine
│   ├── comments/                # templates, safety rules, optional Claude drafter, draft service
│   ├── workflow/                # review queue (approvals audit) + publisher + metrics
│   ├── analytics/               # reporting queries for the dashboard
│   └── insights/                # competitor & content discovery (independent module)
└── tests/                       # pytest suite with an in-memory fake YouTube API
```

## Configuration

### `.env` (settings and secrets, git-ignored)

| Variable | Default | Purpose |
|---|---|---|
| `YOUTUBE_API_KEY` | – | API key for read-only discovery (falls back to channel OAuth if empty) |
| `GOOGLE_OAUTH_CLIENT_SECRETS` | `secrets/client_secret.json` | OAuth Desktop client file |
| `YTGA_TOKEN_DIR` / `YTGA_TOKEN_BACKEND` | `secrets/tokens` / `file` | per-channel token storage (`keyring` = Windows Credential Manager) |
| `YTGA_DATABASE_URL` | `sqlite:///data/ytga.db` | any SQLAlchemy URL |
| `YTGA_DAILY_QUOTA` | `10000` | your project's daily quota |
| `YTGA_QUOTA_RESERVE_FOR_PUBLISHING` | `1000` | units discovery may never use |
| `YTGA_MAX_COMMENTS_PER_CHANNEL_PER_DAY` | `10` | hard publishing cap per channel per 24 h |
| `YTGA_MIN_SECONDS_BETWEEN_COMMENTS` | `180` | spacing between comments of one channel |
| `YTGA_LLM_ENABLED` | `false` | enable Claude drafting |
| `ANTHROPIC_API_KEY` | – | Anthropic API key (only if LLM enabled) |
| `YTGA_LLM_MODEL` | `claude-opus-5-5` | model used for drafting |
| `YTGA_LLM_FALLBACKS` | `true` | server-side refusal fallback (Anthropic API only) |
| `YTGA_LOG_LEVEL` / `YTGA_LOG_DIR` | `INFO` / `logs` | logging |

### `config/channels.yaml` (one entry per channel)

```yaml
channels:
  - slug: culture-of-india              # stable id (also the OAuth token name)
    name: Culture of India
    youtube_channel_id: ""              # filled in automatically by `ytga auth`
    channel_url: https://www.youtube.com/@CultureOfIndia
    description: Documentaries about Indian traditions, festivals, heritage…
    tone: informative, respectful, culturally sensitive
    tone_guidelines: Be respectful of every region, community and belief…
    template_set: cultural              # analytical | cultural | default (comment_templates.yaml)
    allow_links: false                  # allow reviewer-added resource links at all
    utm_campaign: coi-community         # campaign tracking for the channel URL
    topics: [indian festivals, indian heritage, …]
    concepts:                           # related vocabulary per topic (proper nouns capitalised)
      indian festivals: [festival, Diwali, Holi, Onam, …]
    audience:
      languages: [en, hi]
      signal_terms: [documentary, explained, significance]
    negative_keywords: [prank, roast, giveaway]
    campaigns:
      - name: Festivals & Traditions
        search_limit: 25                # max results per keyword (1–50)
        max_age_days: 180               # only videos published in this window
        region_code: IN                 # optional
        relevance_language: en          # optional
        keywords: [significance of Indian festivals, Diwali history and meaning]
```

The full sample, with both channels and four campaigns, is in [`config/channels.example.yaml`](config/channels.example.yaml).
Run `python -m ytga sync-channels` after editing the file. The sync adds and updates, and it never deletes history.
You can also manage everything in the dashboard and export it back to YAML.

## Relevance engine

Each discovered video is scored **separately for each channel** (0–100):

| Component | Max | How it is measured |
|---|---|---|
| Topic relevance | 40 | coverage of the channel's topics through its concept vocabulary (phrase-aware, stemmed) **+** TF-IDF cosine similarity between the video and the channel profile. A contrast check against the other channels' profiles lowers the score when a video fits another channel better. |
| Title relevance | 20 | concept terms in the title + coverage of the search keyword |
| Description relevance | 15 | concept density + profile similarity of the description |
| Audience alignment | 15 | language match, audience signal terms, clickbait/shouting penalties. Negative keywords or made-for-kids → 0. |
| Content freshness | 10 | full points ≤ 7 days, linear decay to 0 at the campaign's `max_age_days` |

The classes are **80–100 highly relevant**, **60–79 needs review** and **below 60 discard**. A negative keyword caps
the total at 40, and near-duplicates are always discarded. The dashboard shows each score with its rationale:
matched topics and terms, similarities and flags.

## Comment generation

1. **Context extraction.** The draft's *focus* is the most specific concept in the title (multi-word terms first,
   then proper nouns). Its *aspect* is a different concept from the description. The question bank comes from the
   focus topic.
2. **Templates.** `config/comment_templates.yaml` has one set per tone. The order is randomised per video, and
   recently used templates go last.
3. **Optional LLM.** With `YTGA_LLM_ENABLED=true`, Claude drafts the comment from the title, description, tone and
   guidelines only. It returns structured JSON and may skip a video. A refusal, error or unsafe output falls back to
   templates.
4. **Safety & uniqueness.** Every draft goes through the content policy and the similarity check before it is queued.

Sample drafts generated from test videos:

> **Beyond Your Screen**: *Appreciate that this treats workflow automation as a set of trade-offs rather than hype.
> Where would you draw the line between what is worth automating and what should stay manual?*
>
> **Culture of India**: *The part about Rama adds a lot of depth to understanding Diwali. Are there regional ways of
> celebrating Diwali that you would like to cover in a future video?*

## Review, approval and publishing

Each queue item has the embedded video, a YouTube link, the title, the description, the score and its rationale, and
an editable comment. The actions are **Save edit**, **Approve**, **Reject**, **Reopen** and **New draft**. Every action
is written to the `approvals` audit table with the reviewer, notes and a text snapshot. An edit that breaks the
content policy is saved, but it can't be approved.

On **Publishing**, approved comments show a pre-flight check: status, policy, daily cap, spacing, existing comment
and channel authorisation. Each comment needs its own confirmation and publish click. The result is stored in
`published_comments`: thread ID, attempts, error code and message. Common API errors (`commentsDisabled`,
`quotaExceeded`, `forbidden`, `channelMismatch`) are shown as they come back. **Refresh engagement metrics** saves
a daily snapshot of likes and replies, and marks comments that YouTube has hidden or removed.

## My videos: suggesting your own videos

Each channel has a library of **your own videos** with a one-line summary. When a discovered video is
*highly relevant* and closely matches one of yours, the draft suggests it. Viewers then see your comment, a short
line, and the link:

```
The part about Rama adds a lot of depth to understanding Diwali. Are there regional ways of celebrating…

If you'd like to explore this further, our channel has a video on it: “Diwali traditions across India” (…)
https://www.youtube.com/watch?v=…
```

Setup:
1. Set `allow_links: true` for the channel in `config/channels.yaml`, then run `python -m ytga sync-channels`.
2. On the **My Videos** page, click **Sync my uploads** (about 3 quota units), or add videos by URL, and edit the
   summaries. CLI: `python -m ytga my-videos sync culture-of-india`.
3. Run discovery as usual. On **Comment Review**, each suggestion appears under "🔗 Link to your video", where you
   can keep it, pick another video, edit the line or remove it.

Limits, enforced in code to keep the channel clear of spam filters:
* only on *highly relevant* videos, and only when one of your videos shares the topic (concept match + text similarity)
* at most `YTGA_MAX_LINK_SHARE` (default 20 %) of a channel's comments in a 7-day window carry a link, checked when
  drafting and again when publishing
* the same video of yours at most `YTGA_MAX_LINKS_PER_OWN_VIDEO_PER_WEEK` times per week (default 3), and never
  twice on the same creator's videos
* never on your own uploads; links never go inside the comment body

## Competitor & content discovery

`python -m ytga insights <slug>` or the **Competitor & Content** page. This module is independent of commenting.
It searches the channel's topics and keywords with `order=viewCount` over a look-back window and enriches the
results with statistics. It then compares them with your own recent uploads, when `youtube_channel_id` is set. The
report covers:

* **Relevant creators**: niche presence × median views/day, with engagement rate
* **Popular videos**: ranked by views per day, not raw views
* **Emerging topics**: phrases over-represented in the last 30 days compared with older uploads, weighted by momentum
* **Content gaps**: concepts with high demand and few recent videos, down-weighted when you already cover them
* **Video ideas**: tone-specific title ideas built from gaps and emerging topics

Reports are stored in `insight_reports`. Cost: about 100 units per query plus a few units for statistics.

## Dashboard

`python -m ytga dashboard` (Streamlit) has these pages:

| Page | What you can do |
|---|---|
| Overview | totals (channels, discovered, relevant, pending reviews, published), per-channel status, quota bar, recent runs |
| Channel Management | add / edit / disable channels; topics, concept vocabulary, tone, audience, negative keywords; campaigns & keywords; per-channel OAuth; YAML sync/export |
| Video Discovery | run discovery with a quota estimate, ad-hoc keyword search, filter by channel / class / score / text, sort, open videos, score breakdown chart, create a draft |
| Comment Review | the review queue described above, by status and channel |
| My Videos | your own videos per channel, editable summaries, sync from YouTube, add by URL |
| Publishing | pre-flight checks, one-by-one publishing with confirmation, publication status & API errors, engagement refresh |
| Analytics | discovery statistics & daily volume, relevance distribution & component averages, campaign and keyword performance, content opportunities |
| Competitor & Content | run and browse insight reports |
| Settings & API | credential status, quota breakdown, LLM status, safety limits |

## CLI reference

```
python -m ytga init | sync-channels | channels | export-config
python -m ytga auth <slug> | whoami <slug> | revoke <slug>
python -m ytga discover [--channel S] [--campaign ID] [--max-keywords N]
python -m ytga score [--channel S] [--rescore]
python -m ytga draft [--channel S] [--limit N] [--high-only]
python -m ytga pipeline [--channel S] [--max-keywords N]              # discover → score → draft
python -m ytga schedule [--interval-minutes 360] [--once]            # never publishes
python -m ytga queue [--status pending_review|approved|…] [--channel S]
python -m ytga review approve|reject|reopen|edit <draft_id> [--text "…"] [--notes "…"]
python -m ytga publish <draft_id>                                    # one draft, asks for confirmation
python -m ytga metrics [--channel S]
python -m ytga my-videos list|sync|add|summary|enable|disable|suggest <slug> [--video URL] [--summary "…"]
python -m ytga insights <slug> [--window-days 90] [--max-queries 6] [--json]
python -m ytga quota
python -m ytga dashboard
```

## Security

* **Credentials are never stored in code.** Keys come from `.env` or the environment, and the OAuth client from
  `secrets/`. `.gitignore` excludes `.env`, `secrets/`, `client_secret*.json`, `token*.json`, the database and the logs.
* **Each channel has its own token.** Tokens are stored outside the database, in `secrets/tokens/<slug>.json` (file
  mode 0600) or in the OS keyring. Authentication is kept separate from the channel configuration.
* **One scope only**: `youtube.force-ssl`. Tokens refresh automatically, and the refreshed token is saved back.
* **API responses are validated.** Every item passes through a pydantic model (video and channel ID formats, types,
  HTML unescaping). Malformed items are logged and skipped.
* **Logs are redacted.** API keys, access and refresh tokens, and Anthropic keys are masked in all log output.
* **Inputs are validated.** Slugs, channel IDs, https-only URLs and search orders are checked, and the comment length
  limit is enforced.

## Error handling & logging

* API errors are mapped to typed exceptions: `QuotaExceededError`, `RateLimitError`, `TransientError`,
  `CommentsDisabledError`, `ForbiddenError`, `NotFoundError`, `AuthRequiredError`, `ChannelMismatchError`,
  `InvalidResponseError` and `PublishBlockedError`.
* Read calls retry rate-limit, 5xx and network errors with exponential backoff and jitter (up to 4 retries). Writes
  are never retried automatically.
* Quota is budgeted before each call and recorded afterwards, including failed calls. A YouTube `quotaExceeded`
  closes the local budget until midnight Pacific. Discovery stops gracefully and marks the run `partial` or `failed`.
* Logs go to the console and to `logs/ytga.log` (rotating, 5 × 2 MB). Discovery runs, review actions and publish
  attempts are also recorded in the database.

## Testing

```bash
python -m pytest -q
```

The 106 tests run offline against an in-memory fake of the YouTube API and a temporary SQLite database. They are
organised by development phase:

| File | Covers |
|---|---|
| `test_phase1_foundation.py` | config validation, multi-channel sync, add-channel-without-code, token storage & refresh, identity check, quota & Pacific reset, retries, error classification, response validation, discovery & duplicate filtering |
| `test_phase2_relevance.py` | scoring weights & bounds, semantic matching beyond keywords, channel-specific classification, negative keywords, language, freshness, clickbait, near-duplicates |
| `test_phase3_comments.py` | safety rules, grounded context, tone sets, non-repetition, Claude drafter (mocked: success, unsafe output, refusal, skip), review state machine & audit, link rules |
| `test_phase4_publish_analytics.py` | publishing guards (approval, no double post, cap, spacing, wrong token, disabled comments), no auto-retry, metrics, analytics, insights, pipeline/scheduler never publish |
| `test_my_videos.py` | URL parsing, upload sync, own-video-only rule, matching, link share & weekly caps, review controls, publish text, DB migration |
| `test_oauth_flow.py` | sign-in listener survives browser pre-connections, manual mode, access-denied hint |
| `test_dashboard.py` | every dashboard page renders on a seeded DB; approve action through the UI |
