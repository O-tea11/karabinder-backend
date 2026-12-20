"""会話ごとのメモと、名刺なしの会話（Issue #69 の 1 本目）のテスト。

仕様書 docs/specs/conversation-notes-recordings.md §5 の T-01〜T-14 に対応する。
複数の録音（REC-09〜REC-19・REC-30〜REC-39）は 2 本目の PR で確かめる。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest import mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.crud import participant as crud_participant
from app.workers.tasks import summarize as summarize_task
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"


def _key() -> dict[str, str]:
    """新しい冪等キー（#68。REC-21 で必須）。"""
    return {"Idempotency-Key": str(uuid4())}


def _create(client: TestClient, **body: object) -> dict[str, object]:
    """名刺なしの会話を作る。"""
    response = client.post("/conversations", json={"met_at": MET_AT, **body}, headers=_key())
    assert response.status_code == 201, response.text
    created: dict[str, object] = response.json()
    return created


def _card(client: TestClient, name: str) -> int:
    response = client.post("/cards", json={"name": name})
    assert response.status_code == 201, response.text
    created: int = response.json()["id"]
    return created


# ================================================================ 名刺なしの作成


def test_a_note_only_conversation_can_be_created(auth_client: TestClient) -> None:
    """メモだけで会話を作れること（名刺も録音も無し。T-01）。"""
    created = _create(auth_client, note="次回、資料を持参する。")

    assert created["note"] == "次回、資料を持参する。"
    assert created["participant_card_ids"] == []
    assert created["card_id"] is None


def test_it_is_listed_as_unassigned(auth_client: TestClient) -> None:
    """作った会話は未割当の一覧から開けること（T-02）。"""
    created = _create(auth_client, note="次回、資料を持参する。")

    listed = auth_client.get("/conversations?unassigned=true")

    assert listed.status_code == 200, listed.text
    assert [c["id"] for c in listed.json()] == [created["id"]]
    assert [c["note"] for c in listed.json()] == ["次回、資料を持参する。"]


def test_a_conversation_without_any_content_is_422(auth_client: TestClient) -> None:
    """参加名刺もメモも無い会話は 422 になること（T-03・REC-22）。"""
    response = auth_client.post("/conversations", json={"met_at": MET_AT}, headers=_key())

    assert response.status_code == 422, response.text
    assert auth_client.get("/conversations?unassigned=true").json() == []


def test_a_blank_note_counts_as_no_content(auth_client: TestClient) -> None:
    """空白だけのメモは中身として数えないこと（T-09・REC-07・REC-22）。"""
    response = auth_client.post(
        "/conversations", json={"met_at": MET_AT, "note": "   "}, headers=_key()
    )

    assert response.status_code == 422, response.text


def test_the_idempotency_key_is_required(auth_client: TestClient) -> None:
    """Idempotency-Key が無ければ 422 になること（T-04・REC-21）。"""
    response = auth_client.post("/conversations", json={"met_at": MET_AT, "note": "メモ"})

    assert response.status_code == 422, response.text
    assert auth_client.get("/conversations?unassigned=true").json() == []


def test_resending_with_the_same_key_returns_the_same_conversation(
    auth_client: TestClient,
) -> None:
    """同じキーで送り直すと、同じ会話 ID が返ること（T-05）。"""
    headers = _key()
    body = {"met_at": MET_AT, "note": "次回、資料を持参する。"}

    first = auth_client.post("/conversations", json=body, headers=headers)
    second = auth_client.post("/conversations", json=body, headers=headers)

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert second.json()["id"] == first.json()["id"]
    assert len(auth_client.get("/conversations?unassigned=true").json()) == 1


def test_participant_cards_can_be_given(auth_client: TestClient, client: TestClient) -> None:
    """参加名刺を指定して作れること。他のユーザーの名刺は 404（T-06・REC-23）。"""
    mine = _card(auth_client, "山田太郎")
    other: LoggedInUser = log_in_new_user(client, "other-conversation-note@example.com")
    created_other = auth_client.post("/cards", json={"name": "よその名刺"}, headers=other.headers)
    theirs = created_other.json()["id"]

    created = _create(auth_client, participant_card_ids=[mine])
    refused = auth_client.post(
        "/conversations",
        json={"met_at": MET_AT, "participant_card_ids": [mine, theirs]},
        headers=_key(),
    )

    assert created["participant_card_ids"] == [mine]
    assert refused.status_code == 404, refused.text
    # 名刺の下の一覧から開ける（参加者として入っている）
    assert [c["id"] for c in auth_client.get(f"/cards/{mine}/conversations").json()] == [
        created["id"]
    ]


