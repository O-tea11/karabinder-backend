"""チーム・所属・共有範囲・共有された会話に対する DB 操作（docs/specs/team-sharing.md）。

「だれが読めるか」をこのファイルに集める理由:
    共有された会話を読める条件（TEAM-17）は「持ち主が今、自分と同じチームにいて、
    share_scope が team」。この条件を route ごとに書くと、どこか 1 か所で書き忘れたとき
    に漏れる。shared_conversations_query の 1 か所だけに書き、一覧・1 件・録音のすべてが
    それを通る。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

from sqlalchemy import Select, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.models.conversation import Conversation
from app.models.recording import Recording
from app.models.team import ROLE_ADMIN, ROLE_MEMBER, Team, TeamMember
from app.models.user import User
from app.schemas.team import ConversationSharingUpdate, ShareScope


class AlreadyInTeamError(Exception):
    """1 人 1 チーム（TEAM-02）に反する追加。"""


# ================================================================ チームと所属


def get_membership(db: Session, user_id: int) -> TeamMember | None:
    """ユーザーの所属を返す。どのチームにも入っていなければ None。"""
    return db.scalars(select(TeamMember).where(TeamMember.user_id == user_id)).first()


def get_team(db: Session, team_id: int) -> Team | None:
    return db.get(Team, team_id)


def list_members(db: Session, team_id: int) -> Sequence[TeamMember]:
    """チームのメンバーを、管理者が先、あとは加わった順で返す（TeamRead）。

    加わった順に user_id を足す理由:
        created_at は DB の now()（トランザクションの開始時刻）で、同じ時刻になりうる。
        並び順を一意に決めるために、決着の値を足す（名刺の一覧の id と同じ）。
    """
    stmt = (
        select(TeamMember)
        .where(TeamMember.team_id == team_id)
        .order_by(
            (TeamMember.role != ROLE_ADMIN),
            TeamMember.created_at,
            TeamMember.user_id,
        )
    )
    return db.scalars(stmt).all()


def create_team(db: Session, *, name: str, admin_id: int) -> Team:
    """チームを作り、作った人を管理者として入れる（TEAM-01・TEAM-05）。

    事前に「もう入っているか」を確かめない理由（TEAM-02）:
        同時に 2 回送られると、どちらの確認も「まだ入っていない」を読む。
        team_members.user_id の一意制約に任せ、INSERT が失敗したら断る。
        チームと所属は同じトランザクションで書くので、失敗したら空のチームも残らない。
    """
    team = Team(name=name)
    db.add(team)
    try:
        db.flush()
        db.add(TeamMember(team_id=team.id, user_id=admin_id, role=ROLE_ADMIN))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AlreadyInTeamError from None
    db.refresh(team)
    return team


class AddResult(Enum):
    ADDED = "added"
    ALREADY_MEMBER = "already_member"


@dataclass(frozen=True)
class AddOutcome:
    result: AddResult
    membership: TeamMember


def add_member(db: Session, *, team_id: int, user: User) -> AddOutcome:
    """チームにメンバーを加える（TEAM-08）。別のチームの人なら AlreadyInTeamError。

    もう入っている人は、同じ所属をそのまま返す（2 回送っても 1 人のまま。TEAM-12）。
    別のチームかどうかも一意制約で判定する（create_team と同じ理由）。
    """
    current = get_membership(db, user.id)
    if current is not None:
        if current.team_id == team_id:
            return AddOutcome(AddResult.ALREADY_MEMBER, current)
        raise AlreadyInTeamError
    membership = TeamMember(team_id=team_id, user_id=user.id, role=ROLE_MEMBER)
    db.add(membership)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # 確かめた直後に、ほかのリクエストがこの人をどこかのチームに入れた
        current = get_membership(db, user.id)
        if current is not None and current.team_id == team_id:
            return AddOutcome(AddResult.ALREADY_MEMBER, current)
        raise AlreadyInTeamError from None
    db.refresh(membership)
    return AddOutcome(AddResult.ADDED, membership)


def _reset_sharing(db: Session, user_ids: Sequence[int]) -> None:
    """抜けた人の会話の共有範囲を、両方 private に戻す（TEAM-11）。commit はしない。

    戻す理由:
        共有範囲の team は「今いるチーム」を指す。戻さずに残すと、その人があとで
        別のチームに入ったとき、昔の会話が新しいチームに自動で見えるようになる。
        本人が選んでいない相手に見せることになるので、抜けた時点で取り消す。
    """
    if not user_ids:
        return
    db.execute(
        update(Conversation)
        .where(Conversation.owner_id.in_(user_ids))
        .values(
            share_scope=ShareScope.PRIVATE.value,
            recording_share_scope=ShareScope.PRIVATE.value,
        )
        # 同じセッションに読み込み済みの会話があれば、その値も書き換える
        .execution_options(synchronize_session="fetch")
    )


def remove_member(db: Session, membership: TeamMember) -> None:
    """メンバーを外す（抜ける）。その人の会話の共有をやめる（TEAM-09・TEAM-11）。"""
    _reset_sharing(db, [membership.user_id])
    db.delete(membership)
    db.commit()


def delete_team(db: Session, team: Team) -> None:
    """チームを消す。メンバー全員の会話の共有をやめる（TEAM-10・TEAM-11）。

    所属の行は ON DELETE CASCADE で DB が消すが、その前に誰がいたかを読んで
    共有範囲を戻す（消したあとでは、誰がメンバーだったか分からない）。
    """
    member_ids = db.scalars(select(TeamMember.user_id).where(TeamMember.team_id == team.id)).all()
    _reset_sharing(db, member_ids)
    db.delete(team)
    db.commit()


# ================================================================ 共有範囲


def set_sharing(
    db: Session, conversation: Conversation, payload: ConversationSharingUpdate
) -> Conversation:
    """会話の共有範囲を変える（TEAM-16）。チームに入っているかは route が確かめる。"""
    conversation.share_scope = payload.share_scope.value
    conversation.recording_share_scope = payload.recording_share_scope.value
    db.commit()
    db.refresh(conversation)
    return conversation


# ================================================================ 共有された会話


def _shared_conversations_query(viewer_team_id: int) -> Select[Conversation, str]:
    """viewer のチームに共有された会話と、その持ち主のメールアドレスを選ぶ（TEAM-17）。

    所属を JOIN で毎回確かめる理由:
        共有は「今、同じチームにいる人」に対するもの。所属を外されたり、
        持ち主がチームを抜けたりしたら、その時から読めなくなる（T-19）。
        共有を作った時点のチームを会話に書き写さないので、外したあとに
        消し忘れる行が生まれない。
    """
    return (
        select(Conversation, User.email)
        .join(TeamMember, TeamMember.user_id == Conversation.owner_id)
        .join(User, User.id == Conversation.owner_id)
        .where(
            TeamMember.team_id == viewer_team_id,
            Conversation.share_scope == ShareScope.TEAM.value,
        )
        .options(
            # 出力に入る関係を、会話の件数によらず 1 回ずつで読む（TEAM-25）
            selectinload(Conversation.tags),
            selectinload(Conversation.participants),
            selectinload(Conversation.recordings),
        )
    )


def list_shared_conversations(
    db: Session, *, viewer_team_id: int, limit: int, offset: int
) -> Sequence[tuple[Conversation, str]]:
    """チームに共有された会話を、会った日時の新しい順で返す（TEAM-18）。"""
    stmt = (
        _shared_conversations_query(viewer_team_id)
        .order_by(Conversation.met_at.desc(), Conversation.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return [(row[0], row[1]) for row in db.execute(stmt).all()]


def get_shared_conversation(
    db: Session, conversation_id: int, *, viewer_team_id: int
) -> tuple[Conversation, str] | None:
    """チームに共有された会話を 1 件返す。読めなければ None（TEAM-19）。"""
    stmt = _shared_conversations_query(viewer_team_id).where(Conversation.id == conversation_id)
    row = db.execute(stmt).first()
    return None if row is None else (row[0], row[1])


def get_shared_recording(
    db: Session, conversation: Conversation, recording_id: int
) -> Recording | None:
    """共有された会話の録音を 1 本返す。録音が共有されていなければ None（TEAM-23）。

    会話はすでに get_shared_conversation で「読める」と確かめたものを受け取る。
    録音の共有範囲と「その会話の録音か」は、ここで SQL の条件として確かめる。
    """
    if conversation.recording_share_scope != ShareScope.TEAM.value:
        return None
    stmt = select(Recording).where(
        Recording.id == recording_id, Recording.conversation_id == conversation.id
    )
    return db.scalars(stmt).one_or_none()
