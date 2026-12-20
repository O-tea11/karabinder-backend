"""人物（people）の DB 操作。仕様は docs/specs/people.md。"""

from collections.abc import Iterable

from sqlalchemy import delete, func, select
from sqlalchemy.exc import InvalidRequestError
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

    app/crud/card.py の create_card がこの関数を「関数の中で import して」呼ぶ理由:
        このファイルは card.py から読み取り用の式（_last_met_at_expression）を
        借りているため、card.py の先頭で person.py を import し返すと
        循環 import になる。呼ばれるのは実行時なので、関数の中で import すれば
        同じ処理を 2 か所に書かずに済む。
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
                selectinload(Card.conversations).options(
                    selectinload(Conversation.tags),
                    selectinload(Conversation.participants),
                    selectinload(Conversation.recordings),
                    selectinload(Conversation.recordings),
                ),
                selectinload(Card.notes),
                selectinload(Card.tag_links),
                with_expression(Card.last_met_at, _last_met_at_expression()),
            ),
        )
        .where(Person.id == person_id, Person.owner_id == owner_id)
    )
    return db.scalars(stmt).one_or_none()


class PersonMismatchError(Exception):
    """名刺の現在の所属が、クライアントが把握していた人物と違うことを表す。

    crud は HTTP を知らない層なので、409 を直接返さずにこの例外を送出する。
    409 に変換するのは routes の役目（EmailAlreadyRegisteredError と同じ）。
    """


class CardVanishedError(Exception):
    """所属を変えようとした名刺が、その間に別の端末で削除されたことを表す。

    route が 404 に変換する（PSN-30 の ①）。
    「スマホで消して、タブレットでまとめる」は普通に起きる順番なので、
    500 ではなく「名刺が見つかりません」を返す。
    """


class PersonVanishedError(Exception):
    """追加先の人物が、route が存在を確かめたあとに消えたことを表す。

    route が 404 に変換する（PSN-24 と同じ文面）。
    相手の最後の名刺が別の端末で消されると、その人物も消える（PSN-42）。
    """


def _lock_people(db: Session, person_ids: Iterable[int]) -> set[int]:
    """人物の行を FOR UPDATE でロックし、実在した ID を返す（PSN-36）。

    人物の行までロックする理由:
        名刺の行だけをロックしても、直列になるのは「同じ名刺を同時に動かす」
        場合だけ。「同じ人物を、別々の名刺から同時に触る」場合は直列にならず、
        片方が「残り 0 枚」と数えている最中に、もう片方が名刺を入れてくる。
        入ってきた名刺の UPDATE は外部キーの確かめで人物の行に FOR KEY SHARE を
        かけるので、人物を FOR UPDATE で押さえておけば、数える前に待たされる。

    FOR NO KEY UPDATE ではなく FOR UPDATE にする理由:
        名刺の UPDATE がかける FOR KEY SHARE と「ぶつかってほしい」ロックなので、
        ぶつからない FOR NO KEY UPDATE では意味がない（名刺の行のロックとは逆）。

    ID の昇順に 1 行ずつロックする理由:
        2 人を同時にロックする操作が交差したとき（A が P→Q、B が Q→P）、
        順番がばらばらだとお互いの相手を待ち合ってデッドロックになる。
        どの呼び出しも同じ順番で取れば、待つのは必ず片方だけになる。
        IN と ORDER BY を 1 本の SELECT に書くと、ロックを取る順番が
        実行計画しだいになるため、1 行ずつ分けて発行する。

    戻り値:
        ロックできた人物の ID。消えていた人物はここに入らない
        （呼び出し側が 404 に翻訳する）。
    """
    locked: set[int] = set()
    for person_id in sorted(set(person_ids)):
        found = db.scalar(select(Person.id).where(Person.id == person_id).with_for_update())
        if found is not None:
            locked.add(found)
    return locked


def delete_person_if_empty(db: Session, person_id: int) -> bool:
    """名刺が 1 枚も残っていない人物を削除する（PSN-06・PSN-35・PSN-42）。削除したら True。

    数える前に人物の行をロックする理由:
        _lock_people のとおり。ロックが無いと、同時に名刺が入ってきたときに
        「0 枚」と数えて人物を消してしまい、cards.person_id の
        ON DELETE CASCADE で入ってきた名刺が会話記録ごと消える。

    commit しない理由:
        所属の変更も名刺の削除も、「名刺を動かす／消す」と
        「空になった人物を消す」を 1 つのトランザクションで行う必要がある
        （PSN-36）。途中で確定すると、名刺 0 枚の人物が残る瞬間ができる。

    ORM の db.delete(person) ではなく DELETE 文にする理由:
        cards.person_id は ON DELETE CASCADE なので、人物を消すと
        名刺も道連れになりうる。ここに来る時点で名刺は 0 枚だが、
        数え間違いがあったときに ORM 経由だと person.cards を
        読み込んで消しにかかる。SQL なら消すのは people の 1 行だけで、
        もし名刺が残っていれば外部キーの向きどおりに DB が判断する。

    呼ぶ前に flush が必要:
        名刺の person_id の変更が DB に届いていないと、
        古い所属のまま数えてしまう。
    """
    if not _lock_people(db, [person_id]):
        # 別の端末が先に消していた。消す対象が無いだけなので何もしない
        return False
    remaining = db.scalar(select(func.count()).select_from(Card).where(Card.person_id == person_id))
    if remaining:
        return False
    db.execute(delete(Person).where(Person.id == person_id))
    return True


