"""会話の参加者（Issue #67）のテスト。

仕様書 docs/specs/conversation-participants.md §6 の受け入れ条件に対応する。

名刺の削除まわり（T-12〜T-16）を tests/test_card_delete_participants.py に
分けている理由:
    参加者の付け外しと、名刺を消したときの扱いは、確かめたいことが違う。
    1 つのファイルに混ぜると、どちらの話か読み取りづらくなる。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core import draft_message as draft_core
from app.core.classification import Classification
from app.core.config import Settings
from app.crud import participant as crud_participant
from app.crud.participant import ConversationVanishedError, set_participants
from app.models.conversation import Conversation
from app.workers.tasks import classify as classify_task
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T10:30:00+09:00"
SUMMARY = "- 在庫管理の仕組みを探している"
MODEL_OUTPUT = """件名: 先日はありがとうございました

山田太郎様

先日はお時間をいただきありがとうございました。"""


@pytest.fixture
def fake_chat(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Ollama への問い合わせを差し替える（理由は tests/test_draft_message.py と同じ）。

    渡したプロンプトを記録する。宛先の名刺が文面の材料になっているかを確かめるために使う。
    """
    prompts: list[str] = []

    def fake(prompt: str, settings: Settings, **kwargs: object) -> str:
        prompts.append(prompt)
        return MODEL_OUTPUT

    monkeypatch.setattr(draft_core, "chat", fake)
    return prompts


def _card(client: TestClient, name: str) -> int:
    response = client.post("/cards", json={"name": name})
    assert response.status_code == 201, response.text
    created: int = response.json()["id"]
    return created


def _conversation(client: TestClient, card_id: int, **extra: object) -> dict[str, object]:
    response = client.post(f"/cards/{card_id}/conversations", json={"met_at": MET_AT, **extra})
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


def _participants(client: TestClient, conversation_id: int) -> list[int]:
    response = client.get(f"/conversations/{conversation_id}/participants")
    assert response.status_code == 200, response.text
    card_ids: list[int] = response.json()["card_ids"]
    return card_ids


def _put(
    client: TestClient,
    conversation_id: int,
    *,
    expected: list[int],
    card_ids: list[int],
    keep_unassigned: bool | None = None,
) -> object:
    payload: dict[str, object] = {"expected_card_ids": expected, "card_ids": card_ids}
    if keep_unassigned is not None:
        payload["keep_unassigned"] = keep_unassigned
    return client.put(f"/conversations/{conversation_id}/participants", json=payload)


def _conversation_ids_of(client: TestClient, card_id: int) -> list[int]:
    response = client.get(f"/cards/{card_id}/conversations")
    assert response.status_code == 200, response.text
    return [c["id"] for c in response.json()]


# ================================================================ 参加者の取得・更新


def test_both_cards_see_the_same_conversation(auth_client: TestClient) -> None:
    """2 枚の名刺を参加者にすると、どちらの名刺からも同じ会話が開けること（T-01）。"""
    first = _card(auth_client, "山田太郎")
    second = _card(auth_client, "佐藤花子")
    conversation = _conversation(auth_client, first)
    conversation_id = int(str(conversation["id"]))

    response = _put(auth_client, conversation_id, expected=[first], card_ids=[first, second])

    assert response.status_code == 200, response.text  # type: ignore[attr-defined]
    assert _conversation_ids_of(auth_client, first) == [conversation_id]
    assert _conversation_ids_of(auth_client, second) == [conversation_id]


def test_participants_are_sorted_by_card_id(auth_client: TestClient) -> None:
    """参加者が名刺 ID の昇順で返ること（T-02）。"""
    first = _card(auth_client, "山田太郎")
    second = _card(auth_client, "佐藤花子")
    conversation_id = int(str(_conversation(auth_client, second)["id"]))

    _put(auth_client, conversation_id, expected=[second], card_ids=[second, first])

    assert _participants(auth_client, conversation_id) == sorted([first, second])


