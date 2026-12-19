"""お礼メールの文面の提案（Issue #34）のテスト。

仕様書 docs/specs/draft-message.md §5 の受け入れ条件に対応する。

本物の LLM を呼ばない理由（MSG-16）:
    #26・#29 と同じ。CPU では 1 回の生成に 1 分以上かかり、
    返る文章も毎回違うので「何が返るか」を確かめるテストにならない。

    確かめたいことを 2 つに分ける。
        (1) 渡す材料と、出力の解釈 … 関数だけで確かめられる
        (2) API の形とエラー（404・422・503・401）… 本物の DB で確かめる
"""

import pytest
from fastapi.testclient import TestClient

from app.core import draft_message as draft_core
from app.core.config import Settings
from app.core.draft_message import DraftPurpose, parse_draft
from tests.auth_helpers import LoggedInUser, log_in_new_user

MET_AT = "2026-12-15T22:30:00+09:00"
SUMMARY = "- 在庫管理の仕組みを探している\n- 来週までに見積もりを送る"

# モデルが指示どおりに返したときの出力
MODEL_OUTPUT = """件名: 先日はありがとうございました
本文:
山田太郎様

先日はお時間をいただきありがとうございました。
在庫管理の仕組みについてのお話、たいへん参考になりました。
来週までに見積もりをお送りいたします。

引き続きよろしくお願いいたします。"""


