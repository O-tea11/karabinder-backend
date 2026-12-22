"""要約からタグと業界を自動で推定する（Issue #29）のテスト。

仕様書 docs/specs/auto-tagging.md §8 の受け入れ条件に対応する。

本物の LLM を呼ばない理由（ATG-23）:
    #26 と同じ。モデルは数 GB あり、CPU では 1 回の生成に数十秒かかる。
    返る文章も毎回少しずつ違うので、「何が返るか」を確かめるテストにならない。

    確かめたいことを 2 つに分ける。
        (1) モデルの出力の解釈（候補外の業界を捨てる、タグを正規化して 5 個に絞る）
            … app/core/classification.py の関数だけで確かめられる（ATG-24）
        (2) 前後のつなぎ（要約を読む → 推定する → 名刺に入れる → 記録する）
            … 本物の DB で確かめる
"""

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.classification import (
    INDUSTRIES,
    MAX_AUTO_TAGS,
    Classification,
    parse_classification,
)
from app.core.config import Settings
from app.core.ollama import OllamaError
from app.models.card import Card
from app.models.conversation import Conversation
from app.models.tag import TAG_SOURCE_AUTO, TAG_SOURCE_MANUAL, CardTag, Tag
from app.workers.tasks import classify as classify_task
from tests.auth_helpers import LoggedInUser

MET_AT = "2026-12-15T10:30:00+09:00"
SUMMARY = "- 在庫管理の仕組みを探している\n- 来週までに見積もりを送る"


