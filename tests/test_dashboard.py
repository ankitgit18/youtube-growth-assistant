"""Smoke-test every dashboard page headlessly with Streamlit's AppTest on a seeded database."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from ytga.scheduler import run_pipeline  # noqa: E402

APP = str(Path(__file__).resolve().parent.parent / "dashboard" / "app.py")
PAGES = ["Overview", "Channel Management", "Video Discovery", "Comment Review", "Publishing", "My Videos", "Analytics",
         "Competitor & Content", "Settings & API"]


@pytest.fixture
def seeded(ctx, settings, monkeypatch, fake_yt):
    ctx.__dict__["oauth"] = SimpleNamespace(load_credentials=lambda slug: object(), has_token=lambda slug: True)
    run_pipeline(ctx)
    item = ctx.review().queue()[0]
    ctx.review().approve(item.draft_id)
    ctx.publisher().publish(item.draft_id)
    fake_yt.search_map["technology"] = ["AAAAAAAAAA1", "AAAAAAAAAA3"]
    ctx.insights().analyze("beyond-your-screen", max_queries=2)
    monkeypatch.setenv("YTGA_DATABASE_URL", settings.database_url)
    monkeypatch.setenv("YTGA_LOG_DIR", str(settings.log_dir))
    monkeypatch.setenv("YTGA_TOKEN_DIR", str(settings.token_dir))
    import streamlit as st

    from ytga.config import get_settings
    get_settings.cache_clear()
    st.cache_resource.clear()  # the dashboard caches AppContext; each test has its own DB
    yield ctx
    get_settings.cache_clear()


@pytest.mark.parametrize("page", PAGES)
def test_page_renders(seeded, page):
    at = AppTest.from_file(APP, default_timeout=60)
    at.run()
    assert not at.exception, at.exception
    at.sidebar.radio[0].set_value(page).run()
    assert not at.exception, [e.message for e in at.exception]
    assert at.title[0].value


def test_review_page_approve_button(seeded):
    at = AppTest.from_file(APP, default_timeout=60)
    at.run()
    at.sidebar.radio[0].set_value("Comment Review").run()
    before = len(seeded.review().queue(status="approved"))
    approve = [b for b in at.button if b.label == "✅ Approve"]
    assert approve, "no approve button rendered"
    approve[0].click().run()
    assert not at.exception
    assert not at.error, [e.value for e in at.error]
    assert len(seeded.review().queue(status="approved")) == before + 1