def test_duplicated_participant_ids_are_422(auth_client: TestClient) -> None:
    """重複した名刺 ID は 422 になること（T-07・REC-24）。"""
    card_id = _card(auth_client, "山田太郎")

    response = auth_client.post(
        "/conversations",
        json={"met_at": MET_AT, "participant_card_ids": [card_id, card_id]},
        headers=_key(),
    )

    assert response.status_code == 422, response.text


# ================================================================ メモの編集


def test_the_note_can_be_edited_and_cleared(auth_client: TestClient) -> None:
    """メモを編集でき、null で消せること（T-08・REC-06）。

    消せるのは、他に中身がある会話（ここでは参加名刺がある）だけ。
    """
    card_id = _card(auth_client, "山田太郎")
    created = _create(auth_client, participant_card_ids=[card_id], note="最初のメモ")

    edited = auth_client.patch(f"/conversations/{created['id']}", json={"note": "直したメモ"})
    cleared = auth_client.patch(f"/conversations/{created['id']}", json={"note": None})

    assert edited.json()["note"] == "直したメモ"
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["note"] is None


def test_omitting_the_note_keeps_it(auth_client: TestClient) -> None:
    """note を省略した編集では、メモが変わらないこと（REC-06・CONV-21）。"""
    created = _create(auth_client, note="最初のメモ")

    updated = auth_client.patch(f"/conversations/{created['id']}", json={"event_name": "◯◯展示会"})

    assert updated.status_code == 200, updated.text
    assert updated.json()["note"] == "最初のメモ"
    assert updated.json()["event_name"] == "◯◯展示会"


def test_clearing_the_only_content_is_409(auth_client: TestClient) -> None:
    """メモを消すと何も残らない会話は 409 になること（T-10・REC-08）。"""
    created = _create(auth_client, note="唯一の中身")

    response = auth_client.patch(f"/conversations/{created['id']}", json={"note": None})

    assert response.status_code == 409, response.text
    # メモは残っている
    assert auth_client.get(f"/conversations/{created['id']}").json()["note"] == "唯一の中身"


def test_clearing_is_allowed_when_a_transcript_remains(auth_client: TestClient) -> None:
    """文字起こしが残っていれば、メモを消せること（REC-08 の「中身」の範囲）。"""
    created = _create(auth_client, note="唯一の中身")
    assert (
        auth_client.patch(
            f"/conversations/{created['id']}", json={"transcript": "本日はありがとうございました"}
        ).status_code
        == 200
    )

    response = auth_client.patch(f"/conversations/{created['id']}", json={"note": None})

    assert response.status_code == 200, response.text
    assert response.json()["note"] is None


def test_a_blank_note_in_an_edit_is_treated_as_none(auth_client: TestClient) -> None:
    """編集でも、空白だけのメモは null として扱われること（REC-07）。"""
    card_id = _card(auth_client, "山田太郎")
    created = _create(auth_client, participant_card_ids=[card_id], note="最初のメモ")

    response = auth_client.patch(f"/conversations/{created['id']}", json={"note": "   "})

    assert response.status_code == 200, response.text
    assert response.json()["note"] is None


# ================================================================ 名刺のメモとの独立


def test_the_conversation_note_does_not_touch_card_notes(auth_client: TestClient) -> None:
    """会話のメモと名刺のメモが互いに影響しないこと（T-11・REC-01）。"""
    card_id = _card(auth_client, "山田太郎")
    created = _create(auth_client, participant_card_ids=[card_id], note="会話のメモ")
    card_note = auth_client.post(f"/cards/{card_id}/notes", json={"body": "名刺のメモ"})
    assert card_note.status_code == 201, card_note.text

    auth_client.patch(f"/conversations/{created['id']}", json={"note": "直した会話のメモ"})

    card = auth_client.get(f"/cards/{card_id}").json()
    assert [note["body"] for note in card["notes"]] == ["名刺のメモ"]
    assert card["conversations"][0]["note"] == "直した会話のメモ"


def test_the_note_is_in_the_summary_output(auth_client: TestClient) -> None:
    """メモが一覧（ConversationSummaryRead）にも入ること（T-12・REC-05）。"""
    card_id = _card(auth_client, "山田太郎")
    _create(auth_client, participant_card_ids=[card_id], note="会話のメモ")

    listed = auth_client.get(f"/cards/{card_id}/conversations").json()

    assert [c["note"] for c in listed] == ["会話のメモ"]


# ================================================================ 未割当一覧のページ分け


