"""ユーザーの DB 操作と、メールアドレスとパスワードによる本人確認。

仕様は docs/specs/auth.md §3・§5.1・§5.2。
"""

from psycopg.errors import UniqueViolation
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import security
from app.models.user import User
from app.schemas.user import normalize_email

# users.email の一意インデックスの名前（app/db/base.py の命名規則で決まる）
_EMAIL_UNIQUE_INDEX = "ix_users_email"


class EmailAlreadyRegisteredError(Exception):
    """登録しようとしたメールアドレスが、既に使われていることを表す。

    crud は HTTP を知らない層なので、409 を直接返さずにこの例外を送出する。
    409 に変換するのは routes の役目。
    """


def get_user(db: Session, user_id: int) -> User | None:
    """ID でユーザーを 1 件取得する。見つからなければ None。"""
    return db.get(User, user_id)


def get_user_by_email(db: Session, email: str) -> User | None:
    """メールアドレスでユーザーを 1 件取得する。

    email は呼び出し側で正規化済みであること（保存されている値は小文字のため）。
    """
    return db.scalar(select(User).where(User.email == email))


def create_user(db: Session, *, email: str, password: str) -> User:
    """ユーザーを作成して commit し、作成したユーザーを返す。

    同じメールアドレスが既にあれば EmailAlreadyRegisteredError を送出する。

    なぜ事前に SELECT で確かめないのか:
        「SELECT で無いことを確かめてから INSERT」では、同時に 2 件の登録が来たときに
        両方とも通ってしまう（競合状態。docs/05-auth.md §8）。
        一意インデックスに任せ、INSERT が失敗したことで重複を知る方が確実で、
        問い合わせも 1 回で済む（AUTH-03、AUTH-09）。
    """
    user = User(email=normalize_email(email), hashed_password=security.hash_password(password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        # 失敗したトランザクションは、rollback するまで次の問い合わせができない
        db.rollback()
        if _is_email_conflict(exc):
            raise EmailAlreadyRegisteredError from exc
        raise
    # id と created_at は DB が決める値なので、DB から読み直して埋める
    db.refresh(user)
    return user


def _is_email_conflict(exc: IntegrityError) -> bool:
    """IntegrityError が「メールアドレスの一意インデックス違反」によるものかを返す。

    IntegrityError は NOT NULL 違反など他の原因でも起きる。
    それらまで 409 にすると本当のバグが隠れるので、原因を確かめてから変換する。
    """
    original = exc.orig
    return (
        isinstance(original, UniqueViolation)
        and original.diag.constraint_name == _EMAIL_UNIQUE_INDEX
    )


def authenticate_user(db: Session, *, email: str, password: str) -> User | None:
    """メールアドレスとパスワードで本人確認し、正しければユーザーを返す。

    失敗した理由（ユーザーがいない・パスワードが違う）は区別せず、どちらも None を返す
    （AUTH-10。理由を区別すると、どのアドレスが登録済みかを調べられてしまう）。

    security.verify_password と呼ぶ理由:
        `from app.core.security import verify_password` と書くと、この関数は
        import した時点の関数を持ち続ける。モジュール経由で呼べば、
        テストで照合が呼ばれたかを記録する差し替え（monkeypatch）が効く。
    """
    # 長すぎるパスワードは、重いハッシュ計算をする前に断る（AUTH-07）。
    # 登録時に 128 文字を超えるパスワードは作れないので、これで正しい利用者が困ることはない
    if len(password) > security.PASSWORD_MAX_LENGTH:
        return None

    user = get_user_by_email(db, normalize_email(email))
    if user is None:
        # ユーザーがいなくても照合をして、応答にかかる時間をそろえる（AUTH-11）
        security.verify_password(password, security.dummy_password_hash())
        return None
    if not security.verify_password(password, user.hashed_password):
        return None
    return user
