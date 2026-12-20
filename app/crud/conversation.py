"""会話記録（conversations）に対する DB 操作。

持ち主（owner_id）を必須のキーワード引数にしている理由:
    会話記録は自分で owner_id を持つ（#67。docs/specs/conversation-participants.md
    PART-06）。参加者が 0 人になりうるため、名刺をたどって持ち主を決める形
    （CONV-03）では「誰のデータか」が分からなくなるため変更した。

    引数を省略できないようにしておくと、絞り込みを書き忘れた呼び出しは
    mypy と実行時の両方でエラーになり、他人の会話記録が漏れる経路を
    作れない（名刺と同じ方針。docs/specs/cards.md CARD-50）。

    取得してから持ち主を比べるのではなく、SQL の条件に入れる理由は
    docs/09-authorization.md §3。
"""

from collections.abc import Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.crud import participant as crud_participant
from app.crud.participant import CardVanishedError
from app.models.card import Card
from app.models.conversation import Conversation
from app.models.conversation_participant import ConversationParticipant
from app.models.pain_point import PainPoint
from app.schemas.conversation import (
    ConversationCreate,
    ConversationStandaloneCreate,
    ConversationUpdate,
)


def create_conversation(db: Session, payload: ConversationCreate, *, card: Card) -> Conversation:
    """会話記録を 1 件追加して、追加後のオブジェクトを返す。

    card_id を payload ではなく引数で受け取る理由:
        どの名刺に付けるかは URL（POST /cards/{card_id}/conversations）が
        決める。本文にも書けるようにすると、URL と本文で違う名刺を
        指せてしまう。

    持ち主の確認をここで行わない理由:
        この関数を呼ぶ前に、route 側が「その名刺がログイン中のユーザーの
        ものか」を確かめている（確かめずに呼べば他人の名刺に書けてしまうが、
        それは route の責務）。crud を 2 度 DB に問い合わせる形にすると、
        同じ確認を二重に行うことになる。
    """
    conversation = Conversation(**payload.model_dump(), owner_id=card.owner_id)
    db.add(conversation)
    # 参加者の INSERT には会話の id が要るので、flush で INSERT だけ先に実行する
    # （commit とは違い、トランザクションは開いたまま）
    db.flush()
    crud_participant.add_participant(db, conversation_id=conversation.id, card_id=card.id)
    db.commit()
    db.refresh(conversation)
    return conversation


def create_standalone_conversation(
    db: Session,
    payload: ConversationStandaloneCreate,
    *,
    owner_id: int,
) -> Conversation:
    """名刺にひもづけずに会話記録を作る（#69。REC-20）。

    create_conversation と分けている理由:
        あちらは名刺 1 枚を参加者にする近道（PART-38）で、持ち主も名刺から取る。
        こちらは参加者が 0 人でも作れるので、持ち主を引数で受け取る。

    参加名刺の確認を route に任せている理由:
        「他のユーザーの名刺が混ざっていたら 404」は HTTP の言葉への翻訳なので
        route の仕事（PART-24 と同じ）。ここに来る時点で確認は済んでいる。

    1 つのトランザクションで入れる理由:
        会話だけ作られて参加者が入らない状態を残さない。

    IntegrityError を CardVanishedError に翻訳する理由（セルフレビューで気づいた）:
        route が持ち主を確かめたあとに、別の端末がその名刺を削除していることがある。
        外部キー違反をそのまま上げると 500 になるので、404 に翻訳させる（REC-23）。
        巻き戻すので会話も作られない。#67 の set_participants と同じ扱い。
    """
    conversation = Conversation(
        met_at=payload.met_at,
        event_name=payload.event_name,
        note=payload.note,
        transcript=payload.transcript,
        summary=payload.summary,
        recording_count=payload.recording_count,
        owner_id=owner_id,
    )
    db.add(conversation)
    try:
        # 参加者の INSERT に会話の id が要るので、先に flush する
        db.flush()
        for card_id in sorted(set(payload.participant_card_ids)):
            crud_participant.add_participant(db, conversation_id=conversation.id, card_id=card_id)
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise CardVanishedError from error
    db.refresh(conversation)
    return conversation


def has_content_without_note(
    db: Session,
    conversation: Conversation,
    *,
    transcript: str | None,
    summary: str | None,
) -> bool:
    """メモ以外に中身があるかを返す（REC-08）。

    何を中身と見るか:
        参加者・録音・文字起こし・要約のどれか。どれも無ければ、
        メモを消すと「開いても何も無い会話」になる。

    transcript と summary を引数で受け取る理由（セルフレビューで気づいた）:
        同じ PATCH で「文字起こしを足しながらメモを消す」ことができる。
        保存されている値だけを見ると、書き込んだあとには中身が残るのに
        409 で拒んでしまう。呼ぶ側が「この更新を適用したあとの値」を渡す。

    録音の予定本数（recording_count）が 1 以上なら、まだ届いていなくても
    「これから録音が来る会話」なので中身があると見る。
    """
    if conversation.participants:
        return True
    if conversation.audio_key is not None or conversation.recording_count > 0:
        return True
    return bool(transcript) or bool(summary)


