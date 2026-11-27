"""Shared pytest fixtures and mock Piazza API payloads."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from piazza_cli.config import save_session


@pytest.fixture
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg_file = tmp_path / "piazza" / "config.json"
    monkeypatch.setenv("PIAZZA_CONFIG", str(cfg_file))
    monkeypatch.delenv("PIAZZA_SESSION_ID", raising=False)
    monkeypatch.delenv("PIAZZA_BASE_URL", raising=False)
    return cfg_file


@pytest.fixture
def logged_in_config(isolated_config: Path) -> Path:
    save_session(
        {"session_id": "test-session-123"},
        email="student@example.edu",
        user_id="uid_me",
        name="Ada Student",
    )
    return isolated_config


SAMPLE_STATUS: dict[str, Any] = {
    "id": "uid_me",
    "email": "student@example.edu",
    "name": "Ada Student",
    "networks": [
        {
            "id": "net_cs101",
            "course_number": "CS 101",
            "name": "Intro to Computer Science",
            "term": "Fall 2026",
            "status": "active",
            "folders": ["hw1", "hw2", "logistics", "exams"],
            "course_description": "<p>Fundamentals of CS.</p>",
            "syllabus": "<p>Week 1: Python<br/>Week 2: Recursion</p>",
            "office_hours": "<p>Tue 14:00-16:00 Room 204</p>",
            "general_info": "<p>Welcome!</p>",
            "prof_hash": {"uid_prof": 1},
        },
        {
            "id": "net_math202",
            "course_number": "MATH 202",
            "name": "Linear Algebra",
            "term": "Fall 2026",
            "status": "active",
            "folders": ["ps1", "midterm"],
            "prof_hash": {"uid_me": 1},
        },
        {
            "id": "net_old",
            "course_number": "CS 101",
            "name": "Intro to Computer Science",
            "term": "Spring 2025",
            "status": "inactive",
            "folders": ["general"],
            "prof_hash": {},
        },
    ],
}

SAMPLE_FEED: dict[str, Any] = {
    "feed": [
        {
            "id": "post_42_id",
            "nr": 42,
            "type": "question",
            "subject": "Clarification on HW2 Q3",
            "content_snipet": "Is O(n log n) acceptable?",
            "folders": ["hw2"],
            "tags": ["hw2", "student"],
            "is_new": True,
            "no_answer": 1,
            "status": "active",
            "modified": "2026-11-25T10:00:00Z",
        },
        {
            "id": "post_41_id",
            "nr": 41,
            "type": "note",
            "subject": "Office hours moved",
            "content_snipet": "Moved to Thursday 3pm",
            "folders": ["logistics"],
            "tags": ["logistics", "instructor-note"],
            "is_new": False,
            "no_answer": 0,
            "status": "active",
            "modified": "2026-11-24T09:00:00Z",
        },
    ]
}

SAMPLE_POST: dict[str, Any] = {
    "id": "post_42_id",
    "nr": 42,
    "type": "question",
    "status": "active",
    "created": "2026-11-25T09:30:00Z",
    "folders": ["hw2"],
    "tags": ["hw2", "student"],
    "unique_views": 18,
    "history": [
        {
            "uid": "uid_me",
            "anon": "no",
            "subject": "Clarification on HW2 Q3",
            "content": "<p>Is O(n log n) acceptable for Q3?</p>",
            "created": "2026-11-25T09:30:00Z",
        }
    ],
    "children": [
        {
            "id": "ans_i_1",
            "type": "i_answer",
            "created": "2026-11-25T10:05:00Z",
            "history": [
                {
                    "uid": "uid_prof",
                    "anon": "no",
                    "content": "<p>Yes, O(n log n) gets full credit.</p>",
                    "created": "2026-11-25T10:05:00Z",
                }
            ],
        },
        {
            "id": "ans_s_1",
            "type": "s_answer",
            "created": "2026-11-25T09:45:00Z",
            "tag_endorse": [{"uid": "uid_prof"}],
            "history": [
                {
                    "uid": "uid_peer",
                    "anon": "stud",
                    "content": "<p>Merge sort works here.</p>",
                    "created": "2026-11-25T09:45:00Z",
                }
            ],
        },
        {
            "id": "fu_1",
            "type": "followup",
            "uid": "uid_me",
            "anon": "no",
            "created": "2026-11-25T10:15:00Z",
            "no_answer": 1,
            "subject": "<p>Does that include space complexity?</p>",
            "children": [
                {
                    "id": "rep_1",
                    "type": "feedback",
                    "uid": "uid_prof",
                    "anon": "no",
                    "created": "2026-11-25T10:20:00Z",
                    "subject": "<p>O(n) extra space is fine.</p>",
                }
            ],
        },
    ],
}

SAMPLE_USERS: list[dict[str, Any]] = [
    {"id": "uid_me", "name": "Ada Student", "role": "student", "email": "student@example.edu"},
    {"id": "uid_prof", "name": "Prof. Turing", "role": "professor", "email": "turing@example.edu"},
    {"id": "uid_peer", "name": "Grace Peer", "role": "student", "email": "grace@example.edu"},
]