def test_one_put_swaps_a_participant(auth_client: TestClient) -> None:
    """1 回の PUT で追加と削除がまとまって反映されること（T-03）。

    追加・削除を別々に送ると、途中で通信が切れたときに片方だけが残る（PART-22）。
    """
    stays = _card(auth_client, "山田太郎")
    leaves = _card(auth_client, "佐藤花子")
    joins = _card(auth_client, "鈴木一郎")
    conversation_id = int(str(_conversation(auth_client, stays)["id"]))
    _put(auth_client, conversation_id, expected=[stays], card_ids=[stays, leaves])

    response = _put(
        auth_client,
        conversation_id,
        expected=[stays, leaves],
        card_ids=[stays, joins],
    )

    assert response.status_code == 200, response.text  # type: ignore[attr-defined]
    assert _participants(auth_client, conversation_id) == sorted([stays, joins])


def test_expected_card_ids_ignores_the_order(auth_client: TestClient) -> None:
    """expected_card_ids の順序が違っても照合が通ること（T-04）。"""
    first = _card(auth_client, "山田太郎")
    second = _card(auth_client, "佐藤花子")
    conversation_id = int(str(_conversation(auth_client, first)["id"]))
    _put(auth_client, conversation_id, expected=[first], card_ids=[first, second])

    response = _put(
        auth_client,
        conversation_id,
        expected=[second, first],  # 逆順で送る
        card_ids=[first],
    )

    assert response.status_code == 200, response.text  # type: ignore[attr-defined]
    assert _participants(auth_client, conversation_id) == [first]


def test_duplicated_card_ids_are_422(auth_client: TestClient) -> None:
    """同じ名刺 ID を 2 回含む配列は 422 になること（T-05）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, card_id)["id"]))

    response = _put(auth_client, conversation_id, expected=[card_id], card_ids=[card_id, card_id])

    assert response.status_code == 422, response.text  # type: ignore[attr-defined]
    assert _participants(auth_client, conversation_id) == [card_id]


def test_other_users_card_is_404_and_changes_nothing(
    auth_client: TestClient, client: TestClient
) -> None:
    """他のユーザーの名刺を混ぜると 404 で、1 件も変わらないこと（T-06）。"""
    mine = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, mine)["id"]))
    other: LoggedInUser = log_in_new_user(client, "other-participants@example.com")
    created = auth_client.post("/cards", json={"name": "よその名刺"}, headers=other.headers)
    assert created.status_code == 201, created.text
    theirs = created.json()["id"]

    response = _put(auth_client, conversation_id, expected=[mine], card_ids=[mine, theirs])

    assert response.status_code == 404, response.text  # type: ignore[attr-defined]
    assert _participants(auth_client, conversation_id) == [mine]


def test_stale_expected_card_ids_returns_409(auth_client: TestClient) -> None:
    """古い expected_card_ids では 409 で、1 件も変わらないこと（T-07）。"""
    first = _card(auth_client, "山田太郎")
    second = _card(auth_client, "佐藤花子")
    third = _card(auth_client, "鈴木一郎")
    conversation_id = int(str(_conversation(auth_client, first)["id"]))
    # 1 台目が参加者を変える
    _put(auth_client, conversation_id, expected=[first], card_ids=[first, second])

    # 2 台目は、変わる前の集合を前提に送ってくる
    response = _put(auth_client, conversation_id, expected=[first], card_ids=[first, third])

    assert response.status_code == 409, response.text  # type: ignore[attr-defined]
    assert _participants(auth_client, conversation_id) == sorted([first, second])


def test_emptying_without_confirmation_is_422(auth_client: TestClient) -> None:
    """card_ids を空にするのに keep_unassigned が無ければ 422 になること（T-08）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, card_id)["id"]))

    response = _put(auth_client, conversation_id, expected=[card_id], card_ids=[])

    assert response.status_code == 422, response.text  # type: ignore[attr-defined]
    assert _participants(auth_client, conversation_id) == [card_id]


