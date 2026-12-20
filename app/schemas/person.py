"""人物（people）の API 出力スキーマ。仕様は docs/specs/people.md 第 4 章。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.card import CardDetailRead


class PersonRead(BaseModel):
    """GET /people/{person_id} が返す人物 1 人の形（PSN-19）。

    氏名を持たない理由（PSN-05）:
        表示に使う氏名・会社・役職は名刺の側にある。人物にも持たせると
        どちらが正かを決められなくなる。画面は cards の先頭
        （いちばん新しい名刺）から読む。

    cards を CardDetailRead にしている理由（PSN-20）:
        この画面は「この人と何を話したか」を見るためのもの。
        会話記録を含まない形だと、名刺ごとに GET /cards/{id} を
        呼び直すことになる。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="人物の ID（名刺の ID とは別の識別子）", examples=[101])

    # 既定値を付けない理由は CardRead.last_met_at・tags と同じ（PSN-23）:
    #   必ず 1 件以上入る（名刺 0 枚の人物は存在しない。PSN-06）。
    #   既定値を付けると OpenAPI の required から外れ、生成される型が
    #   cards?: CardDetailRead[] になってしまう。
    cards: list[CardDetailRead] = Field(
        description="この人物に属する名刺（撮影日時の降順。必ず 1 件以上）",
    )


class CardPersonUpdate(BaseModel):
    """PATCH /cards/{card_id}/person が受け取る本文（PSN-28）。

    expected_person_id（今の所属だと思っている人物の ID）を一緒に送らせる理由:
        2 台の端末で同じ名刺を開いていると、片方がまとめたあと、
        画面を更新していないもう片方が「自分が見ていた所属」を前提に
        別の人物へ移そうとする。そのまま通すと先の操作が黙って消える。
        サーバーは現在の所属と突き合わせ、違っていれば 409 を返す（PSN-31）。

        楽観的ロックと呼ばれる考え方で、名刺を開いている間 DB の行を
        押さえ続ける必要がない（詳細は docs/26-people.md）。

    extra="forbid" を付ける理由（PSN-28）:
        既定では定義にない項目は黙って捨てられる。項目名を打ち間違えた
        リクエストが 200 で返り、「送ったのに変わらない」原因が分からなくなる。

    person_id が「省略は不可だが null は可」である理由:
        null は「まとめを解除する」という意味のある指定で、
        省略は「何をしたいのか分からない」入力。
        既定値を付けないことで必須にし、型で null を許す
        （CardUpdate.name の逆。あちらは省略は可で null が不可）。

    strict=True を付ける理由（PSN-28 の「整数でない値」）:
        Pydantic は既定では文字列の "1" を数値の 1 として受け取る。
        それだと、項目の型を間違えたクライアントが 200 で通ってしまい、
        数字に見える文字列を送り続ける実装がそのまま残る。
        ここは ID を 2 つ受け取るだけの本文なので、型に厳しくしても
        利用者が困る入力（"101" しか送れない事情）が無い。
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    expected_person_id: Annotated[int, Field(ge=1)] = Field(
        description="クライアントが把握している、この名刺の現在の人物 ID",
        examples=[101],
    )
    person_id: Annotated[int, Field(ge=1)] | None = Field(
        description=(
            "移動先の人物 ID。null を送ると、この名刺だけを新しい人物へ外す"
            "（その人物の名刺がこの 1 枚だけなら何も変わらない）"
        ),
        examples=[102],
    )
