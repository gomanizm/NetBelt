"""
バージョン管理とアップデート機能
"""

import contextlib
import os
import sys
import json
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import requests
from typing import Optional, Dict, Callable
from datetime import datetime
import hashlib

# バージョン情報をインポート
try:
    from __version__ import __version__, GITHUB_REPO, APP_NAME
except ImportError:
    # フォールバック
    __version__ = "1.1.1"
    GITHUB_REPO = "gomanizm/NetBelt"
    APP_NAME = "NetBelt"


# cmd が区切りや展開に使う文字。.bat は CreateProcess 経由で
# cmd.exe /c "<コマンドライン>" として起動されるため、外側の引用符が
# 剥がれた状態で cmd が読み直す。引用符で包んでも意味が変わってしまう。
# 実測: ^ は黙って消え、%VAR% は展開され、& 以降は別のコマンドとして走る。
#
# ! も入れる。updater.bat 自身も遅延展開と両立しないため中止するが、
# そのときには呼び出し側が既に QApplication.quit() を呼んでいるので、
# 「更新は絶対に当たらないのにアプリだけ先に終了する」形になる。
_CMD_UNSAFE = "&^%!"


def updater_command(updater_path: str, zip_path: str, app_path: str,
                    expected_sha256: Optional[str] = None) -> str:
    """updater.bat を起動するコマンド行を組み立てる

    subprocess にリストで渡すと、Windows の list2cmdline は空白かタブを
    含む引数しか引用符で包まない。ところが cmd はコンマと等号も引数の
    区切りとして扱うので、パスに , や = が入っていて空白が無いと引数が
    途中で切れる。updater.bat 自身のパスが切れた場合は一度も起動せず、
    アプリだけ終了して更新が永久に当たらない。

    起動元が2箇所（起動時の未適用更新と、更新ダイアログの「適用」）に
    分かれていて、片方だけ直した状態で再発した。組み立てはここへ寄せる。

    引用符で包んでも救えない文字 (& ^ %) は、黙って失敗させずに
    ValueError にする。呼び出し側はどちらも QMessageBox で理由を出せる。
    updater.bat 自身も同じ理由で ! を検出して中止する。

    expected_sha256 を渡すと第4引数として付ける。updater.bat は展開の直前に
    その値と ZIP のハッシュを突き合わせる（VersionManager.launch_updater の
    説明を参照）。16進64桁しか渡さないので、引用符で包めば cmd は素通しする。

    Raises:
        ValueError: cmd が意味を変えてしまう文字がパスに含まれるとき
    """
    for path in (updater_path, zip_path, app_path):
        found = [c for c in _CMD_UNSAFE if c in path]
        if found:
            raise ValueError(
                "パスに %s が含まれているため、更新を適用できません。\n"
                "フォルダ名を変えるか、新しい ZIP を手で展開してください。\n"
                "対象: %s" % (" ".join(found), path))
    command = '"{}" "{}" "{}"'.format(updater_path, zip_path, app_path)
    if expected_sha256:
        command += ' "{}"'.format(expected_sha256)
    return command


# ソース実行で更新を当てようとしたときに出す案内。
# 配布 ZIP はビルド済みの exe 一式で、展開先はリポジトリ直下になる。
SOURCE_RUN_MESSAGE = (
    "ソースから実行しているため、更新を自動で適用できません。\n\n"
    "配布物の ZIP はビルド済みの NetBelt.exe 一式で、展開先は\n"
    "このリポジトリの直下になります。追跡しているファイルが\n"
    "上書きされ、再起動も Python 本体が開くだけになります。\n\n"
    "git pull で更新するか、README の手順で ZIP を別のフォルダへ\n"
    "手で展開してください。")


def running_from_source() -> bool:
    """ソースから動いているか（凍結された exe でないか）を返す。"""
    return not getattr(sys, 'frozen', False)


def updater_env() -> dict:
    """updater.bat へ渡す環境変数を組み立てる

    onefile の exe から更新すると、updater.bat 経由で起動し直すのは
    同じパスの exe になる。PyInstaller のブートローダは _PYI_ARCHIVE_FILE が
    自分と同じなら「同一アプリの子プロセス」と見なし、親が終了時に消した
    _MEIxxxx から python DLL を読もうとする。実測では Python が一度も
    起動しないまま `Failed to load Python DLL` で落ちた。ブートローダ段階の
    失敗なので、ログにも excepthook にも何も残らない。

    PYINSTALLER_RESET_ENVIRONMENT=1 を立てると、子は _PYI_* を引き継がず
    自分用の _MEI を展開し直す。ソース実行では何の影響も無い。
    """
    env = dict(os.environ)
    env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    return env


def sanitized_token(token: Optional[str]) -> Optional[str]:
    """設定された GitHub トークンを、ヘッダへ載せられる形へ整える。

    前後の空白は取り除き、制御文字（CR/LF を含む）が残るものは捨てる。
    requests のヘッダ検証は、値が壊れているとヘッダ値そのもの
    （= `token <トークン>`）を例外文へ埋める。凍結ビルドの stdout は
    %LOCALAPPDATA%\\NetBelt\\logs\\ へ恒久的に退避されるので、その例外を
    そのまま記録するとトークンが平文でディスクに残る。載せなければ、
    その例外自体が起きない。

    Returns:
        使えるトークン、または None（未設定・壊れている）
    """
    if not token:
        return None
    cleaned = token.strip()
    if not cleaned:
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in cleaned):
        # 値そのものは出さない。含まれていること自体を伝えるに留める。
        print("[VersionManager] GitHub トークンに使えない文字が含まれるため、"
              "認証なしで続けます")
        return None
    return cleaned


# 最終名ごとの確定のロック（download_update の確定の手順を参照）。
# 版ごとに 1 つ増えるだけなので、使い終えても消さない。
_finalize_locks_guard = threading.Lock()
_finalize_locks: Dict[str, threading.Lock] = {}


def _finalize_lock(zip_path: str) -> threading.Lock:
    """同じ最終名の確定を、同じプロセスの中で 1 本ずつにするロックを返す。"""
    key = os.path.normcase(os.path.abspath(zip_path))
    with _finalize_locks_guard:
        lock = _finalize_locks.get(key)
        if lock is None:
            lock = _finalize_locks[key] = threading.Lock()
        return lock