def move_card_to_person(
    db: Session, card: Card, *, expected_person_id: int, person_id: int | None
) -> Card:
    """名刺 1 枚の所属を変える（PSN-28〜PSN-37）。

    1 回の操作で動かすのは名刺 1 枚だけ（PSN-04）。
    呼ぶ前に、route が名刺の持ち主（OwnedCard）と追加先の人物の存在
    （get_person）を確かめている（PSN-30 の ① と ②）。

    ロックしてから読み直す理由（PSN-36）:
        照合してから更新するまでの間に、他の端末が同じ名刺の所属を
        変えるかもしれない。行を読むと同時にロックすると、
        もう一方は「こちらが commit するまで待つ → 変わった値を読む →
        照合に失敗して 409」になり、先に入った変更が上書きされない。

        refresh を使うのは、ロックと同時にセッションの持つ値も
        DB の値に合わせるため。別の SELECT で読むと、セッションが古い値を
        持ったままになり、代入しても UPDATE が出ない場合がある。

    FOR UPDATE ではなく FOR NO KEY UPDATE にしている理由:
        FOR UPDATE にすると、この名刺に会話記録・メモ・タグを足す処理と
        ぶつかる。行を足すとき、PostgreSQL は外部キーの確かめのために
        cards の行へ FOR KEY SHARE のロックをかけ、これが FOR UPDATE と
        ぶつかるため。FOR NO KEY UPDATE は「主キーは変えない」ことを
        宣言するロックで、FOR KEY SHARE とはぶつからない。
        所属の変更どうしはぶつかるので、照合には十分
        （docs/24-pain-point-clusters.md §4 と同じ判断）。

    何も変えずに返す 2 つの場合:
        今の所属と同じ人物を指定した（PSN-32）… まとめ直す意味がない。
        名刺 1 枚だけの人物を解除した（PSN-33）… 新しい人物を作ると、
            「解除」を押すたびに人物の ID が変わってしまう。
        どちらも commit して、取ったロックを放す。

    db.refresh(card) を最後に行う理由:
        last_met_at は問い合わせのときに計算する項目なので、
        取り直さないと応答で null になる（update_card と同じ。CARD-61）。
    """
    # 名刺の行をロックしつつ、DB の現在の所属に合わせる。
    # route が名刺を読んでからここに来るまでの間に、別の端末がその名刺を
    # 消していることがある。その場合 refresh は行を見つけられず例外になるので、
    # 500 にせず「名刺が無い」として route に 404 を返させる（PSN-30 の ①）
    try:
        db.refresh(card, with_for_update={"key_share": True})
    except InvalidRequestError as error:
        db.rollback()
        raise CardVanishedError from error

    current_person_id = card.person_id

    if current_person_id != expected_person_id:
        # 何も変えないので、ロックを放すために巻き戻す
        db.rollback()
        raise PersonMismatchError

    if person_id == current_person_id:
        db.commit()  # PSN-32
        return card

    # 人物の行も押さえる。移動元は「残りを数える」ために、移動先は
    # 「数えている間に消されない」ために要る（_lock_people）。
    # 新しく作る人物（person_id が None）は、まだ誰も触れないのでロック不要
    affected = {current_person_id} if person_id is None else {current_person_id, person_id}
    locked = _lock_people(db, affected)
    if person_id is not None and person_id not in locked:
        # route が存在を確かめたあとに、別の端末が追加先の人物を空にして消した。
        # このまま更新すると外部キー違反で 500 になるため、404 に翻訳させる
        db.rollback()
        raise PersonVanishedError

    if person_id is None:
        remaining = db.scalar(
            select(func.count()).select_from(Card).where(Card.person_id == current_person_id)
        )
        if remaining == 1:
            db.commit()  # PSN-33
            return card
        # 他にも名刺がある人物からの解除なので、この名刺だけの人物を作る（PSN-34）
        person_id = create_person(db, owner_id=card.owner_id).id

    card.person_id = person_id
    db.flush()
    delete_person_if_empty(db, current_person_id)  # PSN-35
    db.commit()
    db.refresh(card)
    return card
