"""チームの操作が同時に起きたときのテスト。

docs/specs/team-sharing.md TEAM-11・TEAM-15、T-22・T-23 に対応する。

このファイルだけ db_session フィクスチャを使わない理由は
tests/test_card_person_concurrency.py と同じ。ロックが効いているかは、
本物の接続を 2 本開いて同時に触らないと分からない。

順番の作り方:
    片方の処理を、確認を読んだ直後で止め（monkeypatch で差し込んだ待ち）、
    その間にもう片方を走らせる。ロックが無ければ、もう片方はすぐに終わる。
    ロックがあれば、止めた側が終わるまで待たされる。

後片付け:
    ユーザーを消すと、会話と所属はカスケードで消える。チームはユーザーから
    カスケードしないので、ID で消す。テストが落ちても消えるよう try / finally に入れる。
"""

import contextlib
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete

from app.crud import team as crud_team
from app.db.engine import SessionLocal
from app.models.conversation import Conversation
from app.models.team import ROLE_ADMIN, ROLE_MEMBER, Team, TeamMember
from app.models.user import User
from app.schemas.team import ConversationSharingUpdate, ShareScope

# 他のテストのデータと混ざらないよう、明らかに使われないドメインにする
_EMAILS = (
    "zz-team-admin@example.invalid",
    "zz-team-member@example.invalid",
    "zz-team-newcomer@example.invalid",
)
# ロックが無ければ、後から走らせた側はこの時間のうちに終わる
_RACE_WINDOW_SECONDS = 1.0


@dataclass(frozen=True)
class _Rows:
    team_id: int
    admin_id: int
    member_id: int
    newcomer_id: int
    member_conversation_id: int


@pytest.fixture
def rows() -> Iterator[_Rows]:
    """管理者とメンバーのいるチーム、チームの外の 1 人、メンバーの会話 1 件を確定させる。"""
    with SessionLocal() as setup:
        setup.execute(delete(User).where(User.email.in_(_EMAILS)))
        admin, member, newcomer = (
            User(email=email, hashed_password="dummy-not-a-real-hash") for email in _EMAILS
        )
        team = Team(name="同時操作のテスト")
        setup.add_all([admin, member, newcomer, team])
        setup.flush()
        conversation = Conversation(owner_id=member.id, met_at=datetime(2026, 12, 15, tzinfo=UTC))
        setup.add_all(
            [
                TeamMember(team_id=team.id, user_id=admin.id, role=ROLE_ADMIN),
                TeamMember(team_id=team.id, user_id=member.id, role=ROLE_MEMBER),
                conversation,
            ]
        )
        setup.commit()
        created = _Rows(team.id, admin.id, member.id, newcomer.id, conversation.id)

    try:
        yield created
    finally:
        with SessionLocal() as cleanup:
            cleanup.execute(delete(User).where(User.email.in_(_EMAILS)))
            cleanup.execute(delete(Team).where(Team.id == created.team_id))
            cleanup.commit()


def _pause_after(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> tuple[threading.Event, threading.Event]:
    """crud_team の name の関数を、読み終えた直後で止まるようにする。"""
    real: Callable[..., object] = getattr(crud_team, name)
    read, go = threading.Event(), threading.Event()

    def paused(*args: object, **kwargs: object) -> object:
        result = real(*args, **kwargs)
        read.set()
        go.wait(timeout=10)
        return result

    monkeypatch.setattr(crud_team, name, paused)
    return read, go


def _run(target: Callable[[], None], errors: list[BaseException]) -> threading.Thread:
    def wrapped() -> None:
        try:
            target()
        except BaseException as exc:  # スレッドの中の失敗を、テストの本体へ持ち帰る
            errors.append(exc)

    thread = threading.Thread(target=wrapped)
    thread.start()
    return thread


def _race(
    first: Callable[[], None],
    second: Callable[[], None],
    read: threading.Event,
    go: threading.Event,
) -> Sequence[BaseException]:
    """first を確認の直後で止め、その間に second を走らせ、両方の終わりを待つ。"""
    errors: list[BaseException] = []
    first_thread = _run(first, errors)
    assert read.wait(timeout=10), "first が確認まで進まなかった"
    second_thread = _run(second, errors)
    second_thread.join(timeout=_RACE_WINDOW_SECONDS)
    go.set()
    first_thread.join(timeout=10)
    second_thread.join(timeout=10)
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    return errors


def test_sharing_racing_leave_does_not_stay_team(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """共有の変更が「チームに入っている」を読んだ直後に本人が抜けても、team が残らない（T-22）。

    残ると、本人があとで別のチームに入ったとき、その会話が自動で見えてしまう（TEAM-11）。
    """
    read, go = _pause_after(monkeypatch, "_team_id_for_sharing")

    def share() -> None:
        with SessionLocal() as db:
            conversation = db.get(Conversation, rows.member_conversation_id)
            assert conversation is not None
            payload = ConversationSharingUpdate(
                share_scope=ShareScope.TEAM, recording_share_scope=ShareScope.TEAM
            )
            # 抜けたあとに確認したなら、断られてよい
            with contextlib.suppress(crud_team.NotInTeamError):
                crud_team.set_sharing(db, conversation, payload)

    def leave() -> None:
        with SessionLocal() as db:
            membership = crud_team.get_membership(db, rows.member_id)
            assert membership is not None
            crud_team.remove_member(db, membership)

    errors = _race(share, leave, read, go)

    assert errors == []
    with SessionLocal() as db:
        conversation = db.get(Conversation, rows.member_conversation_id)
        assert conversation is not None
        assert (conversation.share_scope, conversation.recording_share_scope) == (
            "private",
            "private",
        )
        assert crud_team.get_membership(db, rows.member_id) is None


def test_member_added_during_team_deletion_is_refused(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """チームを消している途中の追加は、黙って消されずに「チームが無い」で断られる（T-23）。

    削除がメンバーの一覧を読んだあとに加わった人は、共有範囲を戻す対象から漏れる（TEAM-11）。
    """
    read, go = _pause_after(monkeypatch, "_member_ids")

    def delete_team() -> None:
        with SessionLocal() as db:
            team = crud_team.get_team(db, rows.team_id)
            assert team is not None
            crud_team.delete_team(db, team)

    def add_newcomer() -> None:
        with SessionLocal() as db:
            newcomer = db.get(User, rows.newcomer_id)
            assert newcomer is not None
            crud_team.add_member(db, team_id=rows.team_id, user=newcomer)

    errors = _race(delete_team, add_newcomer, read, go)

    assert [type(e) for e in errors] == [crud_team.TeamNotFoundError]
    with SessionLocal() as db:
        assert crud_team.get_team(db, rows.team_id) is None
        assert crud_team.get_membership(db, rows.newcomer_id) is None