# 別プロセスの NetBelt との重なりを避ける目印（download_update の確定の
# 手順を参照）。目印が取れるまで待つ上限と、異常終了の置き土産とみなす
# までの時間（秒）。確定は os.replace 数回ぶんなので、待つのは数秒でよい。
FINALIZE_WAIT_SEC = 5.0
FINALIZE_STALE_SEC = 60.0
# 目印の中身（_finalize_token の印）を読むときの上限。印は pid・スレッド・
# 時刻を '-' で並べた ASCII で、64 バイトを超えることはない。
_FINALIZE_TOKEN_MAX = 64
# 取れなかったときに利用者へ出す文言（利用者の決定 2026-09-20 / release-04）。
# print だけだったときは、凍結ビルドではログファイル行きで画面に出ず、
# ダイアログは『チェックサムが一致しない場合も含みます』と、原因と違う
# ことを名指ししていた。
FINALIZE_BUSY_MESSAGE = ('別の NetBelt が同じ更新を保存中です。'
                         '先の保存が終わってから、もう一度お試しください。')


def _finalize_token() -> bytes:
    """この確定を他と見分ける印。

    同じプロセスの中でも、同じスレッドが続けて呼んだときでも重ならない
    よう、pid・スレッド・時刻を並べる（.part の名前と同じ考え方）。
    """
    return ('%d-%d-%d' % (os.getpid(), threading.get_ident(),
                          time.monotonic_ns())).encode('ascii')


def _drop_finalize_marker(marker: str, token: bytes) -> None:
    """自分が置いた確定の目印だけを外す。

    名前だけを見て消していたときは、引き取りが起きた後で同じ名前が
    別の確定のものになっているのに、それを外していた。実測（検査役
    cx5m-check-release の p23_finalize_marker.py、FINALIZE_STALE_SEC=0.2 /
    FINALIZE_WAIT_SEC=2）: P1 の確定が古さの境を越えると P2 が引き取り、
    そのあと P1 の後始末が P2 の目印を消して、待たされるはずの P3 が
    0.00 秒で通った（同時に持つ数 = 2）。updater.bat 側が holder.txt で
    避けている型の穴と同じ。

    中身が自分の印のときだけ、引き取りと同じく一意な名前へ改名してから
    消す（読んでから消すまでの窓を狭める）。改名先を引き取りと同じ .stale に
    そろえておくと、残ったときの掃除の条件を 1 つにできる。
    """
    try:
        with open(marker, 'rb') as f:
            if f.read(len(token) + 1) != token:
                return
    except OSError:
        return
    dropped = '%s.%s.stale' % (marker, token.decode('ascii'))
    try:
        os.replace(marker, dropped)
        os.remove(dropped)
    except OSError as e:
        print(f"[VersionManager] 確定の目印を外せませんでした: {e}")


def _finalize_marker_is_alive(grabbed: str, seen: bytes) -> bool:
    """掴んだ目印が、置き土産ではなく生きている確定のものか。

    時刻が FINALIZE_STALE_SEC より新しいか、中身が見たときと違えば、
    掴む前に別の確定が取り直したもの。読めない（もう無い）なら、
    残しても意味が無いので生きていないものとして扱う。
    """
    try:
        if time.time() - os.path.getmtime(grabbed) < FINALIZE_STALE_SEC:
            return True
        with open(grabbed, 'rb') as f:
            return f.read(len(seen) + 1) != seen
    except OSError:
        return False


def _take_over_abandoned_finalize(marker: str) -> None:
    """異常終了で残った確定の目印を引き取る（つかんで、見直してから消す）。

    見てから消すと、同時に「古い」と見た2つが両方とも消してしまい、
    後から消したほうが相手の取り直した目印を消す。改名は同時に1つしか
    通らないので、引き取れるのは片方だけになる。

    掴めたことは「掴んだものが置き土産だ」とまでは言わない。見てから
    掴むまでの間に別の NetBelt が同じ目印を引き取って自分の目印を作って
    いれば、掴めるのはその生きている目印のほうになる。実測（検査役
    cx7a-verify-release の p03_finalize_takeover.py、2/2）: B を
    os.replace の直前で止め、A に引き取らせてから B を再開すると、B は
    A の生きている目印を消し、続く os.open(O_CREAT|O_EXCL) が通って
    A と B が同時に確定へ入った。自然な競走では 40 回中 0 回（負けた側の
    隙間はマイクロ秒で、そこへ勝った側の 50 ms 以上が収まる必要がある）。

    そこで updater.bat の :claim_lock と同じく、掴んでから見直す。
    取り直された直後の目印は必ず FINALIZE_STALE_SEC より新しいので、
    時刻と中身を読み直すだけで見分けられる。生きていたら消さずに
    os.rename で名前を戻す。戻せない＝その間に誰かが新しい目印を作った
    ときは、名前から外れた以上どの排他にもならないので捨てる
    （updater.bat の :lock_put_back と同じ判断）。

    中身を読むのは、古いと分かった後だけにする。待っている側はこの関数を
    50 ms ごとに呼ぶので、先に読むと持ち主の生きている目印を開き続ける
    ことになる。Windows の open() は FILE_SHARE_DELETE を含まないため、
    その一瞬に持ち主の _drop_finalize_marker が走ると os.replace が
    [WinError 32] で失敗し、目印が置き去りになる（実測: 検査役
    cx7a-verify-release2 の r03_regression_read_handle.py /
    p03_multiproc_stress.py、5 本 × 60 回 で 4/297・3/298 件）。置き去りの
    目印は FINALIZE_STALE_SEC のあいだ、誰も保存していないのに
    FINALIZE_BUSY_MESSAGE を出させる。
    """
    try:
        if time.time() - os.path.getmtime(marker) < FINALIZE_STALE_SEC:
            return
        with open(marker, 'rb') as f:
            seen = f.read(_FINALIZE_TOKEN_MAX)
    except OSError:
        return
    grabbed = '%s.%d.stale' % (marker, os.getpid())
    try:
        os.replace(marker, grabbed)
    except OSError:
        return
    if _finalize_marker_is_alive(grabbed, seen):
        try:
            # 空いている名前へだけ戻す。os.replace だと、その間に
            # 作られた新しい目印を今度はこちらが消してしまう。
            os.rename(grabbed, marker)
            return
        except OSError:
            pass
    try:
        os.remove(grabbed)
    except OSError:
        pass


