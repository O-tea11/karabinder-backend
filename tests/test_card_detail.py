"""名刺の詳細に会話記録を含めて返すテスト。

Issue #13 の完了条件と、仕様書 docs/specs/cards.md 第 11 章（CARD-53〜CARD-56）に対応する。
    - GET /cards/{id} の応答に conversations（新しい順）が含まれる
    - selectinload で読み込み、会話記録が増えても SQL の数が増えない（N+1 にならない）
    - 一覧の GET /cards には会話記録を含めない
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.crud import card as crud_card
from app.models.user import User


def _owner_id(db_session: Session) -> int:
    """テストのユーザー（名刺の持ち主）の ID を DB から取る。

    auth_client のユーザーは 1 人だけなので、users の最初の行で足りる。
    """
    owner_id = db_session.scalar(select(User.id))
    assert owner_id is not None
    return owner_id


@pytest.fixture
def card_id(auth_client: TestClient) -> int:
    """ログイン中のユーザーの名刺を 1 枚用意する。"""
    response = auth_client.post("/cards", json={"name": "山田太郎"})
    assert response.status_code == 201, response.text
    created: int = response.json()["id"]
    return created


def _add(client: TestClient, card_id: int, **fields: Any) -> dict[str, Any]:
    """会話記録を 1 件追加する。"""
    payload = {"met_at": "2026-12-08T10:30:00+09:00", **fields}
    response = client.post(f"/cards/{card_id}/conversations", json=payload)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


@contextmanager
def count_selects() -> Iterator[list[str]]:
    """この中で実行された SELECT 文を数える。

    なぜイベントで数えるのか:
        N+1 問題は「結果は正しいが、問い合わせの回数が多い」不具合なので、
        レスポンスを見ても分からない。実際に発行された SQL を数える必要がある。

    before_cursor_execute について:
        SQLAlchemy が DB に文を送る直前に呼ばれるイベント。
        Engine クラスに対して登録すると、すべての接続が対象になる。

    event.remove を忘れると、以降のテストでも数え続けてしまうので、
    contextmanager の finally で必ず外す。
    """
    statements: list[str] = []

    def before_cursor_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(Engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", before_cursor_execute)


def test_card_detail_includes_conversations(auth_client: TestClient, card_id: int) -> None:
    """名刺の詳細に会話記録が含まれること。"""
    _add(auth_client, card_id, event_name="◯◯展示会", summary="在庫管理の課題")

    response = auth_client.get(f"/cards/{card_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "山田太郎"
    assert len(body["conversations"]) == 1
    assert body["conversations"][0]["event_name"] == "◯◯展示会"
    assert body["conversations"][0]["summary"] == "在庫管理の課題"
    assert body["conversations"][0]["card_id"] == card_id


def test_card_detail_conversations_are_newest_first(auth_client: TestClient, card_id: int) -> None:
    """会話記録が新しい順（met_at の降順）に並ぶこと。

    登録順ではなく met_at の順。過去の会話を後から入力することがあるため。
    """
    _add(auth_client, card_id, met_at="2026-12-01T10:00:00+09:00", event_name="1 回目")
    _add(auth_client, card_id, met_at="2026-12-15T10:00:00+09:00", event_name="3 回目")
    _add(auth_client, card_id, met_at="2026-12-08T10:00:00+09:00", event_name="2 回目")

    body = auth_client.get(f"/cards/{card_id}").json()

    assert [c["event_name"] for c in body["conversations"]] == ["3 回目", "2 回目", "1 回目"]


def test_card_detail_without_conversations_returns_empty_list(
    auth_client: TestClient, card_id: int
) -> None:
    """会話記録が 0 件でも、空の配列が入ること（項目ごと無くならない）。

    項目が無いときと空のときで形が変わると、フロントが
    「conversations が無い場合」の分岐を書かなければならなくなる。
    """
    body = auth_client.get(f"/cards/{card_id}").json()

    assert body["conversations"] == []


def test_card_detail_omits_transcript(auth_client: TestClient, card_id: int) -> None:
    """詳細の会話記録に文字起こしが含まれないこと。

    詳細はいちばんよく開く画面なので、全文を載せると開くたびに
    数 MB を転送することになる。全文は GET /conversations/{id} で取得する。
    """
    _add(auth_client, card_id, transcript="あ" * 1000, summary="要約")

    body = auth_client.get(f"/cards/{card_id}").json()

    assert "transcript" not in body["conversations"][0]
    assert body["conversations"][0]["summary"] == "要約"


def test_card_detail_only_includes_its_own_conversations(
    auth_client: TestClient, card_id: int
) -> None:
    """他の名刺の会話記録が混ざらないこと。"""
    other_card = auth_client.post("/cards", json={"name": "佐藤花子"}).json()["id"]
    _add(auth_client, card_id, event_name="山田さんとの会話")
    _add(auth_client, other_card, event_name="佐藤さんとの会話")

    body = auth_client.get(f"/cards/{card_id}").json()

    assert [c["event_name"] for c in body["conversations"]] == ["山田さんとの会話"]


def test_card_list_does_not_include_conversations(auth_client: TestClient, card_id: int) -> None:
    """一覧（GET /cards）には会話記録を含めないこと（Issue #13 の完了条件）。

    人数が増えるほど応答が重くなるうえ、一覧で要るのは「誰がいるか」だけ。
    """
    _add(auth_client, card_id, event_name="◯◯展示会")

    body = auth_client.get("/cards").json()

    assert len(body) == 1
    assert "conversations" not in body[0]


def test_card_detail_query_count_does_not_depend_on_conversation_count(
    auth_client: TestClient, card_id: int
) -> None:
    """会話記録が増えても、発行される SELECT の数が増えないこと（Issue #13 の完了条件）。

    このテストの限界（重要）:
        これは「件数に比例して増えていないこと」しか確かめられない。
        selectinload を外しても通る。1 枚の名刺では、遅延読み込みでも
        会話記録の SELECT は 1 回だけ走るためである
        （件数ぶん走るのは、複数の名刺について会話記録を読む場合）。

        selectinload が効いていること自体は、下の
        test_get_card_detail_loads_conversations_eagerly で確かめる。

    数そのものではなく「変わらないこと」を見る理由:
        1 リクエストの中では認証（ユーザーの取得）などでも SELECT が走り、
        その数は実装の変更で変わりうる。件数依存かどうかが論点なので、
        2 つの場合を比べる。
    """
    # 会話記録 1 件の名刺
    _add(auth_client, card_id, event_name="1 件目")
    with count_selects() as few:
        response = auth_client.get(f"/cards/{card_id}")
    assert response.status_code == 200
    assert len(response.json()["conversations"]) == 1

    # 会話記録 10 件の名刺
    many_card = auth_client.post("/cards", json={"name": "佐藤花子"}).json()["id"]
    for i in range(10):
        _add(auth_client, many_card, met_at=f"2026-12-{i + 1:02d}T10:00:00+09:00")
    with count_selects() as many:
        response = auth_client.get(f"/cards/{many_card}")
    assert response.status_code == 200
    assert len(response.json()["conversations"]) == 10

    assert len(many) == len(few), (
        f"会話記録の件数で SELECT の数が変わっている（1 件: {len(few)}、10 件: {len(many)}）。"
        "N+1 になっていないか確認する"
    )


def test_card_detail_loads_conversations_in_one_extra_query(
    auth_client: TestClient, card_id: int
) -> None:
    """会話記録の読み込みが 1 回の SELECT で済むこと。

    selectinload は「名刺を取る SELECT」と「その名刺の会話記録を
    まとめて取る SELECT」の 2 本になる。
    conversations テーブルを読む SELECT が 1 本だけであることを確かめる。
    """
    for i in range(5):
        _add(auth_client, card_id, met_at=f"2026-12-{i + 1:02d}T10:00:00+09:00")

    with count_selects() as statements:
        auth_client.get(f"/cards/{card_id}")

    # 「conversations という語を含む SELECT」では数えられない。
    # Issue #14 で last_met_at（会話記録の met_at の最大値）を足したため、
    # 名刺を取る SELECT 自体が conversations への副問い合わせを含むようになった。
    # 数えたいのは「会話記録の行を読み込む SELECT」なので、その SELECT の
    # 始まり方で絞る。#67 で会話と名刺が多対多になり、selectinload が
    # 中間テーブルから読むようになったため、始まりが
    # 「SELECT conversation_participants.card_id ...」に変わった。
    # 始まり方だけでは足りない理由:
    #   会話に参加した名刺（participant_card_ids。PART-34）を読む SELECT も
    #   conversation_participants から始まる。読んでいる先で見分ける。
    normalized = [" ".join(s.split()) for s in statements]
    conversation_selects = [
        s for s in normalized if "FROM conversation_participants JOIN conversations" in s
    ]
    participant_selects = [
        s for s in normalized if "FROM conversation_participants JOIN cards" in s
    ]
    assert len(conversation_selects) == 1, f"会話記録の SELECT が {len(conversation_selects)} 本"
    assert len(participant_selects) == 1, (
        f"参加名刺の SELECT が {len(participant_selects)} 本（会話の件数ぶん増えていないか）"
    )


def test_get_card_detail_loads_conversations_eagerly(
    auth_client: TestClient, card_id: int, db_session: Session
) -> None:
    """crud が会話記録を先に読み込んでいること（selectinload が効いていること）。

    なぜこのテストが必要か:
        1 枚の名刺では、遅延読み込み（lazy）でも会話記録の SELECT は
        1 回なので、リクエストの SQL を数えるだけでは
        selectinload を外しても気づけない（実際に外して確かめた）。

    何を見ているか:
        crud から返ってきた Card の conversations に触れたときに、
        SQL が 1 本も発行されないこと。
        selectinload が効いていれば、その時点で既に読み込まれている。
        外すと、ここで SELECT が走ってテストが落ちる。

    これが効いていないと何が起きるか:
        1 枚なら動くが、「複数の名刺について会話記録を読む」処理を
        書いた瞬間に N+1 になる（名刺の件数ぶん SELECT が増える）。
        また、セッションを閉じたあとに触ると
        DetachedInstanceError で失敗する。
    """
    _add(auth_client, card_id, event_name="◯◯展示会")
    db_session.expire_all()  # キャッシュを捨てて、DB から読み直させる

    card = crud_card.get_card_detail(db_session, card_id, owner_id=_owner_id(db_session))
    assert card is not None

    with count_selects() as statements:
        loaded = list(card.conversations)

    assert [c.event_name for c in loaded] == ["◯◯展示会"]
    assert statements == [], f"会話記録に触れたときに SELECT が走った: {statements}"


def test_card_detail_openapi_includes_conversations(auth_client: TestClient) -> None:
    """OpenAPI 仕様で、詳細と一覧の形が分かれていること（フロントの型生成の前提）。"""
    schema = auth_client.get("/openapi.json").json()

    detail = schema["paths"]["/cards/{card_id}"]["get"]
    detail_ref = detail["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert detail_ref.endswith("/CardDetailRead")

    list_schema = schema["paths"]["/cards"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert list_schema["items"]["$ref"].endswith("/CardRead")

    # 詳細の形にだけ conversations があり、中身は文字起こしを含まない形
    detail_props = schema["components"]["schemas"]["CardDetailRead"]["properties"]
    assert "conversations" in detail_props
    assert detail_props["conversations"]["items"]["$ref"].endswith("/ConversationSummaryRead")
    assert "conversations" not in schema["components"]["schemas"]["CardRead"]["properties"]


def test_card_detail_loads_conversation_tags_in_one_extra_query(
    auth_client: TestClient, card_id: int
) -> None:
    """会話記録に付いたタグの読み込みも 1 回の SELECT で済むこと（Issue #71）。

    入れ子の selectinload にしている理由:
        名刺の詳細は会話記録を入れ子で返し、その中にタグが入る（CTAG-15）。
        selectinload(Card.conversations).selectinload(Conversation.tags) の
        後ろ半分を外しても応答の中身は変わらない（遅延ロードで読めてしまう）ので、
        会話記録の件数ぶんだけ SELECT が増えることを見ないと付け忘れに気づけない。

    conversation_tags という語で絞る理由:
        タグを読む SELECT は tags と conversation_tags を結合する。
        名刺そのものを取る SELECT は conversation_tags に触れないので、
        この語を含む SELECT を数えれば「タグを読んだ回数」になる。
    """
    for i in range(3):
        conversation = _add(auth_client, card_id, met_at=f"2026-12-{i + 1:02d}T10:00:00+09:00")
        attached = auth_client.post(
            f"/conversations/{conversation['id']}/tags", json={"name": f"タグ{i}"}
        )
        assert attached.status_code == 201, attached.text

    with count_selects() as statements:
        body = auth_client.get(f"/cards/{card_id}").json()

    assert [len(conversation["tags"]) for conversation in body["conversations"]] == [1, 1, 1]
    tag_selects = [s for s in statements if "conversation_tags" in s.lower()]
    assert len(tag_selects) == 1, f"会話記録のタグを読む SELECT が {len(tag_selects)} 本"


def test_card_detail_loads_notes_in_one_extra_query(auth_client: TestClient, card_id: int) -> None:
    """メモの読み込みも 1 回の SELECT で済むこと（Issue #15）。

    selectinload を付けていないと、notes に触れた時点で
    追加の SELECT が走る。名刺が 1 枚なら 1 回で済んでしまうため、
    「メモの件数を変えても SELECT の数が変わらない」だけでは
    付け忘れを検出できない（Issue #13 で学んだこと）。
    そこで、notes から始まる SELECT が 1 本だけであることを見る。
    """
    for i in range(5):
        response = auth_client.post(f"/cards/{card_id}/notes", json={"body": f"メモ {i}"})
        assert response.status_code == 201

    with count_selects() as statements:
        body = auth_client.get(f"/cards/{card_id}").json()

    assert len(body["notes"]) == 5
    note_selects = [s for s in statements if s.lstrip().upper().startswith("SELECT NOTES.")]
    assert len(note_selects) == 1, f"メモの SELECT が {len(note_selects)} 本"


def test_get_card_detail_loads_notes_eagerly(
    auth_client: TestClient, card_id: int, db_session: Session
) -> None:
    """crud がメモを先に読み込んでいること（selectinload が効いていること）。

    会話記録と同じ形の確認。crud から返ってきた Card の notes に
    触れたときに SQL が 1 本も発行されないことを見る。
    """
    response = auth_client.post(f"/cards/{card_id}/notes", json={"body": "◯◯さんの紹介"})
    assert response.status_code == 201
    db_session.expire_all()

    card = crud_card.get_card_detail(db_session, card_id, owner_id=_owner_id(db_session))
    assert card is not None

    with count_selects() as statements:
        loaded = list(card.notes)

    assert [note.body for note in loaded] == ["◯◯さんの紹介"]
    assert statements == [], f"メモに触れたときに SELECT が走った: {statements}"