@pytest.fixture
def fake_chat(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Ollama への問い合わせを差し替える（MSG-16）。渡したプロンプトを記録する。

    差し替える先を app.core.draft_message.chat にしている理由:
        `from app.core.ollama import chat` で取り込んだ名前は、取り込んだ側に束縛される。
        app.core.ollama の側を差し替えても、こちらは古い参照を呼び続ける。
    """
    prompts: list[str] = []

    def fake(prompt: str, settings: Settings, **kwargs: object) -> str:
        prompts.append(prompt)
        return MODEL_OUTPUT

    monkeypatch.setattr(draft_core, "chat", fake)
    return prompts


@pytest.fixture
def other(client: TestClient) -> LoggedInUser:
    """他のユーザー（持ち主以外からは見えないことを確かめるために使う）。"""
    return log_in_new_user(client, "other-draft@example.com")


def _create_conversation(client: TestClient, *, summary: str | None = SUMMARY) -> int:
    """名刺と会話記録を作り、会話記録の ID を返す。"""
    card = client.post("/cards", json={"name": "山田太郎", "company": "株式会社テスト"})
    assert card.status_code == 201, card.text
    created = client.post(f"/cards/{card.json()['id']}/conversations", json={"met_at": MET_AT})
    assert created.status_code == 201, created.text
    conversation_id: int = created.json()["id"]
    if summary is not None:
        edited = client.patch(f"/conversations/{conversation_id}", json={"summary": summary})
        assert edited.status_code == 200, edited.text
    return conversation_id


# ================================================================ 出力の解釈（LLM 不要）


def test_parse_draft_reads_subject_and_body() -> None:
    """指示どおりの出力から、件名と本文を取り出せること（T-01）。"""
    draft = parse_draft(MODEL_OUTPUT, DraftPurpose.THANKS)

    assert draft.subject == "先日はありがとうございました"
    assert draft.body.startswith("山田太郎様")
    assert "見積もり" in draft.body
    # 「件名:」「本文:」の行そのものは本文に残さない
    assert "件名:" not in draft.body
    assert "本文:" not in draft.body


def test_parse_draft_falls_back_to_a_default_subject() -> None:
    """件名が取れない出力でも、既定の件名で返すこと（MSG-13、T-09）。

    空の件名を返すと、利用者が気づかずに件名なしで送ってしまう。
    """
    draft = parse_draft("山田様\n\n先日はありがとうございました。", DraftPurpose.MEETING)

    assert draft.subject == "打ち合わせのお願い"
    assert draft.body.startswith("山田様")


def test_parse_draft_strips_decorations() -> None:
    """囲み（``` や **）を落とすこと（MSG-14、T-10）。

    画面にそのまま出すと記号が見えてしまう。メールの本文として使うため文字だけにする。
    """
    output = "```\n件名: **ご挨拶**\n本文:\n**山田様**\n\nよろしくお願いいたします。\n```"

    draft = parse_draft(output, DraftPurpose.THANKS)

    assert draft.subject == "ご挨拶"
    assert "**" not in draft.body
    assert "```" not in draft.body


def test_parse_draft_fixes_the_salutation() -> None:
    """宛名を「会社名 氏名様」にそろえること（MSG-19、T-14）。

    なぜコードで直すか（実機で分かった）:
        プロンプトに「宛名は会社名 + 氏名 + 様」と書いても、
        7B のモデルは「山田様」とだけ書くことが多かった。
        完了条件（相手の氏名・会社名が文面に反映される）に関わるので、
        モデルの出来に任せない。
    """
    output = "件名: ご挨拶\n本文:\n山田様\n\n先日はありがとうございました。"

    draft = parse_draft(output, DraftPurpose.THANKS, name="山田太郎", company="株式会社テスト")

    assert draft.body.startswith("株式会社テスト 山田太郎様")
    # 元の宛名の行は置き換える（2 つ並べない）
    assert draft.body.count("様") == 1


def test_parse_draft_adds_a_salutation_when_missing() -> None:
    """宛名が無い出力には、宛名を足すこと（MSG-19）。"""
    output = "件名: ご挨拶\n本文:\n先日はありがとうございました。"

    draft = parse_draft(output, DraftPurpose.THANKS, name="山田太郎", company="株式会社テスト")

    assert draft.body.startswith("株式会社テスト 山田太郎様\n\n先日は")


def test_parse_draft_does_not_leave_two_salutations() -> None:
    """宛名が 2 つ並ばないこと（MSG-19、T-16）。

    なぜ要るか（セルフレビューで見つけた）:
        モデルが「拝啓 時下ますます…」を先頭に置くと、宛名はその下の行になる。
        先頭の 1 行だけを見て諦める実装だったため、宛名を足したうえに
        モデルの「山田様」が残り、宛名が 2 つ並ぶ文面になっていた。
    """
    output = (
        "件名: ご挨拶\n本文:\n"
        "拝啓 時下ますますご清栄のこととお慶び申し上げます。\n\n"
        "山田様\n\nよろしくお願いいたします。\n敬具"
    )

    draft = parse_draft(output, DraftPurpose.THANKS, name="山田太郎", company="株式会社テスト")

    assert draft.body.count("様") == 1, f"宛名が 2 つある: {draft.body!r}"
    assert draft.body.startswith("株式会社テスト 山田太郎様")


def test_parse_draft_removes_a_letter_opening_with_its_greeting() -> None:
    """頭語（拝啓）は、続く時候の挨拶ごと落とすこと（MSG-20、T-17）。

    語だけ消すと「時下ますますご清栄の…」という手紙そのままの一文が残る。
    """
    output = (
        "件名: ご挨拶\n本文:\n"
        "拝啓 時下ますますご清栄のこととお慶び申し上げます。\n\n"
        "山田様\n\n失礼いたします。"
    )

    draft = parse_draft(output, DraftPurpose.THANKS, name="山田太郎", company="株式会社テスト")

    assert "拝啓" not in draft.body
    assert "時下" not in draft.body


def test_parse_draft_uses_the_name_only_without_a_company() -> None:
    """会社名が分からない名刺では、氏名だけの宛名にすること（MSG-19）。"""
    output = "件名: ご挨拶\n本文:\n山田様\n\n先日はありがとうございました。"

    draft = parse_draft(output, DraftPurpose.THANKS, name="山田太郎", company=None)

    assert draft.body.startswith("山田太郎様")


def test_parse_draft_removes_letter_words() -> None:
    """手紙の書式の語（敬具など）を落とすこと（MSG-20、T-15）。

    プロンプトで「使わない」と指示しても守られなかったため、出力でも落とす。
    """
    output = "件名: ご挨拶\n本文:\n拝啓\n\n山田様\n\nよろしくお願いいたします。\n\n敬具"

    draft = parse_draft(output, DraftPurpose.THANKS, name="山田太郎", company="株式会社テスト")

    assert "敬具" not in draft.body
    assert "拝啓" not in draft.body
    assert draft.body.endswith("よろしくお願いいたします。")


def test_prompt_contains_the_card_and_the_summary(fake_chat: list[str]) -> None:
    """プロンプトに相手の氏名・会社名・会った日・要約が入ること（MSG-09、T-02）。"""
    from datetime import datetime

    draft_core.draft_message(
        name="山田太郎",
        company="株式会社テスト",
        met_at=datetime.fromisoformat(MET_AT),
        summary=SUMMARY,
        purpose=DraftPurpose.THANKS,
        settings=Settings(storage_secret_key="x" * 32),
    )

    [prompt] = fake_chat
    assert "山田太郎" in prompt
    assert "株式会社テスト" in prompt
    assert "在庫管理" in prompt
    # 会った日は日本時間の日付で入る（22:30 JST を UTC にすると前日になる）
    assert "2026年12月15日" in prompt


def test_prompt_changes_with_the_purpose() -> None:
    """目的によって結びの指示が変わること（MSG-12、T-03）。"""
    from datetime import datetime

    def prompt_for(purpose: DraftPurpose) -> str:
        return draft_core.build_prompt(
            name="山田太郎",
            company="株式会社テスト",
            met_at=datetime.fromisoformat(MET_AT),
            summary=SUMMARY,
            purpose=purpose,
        )

    thanks = prompt_for(DraftPurpose.THANKS)
    meeting = prompt_for(DraftPurpose.MEETING)
    material = prompt_for(DraftPurpose.MATERIAL)

    assert thanks != meeting != material
    assert "打ち合わせ" in meeting
    assert "資料" in material
    # お礼では次の約束を書かせない
    assert "次の約束は書かない" in thanks


def test_prompt_asks_for_a_mail_style_greeting() -> None:
    """宛名の形と、手紙の書式を使わない指示が入ること（MSG-19・MSG-20、T-13）。

    なぜ要るか（実機で分かった）:
        指示しないと宛名が「山田様」だけになり、完了条件の
        「相手の氏名・会社名が文面に反映される」を満たさなかった。
        また、メールなのに「敬具」（手紙の結語）が使われていた。
    """
    from datetime import datetime

    prompt = draft_core.build_prompt(
        name="山田太郎",
        company="株式会社テスト",
        met_at=datetime.fromisoformat(MET_AT),
        summary=SUMMARY,
        purpose=DraftPurpose.THANKS,
    )

    assert "会社名 + 氏名 + 様" in prompt
    assert "敬具" in prompt, "使わせない語を指示に挙げていない"
    assert "メールの文面にする" in prompt


def test_prompt_marks_an_unknown_company() -> None:
    """会社名が空のときは「不明」と明示すること（MSG-09）。

    項目ごと落とすと、モデルが会社名を作り話で埋めることがある。
    """
    from datetime import datetime

    prompt = draft_core.build_prompt(
        name="山田太郎",
        company=None,
        met_at=datetime.fromisoformat(MET_AT),
        summary=SUMMARY,
        purpose=DraftPurpose.THANKS,
    )

    assert "会社名: （不明）" in prompt


# ================================================================ API


def test_post_returns_a_draft(auth_client: TestClient, fake_chat: list[str]) -> None:
    """件名と本文が返ること（MSG-06、T-01）。"""
    conversation_id = _create_conversation(auth_client)

    response = auth_client.post(f"/conversations/{conversation_id}/draft-message", json={})

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"subject", "body"}
    assert body["subject"] == "先日はありがとうございました"
    assert "山田太郎様" in body["body"]
    assert len(fake_chat) == 1


