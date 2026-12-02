from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import FakeYouTube, make_video  # noqa: E402
from ytga.app import AppContext  # noqa: E402
from ytga.channels.service import ChannelService  # noqa: E402
from ytga.config import load_settings  # noqa: E402
from ytga.db.session import Database  # noqa: E402


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for var in ("YOUTUBE_API_KEY", "YTGA_LLM_ENABLED", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    base = load_settings(env_file=tmp_path / "missing.env")
    return replace(
        base,
        youtube_api_key="test-key",
        database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        token_dir=tmp_path / "tokens",
        log_dir=tmp_path / "logs",
        channels_file=ROOT / "config" / "channels.example.yaml",
        templates_file=ROOT / "config" / "comment_templates.yaml",
        llm_enabled=False,
        min_seconds_between_comments=0,
    )


@pytest.fixture
def db(settings):
    return Database(settings.database_url)


@pytest.fixture
def fake_yt():
    vids = [
        make_video("AAAAAAAAAA1", "AI agents explained: how LLM tool use works",
                   "A deep dive into large language model agents, tool calling and automation workflows for developers.",
                   tags=["ai", "llm", "agents"]),
        make_video("AAAAAAAAAA2", "Top 10 funniest pranks compilation", "prank video lol", days_old=400),
        make_video("AAAAAAAAAA3", "Workflow automation tutorial with Python",
                   "Learn to automate repetitive tasks using Python scripts and no-code tools.", days_old=20),
        make_video("AAAAAAAAAA4", "AI Agents Explained - How LLM Tool Use Works (Re-upload)",
                   "Reupload.", channel_id="UC" + "b" * 22),
        make_video("BBBBBBBBBB1", "Diwali history and meaning | Festival of lights explained",
                   "The significance of Diwali across India: the story of Rama's return, Lakshmi puja, regional traditions and rangoli.",
                   tags=["diwali", "festival", "india"]),
        make_video("BBBBBBBBBB2", "Ancient Indian temple architecture: Konark and Khajuraho",
                   "A documentary on heritage temples, UNESCO monuments and the history of Indian architecture.", days_old=60),
    ]
    search_map = {
        "AI agents explained": ["AAAAAAAAAA1", "AAAAAAAAAA2", "AAAAAAAAAA4"],
        "workflow automation tutorial": ["AAAAAAAAAA3", "AAAAAAAAAA1"],
        "Diwali history and meaning": ["BBBBBBBBBB1"],
        "ancient Indian temple architecture": ["BBBBBBBBBB2"],
    }
    return FakeYouTube(vids, search_map)


@pytest.fixture
def ctx(settings, db, fake_yt):
    c = AppContext(settings=settings, db=db, service_factory=lambda creds, key: fake_yt)
    with db.session() as s:
        ChannelService(s).sync_from_file(settings.channels_file)
    return c