def test_confirmed_emptying_moves_it_to_the_unassigned_list(auth_client: TestClient) -> None:
    """keep_unassigned を付けると参加者を 0 人にでき、未割当の一覧から開けること（T-09）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, card_id)["id"]))

    response = _put(
        auth_client, conversation_id, expected=[card_id], card_ids=[], keep_unassigned=True
    )

    assert response.status_code == 200, response.text  # type: ignore[attr-defined]
    assert _participants(auth_client, conversation_id) == []
    listed = auth_client.get("/conversations?unassigned=true")
    assert listed.status_code == 200, listed.text
    assert [c["id"] for c in listed.json()] == [conversation_id]
    # 参加者がいる会話は、この一覧には出ない
    assert auth_client.get("/conversations").status_code == 422


def test_swapping_keeps_the_conversation_itself(auth_client: TestClient) -> None:
    """参加者を入れ替えても、会話の中身が変わらないこと（T-10・PART-14）。"""
    leaves = _card(auth_client, "山田太郎")
    joins = _card(auth_client, "佐藤花子")
    created = _conversation(auth_client, leaves, event_name="◯◯展示会", summary=SUMMARY)
    conversation_id = int(str(created["id"]))
    tagged = auth_client.post(f"/conversations/{conversation_id}/tags", json={"name": "在庫管理"})
    assert tagged.status_code == 201, tagged.text

    _put(auth_client, conversation_id, expected=[leaves], card_ids=[joins])

    after = auth_client.get(f"/conversations/{conversation_id}").json()
    assert after["id"] == conversation_id
    assert after["event_name"] == "◯◯展示会"
    assert after["summary"] == SUMMARY
    assert [tag["name"] for tag in after["tags"]] == ["在庫管理"]


def test_removed_participant_no_longer_lists_it(auth_client: TestClient) -> None:
    """参加者から外した名刺の一覧からは消えること（T-11）。"""
    leaves = _card(auth_client, "山田太郎")
    joins = _card(auth_client, "佐藤花子")
    conversation_id = int(str(_conversation(auth_client, leaves)["id"]))

    _put(auth_client, conversation_id, expected=[leaves], card_ids=[joins])

    assert _conversation_ids_of(auth_client, leaves) == []
    assert _conversation_ids_of(auth_client, joins) == [conversation_id]


# ================================================================ 会話の出力


def test_output_has_participant_card_ids(auth_client: TestClient) -> None:
    """出力に participant_card_ids が昇順で入ること（T-17）。"""
    first = _card(auth_client, "山田太郎")
    second = _card(auth_client, "佐藤花子")
    conversation_id = int(str(_conversation(auth_client, second)["id"]))

    _put(auth_client, conversation_id, expected=[second], card_ids=[second, first])

    body = auth_client.get(f"/conversations/{conversation_id}").json()
    assert body["participant_card_ids"] == sorted([first, second])


def test_card_id_is_the_smallest_participant_or_null(auth_client: TestClient) -> None:
    """card_id が最小の参加名刺 ID になり、未割当では null になること（T-18）。"""
    first = _card(auth_client, "山田太郎")
    second = _card(auth_client, "佐藤花子")
    conversation_id = int(str(_conversation(auth_client, second)["id"]))
    _put(auth_client, conversation_id, expected=[second], card_ids=[second, first])

    body = auth_client.get(f"/conversations/{conversation_id}").json()
    assert body["card_id"] == min(first, second)

    _put(
        auth_client,
        conversation_id,
        expected=[first, second],
        card_ids=[],
        keep_unassigned=True,
    )
    emptied = auth_client.get(f"/conversations/{conversation_id}").json()
    assert emptied["card_id"] is None


def test_card_id_follows_the_card_in_context(auth_client: TestClient) -> None:
    """名刺の文脈で読むと card_id がその名刺の ID になること（T-19・PART-36）。"""
    first = _card(auth_client, "山田太郎")
    second = _card(auth_client, "佐藤花子")
    conversation_id = int(str(_conversation(auth_client, first)["id"]))
    _put(auth_client, conversation_id, expected=[first], card_ids=[first, second])
    bigger = max(first, second)

    listed = auth_client.get(f"/cards/{bigger}/conversations").json()
    detail = auth_client.get(f"/cards/{bigger}").json()

    assert [c["card_id"] for c in listed] == [bigger]
    assert [c["card_id"] for c in detail["conversations"]] == [bigger]


# ================================================================ お礼メールの宛先


def test_draft_message_requires_a_recipient_when_there_are_many(auth_client: TestClient) -> None:
    """参加者が 2 人以上なら recipient_card_id の省略は 422 になること（T-20）。

    Ollama を呼ぶ前に弾かれるので、差し替えなしで確かめられる。
    """
    first = _card(auth_client, "山田太郎")
    second = _card(auth_client, "佐藤花子")
    conversation_id = int(str(_conversation(auth_client, first, summary=SUMMARY)["id"]))
    _put(auth_client, conversation_id, expected=[first], card_ids=[first, second])

    omitted = auth_client.post(f"/conversations/{conversation_id}/draft-message", json={})
    not_a_participant = auth_client.post(
        f"/conversations/{conversation_id}/draft-message",
        json={"recipient_card_id": _card(auth_client, "参加していない人")},
    )

    assert omitted.status_code == 422, omitted.text
    assert not_a_participant.status_code == 404, not_a_participant.text


def test_draft_message_allows_omitting_the_recipient_for_one_participant(
    auth_client: TestClient, fake_chat: list[str]
) -> None:
    """参加者が 1 人なら recipient_card_id を省略できること（T-21）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, card_id, summary=SUMMARY)["id"]))

    response = auth_client.post(f"/conversations/{conversation_id}/draft-message", json={})

    assert response.status_code == 200, response.text
    assert "山田太郎" in fake_chat[0]


