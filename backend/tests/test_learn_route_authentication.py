"""Lesson routes require a valid signed-in user (authentication containment).

This is authentication only. It is NOT entitlement/source-grant protection;
any active account can still read lesson content.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.security import create_access_token
from app.db import Base, get_db
from app.main import app
from app.models import (
    Exam,
    Lesson,
    LessonBlock,
    Question,
    QuestionArchetype,
    QuestionOption,
    Subject,
    Topic,
    User,
)

settings = get_settings()


def seed(session_factory):
    db = session_factory()
    exam = Exam(slug="ssc-cgl-tier-1", name="Synthetic Exam", duration_minutes=60)
    db.add(exam)
    db.flush()
    subject = Subject(exam_id=exam.id, slug="synthetic-subject", name="Synthetic Subject")
    db.add(subject)
    db.flush()
    topic = Topic(subject_id=subject.id, slug="synthetic-topic", name="Synthetic Topic")
    db.add(topic)
    db.flush()
    lesson = Lesson(
        topic_id=topic.id,
        title="Synthetic lesson",
        intro="Synthetic intro",
        concept="Synthetic concept",
        is_published=True,
    )
    db.add(lesson)
    db.flush()
    db.add(LessonBlock(lesson_id=lesson.id, block_type="concept", title="Block", body="Synthetic body"))
    db.add(
        QuestionArchetype(
            topic_id=topic.id,
            slug="synthetic-archetype",
            name="Synthetic archetype",
            skill="synthetic skill",
            recognition_cues="synthetic cues",
            canonical_method="synthetic method",
        )
    )
    question = Question(
        exam_id=exam.id,
        subject_id=subject.id,
        topic_id=topic.id,
        question_text="Synthetic question text",
        correct_option=2,
        explanation="Synthetic explanation",
        difficulty=1,
        verification_status="verified",
    )
    db.add(question)
    db.flush()
    for position in (1, 2, 3, 4):
        db.add(QuestionOption(question_id=question.id, position=position, text=f"option {position}"))
    active = User(email="active@example.com", password_hash="x", is_active=True)
    inactive = User(email="inactive@example.com", password_hash="x", is_active=False)
    db.add_all([active, inactive])
    db.commit()
    ids = {
        "topic": topic.id,
        "lesson": lesson.id,
        "active": active.id,
        "inactive": inactive.id,
    }
    db.close()
    return ids


@pytest.fixture()
def env():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    def override_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    ids = seed(factory)
    try:
        yield TestClient(app), ids, factory
    finally:
        app.dependency_overrides.clear()


def routes(ids):
    return {
        "lessons": f"/api/v1/learn/topics/{ids['topic']}/lessons",
        "package": f"/api/v1/learn/topics/{ids['topic']}/package",
        "lesson": f"/api/v1/learn/lessons/{ids['lesson']}",
    }


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


ROUTE_NAMES = ["lessons", "package", "lesson"]


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_missing_token_is_rejected(env, name):
    client, ids, _ = env
    response = client.get(routes(ids)[name])
    assert response.status_code == 401
    assert response.json() == {"detail": "Authentication required"}


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_non_bearer_scheme_is_rejected(env, name):
    client, ids, _ = env
    response = client.get(routes(ids)[name], headers={"Authorization": "Basic YTpi"})
    assert response.status_code == 401


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_malformed_token_is_rejected(env, name):
    client, ids, _ = env
    assert client.get(routes(ids)[name], headers=bearer("not-a-jwt")).status_code == 401


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_token_signed_with_another_secret_is_rejected(env, name):
    client, ids, _ = env
    forged = jwt.encode(
        {"sub": str(ids["active"]), "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
        "some-other-secret-value",
        algorithm="HS256",
    )
    assert client.get(routes(ids)[name], headers=bearer(forged)).status_code == 401


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_expired_token_is_rejected(env, name):
    client, ids, _ = env
    expired = jwt.encode(
        {"sub": str(ids["active"]), "exp": datetime.now(timezone.utc) - timedelta(minutes=1)},
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    response = client.get(routes(ids)[name], headers=bearer(expired))
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or expired token"}


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_token_with_non_numeric_subject_is_rejected(env, name):
    client, ids, _ = env
    token = create_access_token("not-a-number")
    assert client.get(routes(ids)[name], headers=bearer(token)).status_code == 401


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_token_for_unknown_or_inactive_user_is_rejected(env, name):
    client, ids, _ = env
    assert client.get(routes(ids)[name], headers=bearer(create_access_token("999999"))).status_code == 401
    assert client.get(routes(ids)[name], headers=bearer(create_access_token(str(ids["inactive"])))).status_code == 401


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_valid_token_is_accepted(env, name):
    client, ids, _ = env
    response = client.get(routes(ids)[name], headers=bearer(create_access_token(str(ids["active"]))))
    assert response.status_code == 200


def test_rejection_responses_never_carry_lesson_content(env):
    client, ids, _ = env
    for url in routes(ids).values():
        body = client.get(url).text
        for marker in ("Synthetic", "explanation", "correct_option"):
            assert marker not in body


def test_unknown_resources_still_404_for_authenticated_users(env):
    client, ids, _ = env
    headers = bearer(create_access_token(str(ids["active"])))
    assert client.get("/api/v1/learn/topics/999999/package", headers=headers).status_code == 404
    assert client.get("/api/v1/learn/topics/999999/lessons", headers=headers).status_code == 404
    assert client.get("/api/v1/learn/lessons/999999", headers=headers).status_code == 404


# Response contract the existing frontend depends on (types in frontend/src/api.ts).
PACKAGE_KEYS = {"subject", "topic", "lessons", "archetypes", "solved_examples"}
LESSON_KEYS = {
    "id", "topic_id", "title", "intro", "concept", "shortcut", "worked_example",
    "memory_rule", "common_traps", "estimated_minutes",
}
SOLVED_EXAMPLE_KEYS = {
    "id", "question_text", "question_image_url", "options", "correct_option",
    "explanation", "fast_method", "pattern_type", "difficulty",
    "expected_time_seconds", "year", "shift",
}


def test_authenticated_payload_contract_is_unchanged(env):
    client, ids, _ = env
    headers = bearer(create_access_token(str(ids["active"])))
    package = client.get(routes(ids)["package"], headers=headers).json()
    assert set(package) == PACKAGE_KEYS
    assert package["topic"]["id"] == ids["topic"]
    assert set(package["lessons"][0]) >= LESSON_KEYS
    assert len(package["solved_examples"]) == 1
    assert set(package["solved_examples"][0]) == SOLVED_EXAMPLE_KEYS
    lessons = client.get(routes(ids)["lessons"], headers=headers).json()
    assert set(lessons[0]) == LESSON_KEYS
    lesson = client.get(routes(ids)["lesson"], headers=headers).json()
    assert set(lesson) == LESSON_KEYS


def test_public_catalog_and_health_stay_public(env):
    client, _, _ = env
    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/content/tree").status_code == 200
    assert client.get("/api/v1/exams").status_code == 200