@pytest.fixture
def worker_session(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """ジョブが開く DB セッションを、テストのセッションに差し替える。

    理由は tests/test_summary.py の同名のフィクスチャと同じ
    （worker は FastAPI の依存関係ではなく SessionLocal で自分でセッションを開く）。
    """

    @contextmanager
    def session_factory() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(classify_task, "SessionLocal", session_factory)


@pytest.fixture
def fake_classifier(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """推定の処理を、決まった結果を返すものに差し替える（ATG-23）。

    返り値には、渡された要約を記録する。
    ジョブが「DB から読んだ要約を渡している」ことを確かめるために使う。
    """
    received: list[str] = []

    def fake(summary: str, *, settings: Settings | None = None) -> Classification:
        received.append(summary)
        return Classification(industry="IT・通信", tags=("在庫管理", "見積もり"))

    monkeypatch.setattr(classify_task, "classify_summary", fake)
    return received


def _create_conversation(client: TestClient, *, summary: str | None = SUMMARY) -> tuple[int, int]:
    """名刺と会話記録を作り、(名刺 ID, 会話記録 ID) を返す。"""
    card = client.post("/cards", json={"name": "山田太郎"})
    assert card.status_code == 201, card.text
    card_id: int = card.json()["id"]
    created = client.post(f"/cards/{card_id}/conversations", json={"met_at": MET_AT})
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    if summary is not None:
        edited = client.patch(f"/conversations/{conversation_id}", json={"summary": summary})
        assert edited.status_code == 200, edited.text
    return card_id, conversation_id


def _card_tag_sources(db: Session, card_id: int) -> dict[str, str]:
    """名刺に付いているタグを {名前: source} で返す。"""
    rows = db.execute(
        select(Tag.name, CardTag.source)
        .join(CardTag, CardTag.tag_id == Tag.id)
        .where(CardTag.card_id == card_id)
    ).all()
    return {name: source for name, source in rows}


# ================================================================ 出力の解釈（LLM 不要）


def test_parse_classification_reads_industry_and_tags() -> None:
    """指示どおりの出力から、業界とタグを取り出せること（ATG-05、T-01）。"""
    output = "業界: IT・通信\nタグ: 在庫管理, 見積もり提出, 再訪問"

    result = parse_classification(output)

    assert result.industry == "IT・通信"
    assert result.tags == ("在庫管理", "見積もり提出", "再訪問")


def test_parse_classification_drops_an_industry_outside_the_candidates() -> None:
    """候補に無い業界は捨てて空のままにすること（ATG-06、T-02）。

    「製造業」「メーカー」のような表記を industry に入れると、
    業界での絞り込みが揺れで使い物にならなくなる。
    """
    for value in ("製造業", "メーカー", "IT", "不明", ""):
        result = parse_classification(f"業界: {value}\nタグ: なし")

        assert result.industry is None, f"候補外が通ってしまった: {value}"
    # 候補ちょうどの表記だけを受け入れる
    assert parse_classification("業界: 製造\nタグ: なし").industry == "製造"


def test_parse_classification_treats_unknown_as_empty() -> None:
    """「不明」は空にすること。`その他` に寄せないこと（ATG-26、T-14）。

    なぜ要るか（実機で分かった）:
        候補に「その他」があり、かつ「判断できない場合は 不明」とも
        指示していたため、逃げ道が 2 つになっていた。
        曖昧な要約でも具体的な業界（製造 など）が選ばれることがあったので、
        「読み取れない＝空」「一覧に無い＝その他」と役割を分けた。
    """
    assert parse_classification("業界: 不明\nタグ: なし").industry is None
    assert parse_classification("業界: その他\nタグ: なし").industry == "その他"


def test_parse_classification_tolerates_decorated_lines() -> None:
    """前置きや飾りが付いた出力からも拾えること（ATG-06）。

    小さいモデルは「**業界**：IT・通信」のような書き方をすることがある。
    """
    output = (
        "以下のとおりです。\n"
        "- **業界**：IT・通信\n"
        "- タグ：在庫管理、見積もり\n"
        "よろしくお願いします。"
    )

    result = parse_classification(output)

    assert result.industry == "IT・通信"
    assert result.tags == ("在庫管理", "見積もり")


def test_parse_classification_limits_and_cleans_tags() -> None:
    """タグは 5 個まで。空や長すぎるものは捨てること（ATG-08、ATG-09、T-06）。"""
    long_name = "あ" * 51
    output = f"業界: その他\nタグ: 1つ目, 2つ目, 3つ目, 4つ目, 5つ目, 6つ目, , {long_name}"

    result = parse_classification(output)

    assert len(result.tags) == MAX_AUTO_TAGS
    assert result.tags == ("1つ目", "2つ目", "3つ目", "4つ目", "5つ目")
    assert long_name not in result.tags


def test_parse_classification_normalizes_tag_names() -> None:
    """タグの名前は tags.md TAG-07 と同じ正規化を通すこと（ATG-09）。

    手動で付けたタグと別物になると、同じ名前のはずのタグが 2 つできる。
    """
    result = parse_classification("業界: その他\nタグ: 　ＶＩＰ　, 在庫管理")

    assert result.tags == ("VIP", "在庫管理")


def test_parse_classification_handles_no_tags() -> None:
    """タグが無いときは空にすること（ATG-08）。"""
    for value in ("なし", "無し", "特になし", ""):
        assert parse_classification(f"業界: その他\nタグ: {value}").tags == ()


def test_industries_are_unique() -> None:
    """業界の候補に重複が無いこと（同じ名前が 2 つあると選択肢として壊れている）。"""
    assert len(INDUSTRIES) == len(set(INDUSTRIES))


# ================================================================ ジョブ本体


def test_job_saves_industry_and_tags(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """要約から業界とタグを推定し、名刺に入れること（ATG-05、ATG-08、T-01、T-04）。"""
    card_id, conversation_id = _create_conversation(auth_client)

    result = classify_task.classify_conversation(conversation_id, logged_in_user.id)

    assert fake_classifier == [SUMMARY], "DB から読んだ要約が渡されていない"
    assert "タグ 2 個" in result

    db_session.expire_all()
    card = db_session.get(Card, card_id)
    assert card is not None
    assert card.industry == "IT・通信"
    # 自動で付けたタグは source='auto'（ATG-10）
    assert _card_tag_sources(db_session, card_id) == {
        "在庫管理": TAG_SOURCE_AUTO,
        "見積もり": TAG_SOURCE_AUTO,
    }


def test_auto_tags_belong_to_one_conversation_and_remain_editable(
    auth_client: TestClient,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """同じ名刺の別の会話から混入せず、手動追加と手動解除を守る（CTAG-18〜20）。"""
    card_id, meeting_id = _create_conversation(auth_client)
    url = f"/conversations/{meeting_id}"
    other = auth_client.post(f"/cards/{card_id}/conversations", json={"met_at": MET_AT}).json()
    assert auth_client.post(f"/cards/{card_id}/tags", json={"name": "名刺のみ"}).is_success
    for name in ("手動", "在庫管理"):
        assert auth_client.post(f"{url}/tags", json={"name": name}).status_code == 201

    classify_task.classify_conversation(meeting_id, logged_in_user.id)
    tags = auth_client.get(url).json()["tags"]
    assert sorted(t["name"] for t in tags) == sorted(["手動", "在庫管理", "見積もり"])
    assert auth_client.get(f"/conversations/{other['id']}").json()["tags"] == []
    tag_id = next(t["id"] for t in tags if t["name"] == "見積もり")
    assert auth_client.delete(f"{url}/tags/{tag_id}").status_code == 204
    assert auth_client.post(f"{url}/tags", json={"name": "見積提出済み"}).status_code == 201
    classify_task.classify_conversation(meeting_id, logged_in_user.id)
    assert fake_classifier == [SUMMARY]
    card = auth_client.get(f"/cards/{card_id}").json()
    assert any(tag["name"] == "見積もり" for tag in card["tags"])
    updated = next(c for c in card["conversations"] if c["id"] == meeting_id)
    assert {t["name"] for t in updated["tags"]} == {"手動", "在庫管理", "見積提出済み"}


def test_changed_summary_prevents_stale_tags(
    auth_client: TestClient,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
    logged_in_user: LoggedInUser,
) -> None:
    """モデルが応答する間に要約を修正した場合、古い推定で付与しない。"""
    card_id, meeting_id = _create_conversation(auth_client)
    url = f"/conversations/{meeting_id}"

    def change_summary(summary: str, *, settings: Settings) -> Classification:
        assert auth_client.patch(url, json={"summary": "編集後の要約"}).is_success
        return Classification(industry="製造", tags=("変更前のタグ",))

    monkeypatch.setattr(classify_task, "classify_summary", change_summary)
    with pytest.raises(RuntimeError, match="要約が変わりました"):
        classify_task.classify_conversation(meeting_id, logged_in_user.id)
    assert auth_client.get(url).json()["tags"] == []
    assert auth_client.get(f"/cards/{card_id}").json()["tags"] == []


def test_job_does_not_overwrite_an_existing_industry(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """業界が入っている名刺は上書きしないこと（ATG-07、T-03）。

    industry は PATCH /cards/{card_id} で人が直せる項目。
    推定が無条件に上書きすると、手で直した値が静かに消える。
    """
    card_id, conversation_id = _create_conversation(auth_client)
    edited = auth_client.patch(f"/cards/{card_id}", json={"industry": "製造"})
    assert edited.status_code == 200, edited.text

    result = classify_task.classify_conversation(conversation_id, logged_in_user.id)

    # #67 で「業界を入れた名刺の枚数」を返すようになった（参加者全員に反映するため。PART-43）
    assert "業界 0 枚" in result
    db_session.expire_all()
    card = db_session.get(Card, card_id)
    assert card is not None
    assert card.industry == "製造"


def test_job_keeps_a_manual_tag_as_manual(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """手動で付いているタグの source は manual のままにすること（ATG-11、T-05）。

    人が付けた記録を自動が塗り替えない。
    """
    card_id, conversation_id = _create_conversation(auth_client)
    attached = auth_client.post(f"/cards/{card_id}/tags", json={"name": "在庫管理"})
    assert attached.status_code == 201, attached.text

    classify_task.classify_conversation(conversation_id, logged_in_user.id)

    db_session.expire_all()
    sources = _card_tag_sources(db_session, card_id)
    assert sources["在庫管理"] == TAG_SOURCE_MANUAL, "手動の記録が自動に塗り替えられた"
    assert sources["見積もり"] == TAG_SOURCE_AUTO


def test_job_result_does_not_contain_the_industry_or_tag_names(
    auth_client: TestClient,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """ジョブの戻り値に業界名やタグ名を含めないこと（ATG-18、T-10）。

    戻り値は Redis に結果として残るため、会話の内容を置く場所を増やさない。
    """
    _card_id, conversation_id = _create_conversation(auth_client)

    result = classify_task.classify_conversation(conversation_id, logged_in_user.id)

    assert "IT・通信" not in result
    assert "在庫管理" not in result


def test_job_does_nothing_for_missing_conversation(
    worker_session: None, fake_classifier: list[str]
) -> None:
    """会話記録が無い場合は、何もせずに終わること（ATG-19、T-07）。"""
    result = classify_task.classify_conversation(999999, 1)

    assert result == "会話記録が見つかりません"
    assert fake_classifier == []


def test_job_does_nothing_without_summary(
    auth_client: TestClient,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """要約が無い場合も、何もせずに終わること（ATG-19、T-07）。"""
    _card_id, conversation_id = _create_conversation(auth_client, summary=None)

    result = classify_task.classify_conversation(conversation_id, logged_in_user.id)

    assert result == "要約がありません"
    assert fake_classifier == []


def test_job_runs_only_once_per_conversation(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """2 回目のジョブは何もしないこと（ATG-16、T-08）。

    なぜ要るか:
        これが無いと、ジョブが積み直されるたびに推定がやり直され、
        利用者が外した自動タグが復活する（ATG-12）。
    """
    card_id, conversation_id = _create_conversation(auth_client)
    classify_task.classify_conversation(conversation_id, logged_in_user.id)
    # 自動で付いたタグを利用者が外す
    db_session.expire_all()
    tag_id = next(iter(_card_tag_ids(db_session, card_id)))
    removed = auth_client.delete(f"/cards/{card_id}/tags/{tag_id}")
    assert removed.status_code == 204, removed.text

    result = classify_task.classify_conversation(conversation_id, logged_in_user.id)

    assert result == "すでに推定済みです"
    assert len(fake_classifier) == 1, "2 回目も推定を呼んでいる"
    db_session.expire_all()
    assert len(_card_tag_sources(db_session, card_id)) == 1, "外したタグが復活した"


def _card_tag_ids(db: Session, card_id: int) -> list[int]:
    """名刺に付いているタグの ID を返す。"""
    return list(db.scalars(select(CardTag.tag_id).where(CardTag.card_id == card_id)).all())


def test_job_records_classified_at(
    auth_client: TestClient,
    db_session: Session,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """推定したことを classified_at に記録すること（ATG-15）。"""
    _card_id, conversation_id = _create_conversation(auth_client)

    classify_task.classify_conversation(conversation_id, logged_in_user.id)

    db_session.expire_all()
    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    assert conversation.classified_at is not None


def test_job_fails_when_ollama_is_unreachable(
    auth_client: TestClient,
    worker_session: None,
    monkeypatch: pytest.MonkeyPatch,
    logged_in_user: LoggedInUser,
) -> None:
    """Ollama に接続できないときは、ジョブを失敗させること（ATG-20、T-13）。

    黙って推定なしで終わると、「推定できなかった」ことに気づけない。
    ここだけは本物の HTTP を試す（何も待ち受けていないポートに向ける）。
    """
    _card_id, conversation_id = _create_conversation(auth_client)
    broken = Settings(ollama_url="http://127.0.0.1:9", storage_secret_key="x" * 32)
    monkeypatch.setattr(classify_task, "get_settings", lambda: broken)

    with pytest.raises(OllamaError, match="接続できません"):
        classify_task.classify_conversation(conversation_id, logged_in_user.id)


# ================================================================ API の形


def test_card_tags_include_the_source(
    auth_client: TestClient,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """名刺に付いたタグに source が入ること（ATG-21、T-11）。"""
    card_id, conversation_id = _create_conversation(auth_client)
    attached = auth_client.post(f"/cards/{card_id}/tags", json={"name": "あ手動"})
    assert attached.status_code == 201, attached.text
    classify_task.classify_conversation(conversation_id, logged_in_user.id)

    body = auth_client.get(f"/cards/{card_id}").json()

    sources = {tag["name"]: tag["source"] for tag in body["tags"]}
    assert sources == {
        "あ手動": TAG_SOURCE_MANUAL,
        "在庫管理": TAG_SOURCE_AUTO,
        "見積もり": TAG_SOURCE_AUTO,
    }
    # 名前の順に並んでいる（TAG-10）
    assert [tag["name"] for tag in body["tags"]] == sorted(sources)


def test_tag_list_does_not_include_the_source(
    auth_client: TestClient,
    worker_session: None,
    fake_classifier: list[str],
    logged_in_user: LoggedInUser,
) -> None:
    """GET /tags の応答に source が入らないこと（ATG-22、T-12）。

    source は「この名刺へのこの付与」の属性で、タグそのものの属性ではない。
    一覧に出すと「このタグ自体が自動で作られた」という別の意味に読める。
    """
    _card_id, conversation_id = _create_conversation(auth_client)
    classify_task.classify_conversation(conversation_id, logged_in_user.id)

    body = auth_client.get("/tags").json()

    assert body, "タグが 1 つも無い"
    for tag in body:
        assert set(tag) == {"id", "name"}