def test_draft_message_without_participants_is_409(auth_client: TestClient) -> None:
    """参加者が 0 人の会話では 409 になること（PART-42）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, card_id, summary=SUMMARY)["id"]))
    _put(auth_client, conversation_id, expected=[card_id], card_ids=[], keep_unassigned=True)

    response = auth_client.post(f"/conversations/{conversation_id}/draft-message", json={})

    assert response.status_code == 409, response.text


# ================================================================ 自動で推定したタグ


@pytest.fixture
def worker_session(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """ジョブが開く DB セッションを、テストのセッションに差し替える。

    理由は tests/test_auto_tagging.py の同名のフィクスチャと同じ。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(classify_task, "SessionLocal", session_factory)


def test_auto_tags_go_to_every_participant(
    auth_client: TestClient,
    logged_in_user: LoggedInUser,
    monkeypatch: pytest.MonkeyPatch,
    worker_session: None,
) -> None:
    """自動で推定したタグが参加者全員の名刺に付くこと（T-26・PART-43）。"""

    def fake(summary: str, *, settings: Settings | None = None) -> Classification:
        return Classification(industry="IT・通信", tags=("在庫管理",))

    monkeypatch.setattr(classify_task, "classify_summary", fake)

    first = _card(auth_client, "山田太郎")
    second = _card(auth_client, "佐藤花子")
    conversation_id = int(str(_conversation(auth_client, first, summary=SUMMARY)["id"]))
    _put(auth_client, conversation_id, expected=[first], card_ids=[first, second])

    classify_task.classify_conversation(conversation_id, logged_in_user.id)

    for card_id in (first, second):
        card = auth_client.get(f"/cards/{card_id}").json()
        assert [tag["name"] for tag in card["tags"]] == ["在庫管理"]
        assert card["industry"] == "IT・通信"


# ================================================================ ログインと持ち主


