# Database schema

SQLite by default (`YTGA_DATABASE_URL`, any SQLAlchemy URL works). Tables are created automatically on first start
(`python -m ytga init`). The ORM definitions live in `ytga/db/models.py`; the DDL below is generated from them.

## Relationships

```
channels 1─* campaigns 1─* keywords
channels 1─* discovered_videos *─1 campaigns, *─1 keywords
discovered_videos 1─1 relevance_scores
discovered_videos 1─1 comment_drafts 1─* approvals (audit trail)
comment_drafts 1─1 published_comments 1─* engagement_metrics (one snapshot per day)
channels 1─* discovery_runs, insight_reports
api_quota_usage (per Pacific-time day and operation)
```

Every business row carries `channel_id` (and `campaign_id` where applicable) so data from different YouTube channels
never mixes. Secrets (OAuth tokens, API keys) are **not** stored in the database.

## Duplicate prevention

| Constraint | Purpose |
|---|---|
| `channels.slug`, `channels.youtube_channel_id` unique | one config row per channel |
| `campaigns (channel_id, name)` | no duplicate campaign names per channel |
| `keywords (campaign_id, term)` | no duplicate keywords per campaign |
| `discovered_videos (channel_id, video_id)` | a video is stored once per channel (it may still be relevant to two channels) |
| `discovered_videos.title_fingerprint` + `duplicate_of_id` | near-duplicates (re-uploads, mirrored titles) are flagged and discarded |
| `relevance_scores (discovered_video_id)` | one current score per video (re-scoring updates in place) |
| `comment_drafts (discovered_video_id)` | one draft per discovered video |
| `published_comments (draft_id)` and `(channel_id, youtube_video_id)` | a channel can never comment twice on the same video |
| `engagement_metrics (published_comment_id, captured_on)` | one metrics snapshot per comment per day |
| `api_quota_usage (quota_day, operation)` | one counter per operation per quota day |

## Status values

* `discovered_videos.status`: `new` → `scored` / `discarded` / `duplicate` → `drafted`
* `relevance_scores.classification`: `highly_relevant` (≥80), `needs_review` (60–79), `discard` (<60)
* `comment_drafts.status`: `pending_review` → `approved` → `published` (or `rejected`, `failed`; `reopen` returns to review)
* `published_comments.status`: `pending` → `published` / `failed` (error code + message kept, `attempts` counted)
* `approvals.action`: `edit`, `approve`, `reject`, `reopen`

## DDL (SQLite)

