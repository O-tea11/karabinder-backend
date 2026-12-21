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

from sqlalchemy import Select, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.models.conversation import Conversation
from app.models.recording import Recording
from app.models.team import ROLE_ADMIN, ROLE_MEMBER, Team, TeamMember
from app.models.user import User
from app.schemas.team import ConversationSharingUpdate, ShareScope


class AlreadyInTeamError(Exception):
    """1 人 1 チーム（TEAM-02）に反する追加。"""


class TeamNotFoundError(Exception):
    """加えようとしたチームが、もう無い（同時に消された）。"""


class NotInTeamError(Exception):
    """チームに入っていないのに、チームへの共有を選んだ（TEAM-15）。"""


# 1 人 1 チーム（TEAM-02）を守る一意制約の名前（app/db/base.py の命名規則で決まる）
_ONE_TEAM_PER_USER = "uq_team_members_user_id"
# 所属からチームへの外部キー。チームが同時に消されたときに失敗する
_MEMBER_TEAM_FK = "fk_team_members_team_id_teams"


def _constraint_name(exc: IntegrityError) -> str | None:
    """IntegrityError がどの制約で起きたかを返す（psycopg の診断情報）。

    制約を見分ける理由:
        IntegrityError は一意制約・外部キー・CHECK のどれでも起きる。全部を
        「すでにチームに入っています」と答えると、チームが消された直後の追加まで
        誤った理由で断ることになる。
    """
    diag = getattr(exc.orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) else None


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
    except IntegrityError as exc:
        db.rollback()
        if _constraint_name(exc) == _ONE_TEAM_PER_USER:
            raise AlreadyInTeamError from None
        raise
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
    except IntegrityError as exc:
        db.rollback()
        constraint = _constraint_name(exc)
        if constraint == _MEMBER_TEAM_FK:
            # 確かめた直後に、チームが消された（delete_team がチームの行を先に押さえる）
            raise TeamNotFoundError from None
        if constraint != _ONE_TEAM_PER_USER:
            raise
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
    """メンバーを外す（抜ける）。その人の会話の共有をやめる（TEAM-09・TEAM-11）。

    所属を先に消してから共有範囲を戻す理由（T-22）:
        共有の変更（set_sharing）は、所属の行を FOR SHARE で押さえてから書く。
        所属の DELETE はその押さえが外れるまで待つので、待ったあとに戻せば、
        同時に書かれた team も確実に private に戻る。
        逆の順（先に会話を戻す）だと、会話の行と所属の行を互いに逆の順で押さえ、
        デッドロックになる。
    """
    db.delete(membership)
    db.flush()
    _reset_sharing(db, [membership.user_id])
    db.commit()


def _member_ids(db: Session, team_id: int) -> Sequence[int]:
    return db.scalars(select(TeamMember.user_id).where(TeamMember.team_id == team_id)).all()


def delete_team(db: Session, team: Team) -> None:
    """チームを消す。メンバー全員の会話の共有をやめる（TEAM-10・TEAM-11）。

    手順と理由（T-23）:
        1. チームの行を FOR UPDATE で押さえる。メンバーの追加は、所属の INSERT の
           外部キーの確認でチームの行を押さえようとして待つ。こうしないと、
           メンバーの一覧を読んだあとに加わった人が、共有範囲を戻す対象から漏れる
           （待たされた追加は、チームが消えたあとに TeamNotFoundError になる）。
        2. 誰がいたかを読み、所属を消してから共有範囲を戻す（remove_member と同じ順）。
    """
    db.execute(select(Team.id).where(Team.id == team.id).with_for_update())
    member_ids = _member_ids(db, team.id)
    db.execute(delete(TeamMember).where(TeamMember.team_id == team.id))
    _reset_sharing(db, member_ids)
    db.delete(team)
    db.commit()


# ================================================================ 共有範囲


def _team_id_for_sharing(db: Session, user_id: int) -> int | None:
    """共有を team にする前に、所属を FOR SHARE で押さえて読む（T-22）。

    押さえる理由:
        ただ読むだけだと、読んだ直後に本人が抜け（会話が private に戻され）、
        そのあとでこちらが team を書き込む順になりうる。所属が無いのに team の
        会話が残り、本人があとで別のチームに入ると自動で見えてしまう（TEAM-11）。
        押さえている間、所属の DELETE は待たされ、こちらの書き込みのあとで戻す。
    """
    stmt = (
        select(TeamMember.team_id).where(TeamMember.user_id == user_id).with_for_update(read=True)
    )
    return db.scalars(stmt).first()


def set_sharing(
    db: Session, conversation: Conversation, payload: ConversationSharingUpdate
) -> Conversation:
    """会話の共有範囲を変える（TEAM-15・TEAM-16）。

    team を選ぶなら、持ち主がチームに入っていなければ NotInTeamError。
    """
    wants_team = ShareScope.TEAM in (payload.share_scope, payload.recording_share_scope)
    if wants_team and _team_id_for_sharing(db, conversation.owner_id) is None:
        db.rollback()
        raise NotInTeamError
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