def test_post_accepts_each_purpose(auth_client: TestClient, fake_chat: list[str]) -> None:
    """目的を指定できること（MSG-05）。"""
    conversation_id = _create_conversation(auth_client)

    for purpose in ("thanks", "meeting", "material"):
        response = auth_client.post(
            f"/conversations/{conversation_id}/draft-message", json={"purpose": purpose}
        )

        assert response.status_code == 200, response.text

    assert len(fake_chat) == 3


def test_post_rejects_an_unknown_purpose(auth_client: TestClient, fake_chat: list[str]) -> None:
    """候補外の目的は 422 を返すこと（MSG-05、T-04）。"""
    conversation_id = _create_conversation(auth_client)

    response = auth_client.post(
        f"/conversations/{conversation_id}/draft-message", json={"purpose": "invoice"}
    )

    assert response.status_code == 422, response.text
    assert fake_chat == [], "検証で弾くべきものがモデルまで届いている"


def test_post_returns_404_without_a_summary(auth_client: TestClient, fake_chat: list[str]) -> None:
    """要約がまだ無い会話記録は 404 を返すこと（MSG-07、T-05）。"""
    conversation_id = _create_conversation(auth_client, summary=None)

    response = auth_client.post(f"/conversations/{conversation_id}/draft-message", json={})

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "会話の要約がありません"}
    assert fake_chat == []


def test_post_hides_other_users_conversation(
    auth_client: TestClient, other: LoggedInUser, fake_chat: list[str]
) -> None:
    """他のユーザーの会話記録は 404 を返すこと（CONV-13、T-06）。"""
    conversation_id = _create_conversation(auth_client)

    response = auth_client.post(
        f"/conversations/{conversation_id}/draft-message",
        json={},
        headers=other.headers,
    )

    assert response.status_code == 404, response.text
    assert fake_chat == []


def test_post_requires_login(auth_client: TestClient, fake_chat: list[str]) -> None:
    """未ログインは 401 を返すこと（T-07）。"""
    conversation_id = _create_conversation(auth_client)

    response = auth_client.post(
        f"/conversations/{conversation_id}/draft-message",
        json={},
        headers={"Authorization": ""},
    )

    assert response.status_code == 401, response.text
    assert fake_chat == []


def test_post_returns_503_when_ollama_is_unreachable(
    auth_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ollama に接続できないときは 503 を返すこと（MSG-08、T-08）。

    ここだけは本物の HTTP を試す（何も待ち受けていないポートに向ける）。
    """
    conversation_id = _create_conversation(auth_client)
    broken = Settings(ollama_url="http://127.0.0.1:9", storage_secret_key="x" * 32)
    monkeypatch.setattr(draft_core, "get_settings", lambda: broken)

    response = auth_client.post(f"/conversations/{conversation_id}/draft-message", json={})

    assert response.status_code == 503, response.text
    assert response.json() == {"detail": "文面を作れませんでした（時間をおいて試してください）"}


def test_post_does_not_change_the_conversation(
    auth_client: TestClient, fake_chat: list[str]
) -> None:
    """文面を作っても保存しないこと（MSG-03、T-11）。

    下書きは利用者が直して使うものなので、アプリは持ち続けない。
    """
    conversation_id = _create_conversation(auth_client)
    before = auth_client.get(f"/conversations/{conversation_id}").json()

    auth_client.post(f"/conversations/{conversation_id}/draft-message", json={})

    after = auth_client.get(f"/conversations/{conversation_id}").json()
    assert after == before, "会話記録が書き換わっている"
