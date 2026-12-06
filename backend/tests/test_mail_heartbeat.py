from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from backend.main import app
from backend.models import ProcessingRun
from backend.services.email_service import EmailService
from backend.services.imap_service import ImapService


@pytest.mark.parametrize(
    "runs,code,status",
    [
        ([], 503, "awaiting_poll"),
        ([("completed", 1)], 200, "healthy"),
        ([("completed", 16)], 503, "stale"),
        ([("completed", 2), ("error", 1)], 503, "poll_failed"),
        ([("completed", 16), ("running", 1)], 503, "stale"),
    ],
)
def test_kuma_mail_check(monkeypatch, runs, code, status):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("backend.database.engine", engine)
    monkeypatch.setenv("POLL_INTERVAL", "5")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test")
    with Session(engine) as session:
        for state, age in runs:
            completed = datetime.now(timezone.utc) - timedelta(minutes=age)
            session.add(
                ProcessingRun(
                    status=state, completed_at=completed if state != "running" else None
                )
            )
        session.commit()
    response = TestClient(app).get("/api/health/mail")
    assert response.status_code == code
    assert response.json() == {"status": status}
    engine.dispose()


@pytest.mark.parametrize("ids,failed", [([], False), (None, True)])
def test_empty_mailbox_and_failed_search(monkeypatch, ids, failed):
    closed = []
    monkeypatch.setattr(ImapService, "connect", lambda *a: "connection")
    monkeypatch.setattr(ImapService, "select_folder", lambda *a: True)
    monkeypatch.setattr(ImapService, "search_messages", lambda *a: ids)
    monkeypatch.setattr(ImapService, "close_and_logout", closed.append)
    poll = EmailService.iter_recent_emails("user", "pw")
    if failed:
        with pytest.raises(ConnectionError):
            list(poll)
    else:
        assert list(poll) == []
    assert closed == ["connection"]