def test_requires_login(auth_client: TestClient) -> None:
    """未ログインは、取得も更新も 401 になること（T-22）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, card_id)["id"]))
    no_token = {"Authorization": ""}

    read = auth_client.get(f"/conversations/{conversation_id}/participants", headers=no_token)
    written = auth_client.put(
        f"/conversations/{conversation_id}/participants",
        json={"expected_card_ids": [card_id], "card_ids": []},
        headers=no_token,
    )

    assert read.status_code == 401, read.text
    assert written.status_code == 401, written.text


def test_other_users_conversation_is_404(auth_client: TestClient, client: TestClient) -> None:
    """他のユーザーの会話は、取得も更新も 404 になること（T-23）。"""
    card_id = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, card_id)["id"]))
    other: LoggedInUser = log_in_new_user(client, "other-conversation@example.com")

    read = auth_client.get(f"/conversations/{conversation_id}/participants", headers=other.headers)
    written = auth_client.put(
        f"/conversations/{conversation_id}/participants",
        json={"expected_card_ids": [card_id], "card_ids": []},
        headers=other.headers,
    )

    assert read.status_code == 404, read.text
    assert written.status_code == 404, written.text


# ================================================================ セルフレビューで足した確認


def test_string_card_ids_are_422(auth_client: TestClient) -> None:
    """数字に見える文字列の名刺 ID は 422 になること（strict=True）。

    #66 の PATCH /cards/{card_id}/person と到達点を揃える。
    受け取ってしまうと、型を間違えたクライアントがそのまま動き続ける。
    """
    card_id = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, card_id)["id"]))

    response = auth_client.put(
        f"/conversations/{conversation_id}/participants",
        json={"expected_card_ids": [str(card_id)], "card_ids": [str(card_id)]},
    )

    assert response.status_code == 422, response.text
    assert _participants(auth_client, conversation_id) == [card_id]


def test_a_card_deleted_on_another_device_is_not_a_server_error(
    auth_client: TestClient, db_session: Session
) -> None:
    """持ち主を確かめたあとに名刺が消えていても、500 ではなく 404 になること（PART-24）。

    何を再現しているか:
        route は owned_card_ids で名刺の持ち主を確かめてから、参加者の行を INSERT する。
        その間に別の端末がその名刺を消すと、外部キー違反で 500 になりうる
        （セルフレビューで見つけた）。

    どう再現するか:
        本物の 2 台を同時に動かす代わりに、確認が通ったあとの状態を作る。
        owned_card_ids が見る cards の行を、INSERT の直前に消すのと同じ状況を、
        「確認のあとに DELETE を割り込ませる」差し替えで作っている。
    """
    staying = _card(auth_client, "山田太郎")
    vanishing = _card(auth_client, "佐藤花子")
    conversation_id = int(str(_conversation(auth_client, staying)["id"]))

    original = crud_participant.owned_card_ids

    def owned_then_delete(*args: object, **kwargs: object) -> set[int]:
        """持ち主の確認だけを通してから、その名刺を消す（別の端末の削除に相当）。"""
        owned = original(*args, **kwargs)  # type: ignore[arg-type]
        db_session.execute(text("DELETE FROM cards WHERE id = :card_id"), {"card_id": vanishing})
        db_session.flush()
        return owned

    with mock.patch.object(crud_participant, "owned_card_ids", owned_then_delete):
        response = auth_client.put(
            f"/conversations/{conversation_id}/participants",
            json={"expected_card_ids": [staying], "card_ids": [staying, vanishing]},
        )

    assert response.status_code == 404, response.text
    assert "名刺が見つかりません" in response.json()["detail"]
    # 1 件も変わっていない
    assert _participants(auth_client, conversation_id) == [staying]

    # 本文の id までは確かめない理由:
    #   route は巻き戻したあとに「無くなっている名刺」をもう一度探して id を入れる。
    #   このテストの削除は同じトランザクションの中なので、巻き戻しで名刺が戻り、
    #   消えた 1 枚を特定できない（本当の 2 台なら相手の削除は確定済みなので特定できる）。
    #   ここで確かめたいのは「500 にせず 404 を返し、1 件も変えないこと」まで。


def test_a_conversation_deleted_on_another_device_is_not_a_server_error(
    auth_client: TestClient, db_session: Session
) -> None:
    """参加者を変える途中で会話が消えていても、500 ではなく 404 になること。

    set_participants は会話の行をロックしつつ読み直す。その行が無いと
    SQLAlchemy は例外を投げるので、ConversationVanishedError に翻訳して
    route に 404 を返させている（その経路の確認）。
    """
    card_id = _card(auth_client, "山田太郎")
    conversation_id = int(str(_conversation(auth_client, card_id)["id"]))
    conversation = db_session.get_one(Conversation, conversation_id)
    db_session.execute(text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
    db_session.flush()

    with pytest.raises(ConversationVanishedError):
        set_participants(
            db_session,
            conversation,
            expected_card_ids={card_id},
            card_ids=set(),
        )