def list_conversations(db: Session, *, card_id: int) -> Sequence[Conversation]:
    """ある名刺の会話記録を、新しい順（met_at の降順）に取得する。

    ページ分けを付けていない理由:
        1 人の相手と会う回数は多くても数十回で、名刺の一覧
        （人数が増え続ける）とは性質が違う。
        必要になってから limit / offset を足す。

    order_by に id を足している理由:
        met_at が同じ記録が 2 件あったときの順番を確定させる。
        これが無いと並び順が DB の都合になり、実行ごとに変わりうる
        （Issue #7 で扱った話と同じ）。

    Card.conversations（モデルの relationship）を使わない理由:
        あちらは「名刺のオブジェクトを起点にたどる」ための定義で、
        使うには先に名刺を読み込む必要がある。
        ここでは card_id だけで直接引けるので、問い合わせが 1 回で済む。
    """
    stmt = (
        select(Conversation)
        # タグは会話ごとに返す（CTAG-15）。まとめて読まないと、
        # 会話の件数だけ問い合わせが増える（#35 の CSV で同じ形の問題があった）
        .options(
            selectinload(Conversation.tags),
            # 参加名刺は出力に入る（PART-34）。まとめて読まないと会話の件数だけ増える
            selectinload(Conversation.participants),
            # 録音も出力に入る（REC-38）。まとめて読まないと会話の件数だけ増える
            selectinload(Conversation.recordings),
        )
        .join(
            ConversationParticipant,
            ConversationParticipant.conversation_id == Conversation.id,
        )
        .where(ConversationParticipant.card_id == card_id)
        .order_by(Conversation.met_at.desc(), Conversation.id.desc())
    )
    return db.scalars(stmt).all()


def get_conversation(db: Session, conversation_id: int, *, owner_id: int) -> Conversation | None:
    """会話記録を 1 件取得する。自分のものでなければ None を返す。

    持ち主を SQL の条件に入れる理由:
        会話記録は owner_id を持つ（PART-06）ので、cards との JOIN は要らない。

            SELECT ... FROM conversations
            WHERE conversations.id = :id AND conversations.owner_id = :owner_id

        条件に入れることで、他人の記録はそもそも取得できない
        （参加者が 0 人の会話も、持ち主からは読める。PART-13）。

    db.get() を使わない理由:
        db.get() は主キーだけで引くので、持ち主の条件を付けられない。
        「取得してから持ち主を比べる」書き方になり、比較を書き忘れると
        他人の記録を返してしまう。

    None を返すだけで 404 を投げない理由:
        「見つからない」をどう扱うかは呼び出し側の判断。
        crud 層は HTTP を知らないままにしておく（名刺と同じ）。
    """
    stmt = (
        select(Conversation)
        .options(
            selectinload(Conversation.tags),
            # 参加名刺は出力に入る（PART-34）。まとめて読まないと会話の件数だけ増える
            selectinload(Conversation.participants),
            # 録音も出力に入る（REC-38）。まとめて読まないと会話の件数だけ増える
            selectinload(Conversation.recordings),
        )
        .where(Conversation.id == conversation_id, Conversation.owner_id == owner_id)
    )
    return db.scalars(stmt).first()


def update_conversation(
    db: Session, conversation: Conversation, payload: ConversationUpdate
) -> Conversation:
    """会話記録の一部を更新する。

    exclude_unset=True で「実際に送られた項目」だけを取り出す。
    これがないと、送らなかった項目まで None で上書きされる
    （詳細は docs/05-phase3-cards-crud.md 5.2）。
    """
    changes = payload.model_dump(exclude_unset=True)
    # 要約が変わるなら、前の要約のベクトルを消す（docs/specs/embeddings.md EMB-10）。
    #
    # 消す理由:
    #   残すと、検索で書き換える前の内容に当たる。NULL にしておけば、
    #   作り直しのジョブ（route が積む）が終わるまで検索に出ないだけで済む。
    # 同じ値を送ってきたときは消さない（EMB-11）。編集画面が全項目を送ってくる場合に、
    # 要約を変えていないのに毎回作り直すことになるため
    if "summary" in changes and changes["summary"] != conversation.summary:
        conversation.summary_embedding = None
    for field, value in changes.items():
        setattr(conversation, field, value)
    db.commit()
    db.refresh(conversation)
    return conversation


