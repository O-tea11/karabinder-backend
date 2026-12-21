"""工程の再実行（#70 の 2 本目）の入力スキーマ。

仕様は docs/specs/processing.md §6。
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.models.processing_step import ProcessingStepName


class ProcessingRetryCreate(BaseModel):
    """POST /conversations/{conversation_id}/processing/retry の入力（PROC-30）。

    expected_attempt を一緒に送らせる理由:
        2 台の端末が同じ会話を開いていると、片方が再実行したあと、
        画面を更新していないもう片方も再実行を押せてしまう。
        そのまま通すと同じ工程のジョブが 2 つ走る。
        サーバーは現在の試行番号と突き合わせ、違っていれば 409 を返す
        （楽観的ロック。#66 の expected_person_id・#67 の expected_card_ids と同じ）。

    strict=True を付ける理由:
        数字に見える文字列（"1"）を受け取らない。#66・#67 と到達点をそろえる。

    extra="forbid" を付ける理由:
        項目名を打ち間違えたリクエストが通って「押したのに動かない」ことを防ぐ。
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    # strict=False をこの項目だけに付ける理由:
    #   strict=True のままだと、Pydantic は「ProcessingStepName そのもの」しか
    #   受け取らず、JSON の "summary" という文字列を拒む（422 になる）。
    #   数値の厳しさ（"1" を拒む）は残したいので、列挙だけ緩める。
    step: Annotated[ProcessingStepName, Field(strict=False)] = Field(
        description=(
            "やり直す工程。transcription・summary・pain_points・classification のいずれか"
        ),
        examples=["summary"],
    )
    # 0 を許す理由（実装時に気づいた）:
    #   まだ受け付けていない工程の attempt は 0 で返る（PROC-06）。
    #   ge=1 にすると、その工程をやり直そうとしたときに 422 になり、
    #   仕様（前の工程が終わっていないなら 409。PROC-32）と食い違う。
    expected_attempt: Annotated[int, Field(ge=0)] = Field(
        description="クライアントが把握している、その工程の現在の試行番号（未着手は 0）",
        examples=[1],
    )
