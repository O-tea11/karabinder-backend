"""人物（people）の DB 操作。仕様は docs/specs/people.md。"""

from sqlalchemy.orm import Session

from app.models.person import Person


def create_person(db: Session, *, owner_id: int) -> Person:
    """名刺 1 枚だけが属する人物を 1 人作る（PSN-41）。

    commit しない理由:
        人物は必ず「名刺を登録するとき」か「名刺の所属を外すとき」に作られ、
        それ単体では意味を持たない（名刺 0 枚の人物は存在しない。PSN-06）。
        ここで commit すると、後続の名刺の INSERT が失敗したときに
        名刺 0 枚の人物だけが残ってしまう。呼び出し側のトランザクションに乗せ、
        確定も巻き戻しも呼び出し側に任せる。

    flush する理由:
        呼び出し側は、できた人物の id を名刺の person_id に入れる必要がある。
        flush で INSERT だけを先に実行し、DB が採番した id を受け取る
        （commit とは違い、トランザクションは開いたまま）。
    """
    person = Person(owner_id=owner_id)
    db.add(person)
    db.flush()
    return person
