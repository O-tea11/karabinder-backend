"""人物（people）の DB 操作。仕様は docs/specs/people.md。"""

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload, with_expression

from app.crud.card import _last_met_at_expression
from app.models.card import Card
from app.models.conversation import Conversation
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

    app/crud/card.py の create_card がこの関数を呼ばない理由:
        card.py は他の crud を import しない基点にしてあり（このファイルも
        pain_point_cluster.py も、読み取り用の式を card.py から借りている）、
        逆向きの import を足すと循環 import になる。create_card は同じ 3 行を
        自分で書いている。
    """
    person = Person(owner_id=owner_id)
    db.add(person)
    db.flush()
    return person


def get_person(db: Session, person_id: int, *, owner_id: int) -> Person | None:
    """人物を 1 人取得する。名刺は読み込まない。

    owner_id を必須のキーワード引数で受け取る理由:
        持ち主の絞り込みを SQL に入れ、他のユーザーの人物を
        「取ってから Python で弾く」形にしない（CARD-50 と同じ方針）。
        引数の順番で取り違えないようキーワード専用にしている。

    get_person_detail と分けている理由:
        所属の変更（PATCH /cards/{card_id}/person）は「追加先の人物が
        自分のものとして在るか」だけを知りたい。名刺や会話記録まで
        読み込むと、使わない問い合わせが毎回 3 回増える。
    """
    stmt = select(Person).where(Person.id == person_id, Person.owner_id == owner_id)
    return db.scalars(stmt).one_or_none()


def get_person_detail(db: Session, person_id: int, *, owner_id: int) -> Person | None:
    """人物を 1 人、属する名刺とその会話記録・メモ・タグごと取得する（PSN-20）。

    selectinload を入れ子にする理由（N+1 問題。PSN-27）:
        何も指定しないと、person.cards に触れた時点で 1 回、
        各名刺の conversations に触れるたびにもう 1 回ずつ SELECT が飛ぶ。
        名刺 3 枚で 1 + 3（会話）+ 3（メモ）+ 3（タグ）= 10 回になる。
        入れ子で指定すると、階層ごとにまとめて 1 回で読む
        （名刺が 1 枚でも 10 枚でも本数は変わらない）。

    with_expression が要る理由:
        Card.last_met_at は列ではなく、問い合わせのときに計算して入れる項目
        （app/models/card.py）。付けずに取ると null になるため、
        名刺を返すどの取得関数にも付ける（CARD-61）。
    """
    stmt = (
        select(Person)
        .options(
            selectinload(Person.cards).options(
                # 会話のタグも一緒に読む（CTAG-15）。
                # 入れ子にしないと、会話の件数だけ問い合わせが増える
                selectinload(Card.conversations).selectinload(Conversation.tags),
                selectinload(Card.notes),
                selectinload(Card.tag_links),
                with_expression(Card.last_met_at, _last_met_at_expression()),
            ),
        )
        .where(Person.id == person_id, Person.owner_id == owner_id)
    )
    return db.scalars(stmt).one_or_none()