@contextlib.contextmanager
def _cross_process_finalize(zip_path: str):
    """確定の手順を、別の NetBelt と 1 本ずつにする目印を取る。

    更新フォルダ（%TEMP% の NetBeltUpdates）は全インスタンスで共通、最終名も
    版ごとに固定なので、2 つの NetBelt が同じ新版を取れば同じ最終名を確定
    しに行く。_finalize_lock はプロセスごとの辞書に載るため、そこには効かない。

    実測（検査役 cx5j-check-release の p4_driver.py、別プロセス 2 本・60 回）:
    2 回、片方が成功を返したのに最終名の ZIP が無く、控え 2 つだけが残った。
    利用者から見ると「ダウンロード完了！」の直後に「更新ファイルが
    見つかりません」になる。

    取れたかを bool で返す。取れなかった側は嘘の成功を返さず失敗させる
    （利用者の決定 2026-09-20 / release-04）。
    """
    marker = zip_path + '.finalizing'
    token = _finalize_token()
    owned = False
    deadline = time.monotonic() + FINALIZE_WAIT_SEC
    while True:
        try:
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, 'wb') as f:
                f.write(token)
            owned = True
            break
        except FileExistsError:
            pass
        except OSError as e:
            # 更新フォルダへ書けないなら、どのみち確定も通らない。
            print(f"[VersionManager] 確定の目印を作れませんでした: {e}")
            break
        if time.monotonic() >= deadline:
            break
        _take_over_abandoned_finalize(marker)
        time.sleep(0.05)
    try:
        yield owned
    finally:
        if owned:
            _drop_finalize_marker(marker, token)


