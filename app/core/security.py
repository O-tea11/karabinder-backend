"""パスワードのハッシュ化と、アクセストークン（JWT）の発行・検証。

仕様は docs/specs/auth.md §6、仕組みと選定理由は docs/06-auth.md §3〜§4。

このファイルは FastAPI に依存させない:
    HTTP の 401 を返す処理は app/api/deps.py に置き、ここでは「正しいか・正しくないか」
    だけを判断する。そうしておくと、HTTP を通らない処理（Phase 5 の worker など）からも
    同じ関数を使える。
"""

import re
import secrets
from datetime import UTC, datetime, timedelta
from functools import cache

import jwt
from pwdlib import PasswordHash

from app.core.config import Settings, get_settings

# パスワードの長さの条件（仕様書 §4.2）。
# 上限を設けるのは、極端に長い入力でハッシュの計算に時間をかけさせる攻撃（DoS）を防ぐため
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128

# 署名の方式はコードで固定し、設定やトークンのヘッダーからは変えられないようにする。
# トークンの alg を信じて検証すると、alg: none（署名なし）のトークンを
# 受け入れてしまう脆弱性になる（docs/06-auth.md §4.4）
JWT_ALGORITHM = "HS256"

# sub（ユーザー ID）として受け入れる形。正の整数を表す半角数字だけ。
# str.isdecimal() は全角数字（"４２"）も True にするため、正規表現で厳密に確かめる
_USER_ID_PATTERN = re.compile(r"[1-9][0-9]*")

# Argon2id でハッシュ化する道具。recommended() は pwdlib が推奨する設定で、
# 中身は argon2-cffi の既定値（時間コスト 3、メモリ 64 MiB、並列度 4）。
# 選定理由は docs/06-auth.md §3.3〜§3.4
_password_hash = PasswordHash.recommended()


class InvalidAccessTokenError(Exception):
    """アクセストークンが検証に失敗したことを表す。

    失敗の理由（期限切れ・署名の誤りなど）を呼び出し側で区別させないため、
    すべてこの 1 つの例外にまとめる（AUTH-13）。
    """


def hash_password(password: str) -> str:
    """パスワードを Argon2id でハッシュ化し、PHC 文字列形式で返す。

    戻り値の例: $argon2id$v=19$m=65536,t=3,p=4$<ソルト>$<ハッシュ>
    ソルトは呼ぶたびにランダムに作られるので、同じパスワードでも毎回違う値になる。
    """
    return _password_hash.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    """パスワードが、保存されているハッシュと一致するかを返す。

    文字列の == で比べず、必ずライブラリの照合関数を使う（AUTH-15）。
    ハッシュに書かれた方式とソルトを読み取って同じ計算をし直す必要があるうえ、
    ライブラリは比較にかかる時間が内容によって変わらないように作られている。
    """
    return _password_hash.verify(password, hashed_password)


@cache
def dummy_password_hash() -> str:
    """存在しないユーザーでのログインのときに、照合に使うハッシュ（仕様書 §6.3）。

    なぜ必要か:
        ユーザーが存在しないときに照合を省くと、応答がとても速くなる。
        その時間の差から「このメールアドレスは登録されていない」と分かってしまう
        （タイミング攻撃。docs/06-auth.md §7.2）。
        存在しない場合もこのハッシュと照合して、かかる時間をそろえる。

    @cache を付けて最初の 1 回だけ作る。モジュールの読み込み時に作らないのは、
    ハッシュ化に数十ミリ秒かかり、このファイルを import するだけで遅くなるため。
    """
    return hash_password(secrets.token_urlsafe(32))


def create_access_token(user_id: int, *, settings: Settings | None = None) -> str:
    """ユーザー ID を入れたアクセストークン（JWT）を発行する。

    クレームは sub・iat・exp の 3 つだけ（仕様書 §6.2）。
    ペイロードは誰でも読めるので、メールアドレスなどの個人情報は入れない（AUTH-16）。

    settings を引数で受け取れるようにしている理由:
        テストで有効期限や鍵を変えた Settings を渡せるようにするため。
        省略すると、アプリ全体の設定（get_settings()）を使う。
    """
    settings = settings or get_settings()
    issued_at = datetime.now(UTC)
    expires_at = issued_at + timedelta(minutes=settings.access_token_expire_minutes)
    payload = {
        # JWT の規格（RFC 7519）で sub は文字列と決まっているため、str にする
        "sub": str(user_id),
        # PyJWT は datetime を UNIX 秒（整数）に変換して入れる
        "iat": issued_at,
        "exp": expires_at,
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str, *, settings: Settings | None = None) -> int:
    """アクセストークンを検証し、中のユーザー ID を返す。

    次のどれかに当てはまれば InvalidAccessTokenError を送出する（仕様書 §6.2）。
        - 署名が正しくない、または HS256 以外の方式で署名されている
        - exp・iat・sub のどれかが無い
        - 期限が切れている
        - sub が正の整数を表す文字列でない

    ユーザーが DB に存在するかは確かめない（DB を使う app/api/deps.py の役目）。
    """
    settings = settings or get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            # 受け入れる方式を HS256 だけに限定する。トークンのヘッダーの alg は信じない
            algorithms=[JWT_ALGORITHM],
            # これらのクレームが無いトークンは不正として扱う
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.InvalidTokenError as exc:
        # PyJWT の例外（期限切れ・署名の誤り・形式の誤りなど）はすべて InvalidTokenError の子。
        # 理由を区別せず、1 つの例外にまとめる
        raise InvalidAccessTokenError from exc

    subject = payload["sub"]
    if not isinstance(subject, str) or not _USER_ID_PATTERN.fullmatch(subject):
        raise InvalidAccessTokenError
    return int(subject)
