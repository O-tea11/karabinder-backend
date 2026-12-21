"""名刺の CSV を組み立てる（docs/specs/exports.md §3、docs/16-csv-export.md）。

route から分けている理由:
    HTTP を通さずに試せるようにするため。将来ワーカーで書き出して
    メールで送る、といった使い方をしても同じ関数を使える。
    DB には触らず、crud から受け取った値を CSV のバイト列にするだけにする。
"""

import csv
import io
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta, timezone

from app.models.card import Card

# 見出し（EXP-10）。列の順番はこの並びで決まる。
# 英語の列名にしていない理由: 開くのは Excel やスプレッドシートを使う人で、
# CRM に取り込む場合も、取り込む側で列を対応づける画面がある
HEADER: tuple[str, ...] = (
    "ID",
    "氏名",
    "よみ",
    "会社名",
    "部署",
    "役職",
    "電話番号",
    "メールアドレス",
    "業界",
    "タグ",
    "最後に会った日時",
    "最新の会話の要約",
    "登録日時",
)

# 日本時間（EXP-14）。
# zoneinfo.ZoneInfo("Asia/Tokyo") にしない理由: 日本には夏時間が無いので固定の
# +09:00 と結果は同じで、コンテナに tzdata が入っているかに左右されない
JST = timezone(timedelta(hours=9), "JST")

# Excel が秒まで出すと列が詰まって読みにくいので、分までにする。
# この形（ISO 8601 の T や Z が無い形）なら Excel が日時として読める
DATETIME_FORMAT = "%Y-%m-%d %H:%M"

# 先頭にあると、Excel などが値を数式として扱う文字（EXP-16。OWASP の CSV Injection の推奨）。
# タブと CR は、Excel がセルの先頭の空白として読み飛ばしたあとに = が来る場合への備え
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value: str) -> str:
    """数式として動く記号で始まる値の先頭に ' を付ける（EXP-16〜EXP-18）。

    なぜ必要か（CSV インジェクション）:
        Excel は = で始まるセルを数式として実行する。名刺の値は利用者の入力・OCR・
        文字起こしから来るので、=HYPERLINK(...) のような値が入っていてもおかしくない。
        開いた人がクリックすると、隣のセルの値を外部に送れてしまう。

    ' を付ける理由:
        Excel では ' が「この後ろは文字として扱う」の印で、セルには表示されない。
        +81... の電話番号も、数値に変わって + が消えることがなくなる。
        Excel 以外のツールでは ' が値の一部として残るが、安全を優先する
        （docs/16-csv-export.md §5.2）。
    """
    if value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def jst_day_range(start: date | None, end: date | None) -> tuple[datetime | None, datetime | None]:
    """日本時間の日付の期間を、日時の半開区間（start 以上・end 未満）に直す（EXP-21）。

    end の日を含めるため、end の翌日の 0:00（日本時間）を「未満」の側にする。
    「end の 23:59:59 以下」にしないのは、秒より細かい端数がこぼれるため。

    日本時間で区切る理由:
        CSV の日時は日本時間で書く（EXP-14）。期間だけ UTC で区切ると、
        日本時間の朝 0〜9 時に会った記録が前日の扱いになり、CSV に出る日付と食い違う。

    None（指定なし）はそのまま None を返す。

    end が date の最大（9999-12-31）のときに None を返す理由:
        翌日の 10000-01-01 は Python の date で表せず、OverflowError で 500 になる。
        「9999-12-31 まで」は上限なしと同じなので、未満の側を付けない
        （「上限なし」のつもりで遠い未来の日付を送るクライアントがありうる）。
    """
    since = None if start is None else datetime.combine(start, time.min, tzinfo=JST)
    if end is None or end == date.max:
        return since, None
    before = datetime.combine(end + timedelta(days=1), time.min, tzinfo=JST)
    return since, before


def _format_datetime(value: datetime | None) -> str:
    """日時を日本時間の YYYY-MM-DD HH:MM にする。None は空の欄（EXP-11, EXP-14）。"""
    if value is None:
        return ""
    return value.astimezone(JST).strftime(DATETIME_FORMAT)


def _text(value: str | None) -> str:
    """NULL を空の欄にし、数式の打ち消しをかける（EXP-11, EXP-16）。

    None をそのまま csv.writer に渡しても空になるが、safe_cell は文字列しか
    受け取れないので、ここで揃える。
    """
    return "" if value is None else safe_cell(value)


def _row(card: Card, latest_summary: str | None) -> list[str]:
    """名刺 1 枚を CSV の 1 行にする。並びは HEADER と同じ。"""
    return [
        str(card.id),
        _text(card.name),
        _text(card.name_kana),
        _text(card.company),
        _text(card.department),
        _text(card.job_title),
        _text(card.phone),
        _text(card.email),
        _text(card.industry),
        # 名刺に付いたタグを名前の順に 、 でつなぐ（docs/specs/tags.md TAG-29）。
        # タグ 1 つにつき 1 列にしないのは、タグの数が名刺ごとに違い、列の数が決まらないため。
        # 数式の打ち消しは、つないだ後の値にかける（TAG-30。先頭のタグが = で始まる場合）
        _text("、".join(tag.name for tag in card.tags)),
        _format_datetime(card.last_met_at),
        _text(latest_summary),
        _format_datetime(card.created_at),
    ]


def build_cards_csv(rows: Iterable[tuple[Card, str | None]]) -> bytes:
    """(名刺, 最新の要約) の並びから、BOM 付き UTF-8 の CSV を作る（EXP-08〜EXP-10）。

    csv.writer を使う理由:
        カンマ・ダブルクォート・改行を含む値のクォート（RFC 4180）を任せられる。
        ",".join(...) で組み立てると、要約の中のカンマで列がずれる。
        改行は csv.writer の既定（CRLF）のまま（EXP-09）。

    utf-8-sig を使う理由:
        先頭に BOM（EF BB BF）が付き、日本語版の Excel が UTF-8 だと分かって
        文字化けしない（EXP-08）。
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(HEADER)
    for card, latest_summary in rows:
        writer.writerow(_row(card, latest_summary))
    return buffer.getvalue().encode("utf-8-sig")
