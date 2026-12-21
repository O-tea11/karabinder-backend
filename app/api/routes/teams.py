"""チームのエンドポイント（docs/specs/team-sharing.md 第 3 章）。

/teams/me の形にしている理由:
    1 人が入れるチームは 1 つ（TEAM-02）なので、「自分のチーム」で一意に決まる。
    URL にチームの ID を入れると、「その ID のチームのメンバーか」を毎回確かめる
    必要があり、確かめ忘れた操作が他人のチームに届く。me なら、そもそも
    自分のチーム以外を指せない。
"""

from typing import Any

from fastapi import APIRouter, HTTPException, Response, status

from app.api.deps import CurrentUser
from app.crud import team as crud_team
from app.crud import user as crud_user
from app.db.session import DbSession
from app.models.team import ROLE_ADMIN, TeamMember
from app.schemas.team import TeamCreate, TeamMemberAdd, TeamMemberRead, TeamRead, TeamRole

router = APIRouter(tags=["teams"])

_NOT_IN_TEAM = "チームに入っていません"
_ADMIN_ONLY = "チームの管理者だけが行えます"

_MY_TEAM_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_403_FORBIDDEN: {"description": "管理者だけの操作を、メンバーが行った"},
    status.HTTP_404_NOT_FOUND: {"description": "チームに入っていない"},
}


def _membership_or_404(db: DbSession, user_id: int) -> TeamMember:
    membership = crud_team.get_membership(db, user_id)
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_IN_TEAM)
    return membership


def _require_admin(membership: TeamMember) -> None:
    """管理者だけの操作か確かめる（TEAM-07）。

    404 ではなく 403 にする理由:
        相手はもう同じチームのメンバーで、チームがあることも知っている。
        隠す情報が無いので、「できない」ことをそのまま伝える。
    """
    if membership.role != ROLE_ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ADMIN_ONLY)


def _team_read(db: DbSession, membership: TeamMember) -> TeamRead:
    team = crud_team.get_team(db, membership.team_id)
    assert team is not None  # 所属がある限りチームはある（ON DELETE CASCADE）
    return TeamRead(
        id=team.id,
        name=team.name,
        my_role=TeamRole(membership.role),
        members=[TeamMemberRead.model_validate(m) for m in crud_team.list_members(db, team.id)],
    )


@router.post(
    "/teams",
    status_code=status.HTTP_201_CREATED,
    responses={status.HTTP_409_CONFLICT: {"description": "すでにチームに入っている"}},
)
def create_team(payload: TeamCreate, user: CurrentUser, db: DbSession) -> TeamRead:
    """チームを作り、作った人を管理者にする（TEAM-05）。

    冪等キーを使わない理由（TEAM-12）:
        1 人 1 チームなので、送り直されても 2 つ目はできない（409）。
        応答を受け取れずに送り直して 409 になったら、GET /teams/me で作れたかを確かめられる。
    """
    try:
        crud_team.create_team(db, name=payload.name, admin_id=user.id)
    except crud_team.AlreadyInTeamError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="すでにチームに入っています"
        ) from None
    return _team_read(db, _membership_or_404(db, user.id))


@router.get(
    "/teams/me",
    responses={status.HTTP_404_NOT_FOUND: {"description": "チームに入っていない"}},
)
def get_my_team(user: CurrentUser, db: DbSession) -> TeamRead:
    """自分のチームとメンバーを返す（TEAM-06）。"""
    return _team_read(db, _membership_or_404(db, user.id))


@router.post(
    "/teams/me/members",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_200_OK: {"description": "もうこのチームのメンバーだった"},
        **_MY_TEAM_RESPONSES,
        status.HTTP_409_CONFLICT: {"description": "別のチームに入っている"},
    },
)
def add_member(
    payload: TeamMemberAdd, user: CurrentUser, db: DbSession, response: Response
) -> TeamMemberRead:
    """登録済みのユーザーを、メールアドレスで加える（TEAM-08）。

    登録されていないアドレスに 404 を返す理由:
        招待メールの仕組みを持たない（§1.2）ので、「その人はまだ登録していない」と
        管理者に伝えないと、先に進めない。登録済みかどうかは、もともとユーザー登録の
        409 で分かる（docs/06-auth.md §7.3 と同じトレードオフ）。
    """
    membership = _membership_or_404(db, user.id)
    _require_admin(membership)
    target = crud_user.get_user_by_email(db, payload.email)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="ユーザーが見つかりません"
        )
    try:
        outcome = crud_team.add_member(db, team_id=membership.team_id, user=target)
    except crud_team.AlreadyInTeamError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="このユーザーは別のチームに入っています"
        ) from None
    except crud_team.TeamNotFoundError:
        # 確かめた直後に、別の端末でチームが消された
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_IN_TEAM) from None
    if outcome.result is crud_team.AddResult.ALREADY_MEMBER:
        response.status_code = status.HTTP_200_OK
    return TeamMemberRead.model_validate(outcome.membership)


@router.delete(
    "/teams/me/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        **_MY_TEAM_RESPONSES,
        status.HTTP_409_CONFLICT: {"description": "管理者が自分を外そうとした"},
    },
)
def remove_member(user_id: int, user: CurrentUser, db: DbSession) -> None:
    """メンバーを外す。メンバーは自分だけを外せる（チームを抜ける）（TEAM-09・TEAM-11）。

    管理者が自分を外せない理由:
        管理者がいなくなると、だれもメンバーを加えたり、チームを消したりできなくなる。
        管理者の交代は作っていない（§1.2）ので、抜けたいときはチームを消してもらう。
    """
    membership = _membership_or_404(db, user.id)
    if user_id != user.id:
        _require_admin(membership)
    elif membership.role == ROLE_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="管理者はチームを抜けられません（チームを削除してください）",
        )
    target = crud_team.get_membership(db, user_id)
    if target is None or target.team_id != membership.team_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="メンバーが見つかりません"
        )
    crud_team.remove_member(db, target)


@router.delete(
    "/teams/me",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_MY_TEAM_RESPONSES,
)
def delete_team(user: CurrentUser, db: DbSession) -> None:
    """チームを消す（TEAM-10・TEAM-11）。メンバー全員の会話の共有をやめる。"""
    membership = _membership_or_404(db, user.id)
    _require_admin(membership)
    team = crud_team.get_team(db, membership.team_id)
    assert team is not None
    crud_team.delete_team(db, team)
