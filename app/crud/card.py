"""名刺（cards）に対する DB 操作。

route からは関数として呼び、SQL は必ずこのファイルに置く。
ワーカー（OCR の完了処理など）は HTTP を通らないため route の関数を
呼べないが、ここの関数なら呼べる。

持ち主（owner_id）を必須のキーワード引数にしている理由（docs/specs/cards.md CARD-50）:
    名刺は登録したユーザーのものなので、取得・一覧では必ず持ち主で絞り込む。
    引数を省略できないようにしておくと、絞り込みを書き忘れた呼び出しは
    mypy と実行時の両方でエラーになり、他人の名刺が漏れる経路を作れない。
    取得してから持ち主を比べるのではなく、SQL の条件に入れる理由は docs/09-authorization.md §3。

各関数が db を第一引数で受け取る理由:
    セッションを関数の内部で作らないことで、呼び出し側がトランザクションの
    範囲を決められる。複数の操作を 1 つのトランザクションにまとめたい場合に、
    関数を書き換えずに済む。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, func, literal, or_, select, union_all, update
from sqlalchemy.orm import Session, selectinload, with_expression
from sqlalchemy.sql.selectable import ScalarSelect

from app.models.card import Card
from app.models.conversation import Conversation
from app.models.conversation_participant import ConversationParticipant
from app.models.pain_point import PainPoint
from app.models.tag import CardTag, ConversationTag, Tag
from app.schemas.card import CardCreate, CardUpdate


def create_card(db: Session, payload: CardCreate, *, owner_id: int) -> Card:
    """名刺を 1 件登録して、登録後のオブジェクトを返す。

    持ち主を payload ではなく引数で受け取る理由:
        持ち主はリクエストの本文ではなく、ログイン中のユーザーから決める（CARD-45）。
        CardCreate に owner_id を入れると、他人の ID を書いて送れてしまう
        （Mass Assignment。docs/09-authorization.md §5）。

    payload.model_dump() について:
        Pydantic のオブジェクトを dict に変換する（v1 の .dict() に相当）。
        CardCreate の項目名は Card の列名と一致させてあるため、
        そのまま Card(**data) に渡せる。
        一致させておくと、項目が増えてもこの関数を書き換えなくてよい。

    処理の流れ:
        db.add     … このセッションで「追加する予定」として登録する（まだ SQL は飛ばない）
        db.commit  … INSERT を実行してトランザクションを確定する
        db.refresh … DB が生成した値（id・created_at・updated_at）を読み直す

    db.refresh が必要な理由:
        created_at と updated_at は server_default=func.now() で
        「DB 側が値を入れる」列なので、INSERT する前の Python 側は値を知らない。
        refresh で DB から読み直すことで、レスポンスに正しい日時を載せられる。
        （id は INSERT 時の RETURNING で取得されるため refresh なしでも読める）

    commit をここで行う理由:
        「名刺を 1 件登録する」はそれ自体で完結した操作なので、
        この関数の中で確定させる。複数の操作をまとめたい場合は、
        commit しない関数を別に用意する方針にする。
    """
    # 名刺は必ずどれか 1 人に属するため、先に人物を 1 人作る（PSN-41）。
    # create_person は commit しないので、人物と名刺は 1 つのトランザクションで
    # 確定する。名刺の INSERT が失敗すれば人物も残らない。
    # import を関数の中で書いている理由は delete_card と同じ（循環 import を避ける）
    from app.crud.person import create_person

    person = create_person(db, owner_id=owner_id)
    card = Card(**payload.model_dump(), owner_id=owner_id, person_id=person.id)
    db.add(card)
    db.commit()
    db.refresh(card)
    return card


def _escape_like(term: str) -> str:
    """LIKE / ILIKE のワイルドカードを打ち消して、文字そのものとして扱わせる。

    なぜ必要か:
        ILIKE のパターンでは % が「任意の文字列」、_ が「任意の 1 文字」を
        表す。利用者が入力した文字列をそのまま埋め込むと、
        「%」で検索した人に全件が返り、「山_太郎」で検索した人に
        「山田太郎」が一致してしまう。

        利用者は「% という文字を含む会社名」を探しているのであって、
        パターンを書いているつもりはない。入力は文字として扱う。

    打ち消しには、ILIKE の escape= に渡す文字（ここではバックスラッシュ）を
    前に付ける。その文字そのものを最初に置き換えるのが要点で、
    順番を逆にすると、% を打ち消すために足したバックスラッシュまで
    後の処理で二重化してしまい、パターンが壊れる。
    """
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _last_met_at_expression(*conditions: ColumnElement[bool]) -> ScalarSelect[datetime]:
    """名刺ごとの「最後に会った日」を求める副問い合わせを組み立てる。

    conditions を渡すと、その条件に合う会話記録だけで求める
    （書き出しの会った期間の指定。docs/specs/exports.md EXP-24）。

    scalar_subquery について:
        「1 行 1 列だけを返す問い合わせ」を、列と同じように使える形にする。
        外側の Card.id を参照しているため、名刺ごとに評価される
        （相関副問い合わせ）。SQL ではこうなる。

            SELECT cards.*, (SELECT max(conversations.met_at)
                             FROM conversations
                             JOIN conversation_participants
                               ON conversation_participants.conversation_id = conversations.id
                             WHERE conversation_participants.card_id = cards.id) AS last_met_at
            FROM cards WHERE cards.owner_id = :owner_id

        会話記録が 1 件も無い名刺では NULL になる（CARD-60）。

        名刺が何件あっても、発行される SQL は 1 本のままになる。
        ただし「費用が一定」ではない。並べ替えの基準に使っているため、
        ページに載る分だけでなく、その人の名刺すべてについて評価される
        （実行計画は docs/10-phase4-conversations.md 4.1）。

    Python 側で計算しない理由:
        card.conversations を読んで max を取る書き方は、名刺の件数ぶん
        問い合わせが増える（N+1）。50 件の一覧で 51 回になる。集計は DB の仕事。

    関数にしている理由:
        値を入れる（with_expression）と並べ替えに使う（order_by）の
        両方で同じ式が必要になる。
    """
    return (
        select(func.max(Conversation.met_at))
        # #67 で会話と名刺は多対多になったので、参加関係を経由して絞る（PART-15）
        .join(
            ConversationParticipant,
            ConversationParticipant.conversation_id == Conversation.id,
        )
        .where(ConversationParticipant.card_id == Card.id, *conditions)
        # correlate(Card) を明示する理由:
        #   SQLAlchemy は「外側にもある表」を自動で副問い合わせの FROM から外す。
        #   #67 で conversation_participants を結合したことで、
        #   どれを外すかの判断に迷い「FROM が 1 つも残らない」と例外になった。
        #   外したいのは cards だけ（名刺ごとに評価する相関副問い合わせ）なので、
        #   それだけを指定して、会話と参加関係は FROM に残す
        .correlate(Card)
        .scalar_subquery()
    )


def list_cards(
    db: Session,
    *,
    owner_id: int,
    q: str | None = None,
    tag: str | None = None,
    industry: str | None = None,
    met_from: datetime | None = None,
    met_before: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> Sequence[Card]:
    """owner_id のユーザーの名刺を新しい順に取得する。q を渡すと氏名・よみ・会社名で絞り込む。

    tag を渡すと、その名前のタグが付いた名刺だけにする（docs/specs/tags.md TAG-24〜TAG-27）。
    名刺のタグに加えて、名刺が参加している会話のタグでも見つかる（docs/specs/card-filters.md
    FILT-10）。tag は正規化した後の名前を受け取る（app/schemas/tag.py の normalize_tag_name）。

    industry・met_from・met_before（docs/specs/card-filters.md）:
        industry は完全一致（FILT-04）。met_from 以上・met_before 未満の met_at を持つ
        会話記録に参加している名刺だけにする（FILT-06）。日本時間の日付からの変換は
        app/core/card_export.py の jst_day_range が行う（書き出しと同じ区切り。FILT-05）。
        条件はすべて AND でつなぐ（FILT-01）。

    検索（q）も持ち主の絞り込みの内側で行う:
        WHERE owner_id = ? AND (name ILIKE ? OR ...) の形になる。
        or_ の条件を owner_id と同じ where に並べると、SQLAlchemy は
        AND でつなぐので、検索語が他人の名刺に一致しても返らない（CARD-46）。

    検索の対象を 3 つに限っている理由:
        名刺を探すときの手がかりは「名前」か「どこの会社の人か」。
        全項目を対象にすると、たとえば「部長」で検索したときに
        役職が部長の人が全員返ってきて、絞り込みにならない。
        仕様書 docs/specs/cards.md の CARD-21 を参照。

    ILIKE を使う理由:
        LIKE の大文字小文字を区別しない版（PostgreSQL の機能）。
        "yamada" でも "YAMADA" でも一致する。
        英字の社名やメールアドレス風の表記で、入力の揺れを吸収できる。

        Python 側で lower() して比較する方法もあるが、
        それだと DB から全件を取り出してから絞ることになる。
        絞り込みは DB に任せる方が、転送量も処理も少ない。

    or_ を使う理由:
        3 つの項目の「どれかに一致」を表す。and_ にすると
        3 つすべてに含まれる名刺しか返らない。

        name_kana と company は NULL を許す列だが、
        NULL に対する ILIKE の結果は NULL（真ではない）になるため、
        その名刺は単に一致しないものとして扱われる。
        IS NULL の条件を足す必要はない。

    ILIKE の速さについて:
        前後に % が付くパターン（部分一致）では、既存の btree の
        インデックス（ix_cards_name など）は使えない。全行を見る。
        名刺が数千件のうちは問題にならないが、遅くなってきたら
        pg_trgm 拡張と GIN インデックスを足す（別 Issue で扱う）。

    SQLAlchemy 2.0 の書き方:
        select(Card) で SELECT 文を組み立て、db.scalars() で実行する。
        scalars() は「各行の 1 列目（= Card オブジェクト）」を取り出す。
        db.execute() だと行がタプルで返るため、Card だけが欲しい場合は
        scalars() の方が素直に書ける。

    order_by に id を足している理由:
        created_at は DB の now() で入るが、PostgreSQL の now() は
        「トランザクションの開始時刻」を返すため、同じトランザクションで
        登録した複数件はまったく同じ値になる。
        created_at だけで並べると、その中の順番は DB の都合で決まり、
        実行ごとに変わりうる。

        並び順が安定しないと、ページ分けで事故が起きる:
            1 ページ目に出た名刺が 2 ページ目にも出る（重複）
            どのページにも出てこない名刺ができる（取りこぼし）

        そこで「必ず一意に決まる値」である id を 2 番目の基準に足して、
        並び順を一意に確定させている（tie-breaker と呼ばれる）。

    LIMIT / OFFSET でページ分けする理由と限界:
        OFFSET は「先頭から n 件読み飛ばす」指定なので、ページが深くなると
        読み飛ばす分だけ遅くなる。件数が増えたら「前回の最後の id より小さい
        ものを取る」方式（カーソル方式）に変える余地がある。
        今回は社内向けで件数が限られるため、実装が単純な方を選んだ。

    引数の * について:
        * より後ろはキーワード専用引数になる。
        list_cards(db, 50, 0) と書けなくなるので、
        呼び出し側で limit と offset の順番を取り違えられない。
    """
    # with_expression で、モデルの last_met_at（query_expression）に
    # 副問い合わせの結果を入れる。これで Card.last_met_at がそのまま読めるので、
    # CardRead への詰め替えで特別な処理が要らない。
    last_met_at = _last_met_at_expression()
    stmt = (
        select(Card)
        # タグは一覧にも含める（TAG-22）。selectinload で、ページに載る名刺のタグを
        # まとめて 1 回で読む（TAG-23）。名刺ごとに card.tags を読むと N+1 になる
        .options(with_expression(Card.last_met_at, last_met_at), selectinload(Card.tag_links))
        .where(Card.owner_id == owner_id)
    )

    # 会った期間の条件（FILT-05・FILT-06）。期間での絞り込みと、会話のタグを期間の中の
    # 会話だけで見る（FILT-11）の両方で使う
    period: list[ColumnElement[bool]] = []
    if met_from is not None:
        period.append(Conversation.met_at >= met_from)
    if met_before is not None:
        period.append(Conversation.met_at < met_before)

    # タグでの絞り込み（TAG-24）。
    #   cards.id IN (そのタグが付いた名刺の id) の形にする。
    #   JOIN で絞ると名刺の行が JOIN の結果として作り直され、並び順やページ分けと
    #   組み合わせたときに考えることが増える。IN なら名刺の行はそのままで、条件が 1 つ増えるだけ。
    #
    #   タグの持ち主を条件に入れる理由（TAG-26）:
    #     名刺の持ち主で絞っているので結果は同じだが、「他のユーザーのタグを名前で探す」
    #     SQL にしないことで、読み手が持ち主の漏れを疑わなくて済む
    if tag:
        tagged_card_ids = (
            select(CardTag.card_id)
            .join(Tag, Tag.id == CardTag.tag_id)
            .where(Tag.owner_id == owner_id, Tag.name == tag)
        )
        # 会話のタグでも見つける（FILT-10）。期間を指定したときは期間の中の会話だけを見る
        # （FILT-11）: 「11 月の会話で在庫の話をした」相手を、12 月 × 在庫管理 で出さないため。
        #
        # 名刺のタグに期間を掛けない理由:
        #   名刺のタグは「その人について」の印で、いつの会話の話かを持っていない。
        #   期間の条件そのもの（期間の中に会話があること）は下で別に掛かる
        conversation_tagged_card_ids = (
            select(ConversationParticipant.card_id)
            .join(
                ConversationTag,
                ConversationTag.conversation_id == ConversationParticipant.conversation_id,
            )
            .join(Tag, Tag.id == ConversationTag.tag_id)
            .join(Conversation, Conversation.id == ConversationParticipant.conversation_id)
            .where(
                Conversation.owner_id == owner_id,
                Tag.owner_id == owner_id,
                Tag.name == tag,
                *period,
            )
        )
        stmt = stmt.where(
            or_(Card.id.in_(tagged_card_ids), Card.id.in_(conversation_tagged_card_ids))
        )

    # 業界（FILT-04）。空白の除去と「空なら絞り込まない」は route で済ませてある
    if industry:
        stmt = stmt.where(Card.industry == industry)

    # 会った期間（FILT-06・FILT-07）。期間の中の会話に参加している名刺だけにする。
    #   会話記録が無い名刺は、この IN に入らないので返らない（登録日では代えない）。
    #
    #   last_met_at（並び順と応答）に期間を掛けない理由（FILT-09）:
    #     書き出し（EXP-24）と違い、一覧の last_met_at は画面に「最後に会った日」として出る。
    #     絞り込みを変えるたびに同じ人の「最後に会った日」が変わると、読み手が混乱する
    if period:
        met_card_ids = (
            select(ConversationParticipant.card_id)
            .join(Conversation, Conversation.id == ConversationParticipant.conversation_id)
            .where(Conversation.owner_id == owner_id, *period)
        )
        stmt = stmt.where(Card.id.in_(met_card_ids))

    # q が None（指定なし）でも、空文字や空白だけでも絞り込まない。
    # 検索欄を空にした状態は「全件を見たい」であって、
    # 「空文字を含む名刺を探している」ではない
    if q is not None and q.strip():
        pattern = f"%{_escape_like(q.strip())}%"
        stmt = stmt.where(
            or_(
                Card.name.ilike(pattern, escape="\\"),
                Card.name_kana.ilike(pattern, escape="\\"),
                Card.company.ilike(pattern, escape="\\"),
            )
        )

    # 並び順（CARD-17）:
    #   1. last_met_at の降順 … 最近会った人を上に出す
    #   2. nullslast()        … 会話記録が無い名刺を後ろにまとめる
    #   3. created_at の降順  … 同じ日に会った名刺、および会話記録が無い
    #                            名刺の中での順番
    #   4. id の降順          … それでも同値になる場合の決着（#7 と同じ）
    #
    # nullslast() が必要な理由:
    #   PostgreSQL は降順のとき NULL を先に置く（NULLS FIRST が既定）。
    #   指定しないと、会話記録が 1 件も無い名刺が一覧の先頭に並んでしまう。
    stmt = stmt.order_by(*_card_list_order(last_met_at)).limit(limit).offset(offset)

    return db.scalars(stmt).all()


def _card_list_order(last_met_at: ScalarSelect[datetime]) -> tuple[Any, ...]:
    """一覧の並び順（CARD-17）。書き出し（list_cards_for_export）でも同じ順にする（EXP-15）。

    2 か所に同じ order_by を書くと、片方だけ直して一覧と CSV の並びが
    食い違うことがあるので、1 か所にまとめる。各項目の意味は list_cards のコメントを参照。
    """
    return (
        last_met_at.desc().nullslast(),
        Card.created_at.desc(),
        Card.id.desc(),
    )


def _latest_summary_expression(*conditions: ColumnElement[bool]) -> ScalarSelect[str | None]:
    """名刺ごとの「最新の会話記録の要約」を求める副問い合わせ（EXP-13）。

    conditions は _last_met_at_expression と同じで、期間の中の会話記録だけから選ぶ（EXP-24）。

    最大値のような集計ではなく「最新の 1 件の値」なので、max ではなく
    ORDER BY ... LIMIT 1 で取る。

            (SELECT conversations.summary FROM conversations
             JOIN conversation_participants
               ON conversation_participants.conversation_id = conversations.id
             WHERE conversation_participants.card_id = cards.id
             ORDER BY met_at DESC, id DESC LIMIT 1)

    並べ方を Card.conversations の order_by（met_at の降順、同じなら id の降順）と
    揃えている理由:
        名刺の詳細で一番上に見える会話記録の要約と、CSV の要約が一致するようにするため。

    最新の会話記録の summary が NULL なら、古い会話記録の要約では埋めずに NULL を返す。
    WHERE summary IS NOT NULL を足すと「最新の会話の要約」の欄に古い会話の内容が入り、
    読む人が取り違える（docs/16-csv-export.md §6.1）。
    """
    return (
        select(Conversation.summary)
        .join(
            ConversationParticipant,
            ConversationParticipant.conversation_id == Conversation.id,
        )
        .where(ConversationParticipant.card_id == Card.id, *conditions)
        .order_by(Conversation.met_at.desc(), Conversation.id.desc())
        .limit(1)
        # correlate(Card) が要る理由は _last_met_at_expression と同じ
        .correlate(Card)
        .scalar_subquery()
    )


def list_cards_for_export(
    db: Session,
    *,
    owner_id: int,
    met_from: datetime | None = None,
    met_before: datetime | None = None,
) -> Sequence[tuple[Card, str | None]]:
    """CSV の書き出し用に、owner_id のユーザーの名刺と最新の要約を取得する。

    戻り値は (名刺, 最新の会話記録の要約) の組の並び。名刺の last_met_at も入っている。

    会った期間（docs/specs/exports.md §2.1）:
        met_from 以上・met_before 未満の met_at を持つ会話記録だけを見る。
        どちらかを渡すと、その期間に会話記録がある名刺だけを返し（EXP-23）、
        最後に会った日時と要約も期間の中の会話記録から求める（EXP-24）。
        両方 None なら、会話記録の無い名刺も含めてすべて返す（EXP-22）。

        日付ではなく日時の半開区間（以上・未満）で受け取る理由:
            「12/31 まで」を 12/31 23:59:59 以下と書くと、ミリ秒の端数がこぼれる。
            翌日 0:00 未満にすれば取りこぼしが無い。日本時間の日付から日時への
            変換は app/core/card_export.py の jst_day_range が行う。

        期間の中に会話記録があるかの判定に、副問い合わせ（EXISTS など）を足さない理由:
            期間で絞った last_met_at は、期間の中に会話記録が無ければ NULL になる。
            その NULL で弾けば、同じ副問い合わせを 2 回書かずに済む。

    1 本の SELECT で取る理由（EXP-19）:
        名刺ごとに card.conversations を読むと、枚数ぶん問い合わせが増える（N+1）。
        書き出しはページ分けをしないので、500 枚なら 501 回になる。
        最後に会った日時と最新の要約を、どちらも相関副問い合わせで DB に計算させる。

    selectinload(Card.conversations) を使わない理由（EXP-20）:
        会話記録を丸ごと読むことになり、数万文字になりうる transcript まで転送される。
        欲しいのは要約 1 つだけなので、副問い合わせで summary の列だけを取る。

    limit / offset を取らない理由（EXP-06）:
        書き出しは「全部ほしい」操作なので、その人の名刺をすべて返す。
    """
    conditions: list[ColumnElement[bool]] = []
    if met_from is not None:
        conditions.append(Conversation.met_at >= met_from)
    if met_before is not None:
        conditions.append(Conversation.met_at < met_before)

    last_met_at = _last_met_at_expression(*conditions)
    stmt = (
        select(Card, _latest_summary_expression(*conditions))
        # タグの列（docs/specs/tags.md TAG-29）。selectinload なら名刺の枚数によらず
        # タグの SELECT は 1 本増えるだけ（TAG-31）
        # CSV は card.tags（タグの名前）を読むので、こちらは tags 側をまとめて読む。
        # API の読み取り（list_cards・get_card_detail）は source も返すため tag_links 側を読む
        .options(with_expression(Card.last_met_at, last_met_at), selectinload(Card.tags))
        .where(Card.owner_id == owner_id)
        .order_by(*_card_list_order(last_met_at))
    )
    if conditions:
        stmt = stmt.where(last_met_at.is_not(None))
    return db.execute(stmt).all()


def get_card(db: Session, card_id: int, *, owner_id: int) -> Card | None:
    """owner_id のユーザーの名刺を 1 件取得する。見つからない場合は None を返す。

    他人の名刺も None になる:
        WHERE id = ? AND owner_id = ? で取得するので、「その id の名刺が無い」と
        「他人の名刺」は、どちらも 0 件という同じ結果になる。route はこれを
        同じ 404 にする（存在自体を知らせない。CARD-47、docs/09-authorization.md §4）。

    db.get() を使わなくなった理由:
        db.get() は主キーだけで取得するメソッドで、持ち主の条件を足せない。
        取得してから card.owner_id を比べる書き方もできるが、比べるのを
        忘れると漏れるので、select と where で取得の時点で絞り込む。
        one_or_none() は「0 件なら None、1 件ならその名刺」を返す
        （主キーで絞るので 2 件以上にはならない）。

    404 をここで投げない理由:
        「見つからない」をどう扱うかは呼び出し側の判断。
        HTTP なら 404 だが、ワーカーから呼ぶ場合は「スキップして次へ」が
        正しいこともある。crud 層は HTTP を知らないままにしておく。
    """
    stmt = (
        select(Card)
        .options(with_expression(Card.last_met_at, _last_met_at_expression()))
        .where(Card.id == card_id, Card.owner_id == owner_id)
    )
    return db.scalars(stmt).one_or_none()


def get_card_detail(db: Session, card_id: int, *, owner_id: int) -> Card | None:
    """名刺を 1 件取得する。会話記録とメモも一緒に読み込む。

    selectinload を使う理由（N+1 問題）:
        何も指定しないと、card.conversations に触れた瞬間に
        SQLAlchemy が別の SELECT を発行する（遅延読み込み）。
        名刺 1 件なら問い合わせは 2 回で済むが、一覧で 50 件の名刺について
        会話記録を読むと「1 回（名刺の一覧）+ 50 回（各名刺の会話記録）」= 51 回になる。
        これを N+1 問題と呼ぶ。

        selectinload は、必要な名刺を取ったあとで
        「その名刺に属する会話記録」をまとめて 1 回で取る。

            SELECT * FROM cards WHERE id = :id AND owner_id = :owner_id
            SELECT * FROM conversations WHERE card_id IN (:id)

        会話記録が 1 件でも 100 件でも、問い合わせは 2 回のままになる。

    joinedload（JOIN で 1 回にまとめる方式）を選ばなかった理由:
        1 対多で JOIN すると、名刺の列が会話記録の件数ぶん繰り返されて返る
        （名刺 1 件 × 会話記録 100 件 = 100 行、名刺の内容が 100 回）。
        会話記録の件数が増えるほど無駄が増えるため、
        「件数が読めない 1 対多」では selectinload が向く。
        1 対 1 や多対 1（名刺 → 持ち主など）では joinedload が向く。

    get_card と分けている理由:
        編集・削除は会話記録もメモも使わないので、読み込む必要がない。
        常に読み込む作りにすると、使わない問い合わせが毎回 1 回増える。
    """
    stmt = (
        select(Card)
        .options(
            # 会話のタグも一緒に読む（CTAG-15）。
            # 入れ子にしないと、会話の件数だけ問い合わせが増える
            selectinload(Card.conversations).options(
                selectinload(Conversation.tags),
                selectinload(Conversation.participants),
                selectinload(Conversation.recordings),
            ),
            selectinload(Card.notes),
            selectinload(Card.tag_links),
            with_expression(Card.last_met_at, _last_met_at_expression()),
        )
        .where(Card.id == card_id, Card.owner_id == owner_id)
    )
    return db.scalars(stmt).first()


def update_card(db: Session, card: Card, payload: CardUpdate) -> Card:
    """名刺の一部を更新する。

    exclude_unset=True が要点:
        model_dump() は既定で全項目を返すため、送られなかった項目も
        None として含まれてしまう。それをそのまま代入すると、
        「一部の項目だけ直したいのに、送らなかった項目まで空になる」
        ことになる。

            model_dump()                   → 10 項目すべて（未指定は None）
            model_dump(exclude_unset=True)  → 実際に送られた項目だけ

        Pydantic は「値が渡されたかどうか」を覚えているので、
        既定値の None と「null を明示的に送った」を区別できる。

    setattr を使う理由:
        項目名は実行時に決まる（どれが送られたかはリクエスト次第）ため、
        card.company = ... のようには書けない。
        setattr(card, "company", 値) で「名前を文字列で指定した代入」を行う。
        項目を追加してもこの関数を書き換えなくてよい。

    db.add が不要な理由:
        card は get_card() で取得した「このセッションが管理しているオブジェクト」。
        属性を書き換えると SQLAlchemy が変更を検知し、commit 時に
        UPDATE 文を自動で発行する（変更追跡と呼ばれる仕組み）。
        新規作成の add とは違い、改めて登録する必要はない。

    何も送られなかった場合:
        更新する項目がないため、SQLAlchemy は UPDATE 文を発行しない。
        結果として updated_at も変わらない（無意味な更新を避けられる）。

    updated_at について:
        models 側で onupdate=func.now() を指定しているため、
        UPDATE 文に updated_at = now() が自動で含まれる。
        route や crud で現在時刻を代入する必要はない。
    """
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(card, field, value)
    db.commit()
    db.refresh(card)
    return card


def set_card_industry_if_empty(db: Session, card: Card, industry: str) -> bool:
    """名刺の業界が空のときだけ、推定した業界を入れる（ATG-07）。入れたら True。

    空のときだけにする理由:
        industry は PATCH /cards/{card_id} で人が直せる項目。
        推定が無条件に上書きすると、手で直した値が静かに消える
        （#26 のセルフレビューで見つけた、要約の上書きと同じ形）。

    専用の関数にしている理由:
        「推定が industry を書く経路」をここ 1 つに絞り、
        route からの更新（update_card）と混ざらないようにする。
    """
    # 推定中に手動で保存された業界も守る。タグと推定済み日時が揃うまで commit しない。
    changed = db.scalar(
        update(Card)
        .where(Card.id == card.id, or_(Card.industry.is_(None), Card.industry == ""))
        .values(industry=industry)
        .returning(Card.id)
    )
    return changed is not None


def delete_card(db: Session, card: Card) -> None:
    """名刺を削除する（物理削除）。

    物理削除にしている理由:
        設計ドキュメント（docs/02-project-structure.md §9）のとおり、
        行を実際に消す。deleted_at を立てる論理削除は、共有機能を
        入れるときに再検討する。

        論理削除にすると、すべての取得処理に
        「WHERE deleted_at IS NULL」を書く必要があり、書き忘れた
        1 か所から消したはずの名刺が見えてしまう。
        今の規模では、消えていることが確実な物理削除の方が安全。

    db.delete について:
        「このオブジェクトを削除する予定」としてセッションに登録する。
        実際の DELETE 文は commit のときに発行される（add と同じ考え方）。

    戻り値を None にしている理由:
        削除後のオブジェクトを返しても、DB にはもう存在しない。
        使い道のない値を返さないことで、呼び出し側が
        「消したものを参照してしまう」ことを防ぐ。

    空になった人物も消す理由（PSN-42）:
        名刺 0 枚の人物は存在しないことにしている（PSN-06）。
        最後の 1 枚を消したあとに人物が残ると、開いても何も無い人物が
        履歴の一覧に並び続ける。

    途中で commit しない理由:
        名刺の削除と人物の削除は 1 つのトランザクションで行う（PSN-36）。
        間で確定すると、名刺 0 枚の人物が残る瞬間ができ、
        そこで処理が落ちるとその状態のままになる。

    import を関数の中で書いている理由:
        app/crud/person.py はこのファイルから読み取り用の式
        （_last_met_at_expression）を借りているため、ファイルの先頭で
        import し返すと循環 import になる。呼ばれるのは実行時なので、
        そのときには person.py の読み込みが終わっている。
        「名刺 0 枚の人物は消す」という判断を 2 か所に書かないために、
        所属の変更（move_card_to_person）と同じ関数を使う。
    """
    from app.crud.person import delete_person_if_empty

    person_id = card.person_id
    db.delete(card)
    # 人物に残っている名刺を数える前に、この削除を DB に届ける
    db.flush()
    delete_person_if_empty(db, person_id)
    db.commit()


def set_card_image_key(db: Session, card: Card, image_key: str) -> Card:
    """名刺に画像のストレージ上のキーを記録する（docs/specs/card-image.md §4.3）。

    update_card と分けている理由:
        image_key は利用者の入力（CardUpdate）では変えられない項目で、
        書き込めるのは画像を保存し終えたアップロードの API だけ（IMG-04）。
        専用の関数にしておくと、「どこから image_key が書き換わるか」を
        この関数の呼び出し元だけ見れば追える。

    キーは名刺ごとに同じ値（cards/{id}/image）なので、撮り直しでは同じ値を書くことになる。
    その場合 SQLAlchemy は「変更なし」とみなして UPDATE を発行せず、updated_at も変わらない。
    画像の中身はストレージで置き換わっている。
    """
    card.image_key = image_key
    db.commit()
    db.refresh(card)
    return card


def start_card_ocr(db: Session, card: Card, job_id: str) -> Card:
    """OCR のジョブを積む前に、名刺を「待機中」にして、ジョブ ID を記録する（OCR-05）。

    ジョブを積む「前」に記録する理由:
        積んだ直後に worker がジョブを実行することがある。そのときに名刺の
        ocr_job_id がまだ古いままだと、ジョブは「自分は最新ではない」と判断して
        何もせずに終わってしまう。先に記録しておけば、この食い違いが起きない。

    前の下書きを消す理由:
        撮り直した名刺に、前の画像の下書きを見せないため。
    """
    card.ocr_status = "queued"
    card.ocr_job_id = job_id
    card.ocr_draft = None
    db.commit()
    db.refresh(card)
    return card


def update_card_ocr(
    db: Session,
    card_id: int,
    job_id: str,
    *,
    status: str,
    draft: dict[str, Any] | None = None,
) -> bool:
    """名刺の OCR の状態と下書きを、ジョブ ID が最新のときだけ更新する（OCR-07、08）。

    更新できたら True、ジョブ ID が最新でなかった（撮り直された・名刺が消えた）ら False。

    UPDATE ... WHERE ocr_job_id = :job_id の 1 文で行う理由:
        「名刺を読み込んで、ジョブ ID を比べて、書き込む」と 3 段に分けると、
        比べてから書き込むまでの間に撮り直しが起きたとき、古い結果で上書きしてしまう。
        条件付きの UPDATE なら、比べることと書き込むことを DB が 1 度に（不可分に）行う。
        一致する行が無ければ 0 行の更新になるだけで、何も書き換わらない。
        rowcount は「条件に一致して更新された行の数」（docs/15-card-ocr.md §7）。

    route ではなく worker から呼ぶ関数なので、持ち主での絞り込みはしない。
    ジョブを積んだ時点で、API が持ち主を確かめている。
    """
    stmt = (
        update(Card)
        .where(Card.id == card_id, Card.ocr_job_id == job_id)
        .values(ocr_status=status, ocr_draft=draft)
    )
    result = db.execute(stmt)
    db.commit()
    # update() の結果は CursorResult なので rowcount を持つ（mypy には Result として見える）
    updated: int = result.rowcount  # type: ignore[attr-defined]
    return updated > 0


@dataclass(frozen=True)
class CardSearchHit:
    """意味検索で見つかった名刺と、いちばん近かったもの（docs/specs/search.md SRCH-08）。"""

    card: Card
    similarity: float
    kind: str
    text: str
    conversation_id: int


def search_cards_by_meaning(
    db: Session,
    query_vector: list[float],
    *,
    owner_id: int,
    min_similarity: float,
    limit: int,
) -> list[CardSearchHit]:
    """検索語のベクトルに近い要約・課題を持つ名刺を、近い順に返す（docs/specs/search.md）。

    SQL の形:
        1. 候補: 持ち主の名刺に付いた要約と課題のベクトルを、1 つの表に並べる（UNION ALL）。
           どちらも (名刺の ID, 近さ, 種類, 文, 会話記録の ID) の形にそろえる。
        2. 名刺ごとに、近い順に番号を振り（row_number）、1 番だけを残す（SRCH-08）。
        3. しきい値で絞り、近い順に limit 件（SRCH-09・SRCH-10）。
        4. 残った名刺を、一覧と同じ読み方（最後に会った日時・タグ）でまとめて読む。

    近さを 1 - (a <=> b) にする理由（SRCH-07）:
        <=> は pgvector のコサイン「距離」（0 で同じ向き、2 で逆向き）。
        1 から引くとコサイン類似度になり、「大きいほど近い」で読める。

    近似の索引（HNSW）を使わない理由（SRCH-12、docs/23-semantic-search.md §4）:
        持ち主で絞った後に比べる件数は、1 人あたり多くても数千。全部比べても速い。
        HNSW は「全体から近いものを n 件」を先に探してから WHERE で絞るので、
        他のユーザーの行で枠が埋まると、自分の名刺が結果から漏れることがある。

    問い合わせの回数（T-10）:
        検索の 1 回と、名刺・タグの読み込み（selectinload の 1 回）で、名刺の枚数によらず決まる。
    """
    summary_candidates = (
        select(
            # 参加者ごとに 1 行にする（PART-15）。複数人の会話は、参加している
            # どの名刺の検索結果にも出る
            ConversationParticipant.card_id.label("card_id"),
            (1 - Conversation.summary_embedding.cosine_distance(query_vector)).label("similarity"),
            literal("summary").label("kind"),
            Conversation.summary.label("text"),
            Conversation.id.label("conversation_id"),
        )
        .join(
            ConversationParticipant,
            ConversationParticipant.conversation_id == Conversation.id,
        )
        .join(Card, Card.id == ConversationParticipant.card_id)
        .where(Card.owner_id == owner_id, Conversation.summary_embedding.is_not(None))
    )
    pain_point_candidates = (
        select(
            ConversationParticipant.card_id,
            1 - PainPoint.embedding.cosine_distance(query_vector),
            literal("pain_point"),
            PainPoint.text,
            Conversation.id,
        )
        .join(Conversation, Conversation.id == PainPoint.conversation_id)
        .join(
            ConversationParticipant,
            ConversationParticipant.conversation_id == Conversation.id,
        )
        .join(Card, Card.id == ConversationParticipant.card_id)
        .where(Card.owner_id == owner_id, PainPoint.embedding.is_not(None))
    )
    candidates = union_all(summary_candidates, pain_point_candidates).subquery()

    # 名刺ごとの順位。同じ近さなら課題を先に（"pain_point" < "summary"）、
    # それでも同じなら会話記録の ID の小さい方（SRCH-08）。順位を決め切っておかないと、
    # 同じ検索でも実行のたびに「いちばん近かったもの」が入れ替わりうる
    ranked = select(
        candidates,
        func.row_number()
        .over(
            partition_by=candidates.c.card_id,
            order_by=(
                candidates.c.similarity.desc(),
                candidates.c.kind,
                candidates.c.conversation_id,
            ),
        )
        .label("rank"),
    ).subquery()
    best = db.execute(
        select(
            ranked.c.card_id,
            ranked.c.similarity,
            ranked.c.kind,
            ranked.c.text,
            ranked.c.conversation_id,
        )
        .where(ranked.c.rank == 1, ranked.c.similarity >= min_similarity)
        .order_by(ranked.c.similarity.desc(), ranked.c.card_id)
        .limit(limit)
    ).all()
    if not best:
        return []

    # 名刺は一覧（list_cards）と同じ読み方にする。CardRead の last_met_at・tags を埋めるため
    cards = {
        card.id: card
        for card in db.scalars(
            select(Card)
            .options(
                with_expression(Card.last_met_at, _last_met_at_expression()),
                selectinload(Card.tag_links),
            )
            .where(Card.id.in_([row.card_id for row in best]))
        )
    }
    return [
        CardSearchHit(
            card=cards[row.card_id],
            similarity=float(row.similarity),
            kind=row.kind,
            text=row.text,
            conversation_id=row.conversation_id,
        )
        for row in best
    ]