def set_conversation_audio_key(
    db: Session, conversation: Conversation, audio_key: str
) -> Conversation:
    """録音のキーを記録し、前の文字起こしと要約を消す（AUD-04、TRN-18、SUM-16）。

    専用の関数にしている理由:
        audio_key は利用者の入力（ConversationUpdate）では変えられない項目で、
        書き込めるのは音声を保存し終えたアップロードの API だけ。
        専用の関数にしておくと、「どこから audio_key が書き換わるか」を
        この関数の呼び出し元だけ見れば追える
        （名刺画像の set_card_image_key と同じ）。

    transcript と summary（と、そこから抜き出した課題）を消す理由（TRN-18、SUM-16、PAIN-20）:
        録音が差し替わると、前の文字起こしも、そこから作った要約も、
        その録音の内容ではなくなる。残しておくと、画面には古い録音の
        文字起こしと要約が出たままになる。

        文字起こしのジョブ側と対になっている:
            ジョブは transcript が空のときだけ保存する（TRN-17）。
            そうしないと、文字起こしを待っている数分の間に利用者が
            手で直した内容を、ジョブが黙って上書きしてしまう。
            「消すのはアップロード、書くのはジョブ」と役割を分けることで、
            手で直した内容が消えるのはアップロードした本人の操作のときだけになる。
    """
    conversation.audio_key = audio_key
    conversation.transcript = None
    conversation.summary = None
    # 要約のベクトルも前の要約から作ったものなので消す（EMB-09）
    conversation.summary_embedding = None
    # 課題も前の録音の要約から作ったものなので、一緒に消す（PAIN-20）。
    #
    # 先に flush する理由:
    #   会話記録の UPDATE を先に流すと、この行のロックを取れる。
    #   課題の抽出のジョブも保存の前に同じ行をロックする（app/workers/tasks/pain_points.py）ので、
    #   ジョブが書き込んでいる最中ならここで待ち、ジョブが書き終えてから下の DELETE が流れる。
    #   ロックを取ったあとのジョブは summary が空になったのを見て、保存せずに終わる。
    #
    # conversation.pain_points.clear() で消さない理由:
    #   リストから外して消すと、消えるのは「リクエストの最初に読み込んだ課題」だけになる。
    #   録音の保存（数秒）の間に、前の録音の抽出のジョブが新しい課題を書き込むことがあり、
    #   それが summary = NULL の横に残ってしまう。DB に「この会話の課題を全部」と頼めば、
    #   いつ書かれた行でも消せる
    db.flush()
    db.execute(delete(PainPoint).where(PainPoint.conversation_id == conversation.id))
    # 読み込み済みのリストは古いので捨てる（commit のあとの refresh で読み直される）
    db.expire(conversation, ["pain_points"])
    db.commit()
    db.refresh(conversation)
    return conversation


def mark_conversation_classified(db: Session, conversation: Conversation) -> Conversation:
    """タグと業界の推定を行ったことを記録する（ATG-15）。

    記録する理由:
        推定を会話記録ごとに 1 度だけにする（ATG-16）。
        これが無いと、ジョブが積み直されるたびに推定がやり直され、
        利用者が外した自動タグが復活する。

    日時を DB の時計で入れる理由:
        created_at などと同じ。アプリの時計がずれていても、
        DB の中では時刻の前後が揃う。
    """
    conversation.classified_at = func.now()
    db.commit()
    db.refresh(conversation)
    return conversation


def delete_conversation(db: Session, conversation: Conversation) -> None:
    """会話記録を削除する（物理削除）。

    名刺の削除（app/crud/card.py の delete_card）と同じ方針。
    会話記録だけを消しても、名刺や他の記録には影響しない。
    """
    db.delete(conversation)
    db.commit()


def list_conversations_missing_embeddings(db: Session) -> list[tuple[int, int]]:
    """ベクトルを作る必要がある会話記録を、全ユーザーぶん返す（EMB-20）。

    戻り値:
        (会話記録の ID, 名刺の持ち主の ID) の一覧。ID の順。
        持ち主はジョブを積むときの user_id にする（GET /jobs/{id} で本人が見られるように）。

    対象（どちらかに当てはまるもの）:
        - 要約が空白だけでなく、要約のベクトルが NULL（EMB-06 と同じ判定を SQL で行う）
        - ベクトルが NULL の課題がある

    全ユーザーを対象にする理由:
        既にある会話記録のためのコマンド（運用者が流す）から呼ぶもので、
        利用者のリクエストからは呼ばない。持ち主ごとの確認は要らない。
    """
    missing_pain_point = (
        select(PainPoint.id)
        .where(PainPoint.conversation_id == Conversation.id, PainPoint.embedding.is_(None))
        .exists()
    )
    missing_summary = (func.trim(Conversation.summary) != "") & Conversation.summary_embedding.is_(
        None
    )
    rows = db.execute(
        select(Conversation.id, Conversation.owner_id)
        .where(missing_summary | missing_pain_point)
        .order_by(Conversation.id)
    ).all()
    return [(conversation_id, owner_id) for conversation_id, owner_id in rows]