def test_the_unassigned_list_can_be_paged(auth_client: TestClient) -> None:
    """未割当の一覧に limit と offset が効くこと（T-13・REC-28）。"""
    for day in (1, 2, 3):
        auth_client.post(
            "/conversations",
            json={"met_at": f"2026-12-0{day}T10:00:00+09:00", "note": f"{day} 日目"},
            headers=_key(),
        )

    first_page = auth_client.get("/conversations?unassigned=true&limit=2")
    second_page = auth_client.get("/conversations?unassigned=true&limit=2&offset=2")

    # 新しい順（met_at の降順）に並ぶ
    assert [c["note"] for c in first_page.json()] == ["3 日目", "2 日目"]
    assert [c["note"] for c in second_page.json()] == ["1 日目"]


def test_out_of_range_paging_is_422(auth_client: TestClient) -> None:
    """limit が範囲外・offset が負なら 422 になること（T-13）。"""
    assert auth_client.get("/conversations?unassigned=true&limit=0").status_code == 422
    assert auth_client.get("/conversations?unassigned=true&limit=101").status_code == 422
    assert auth_client.get("/conversations?unassigned=true&offset=-1").status_code == 422


# ================================================================ AI の処理との独立


def test_regenerating_the_summary_keeps_the_note(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    db_session: Session,
    job_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """要約を作り直してもメモが変わらないこと（T-14・REC-04）。

    AI が書くのは summary と transcript だけで、利用者が書いた note には
    触れない。混ざると「書いたはずのメモが消えた」ことになる。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(summarize_task, "SessionLocal", session_factory)
    monkeypatch.setattr(summarize_task, "get_settings", lambda: job_settings)
    monkeypatch.setattr(
        summarize_task,
        "summarize_transcript",
        lambda transcript, *, settings=None: "- 在庫管理の仕組みを探している",
    )

    created = _create(auth_client, note="次回、資料を持参する。")
    assert (
        auth_client.patch(
            f"/conversations/{created['id']}",
            json={"transcript": "本日はありがとうございました。在庫管理の話をしました。"},
        ).status_code
        == 200
    )

    summarize_task.summarize_conversation(int(str(created["id"])), logged_in_user.id)

    after = auth_client.get(f"/conversations/{created['id']}").json()
    assert after["summary"] == "- 在庫管理の仕組みを探している"
    assert after["note"] == "次回、資料を持参する。"


# ================================================================ セルフレビューで足した確認


def test_a_transcript_alone_is_enough_content(auth_client: TestClient) -> None:
    """文字起こしだけでも会話を作れること（T-15・REC-22）。

    メモを消すときの判定（REC-08）は文字起こしを「中身」と見るので、
    作成のときだけ数えないと基準が食い違う。
    """
    response = auth_client.post(
        "/conversations",
        json={"met_at": MET_AT, "transcript": "本日はありがとうございました"},
        headers=_key(),
    )

    assert response.status_code == 201, response.text
    assert response.json()["transcript"] == "本日はありがとうございました"
    assert response.json()["note"] is None


def test_clearing_the_note_while_adding_a_transcript(auth_client: TestClient) -> None:
    """同じ PATCH で文字起こしを足しながらメモを消せること（T-16・REC-08）。

    保存されている値だけで判定していたときは、書き込んだあとには中身が残るのに
    409 で拒まれ、文字起こしも保存されなかった（セルフレビューで気づいた）。
    """
    created = _create(auth_client, note="唯一の中身")

    response = auth_client.patch(
        f"/conversations/{created['id']}",
        json={"note": None, "transcript": "本日はありがとうございました"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["note"] is None
    assert response.json()["transcript"] == "本日はありがとうございました"


def test_a_card_deleted_on_another_device_is_not_a_server_error(
    auth_client: TestClient, db_session: Session
) -> None:
    """持ち主を確かめたあとに名刺が消えても、500 ではなく 404 になること（T-17・REC-23）。

    再現の仕方は #67 の同名のテストと同じ（確認が通ったあとに削除を割り込ませる）。
    #67 で PUT /participants について直した競合が、新しい作成の経路にも
    あることに、セルフレビューで気づいた。
    """
    card_id = _card(auth_client, "山田太郎")
    original = crud_participant.owned_card_ids

    def owned_then_delete(*args: object, **kwargs: object) -> set[int]:
        """持ち主の確認だけを通してから、その名刺を消す（別の端末の削除に相当）。"""
        owned = original(*args, **kwargs)  # type: ignore[arg-type]
        db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": card_id})
        db_session.flush()
        return owned

    with mock.patch.object(crud_participant, "owned_card_ids", owned_then_delete):
        response = auth_client.post(
            "/conversations",
            json={"met_at": MET_AT, "participant_card_ids": [card_id]},
            headers=_key(),
        )

    assert response.status_code == 404, response.text
    assert "名刺が見つかりません" in response.json()["detail"]
    # 会話は作られていない
    assert auth_client.get("/conversations?unassigned=true").json() == []