class VersionManager:
    """バージョン管理とアップデート機能を提供するクラス"""
    
    CURRENT_VERSION = __version__
    # 1回で複数世代ぶんを取る。/releases/latest だと最新1件しか返らず、
    # 何世代か飛ばしている利用者へ「その間に何が変わったか」を出せない。
    # 一覧なら要求は同じ1回のままで、下書きと事前公開は自分で除ける。
    GITHUB_API_URL = (
        f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=10")
    # 通知に載せる世代数の上限。全部並べると読まれない
    MAX_NOTES_GENERATIONS = 5
    UPDATE_DIR = os.path.join(tempfile.gettempdir(), f"{APP_NAME}Updates")
    
    def __init__(self, github_token: Optional[str] = None):
        """
        初期化
        
        Args:
            github_token: GitHub Personal Access Token（プライベートリポジトリの場合必須）
        """
        self.github_token = sanitized_token(github_token)
        # 受信中の応答。中止の要求が来たら、これを閉じて読み取りを打ち切る
        self._response = None
        # 直前の download_update が None を返した理由（画面へ出せる文言）。
        # 分かっているときだけ入る。None のときは呼ぶ側がこれまでどおりの
        # 一般的な文言を出す。
        self.last_failure: Optional[str] = None
        # 更新用ディレクトリを作成。
        # ここで例外を外へ出さない。起動時の未適用更新チェックは同期で
        # VersionManager を作るだけなので、%TEMP%\NetBeltUpdates が通常
        # ファイルになっている／%TEMP% に作成権限が無いといった異常で、
        # 更新機能ではなくアプリ全体が起動できなくなっていた。
        # 作れなかった場合は更新が使えないだけに留め、記録して続ける。
        try:
            os.makedirs(self.UPDATE_DIR, exist_ok=True)
        except Exception as e:
            print(f"[VersionManager] 更新用フォルダを用意できません（更新は使えません）: {e}")

    def _redact(self, text) -> str:
        """外へ出す文字列から、トークンの値を伏せる。

        例外文はトークンを生のままでも、repr を通した形（改行が `\\n` の
        2文字になる）でも持ちうる。どちらの形も伏字にしてから
        print と error へ渡す。
        """
        text = str(text)
        token = self.github_token
        if not token:
            return text
        for form in (token, repr(token)[1:-1]):
            if form:
                text = text.replace(form, '***')
        return text

    @staticmethod
    def compare_versions(version1: str, version2: str) -> int:
        """
        バージョンを比較
        
        Args:
            version1: 比較元バージョン (e.g., "1.0.0" or "v1.0.0")
            version2: 比較先バージョン (e.g., "1.1.0" or "v1.1.0")
        
        Returns:
            -1: version1 < version2
             0: version1 == version2
             1: version1 > version2
        """
        # 並べ替え（_published）と同じ読み方で比べる。読み方が食い違って
        # いたときは、接尾辞付きのタグが新版より上に並んで「最新」になり、
        # 本物の新版が通知されなかった
        k1 = VersionManager._version_key(version1)
        k2 = VersionManager._version_key(version2)
        return (k1 > k2) - (k1 < k2)
    
    @staticmethod
    def _published(payload) -> list:
        """公開済みのリリースだけを、新しい順で返す。

        一覧には下書きと事前公開も混ざる。並び順は GitHub が新しい順で
        返すが、当てにせず版で並べ直す。
        """
        if isinstance(payload, dict):       # 単一リリースを渡された場合
            payload = [payload]
        if not isinstance(payload, list):
            return []
        published = [r for r in payload
                     if isinstance(r, dict)
                     and not r.get('draft') and not r.get('prerelease')
                     and r.get('tag_name')]
        return sorted(
            published,
            key=lambda r: VersionManager._version_key(
                r.get('tag_name', '').lstrip('v')),
            reverse=True)

    @staticmethod
    def _version_key(version: str) -> tuple:
        """比較・並べ替え用に版を読む。compare_versions もこれで比べる。

        区切りごとに先頭の数字だけを読み（読めない部分は 0）、数字の並びで
        比べる（末尾の 0 は無視するので 1.3 と 1.3.0 は同じ）。数字の並びが
        同じなら、接尾辞付き（1.3.4-rc1 など）を正式版（1.3.4）より前とする。
        """
        parts = []
        suffixed = False
        for chunk in str(version).lstrip('v').split('.'):
            digits = ''
            for ch in chunk:
                if not ch.isdigit():
                    break
                digits += ch
            suffixed = suffixed or len(digits) != len(chunk)
            parts.append(int(digits) if digits else 0)
        while parts and parts[-1] == 0:
            parts.pop()
        return (tuple(parts), 0 if suffixed else 1)

    def collect_notes(self, releases: list) -> str:
        """いま入っている版より新しいリリースの内容を、まとめて返す。

        リリースノートに README や告知しか無いと、利用者は何が変わったのか
        分からない。何世代か飛ばしている場合は、その間のぶんも並べる。
        多すぎると読まれないので上限を設ける。
        """
        newer = [r for r in releases
                 if self.compare_versions(
                     self.CURRENT_VERSION,
                     r.get('tag_name', '').lstrip('v')) < 0]
        if not newer:
            return releases[0].get('body', '') if releases else ''

        shown = newer[:self.MAX_NOTES_GENERATIONS]
        blocks = []
        for release in shown:
            version = release.get('tag_name', '').lstrip('v')
            body = (release.get('body') or '').strip()
            blocks.append("# v%s\n\n%s" % (version, body or '(内容なし)'))
        if len(newer) > len(shown):
            blocks.append("（さらに古い %d 世代ぶんは省略しました）"
                          % (len(newer) - len(shown)))
        return "\n\n---\n\n".join(blocks)

    def check_for_updates(self, timeout: int = 10) -> Optional[Dict]:
        """
        GitHubから最新バージョンを確認
        
        Args:
            timeout: タイムアウト秒数
        
        Returns:
            更新情報の辞書、または None（エラー時）
            {
                'available': bool,
                'version': str,
                'release_notes': str,
                'download_url': str,
                'published_at': str
            }
        """
        try:
            # ヘッダーを準備（認証トークンがあれば追加）
            headers = {}
            if self.github_token:
                headers['Authorization'] = f'token {self.github_token}'
            
            response = requests.get(self.GITHUB_API_URL, headers=headers, timeout=timeout)
            response.raise_for_status()

            payload = response.json()
            releases = self._published(payload)
            if not releases:
                return None
            data = releases[0]

            # 最新バージョンを取得
            latest_version = data.get('tag_name', '').lstrip('v')
            
            # バージョン比較
            is_newer = self.compare_versions(self.CURRENT_VERSION, latest_version) < 0
            
            # ダウンロードURLを取得（Windows 64bit用のZIPを探す）
            download_url = None
            download_name = None
            assets = data.get('assets', [])
            
            # CI が付ける配布物の名前。同じリリースに windows を名前に
            # 含む別の ZIP が並ぶと、先頭から拾う版はそちらを掴む。
            # その ZIP 専用の .sha256 まで揃っていれば照合も通ってしまい、
            # 利用者は本体でないものを「更新」として入れることになる。
            wanted_zip = f'{APP_NAME}-v{latest_version}-Windows-Portable.zip'.lower()
            for asset in assets:
                if asset.get('name', '').lower() == wanted_zip:
                    download_url = asset.get('url')  # APIのURLを使用（プライベートリポジトリ対応）
                    download_name = asset.get('name', '')
                    break

            # 正規名の資産が無いリリースを黙って切り捨てないための保険。
            # build-release.yml はこれまでの全リビジョンで上の正規名だけを
            # 作っており、「昔の命名」のリリースは存在しない。ここへ落ちるのは
            # 正規の資産が欠けたリリースだけで、そのときは windows を名前に
            # 含む最初の .zip という弱い選び方に戻る。本体でない ZIP を
            # 掴んだ場合は、実行ファイルが無いことに updater.bat が気づいて
            # exit 1 で止める。
            if not download_url:
                for asset in assets:
                    name = asset.get('name', '').lower()
                    if 'windows' in name and name.endswith('.zip'):
                        download_url = asset.get('url')
                        download_name = asset.get('name', '')
                        break
            
            # Windows 向けの ZIP が無ければ何も選ばない。以前は「最初の ZIP」へ
            # 落ちていたが、実行可能物でない ZIP を掴む余地を残すだけで、
            # 見つからないことは呼び出し側が扱える。
            
            # 選んだ ZIP に対応する控えを探す。「最初の .sha256」を取ると、
            # asset が1つ増えただけで別物を掴み、照合が必ず外れて自動更新が
            # 黙って止まる。
            sha256_url = None
            if download_name:
                wanted = (download_name + '.sha256').lower()
                for asset in assets:
                    if asset.get('name', '').lower() == wanted:
                        sha256_url = asset.get('url')
                        break

            return {
                'available': is_newer,
                'version': latest_version,
                'release_notes': self.collect_notes(releases),
                'download_url': download_url,
                'sha256_url': sha256_url,
                'published_at': data.get('published_at', '')
            }
        
        except requests.exceptions.RequestException as e:
            # None を返すと呼び出し側が「更新なし」と区別できず、
            # 通信が壊れていても『最新です』と表示されてしまう。
            # 例外文にはヘッダ値（＝トークン）が混ざりうるので伏せてから出す
            detail = self._redact(e)
            print(f"[VersionManager] 更新チェックエラー: {detail}")
            return {'available': False, 'error': f"更新の確認に失敗しました: {detail}"}
        except Exception as e:
            detail = self._redact(e)
            print(f"[VersionManager] 予期しないエラー: {detail}")
            return {'available': False, 'error': f"更新の確認に失敗しました: {detail}"}
    
    def abort(self) -> None:
        """受信中の応答を閉じ、読み取りを直ちに終わらせる。

        中止の判定はチャンクの区切りでしか行えないので、相手が黙り込むと
        読み取りのタイムアウト（60秒）まで戻ってこない。その間スレッドが
        残り続けるため、ソケット側から打ち切る。別のスレッドから呼ばれる。

        閉じる操作自体は別スレッドへ逃がす。requests の Response.close() は
        下の読み取りが片付くまで戻らないため、呼び出し元（GUI スレッド）で
        待つと、打ち切るはずの60秒ぶんそのまま固まってしまう。
        """
        response = self._response
        if response is None:
            return

        def _close():
            # Response.close() は makefile の参照を減らすだけで OS のソケットを
            # 閉じないので、相手が黙り込んだ recv は起きない。先に下のソケット
            # そのものを閉じる（取れないときは今までどおり close() だけ）
            self._close_raw_socket(response)
            try:
                response.close()
            except Exception as e:
                print(f"[VersionManager] 受信の中断に失敗: {e}")

        threading.Thread(target=_close, daemon=True,
                         name="netbelt-update-abort").start()

    @staticmethod
    def _close_raw_socket(response) -> None:
        """応答の下にある OS のソケットを閉じ、止まった recv を起こす。

        requests / urllib3 の私有の属性をたどるので、見つからなければ
        何もしない。detach してから閉じるのは、makefile の参照が残って
        いても実体を閉じるため（socket.close() だけでは閉じない）。
        """
        conn = getattr(getattr(response, 'raw', None), '_connection', None)
        sock = getattr(conn, 'sock', None)
        if not isinstance(sock, socket.socket):
            return
        try:
            if sock.fileno() == -1:
                # もう閉じている（受信が終わった直後や 2 回目の abort）
                return
            socket.close(sock.detach())
        except Exception as e:
            print(f"[VersionManager] 受信ソケットを閉じられませんでした: {e}")

    @staticmethod
    def _safe_name_part(text) -> str:
        """ファイル名に使える文字だけを残す（版はリリースのタグ由来）。"""
        return ''.join(c for c in str(text)
                       if c.isalnum() or c in ('.', '_', '-'))

    @classmethod
    def _download_filename(cls, url: str, version: Optional[str] = None) -> str:
        """ダウンロード先のファイル名を決める。

        GitHub の asset は API 形式の URL（末尾は asset の番号）で取るため、
        basename からはファイル名が分からず、どの版も同じ
        NetBelt-update.zip を共有していた。後から来たダウンロードが、
        別の版を表示しているダイアログの ZIP を静かに置き換えられる。
        版が分かっているときは版ごとに分ける。
        """
        safe = cls._safe_name_part(version) if version else ''
        if safe:
            return f"{APP_NAME}-{safe}.zip"
        filename = os.path.basename(url)
        if not filename.endswith('.zip'):
            filename = f"{APP_NAME}-update.zip"
        return filename

    @staticmethod
    def _discard(path: str) -> None:
        """検証に失敗したダウンロードを残さない。"""
        try:
            import os as _os
            if _os.path.exists(path):
                _os.remove(path)
        except Exception as e:
            print(f"[VersionManager] 一時ファイルの削除に失敗: {e}")

    @staticmethod
    def _sha256_of(path: str) -> str:
        """ファイルの SHA-256 を16進小文字で返す。"""
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                h.update(chunk)
        return h.hexdigest()

    def _fetch_expected_sha256(self, sha256_url: str, timeout: int = 30) -> Optional[str]:
        """チェックサムファイルを取得して期待値を返す。

        `<hash>` だけの形式と、sha256sum 形式の `<hash>  <ファイル名>` の
        どちらも受け付ける。
        """
        headers = {'Accept': 'application/octet-stream'}
        if self.github_token:
            headers['Authorization'] = f'token {self.github_token}'
        try:
            r = requests.get(sha256_url, headers=headers, timeout=timeout,
                             allow_redirects=True)
            r.raise_for_status()
            first = (r.text or '').strip().split()
            if not first:
                return None
            value = first[0].strip().lower()
            return value if len(value) == 64 else None
        except Exception as e:
            print(f"[VersionManager] チェックサム取得エラー: {self._redact(e)}")
            return None

    def download_update(
        self,
        url: str,
        progress_callback: Optional[Callable[[int, int, int], None]] = None,
        sha256_url: Optional[str] = None,
        version: Optional[str] = None,
        cancel_check: Optional[Callable[[], bool]] = None
    ) -> Optional[str]:
        """
        更新ファイルをダウンロード
        
        Args:
            url: ダウンロードURL
            progress_callback: プログレスコールバック関数
                               (進捗%, ダウンロード済みバイト, 総バイト)
        
        Returns:
            ダウンロードしたZIPファイルのパス、またはNone（エラー時）
        """
        # 受信中に例外が出ても書きかけを残さないよう、外側でも掴んでおく
        part_path = None
        # 前回の理由を残したままにしない
        self.last_failure = None
        try:
            # ファイル名を生成（版ごとに分ける）
            filename = self._download_filename(url, version)
            
            zip_path = os.path.join(self.UPDATE_DIR, filename)
            
            # ヘッダーを準備（認証トークンとAcceptヘッダーを追加）
            headers = {
                'Accept': 'application/octet-stream'  # アセットのバイナリダウンロード用
            }
            if self.github_token:
                headers['Authorization'] = f'token {self.github_token}'
            # トークンの値そのものはログへ出さない。凍結ビルドでは stdout が
            # %LOCALAPPDATA%\NetBelt\logs\ へ恒久的に退避されるため、
            # 一部であってもディスクに残すと不具合報告への添付などで流出する。
            # 有無は下の行で真偽値としてのみ記録する。
            
            print(f"[VersionManager] ダウンロード URL: {url}")
            print(f"[VersionManager] ヘッダー: Accept={headers.get('Accept')}, Auth={'あり' if 'Authorization' in headers else 'なし'}")
            
            # ダウンロード（リダイレクトに従う）
            response = requests.get(url, headers=headers, stream=True, timeout=60, allow_redirects=True)
            self._response = response
            
            print(f"[VersionManager] レスポンスステータス: {response.status_code}")
            
            response.raise_for_status()
            
            total_size = int(response.headers.get('content-length', 0))
            downloaded = 0
            
            # 検証を通るまでは .part 名で書く。最終名(.zip)で書くと、中断した
            # 未検証ファイルが「未適用の更新」として拾われ、検証なしで適用できる。
            # 名前はダウンロードごとに変える。共有していたときは、同時に
            # 受信した2つが同じ .part を奪い合って両方とも失敗していた。
            part_path = '%s.%d-%d.part' % (zip_path, os.getpid(),
                                           threading.get_ident())
            self._discard(part_path)
            with open(part_path, 'wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if cancel_check is not None and cancel_check():
                        print("[VersionManager] ダウンロードを中止しました")
                        f.close()
                        self._discard(part_path)
                        return None
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        
                        # プログレス通知
                        if progress_callback and total_size > 0:
                            progress = int(downloaded / total_size * 100)
                            progress_callback(progress, downloaded, total_size)
            
            print(f"[VersionManager] ダウンロード完了: {part_path}")

            # SHA-256 を照合する。壊れたファイルを展開・上書きしないための検証で、
            # ハッシュはリリースと同じ場所から取るため、GitHub 自体が侵害された
            # 場合の改ざんまでは検知できない点に注意。
            expected = self._fetch_expected_sha256(sha256_url) if sha256_url else None
            if not expected:
                print("[VersionManager] チェックサムを取得できないため更新を中止します")
                self._discard(part_path)
                return None
            actual = self._sha256_of(part_path)
            if actual.lower() != expected:
                print("[VersionManager] チェックサムが一致しません。更新を中止します")
                print(f"[VersionManager]   期待: {expected}")
                print(f"[VersionManager]   実際: {actual}")
                self._discard(part_path)
                return None
            print("[VersionManager] チェックサム照合 OK")

            # 受信し終わっても、チェックサムの取得（別の要求。応答が遅いと
            # 最大30秒）と照合が残る。ここを見ていなかったため、その間に
            # 中止しても最終名の ZIP と検証記録がそのまま公開され、次回起動時に
            # 「未適用の更新」として提示されていた。abort() が閉じられるのは
            # 本体側の応答だけで、この窓は短くならない。
            if cancel_check is not None and cancel_check():
                print("[VersionManager] ダウンロードを中止しました")
                self._discard(part_path)
                return None

            # 検証済みの証（ハッシュと版）は、最終名にする前に .part の傍らへ
            # 書く。最終名にしてから書いていたときは、控えの書き込みが失敗しても
            # zip_path をそのまま返していた。画面は「ダウンロード完了！」まで
            # 進むのに、適用は is_verified_update が False で必ず拒否される。
            # 同じ版を取り直した場合はさらに悪く、適用できていた検証済み ZIP を
            # 先に上書きしてから控えの更新に失敗するため、使えていた更新まで
            # 巻き添えで壊れた。版の控えは失敗を握り潰していたので、痕跡も
            # 残らなかった（控えが無いと、次回起動時に「これは今より新しいか」を
            # 判断できず適用を勧められない）。
            sha_part = part_path + '.sha256'
            ver_part = part_path + '.version'
            try:
                with open(sha_part, 'w', encoding='ascii') as f:
                    f.write(actual.lower())
                if version:
                    with open(ver_part, 'w', encoding='ascii') as vf:
                        vf.write(str(version))
            except Exception as e:
                print(f"[VersionManager] チェックサムの控えを書けませんでした: {e}")
                self._discard(sha_part)
                self._discard(ver_part)
                self._discard(part_path)
                return None

            # 最終名にする直前にも中止を見る。控えを書いている間に押された
            # 中止を取りこぼすと、やはり検証済みの更新として公開されてしまう。
            if cancel_check is not None and cancel_check():
                print("[VersionManager] ダウンロードを中止しました")
                self._discard(sha_part)
                self._discard(ver_part)
                self._discard(part_path)
                return None

            # 3つそろって初めて最終名にする。
            # 消してから改名していたときは、その隙に別の受信が失敗すると
            # 検証済みだった ZIP まで失われた。
            # 同じ版を取り直すときは、既にある組をいったん退避名へ移してから
            # 置き換え、途中で失敗したら戻す。以前は失敗すると既存の組まで
            # 無条件に消しており、既存のファイルに触れる前の失敗（最終名の
            # ZIP を別の NetBelt がハッシュしている等）でも、使えていた
            # 検証済みの更新が失われていた。退避名は .part で終え、
            # 取り残されても cleanup_old_updates が拾えるようにする。
            moves = [(part_path, zip_path), (sha_part, zip_path + '.sha256')]
            if version:
                moves.append((ver_part, zip_path + '.version'))
            # 同じ版のダウンロード 2 本が同時にここへ来ると、互いの組を退避したり、
            # 失敗の後始末で相手が置いた最終名を消したりする。実測では、片方が
            # 成功を返したのに ZIP が無く控えだけが残った（同じプロセスの中で
            # 600 回中 4 回、別プロセス 2 本で 60 回中 2 回）。同じプロセスの中は
            # ロックで、別の NetBelt とは更新フォルダの目印で 1 本ずつにする。
            with _finalize_lock(zip_path), \
                    _cross_process_finalize(zip_path) as owned:
                # ロックを待っている間に押された中止も拾う。手前の確認は
                # ロックを取る前なので、待たされた分だけ見落としが生じる。
                # 実測（tests/test_update_cancel_during_finalize_lock.py）:
                # 待ちの間に中止しても最終名で公開され、次回起動時に
                # 「未適用の更新」として提示された。まだ何も動かしていない
                # ので、捨てるのは今回の .part 3 つだけでよい。
                if cancel_check is not None and cancel_check():
                    print("[VersionManager] ダウンロードを中止しました")
                    self._discard(sha_part)
                    self._discard(ver_part)
                    self._discard(part_path)
                    return None

                # 別の NetBelt が同じ最終名を確定している間は、待っても
                # 取れなければ失敗として返す。ここで進むと、両方が成功を
                # 返したのに ZIP が残らない形になりうる。
                if not owned:
                    print(f"[VersionManager] {FINALIZE_BUSY_MESSAGE}")
                    self.last_failure = FINALIZE_BUSY_MESSAGE
                    self._discard(sha_part)
                    self._discard(ver_part)
                    self._discard(part_path)
                    return None

                stash = part_path[:-len('.part')] + '.prev.part'
                saved = []   # (退避名, 元の名前)
                placed = []  # 今回置いた最終名
                try:
                    for _, dst in moves:
                        if os.path.exists(dst):
                            kept = stash + dst[len(zip_path):]
                            os.replace(dst, kept)
                            saved.append((kept, dst))
                    for src, dst in moves:
                        os.replace(src, dst)
                        placed.append(dst)
                except Exception as e:
                    # 中途半端な組は「未適用の更新」として毎回弾かれ続けるだけ
                    # なので、今回の分は残さず、以前の組を元へ戻す。
                    print(f"[VersionManager] 更新ファイルを確定できませんでした: {e}")
                    for leftover in placed + [part_path, sha_part, ver_part]:
                        self._discard(leftover)
                    for kept, dst in saved:
                        try:
                            os.replace(kept, dst)
                        except Exception as e2:
                            print(f"[VersionManager] 以前の更新ファイルを戻せませんでした: {e2}")
                            self._discard(kept)
                    return None

                for kept, _ in saved:
                    self._discard(kept)
            return zip_path
        
        except Exception as e:
            # 中止の abort() が下のソケットを閉じると、受信が旗を見るより先に
            # 読み取りが失敗してここへ来る。利用者が止めただけなので障害と書かない
            if cancel_check is not None and cancel_check():
                print("[VersionManager] ダウンロードを中止しました")
            else:
                print(f"[VersionManager] ダウンロードエラー: {self._redact(e)}")
            # 受信中に切れた場合、ここまでは書きかけが残ったままだった。
            # get_pending_update_files は .zip しか拾わないので掃除にも
            # かからず、利用者が再試行しない限り temp に居座り続ける。
            # 書きかけの控え（.part.sha256 / .part.version）も同じ扱い。
            if part_path:
                for suffix in ('', '.sha256', '.version'):
                    self._discard(part_path + suffix)
            return None
        finally:
            self._response = None
    
    @staticmethod
    def pending_version(zip_path: str) -> Optional[str]:
        """ダウンロード時に控えた版を返す（無ければ None）"""
        try:
            with open(zip_path + '.version', encoding='ascii') as f:
                return f.read().strip() or None
        except Exception:
            return None

    def is_verified_update(self, zip_path: str) -> bool:
        """適用前に、ダウンロード時の検証を通ったファイルかを確かめる。

        傍らの .sha256 と実ファイルのハッシュを突き合わせる。控えが無い、
        あるいは一致しないものは適用しない（未検証のZIPが適用される経路を残さない）。
        """
        side = zip_path + '.sha256'
        try:
            if not os.path.exists(side):
                print(f"[VersionManager] 検証記録がありません: {os.path.basename(zip_path)}")
                return False
            with open(side, encoding='ascii') as f:
                expected = (f.read() or '').strip().split()[0].lower()
            if len(expected) != 64:
                return False
            return self._sha256_of(zip_path).lower() == expected
        except Exception as e:
            print(f"[VersionManager] 検証記録の確認に失敗: {e}")
            return False

    def verify_before_apply(self, zip_path: str,
                            expected_version: Optional[str] = None) -> Optional[str]:
        """updater を起動する直前に、更新ファイルをもう一度確かめる

        候補を選んだ時点と、利用者が確認ダイアログを閉じた時点の間には
        間がある。その間に ZIP が消えたり、別の版へ差し替わったりしうる
        （NetBelt を二重に起動しているときなど）。適用の直前にもう一度
        見ないと、見せた内容と違うものがそのまま展開される。

        更新ダイアログからの適用と、起動時の未適用更新の適用が同じ確認を
        通るように、ここへまとめる。

        Args:
            zip_path: 適用しようとしている更新ファイル
            expected_version: 利用者へ見せた版（省略時は版を確かめない）

        Returns:
            問題が無ければ None。あれば利用者へ見せる文言
        """
        if not zip_path or not os.path.exists(zip_path):
            return "更新ファイルが見つかりません。"
        if not self.is_verified_update(zip_path):
            return ("ダウンロードした更新ファイルが、表示していた内容と\n"
                    "一致しません。もう一度ダウンロードしてください。")
        if expected_version and self.pending_version(zip_path) != expected_version:
            return ("ダウンロードした更新ファイルが、表示していた内容と\n"
                    "一致しません。もう一度ダウンロードしてください。")
        return None

    def stage_for_apply(self, zip_path: str,
                        expected_version: Optional[str] = None):
        """適用の直前に、あとから差し替えられない写しを用意する。

        verify_before_apply が通ってから updater.bat が Expand-Archive で
        開き直すまでには間がある（updater.bat は NetBelt が終わるのを待つ。
        実測で約3.0〜3.5秒）。渡しているのはパス文字列だけで、写しもロックも
        取っていなかったため、その間に同じ利用者の権限で動く別プロセスが
        更新フォルダの「版ごとの決まった名前」の ZIP を別の有効な ZIP へ
        置き換えると、.sha256 と一致しないバイト列がそのまま展開・
        インストールされ、しかも「更新が完了しました」と表示された。

        確かめたバイト列と展開されるバイト列を同じものにする。名前を
        推測できない写しを作り、その写し自身をもう一度 verify_before_apply へ
        かけ、通ったら写しのパスを updater.bat へ渡す。写している最中に
        元が差し替えられた場合は、写しと控えが食い違うのでここで止まる。

        写しの置き場は元と同じ更新フォルダで、そこへ書ける相手（＝同じ
        利用者の権限で既にコードを実行できている相手）は、フォルダを列挙
        すれば写しの名前も知れる。そのため updater.bat へは控えたハッシュも
        渡し、展開の直前にもう一度突き合わせる（launch_updater の説明を参照）。

        元の ZIP はここでは消さない（updater.bat が消すのは渡した写しの
        ほう）。当たらなかったときに手元から失わせないためで、残ったぶんは
        cleanup_old_updates が24時間で片付ける。

        Args:
            zip_path: 適用しようとしている更新ファイル
            expected_version: 利用者へ見せた版（省略時は版を確かめない）

        Returns:
            (updater.bat へ渡すパス, 問題の文言)。
            問題があれば (None, 文言)
        """
        problem = self.verify_before_apply(zip_path, expected_version)
        if problem:
            return None, problem

        staged = None
        try:
            fd, staged = tempfile.mkstemp(
                prefix='%s-apply-' % APP_NAME, suffix='.zip',
                dir=os.path.dirname(os.path.abspath(zip_path)))
            os.close(fd)
            shutil.copyfile(zip_path, staged)
            for suffix in ('.sha256', '.version'):
                if os.path.exists(zip_path + suffix):
                    shutil.copyfile(zip_path + suffix, staged + suffix)
        except OSError as e:
            print(f"[VersionManager] 更新ファイルの写しを作れませんでした: {e}")
            if staged:
                self._discard_staged(staged)
            return None, ("更新の準備ができませんでした。\n"
                          "空き容量を確かめて、もう一度お試しください。")

        problem = self.verify_before_apply(staged, expected_version)
        if problem:
            self._discard_staged(staged)
            return None, problem
        return staged, None

    @staticmethod
    def recorded_sha256(zip_path: str) -> Optional[str]:
        """傍らの .sha256 に控えた値を返す（無い・壊れていれば None）。"""
        try:
            with open(zip_path + '.sha256', encoding='ascii') as f:
                value = (f.read() or '').strip().split()[0].lower()
        except Exception:
            return None
        if len(value) != 64 or value.strip('0123456789abcdef'):
            return None
        return value

    def _discard_staged(self, staged: str) -> None:
        """用意しかけた写しを、控えごと片付ける。"""
        for suffix in ('', '.sha256', '.version'):
            self._discard(staged + suffix)

    def launch_updater(self, updater_path: str, staged_path: str,
                       app_path: str) -> None:
        """stage_for_apply が作った写しを渡して updater.bat を起動する。

        起動できなかったとき（updater_command がパスを拒んだ・Popen の失敗）は、
        写しを控えごと片付けてから例外を投げ直す。以前は呼び出し側が理由を
        表示して戻るだけで、失敗のたびに配布 ZIP 1 個分の写しが更新フォルダに
        溜まり、検証記録つきの .zip として未適用の更新の候補にも並んでいた。
        起動元の 2 箇所（更新ダイアログと起動時の未適用更新）が同じここを
        通るので、片方だけ直る形にならない。

        ダウンロード時に控えた SHA-256 も渡す。写しを作ってから updater.bat が
        Expand-Archive で開き直すまでには間があり、更新フォルダへ書ける相手は
        その写しも置き換えられる。実測（検査役 cx5j-check-release の
        p5_staged_swap.py）: 写しだけを別の有効な ZIP へ置き換えると、
        updater.bat は渡されたパスを開くだけだったので、控えと食い違う中身が
        そのまま据わり「更新が完了しました」まで出た。控えが無い・壊れている
        ときは渡さない（updater.bat はこれまでどおり展開する）。
        """
        try:
            # リストで渡すと、パスの , や = で引数が途中で切れる
            # （updater_command の説明を参照）
            subprocess.Popen(
                updater_command(updater_path, staged_path, app_path,
                                self.recorded_sha256(staged_path)),
                creationflags=subprocess.CREATE_NEW_CONSOLE,
                env=updater_env())
        except Exception:
            self._discard_staged(staged_path)
            raise

    def get_pending_update_files(self) -> list:
        """
        未適用の更新ファイルをリストアップ
        
        Returns:
            ZIPファイルのパスのリスト
        """
        if not os.path.exists(self.UPDATE_DIR):
            return []
        
        pending_files = []
        
        try:
            for filename in os.listdir(self.UPDATE_DIR):
                if filename.endswith('.zip'):
                    file_path = os.path.join(self.UPDATE_DIR, filename)
                    pending_files.append(file_path)
        except Exception as e:
            print(f"[VersionManager] 未適用ファイル確認エラー: {e}")
        
        return pending_files
    
    def cleanup_old_updates(self, max_age_hours: int = 24) -> int:
        """
        古い更新ファイルを削除
        
        Args:
            max_age_hours: 削除する最大経過時間（時間）
        
        Returns:
            削除したファイル数
        """
        deleted_count = 0
        current_time = datetime.now().timestamp()
        max_age_seconds = max_age_hours * 3600
        
        for zip_path in self.get_pending_update_files():
            try:
                file_age = current_time - os.path.getmtime(zip_path)
                
                if file_age > max_age_seconds:
                    os.remove(zip_path)
                    print(f"[VersionManager] 古い更新ファイルを削除: {zip_path}")
                    deleted_count += 1
                    # 検証を通った ZIP の隣には .sha256 と .version がある。
                    # ZIP だけ消すと孤児として残り続ける（適用したときは
                    # updater.bat が3つとも消すので、適用しなかったぶんが
                    # 溜まる）。
                    for suffix in ('.sha256', '.version'):
                        self._discard(zip_path + suffix)
            except Exception as e:
                print(f"[VersionManager] ファイル削除エラー: {e}")

        # 書きかけ (.part) も片付ける。get_pending_update_files は
        # 「適用できる更新」を返す口なので、未検証の断片をそこへ混ぜる
        # わけにはいかない（検証を通っていないものを適用してしまう）。
        # 掃除だけはここで面倒を見る。まだ書いている最中かもしれないので、
        # ZIP と同じく古くなったものだけを対象にする。
        # 書きかけの傍らの控え（.part.sha256 / .part.version）と、取り直しの
        # 退避名（.prev.part とその控え）も同じ扱い。確定の途中でプロセスが
        # 終わると残り、'.part' だけを見ていた以前は控えが残り続けていた。
        # 確定の目印（.finalizing）と、引き取り・後始末の改名先
        # （.finalizing.<印>.stale）もここで見る。kill されると contextmanager の
        # finally が走らず、どちらも 0 バイトのまま残る（実測: 48 時間前の
        # 日付で置いても cleanup_old_updates(24) の消した数は 0）。同じ版を二度と
        # 落とさなければ、そのまま居座り続ける。保持期間を過ぎたものだけなので、
        # 今まさに確定している目印（数秒）には当たらない。
        try:
            for filename in os.listdir(self.UPDATE_DIR):
                if not (filename.endswith(('.part', '.part.sha256',
                                           '.part.version', '.finalizing'))
                        or ('.finalizing.' in filename
                            and filename.endswith('.stale'))):
                    continue
                part_path = os.path.join(self.UPDATE_DIR, filename)
                try:
                    if current_time - os.path.getmtime(part_path) > max_age_seconds:
                        os.remove(part_path)
                        print(f"[VersionManager] 置き去りの作業ファイルを削除: {part_path}")
                        deleted_count += 1
                except Exception as e:
                    print(f"[VersionManager] ファイル削除エラー: {e}")
        except Exception as e:
            print(f"[VersionManager] 書きかけの確認エラー: {e}")

        # 本体の ZIP を失った控え（<版>.zip.sha256 / .version）も片付ける。
        # 確定の手順は、取り直しのときに既存の組をいったん退避名へ移す。
        # ZIP だけを退避したところで終わると、控え 2 つが本体の無いまま
        # 残る。名前が '.zip' でも '.part' でもないので、上のどちらの段でも
        # 拾われない（実測: 退避の2回目で終わらせると、48時間前の日付でも
        # <版>.zip.sha256 と <版>.zip.version が残り続けた）。
        # 保持期間を過ぎたものだけを対象にする。確定の最中は、本体が
        # 退避名へ移っている一瞬だけ控えが孤児に見えるため。
        try:
            for filename in os.listdir(self.UPDATE_DIR):
                if not filename.endswith(('.zip.sha256', '.zip.version')):
                    continue
                side_path = os.path.join(self.UPDATE_DIR, filename)
                if os.path.exists(side_path.rsplit('.', 1)[0]):
                    continue
                try:
                    if current_time - os.path.getmtime(side_path) > max_age_seconds:
                        os.remove(side_path)
                        print(f"[VersionManager] 本体の無い検証記録を削除: {side_path}")
                        deleted_count += 1
                except Exception as e:
                    print(f"[VersionManager] ファイル削除エラー: {e}")
        except Exception as e:
            print(f"[VersionManager] 検証記録の確認エラー: {e}")

        return deleted_count
    
    @staticmethod
    def format_file_size(size_bytes: int) -> str:
        """
        ファイルサイズを読みやすい形式に変換
        
        Args:
            size_bytes: バイト数
        
        Returns:
            フォーマットされた文字列（例: "12.5 MB"）
        """
        for unit in ['B', 'KB', 'MB', 'GB']:
            if size_bytes < 1024.0:
                return f"{size_bytes:.1f} {unit}"
            size_bytes /= 1024.0
        return f"{size_bytes:.1f} TB"