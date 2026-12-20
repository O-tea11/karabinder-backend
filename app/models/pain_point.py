"""会話記録から抜き出した課題（pain_points テーブル）のモデル定義（#27）。

仕様は docs/specs/pain-points.md §3、理由は docs/20-pain-points.md。

このテーブルが表すもの:
    会話の相手が抱えている課題・困りごとを、短い 1 文ずつにしたもの
    （例: 「在庫管理が手作業」）。会話記録 1 件に対して 0〜5 件（PAIN-05）。

会話記録の列（配列や JSON）ではなく、別のテーブルにしている理由:
    次の Issue（#30）で、課題ごとに埋め込みベクトルを持たせ、
    #32 で「似た課題の人」をまとめる。1 件 1 行にしておけば、
    この表にベクトルの列を 1 つ足すだけで済み、
    「課題で探す」問い合わせも行を相手に書ける。

書くのは抽出のジョブ（app/workers/tasks/pain_points.py）だけ:
    API からは読むだけで、追加・編集はしない（仕様 §1.2）。
"""

from datetime import datetime
from typing import TYPE_CHECKING

from pgvector.sqlalchemy import Vector
from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.embeddings import EMBEDDING_DIMENSIONS
from app.core.pain_points import MAX_PAIN_POINT_CHARS
from app.db.base import Base

if TYPE_CHECKING:
    # 型の注釈にだけ使う。実行時に import すると、
    # conversation.py もこのファイルを参照しているため循環 import になる
    from app.models.conversation import Conversation


class PainPoint(Base):
    """会話の相手が抱えている課題 1 件。"""

    __tablename__ = "pain_points"

    # (conversation_id, position) を一意にする理由（PAIN-06）:
    #   「この会話の 2 番目の課題」が 2 つあると、並び順が決まらない。
    #   抽出のジョブは課題を全部入れ替えるので、入れ替えの途中で
    #   古い行と新しい行が混ざっていないかも、この制約が見張ってくれる
    __table_args__ = (UniqueConstraint("conversation_id", "position"),)

    id: Mapped[int] = mapped_column(primary_key=True)

    # どの会話記録の課題か。
    #
    # ondelete="CASCADE": 会話記録を消すと課題も DB が消す（会話記録とメモの関係と同じ）。
    # index=True: 「この会話の課題を全部出す」が主な使い方なので、毎回この列で絞り込む。
    #   一意制約の索引の先頭もこの列だが、何に頼っているかを読み手に分かるよう明示する
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
    )

    # 会話の中での並び順（0 から）。
    #
    # 並び順の列を持つ理由:
    #   id の順でも挿入の順にはなるが、id は「並び順」を表すための値ではない。
    #   モデルが出した順（話の中での重みの順になりやすい）を、意味のある値として残す
    position: Mapped[int]

    # 課題の文。抽出のときに MAX_PAIN_POINT_CHARS（100 文字）で切ってから入れる（PAIN-11）。
    #
    # Text ではなく String(100) にしている理由:
    #   会話記録の summary などと違い、「短い 1 文」であることが仕様で決まっている。
    #   上限を DB にも書いておくと、整える処理を通さずに書き込んだときに気づける
    text: Mapped[str] = mapped_column(String(MAX_PAIN_POINT_CHARS))
    # text のベクトル（docs/specs/embeddings.md EMB-07）。NULL は「まだ作っていない」の印。
    #
    # 課題の行に持たせる理由:
    #   課題は抜き出し直すたびに行ごと入れ替わる（PAIN-15）。同じ行に置けば、
    #   古い課題のベクトルが一緒に消え、新しい行は NULL から始まる。
    #
    # deferred=True と型の注釈の理由は Conversation.summary_embedding と同じ
    # （課題は会話記録と一緒に読み込む（PAIN-22）ので、ここを読むと名刺の詳細が重くなる）
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIMENSIONS), deferred=True
    )

    # どのグループに入っているか（docs/specs/clusters.md CLU-02・CLU-04）。
    # NULL はどこにも入っていない。
    #
    # ondelete="SET NULL": グループを作り直すとき、ジョブは前のグループの行を消す。
    #   消したグループに入っていた課題は、DB が NULL に戻す（課題そのものは消さない）。
    # index=True: 「このグループの課題を全部出す」（#33）で、毎回この列で絞り込むため
    cluster_id: Mapped[int | None] = mapped_column(
        ForeignKey("pain_point_clusters.id", ondelete="SET NULL"), index=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    conversation: Mapped["Conversation"] = relationship(back_populates="pain_points")

    def __repr__(self) -> str:
        """デバッグ時に中身が分かる表示にする（本文は会話の中身なので出さない）。"""
        return (
            f"<PainPoint id={self.id} conversation_id={self.conversation_id} "
            f"position={self.position}>"
        )