```sql
CREATE TABLE api_quota_usage (
	id INTEGER NOT NULL, 
	quota_day DATE NOT NULL, 
	operation VARCHAR(64) NOT NULL, 
	units INTEGER NOT NULL, 
	calls INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_quota_day_op UNIQUE (quota_day, operation)
);

CREATE TABLE channels (
	id INTEGER NOT NULL, 
	slug VARCHAR(64) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	youtube_channel_id VARCHAR(64), 
	channel_url VARCHAR(500), 
	description TEXT NOT NULL, 
	tone VARCHAR(200) NOT NULL, 
	tone_guidelines TEXT NOT NULL, 
	template_set VARCHAR(64) NOT NULL, 
	topics JSON NOT NULL, 
	concepts JSON NOT NULL, 
	audience JSON NOT NULL, 
	negative_keywords JSON NOT NULL, 
	allow_links BOOLEAN NOT NULL, 
	utm_campaign VARCHAR(100), 
	enabled BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (slug), 
	UNIQUE (youtube_channel_id)
);

CREATE TABLE campaigns (
	id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	description TEXT NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	search_limit INTEGER NOT NULL, 
	max_age_days INTEGER NOT NULL, 
	region_code VARCHAR(8), 
	relevance_language VARCHAR(8), 
	search_order VARCHAR(20) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_campaign_channel_name UNIQUE (channel_id, name), 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE
);

CREATE TABLE insight_reports (
	id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	window_days INTEGER NOT NULL, 
	payload JSON NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE
);

CREATE TABLE discovery_runs (
	id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	campaign_id INTEGER, 
	started_at DATETIME NOT NULL, 
	finished_at DATETIME, 
	keywords_searched INTEGER NOT NULL, 
	videos_found INTEGER NOT NULL, 
	videos_new INTEGER NOT NULL, 
	quota_used INTEGER NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	error TEXT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE, 
	FOREIGN KEY(campaign_id) REFERENCES campaigns (id) ON DELETE CASCADE
);

CREATE TABLE keywords (
	id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	campaign_id INTEGER NOT NULL, 
	term VARCHAR(200) NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	last_searched_at DATETIME, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_keyword_campaign_term UNIQUE (campaign_id, term), 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE, 
	FOREIGN KEY(campaign_id) REFERENCES campaigns (id) ON DELETE CASCADE
);

CREATE TABLE discovered_videos (
	id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	campaign_id INTEGER NOT NULL, 
	keyword_id INTEGER, 
	video_id VARCHAR(32) NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	description TEXT NOT NULL, 
	yt_channel_title VARCHAR(300) NOT NULL, 
	yt_channel_id VARCHAR(64) NOT NULL, 
	published_at DATETIME, 
	url VARCHAR(300) NOT NULL, 
	tags JSON NOT NULL, 
	category_id VARCHAR(8), 
	default_language VARCHAR(16), 
	default_audio_language VARCHAR(16), 
	duration VARCHAR(32), 
	view_count INTEGER, 
	like_count INTEGER, 
	comment_count INTEGER, 
	comments_enabled BOOLEAN NOT NULL, 
	made_for_kids BOOLEAN NOT NULL, 
	title_fingerprint VARCHAR(64) NOT NULL, 
	duplicate_of_id INTEGER, 
	status VARCHAR(20) NOT NULL, 
	discovered_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_video_per_channel UNIQUE (channel_id, video_id), 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE, 
	FOREIGN KEY(campaign_id) REFERENCES campaigns (id) ON DELETE CASCADE, 
	FOREIGN KEY(keyword_id) REFERENCES keywords (id) ON DELETE SET NULL, 
	FOREIGN KEY(duplicate_of_id) REFERENCES discovered_videos (id) ON DELETE SET NULL
);
CREATE INDEX ix_discovered_status ON discovered_videos (channel_id, status);
CREATE INDEX ix_discovered_fingerprint ON discovered_videos (channel_id, title_fingerprint);

CREATE TABLE comment_drafts (
	id INTEGER NOT NULL, 
	discovered_video_id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	campaign_id INTEGER NOT NULL, 
	suggested_text TEXT NOT NULL, 
	edited_text TEXT, 
	resource_url VARCHAR(500), 
	source VARCHAR(20) NOT NULL, 
	template_id VARCHAR(64), 
	grounding JSON NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_draft_video UNIQUE (discovered_video_id), 
	FOREIGN KEY(discovered_video_id) REFERENCES discovered_videos (id) ON DELETE CASCADE, 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE, 
	FOREIGN KEY(campaign_id) REFERENCES campaigns (id) ON DELETE CASCADE
);
CREATE INDEX ix_draft_status ON comment_drafts (channel_id, status);

CREATE TABLE relevance_scores (
	id INTEGER NOT NULL, 
	discovered_video_id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	campaign_id INTEGER NOT NULL, 
	topic_score FLOAT NOT NULL, 
	title_score FLOAT NOT NULL, 
	description_score FLOAT NOT NULL, 
	audience_score FLOAT NOT NULL, 
	freshness_score FLOAT NOT NULL, 
	total FLOAT NOT NULL, 
	classification VARCHAR(20) NOT NULL, 
	rationale JSON NOT NULL, 
	engine_version VARCHAR(20) NOT NULL, 
	scored_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_score_video UNIQUE (discovered_video_id), 
	FOREIGN KEY(discovered_video_id) REFERENCES discovered_videos (id) ON DELETE CASCADE, 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE, 
	FOREIGN KEY(campaign_id) REFERENCES campaigns (id) ON DELETE CASCADE
);

CREATE TABLE approvals (
	id INTEGER NOT NULL, 
	draft_id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	action VARCHAR(20) NOT NULL, 
	notes TEXT NOT NULL, 
	reviewer VARCHAR(100) NOT NULL, 
	text_snapshot TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(draft_id) REFERENCES comment_drafts (id) ON DELETE CASCADE, 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE
);

CREATE TABLE published_comments (
	id INTEGER NOT NULL, 
	draft_id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	campaign_id INTEGER NOT NULL, 
	youtube_video_id VARCHAR(32) NOT NULL, 
	comment_thread_id VARCHAR(100), 
	text_published TEXT NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	error_code VARCHAR(100), 
	error_message TEXT, 
	attempts INTEGER NOT NULL, 
	published_at DATETIME, 
	last_attempt_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_published_draft UNIQUE (draft_id), 
	CONSTRAINT uq_published_channel_video UNIQUE (channel_id, youtube_video_id), 
	FOREIGN KEY(draft_id) REFERENCES comment_drafts (id) ON DELETE CASCADE, 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE, 
	FOREIGN KEY(campaign_id) REFERENCES campaigns (id) ON DELETE CASCADE
);

CREATE TABLE engagement_metrics (
	id INTEGER NOT NULL, 
	published_comment_id INTEGER NOT NULL, 
	channel_id INTEGER NOT NULL, 
	captured_on DATE NOT NULL, 
	like_count INTEGER NOT NULL, 
	reply_count INTEGER NOT NULL, 
	still_visible BOOLEAN NOT NULL, 
	captured_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_metric_day UNIQUE (published_comment_id, captured_on), 
	FOREIGN KEY(published_comment_id) REFERENCES published_comments (id) ON DELETE CASCADE, 
	FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE CASCADE
);

```
