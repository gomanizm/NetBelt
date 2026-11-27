"""サーバーパネルのアクティビティログへ 1 行足す（届いた文字列を平文で積む）

QTextEdit.append() は渡された文字列がリッチテキストらしければ HTML として
解釈する。TFTP は認証が無く、存在しないファイルへの RRQ でもログが 1 行
増えるので、届く相手なら誰でもファイル名に <br> を入れられる。実測
（基準 f4cad23、ファイル名 'missing<br>[12:00:00] [192.0.2.9] 転送完了:
backup.cfg' の RRQ 1 件）では、

    0: '[10:33:41] [192.0.2.5] 要求されたファイルがありません: missing'
    1: '[12:00:00] [192.0.2.9] 転送完了: backup.cfg'

と画面のログが 2 行に割れ、2 行目が本物の完了記録に見えた。エクスポートは
toPlainText() をそのまま保存するため、偽の行はファイルにも残り、しかも
元の要求文字列（<br> を含む名前）は失われる。

そこで append() を使わず、QTextCursor.insertText で 1 行足す。これは
QTextEdit.append() が平文を渡されたときに行う処理と同じで、リッチテキスト
の判定だけを通らない。document().setMaximumBlockCount による行数上限は
これまでどおり効く。

ただしそれだけでは、<br> の代わりに生の改行を入れれば同じ被害が出る
（実測。chr(10) / chr(13) / CRLF / chr(11) / chr(12) / U+0085 / U+2028 /
U+2029 のどれでも 2 行に割れた。Qt が枠の区切りに使う U+FDD0 / U+FDD1 も
同じで、toPlainText() では chr(10) になる）。届いた文字列は insertText へ渡す前に
fold_to_one_line() で 1 行へ畳む。畳むときは値を捨てずに見える表記へ
置き換える。

そのうえで、畳んだ 1 行が MAX_LINE_CHARS（1,024 文字）を超える分は切り、
省いた文字数を添える（clip_to_limit()）。切った分はログにもエクスポートにも
残らない。切る理由: ログ欄は折り返しありで、切れ目の無い長い行の組版は長さの
二乗で重い（TFTP の受け口の上限を入れる前の実測。60,000 文字の名前の RRQ
1 個で GUI が約 244ms 止まり、毎秒 4 個送り続けると GUI の 99% が止まった。
TFTP は認証が無いので、届く相手ならだれでも GUI を止められた）。今は
core/tftp_server が 512 オクテットを超える RRQ / WRQ を受け口で断るので、
TFTP からその長さの名前はログまで届かない。この上限が今も効くのは、畳むと
広がる文字（改行や FS などの制御文字）を並べた 512 オクテット以内の名前と、
内蔵 FTP・内蔵 SFTP でログインした相手の長い名前。改行などを含まない、
ふつうの名前の TFTP の要求（512 オクテットまで）は、名前だけで上限を超える
ことは無い。
ただし改行は畳むと 2 文字以上の表記に広がるので、改行を並べた名前は
512 オクテット以内でも切れうる。保存先を開けなかった行も、OS のエラー文に
同じ名前が入るので、名前が数百文字あると末尾が切れる。

FTP / SFTP のログは転送名が届くのがログイン後なので前提は重いが、同じ
実装を共有しているため 3 パネルとも同じ経路に揃える。
"""
from PyQt6.QtGui import QTextCursor

# 1 行に残す文字数の上限（畳んだ後の文字数。clip_to_limit）
MAX_LINE_CHARS = 1024

# 置き換え表。ソースへ生の制御文字を書かないよう chr() で組み立てる
# （見えない文字はレビューでも差分でも追えない）。バックスラッシュも
# エスケープの読み違いを避けるため同じ作り方にする。
_BACKSLASH = chr(92)
_LINE_BREAKS = (
    (chr(0x0A), _BACKSLASH + "n"),
    (chr(0x0D), _BACKSLASH + "r"),
    (chr(0x0B), _BACKSLASH + "v"),
    (chr(0x0C), _BACKSLASH + "f"),
    # Qt の画面では割れないが、保存したログを str.splitlines() などで読むと
    # 行が割れる（Syslog のテキスト保存と同じ基準・同じ表記にそろえる）
    (chr(0x1C), _BACKSLASH + "x1c"),
    (chr(0x1D), _BACKSLASH + "x1d"),
    (chr(0x1E), _BACKSLASH + "x1e"),
    (chr(0x85), _BACKSLASH + "u0085"),
    (chr(0x2028), _BACKSLASH + "u2028"),
    (chr(0x2029), _BACKSLASH + "u2029"),
    # insertText は QTextBeginningOfFrame / QTextEndOfFrame でもブロックを
    # 作り、toPlainText() はそこを chr(10) にして返す（実測）
    (chr(0xFDD0), _BACKSLASH + "ufdd0"),
    (chr(0xFDD1), _BACKSLASH + "ufdd1"),
)


def fold_to_one_line(line):
    """行を割れる文字を見える表記へ置き換え、1 行に畳んで返す。

    ここでは値を捨てない。機器から届いた名前をあとから読み解けるように
    しておく。長さの上限で切るのは、畳んだ後に clip_to_limit() が行う。

    残る制限: 元からあるバックスラッシュは逃がさないので、本物の区切り文字と、
    機器が文字どおり送ってきた同じ表記（バックスラッシュ + "n" や "x1c"）は
    同じ文字列になり見分けられない（目的は 1 件を 1 行に保つこと）。

    Args:
        line: 畳む前の 1 行

    Returns:
        改行を含まない 1 行
    """
    for char, shown in _LINE_BREAKS:
        if char in line:
            line = line.replace(char, shown)
    return line


def clip_to_limit(line):
    """1 行が MAX_LINE_CHARS を超えるときは先頭だけを残し、省いた文字数を添える

    上限以下の行はそのまま返す。切った分は捨てる（モジュールの説明を参照）。

    Args:
        line: 畳んだ後の 1 行

    Returns:
        上限以下の行、または先頭 MAX_LINE_CHARS 文字 + 「…（以下 N 文字を省略）」
    """
    if len(line) <= MAX_LINE_CHARS:
        return line
    return "%s…（以下 %s 文字を省略）" % (
        line[:MAX_LINE_CHARS], format(len(line) - MAX_LINE_CHARS, ","))


def append_line(text_edit, line):
    """ログの末尾へ 1 行足し、末尾まで送る

    表示中のカーソル・選択範囲には触らない（別のカーソルで書き足す）。
    行は 1 行へ畳んでから、上限を超える分を切る（数えるのは前置きを含めた
    畳んだ後の文字数）。

    Args:
        text_edit: 追記先の QTextEdit
        line: 足す 1 行。HTML として解釈されず、改行で割れることもない
    """
    document = text_edit.document()
    cursor = QTextCursor(document)
    cursor.movePosition(QTextCursor.MoveOperation.End)
    cursor.beginEditBlock()
    if not document.isEmpty():
        cursor.insertBlock()
    cursor.insertText(clip_to_limit(fold_to_one_line(line)))
    cursor.endEditBlock()
    scrollbar = text_edit.verticalScrollBar()
    scrollbar.setValue(scrollbar.maximum())
