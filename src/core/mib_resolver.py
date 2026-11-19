"""
MIB解決機能

OIDを人間が読める名前に変換
"""
import os
import sys
from typing import Dict, Optional


# MIB 解析器の版。抽出・解決の規則を変えたら上げる。mib_cache.json は
# この値も鍵にするので、古い解析器が作ったキャッシュがアプリの更新後に
# そのまま使われることがなくなる。
MIB_PARSER_VERSION = '2026-11-06.1'


def app_dir() -> str:
    """アプリのディレクトリを返す。

    凍結ビルド（NetBelt.exe）なら exe のあるディレクトリ、開発実行なら
    リポジトリの直下。mibs/・custom_mibs.json・mib_cache.json は
    ここを基準に探す。作業ディレクトリ相対で開くと、ショートカットの
    「作業フォルダー」が違うだけで別の（あるいは存在しない）MIB を読み、
    同じ OID が別の名前に解決されるうえ、起動したフォルダに
    mib_cache.json を書き散らす。
    """
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))


def _app_path(name: str) -> str:
    """アプリのディレクトリにある name のパスを返す。

    そこに無く、作業ディレクトリにはあるときだけ、これまでどおり作業
    ディレクトリ側を使う。どちらにも無ければアプリのディレクトリ側。
    """
    primary = os.path.join(app_dir(), name)
    if os.path.exists(primary):
        return primary
    fallback = os.path.abspath(name)
    if os.path.exists(fallback):
        return fallback
    return primary


def _custom_mibs_fingerprint() -> str:
    """custom_mibs.json の中身の指紋（無ければ空文字）。

    mibs/ の定義は custom_mibs.json の名前を親にできるので、そちらを
    直したらキャッシュも作り直す必要がある。mtime ではなく中身を見る。
    コピーで mtime が保たれたり、同じ秒に書き直したりしても取りこぼさない。
    """
    import hashlib
    path = _app_path('custom_mibs.json')
    try:
        with open(path, 'rb') as f:
            return hashlib.sha1(f.read()).hexdigest()
    except OSError:
        return ''


def _mib_file_stamp(path: str) -> dict:
    """mibs/ のファイルが変わったかを見るための印（mtime・大きさ・sha1）。

    mtime だけだと、中身を差し替えても mtime が保たれたとき（固定日時で
    作られた配布アーカイブを展開し直す、mtime を保つコピー）に古い
    キャッシュが使われ続ける（実測）。中身の sha1 まで見る。費用は中身を
    読む分（合成 MIB 45MB・150 ファイルで、キャッシュが効く起動が 0.075 秒
    から 0.11 秒）で、読み込みはバックグラウンドのスレッドで動く。中身を
    読めない（排他ロックなど）ときは sha1 を None にする。
    """
    import hashlib
    stat = os.stat(path)
    try:
        with open(path, 'rb') as f:
            sha1 = hashlib.sha1(f.read()).hexdigest()
    except OSError:
        sha1 = None
    return {'mtime': stat.st_mtime, 'size': stat.st_size, 'sha1': sha1}


class MIBResolver:
    """
    MIB解決クラス
    
    OIDを名前に変換する辞書を管理
    """
    
    def __init__(self):
        self.oid_to_name: Dict[str, str] = {}
        self.name_to_oid: Dict[str, str] = {}
        # 直前の読み込みで mib_cache.json をそのまま使えたか。
        # 読み込み件数の知らせに「（キャッシュ使用）」を付けるかを決める
        self._mib_cache_used = False
        # モジュール名→そのモジュールが宣言している名前。抽出のあいだに
        # 貯めて解決で使う。詳しくは _MIB_LOCAL_NAME を見ること
        self._module_local_names: Dict[str, set] = {}
        # 1.3.1 では読めなかった形で抜き出した定義。詳しくは
        # _extract_mib_definitions を見ること
        self._newly_read_definitions: set = set()
        self._load_default_mibs()
        self._load_custom_mibs()
    
    def _load_default_mibs(self):
        """デフォルトMIBを読み込み"""
        
        # 標準MIB-II
        standard_mibs = {
            # 標準 OID ツリーの起点。iso は ASN.1 の暗黙の根で、どの MIB
            # ファイルにも定義が無い。ここに無いと、利用者が mibs/ へ置いた
            # 標準 MIB の `::= { mib-2 n }` が親を引けず、その MIB の配下が
            # 丸ごと解決できない（知らせるのは標準出力の「0件」だけ）。
            '1': 'iso',
            '1.3': 'org',
            '1.3.6': 'dod',
            '1.3.6.1': 'internet',
            '1.3.6.1.2': 'mgmt',
            '1.3.6.1.2.1': 'mib-2',
            '1.3.6.1.2.1.10': 'transmission',
            '1.3.6.1.3': 'experimental',
            '1.3.6.1.4': 'private',
            '1.3.6.1.4.1': 'enterprises',
            '1.3.6.1.5': 'security',
            '1.3.6.1.6': 'snmpV2',
            # snmpModules は SNMPv2-MIB の MODULE-IDENTITY
            # （snmpMIB ::= { snmpModules 1 }）の親。標準 Trap 名を
            # 引きたい利用者が mibs/ へ SNMPv2-MIB を置いても、これが
            # 無いとその配下が丸ごと解決できない。
            '1.3.6.1.6.3': 'snmpModules',

            # System Group
            '1.3.6.1.2.1.1': 'system',
            '1.3.6.1.2.1.1.1.0': 'sysDescr',
            '1.3.6.1.2.1.1.2.0': 'sysObjectID',
            '1.3.6.1.2.1.1.3.0': 'sysUpTime',
            '1.3.6.1.2.1.1.4.0': 'sysContact',
            '1.3.6.1.2.1.1.5.0': 'sysName',
            '1.3.6.1.2.1.1.6.0': 'sysLocation',
            '1.3.6.1.2.1.1.7.0': 'sysServices',
            
            # Interfaces Group
            '1.3.6.1.2.1.2': 'interfaces',
            '1.3.6.1.2.1.2.1.0': 'ifNumber',
            '1.3.6.1.2.1.2.2': 'ifTable',
            '1.3.6.1.2.1.2.2.1': 'ifEntry',
            '1.3.6.1.2.1.2.2.1.1': 'ifIndex',
            '1.3.6.1.2.1.2.2.1.2': 'ifDescr',
            '1.3.6.1.2.1.2.2.1.3': 'ifType',
            '1.3.6.1.2.1.2.2.1.5': 'ifSpeed',
            '1.3.6.1.2.1.2.2.1.7': 'ifAdminStatus',
            '1.3.6.1.2.1.2.2.1.8': 'ifOperStatus',
            
            # BGP-4 MIB
            '1.3.6.1.2.1.15': 'bgp',
            '1.3.6.1.2.1.15.1': 'bgpVersion',
            '1.3.6.1.2.1.15.2': 'bgpLocalAs',
            '1.3.6.1.2.1.15.3': 'bgpPeerTable',
            '1.3.6.1.2.1.15.3.1': 'bgpPeerEntry',
            '1.3.6.1.2.1.15.3.1.1': 'bgpPeerIdentifier',
            '1.3.6.1.2.1.15.3.1.2': 'bgpPeerState',
            '1.3.6.1.2.1.15.3.1.3': 'bgpPeerAdminStatus',
            '1.3.6.1.2.1.15.3.1.7': 'bgpPeerRemoteAddr',
            '1.3.6.1.2.1.15.3.1.9': 'bgpPeerRemoteAs',
            '1.3.6.1.2.1.15.7': 'bgpTraps',
            '1.3.6.1.2.1.15.7.1': 'bgpEstablished',
            '1.3.6.1.2.1.15.7.2': 'bgpBackwardTransition',
            
            # SNMP Group
            '1.3.6.1.6.3.1.1.4.1.0': 'snmpTrapOID',
            '1.3.6.1.6.3.1.1.4.3.0': 'snmpTrapEnterprise',
            
            # Standard Traps
            '1.3.6.1.6.3.1.1.5.1': 'coldStart',
            '1.3.6.1.6.3.1.1.5.2': 'warmStart',
            '1.3.6.1.6.3.1.1.5.3': 'linkDown',
            '1.3.6.1.6.3.1.1.5.4': 'linkUp',
            '1.3.6.1.6.3.1.1.5.5': 'authenticationFailure',
        }
        
        # デフォルトMIBは標準MIB-IIのみ
        # ベンダー固有MIBは mibs/ ディレクトリにMIBファイルを配置して使用
        self.oid_to_name.update(standard_mibs)
        
        # 逆引き辞書も作成
        self.name_to_oid = {v: k for k, v in self.oid_to_name.items()}
    
    @staticmethod
    def _valid_custom_entries(custom_mibs) -> dict:
        """custom_mibs.json の mibs から、使えるエントリだけを返す。

        custom_mibs.json は利用者が手で書くファイルなので、値が文字列で
        ない（list や数値）ことがある。そのまま辞書へ入れると、逆引きの
        組み立てで例外になった時点で片側だけ更新された状態が残り、
        非文字列の名前が resolve_oid() から返って受け取った側
        （Trap 表の QStandardItem）が Trap 1件ごとに落ちる。

        OID は数字とドットだけ、名前は空でない文字列。外れたものは
        捨てて警告する。
        """
        import re

        if not isinstance(custom_mibs, dict):
            print("[MIBResolver] custom_mibs.json の mibs が辞書ではありません")
            return {}
        valid = {}
        for oid, name in custom_mibs.items():
            if not isinstance(oid, str) or not re.fullmatch(r'\d+(\.\d+)*',
                                                            oid):
                print(f"[MIBResolver] custom_mibs.json の不正なOIDを無視: {oid!r}")
                continue
            if not isinstance(name, str) or not name:
                print(f"[MIBResolver] custom_mibs.json の不正な名前を無視: "
                      f"{oid} -> {name!r}")
                continue
            valid[oid] = name
        return valid

    def _load_custom_mibs(self):
        """カスタムMIBファイルを読み込み（キャッシュ対応）"""
        import json
        import os

        # 1. custom_mibs.jsonを読み込み（アプリのディレクトリ基準）
        custom_mib_file = _app_path('custom_mibs.json')

        if os.path.exists(custom_mib_file):
            try:
                # utf-8-sig: 利用者が手で書くファイルなので、Windows の
                # 編集（メモ帳の「UTF-8 (BOM 付き)」・PowerShell 5.1 の
                # Out-File -Encoding utf8）で BOM が付く。utf-8 のままだと
                # json.load が 'Unexpected UTF-8 BOM' で落ち、下の except が
                # コンソールへ出すだけなので、画面には何も出ないまま利用者が
                # 登録した OID 名が全部消える（実測）。BOM が無ければ utf-8
                # と同じ
                with open(custom_mib_file, 'r', encoding='utf-8-sig') as f:
                    data = json.load(f)
                custom_mibs = self._valid_custom_entries(
                    data.get('mibs', {}) if isinstance(data, dict) else {})

                # カスタムMIBを登録（検証後にまとめて反映する）
                self.oid_to_name.update(custom_mibs)

                # 逆引き辞書を更新
                for oid, name in custom_mibs.items():
                    self.name_to_oid[name] = oid

                print(f"[MIBResolver] カスタムMIB {len(custom_mibs)}件を読み込みました")
            except Exception as e:
                print(f"[MIBResolver] カスタムMIB読み込みエラー: {str(e)}")
        
        # 2. mibsディレクトリからMIBファイルを読み込み（キャッシュ使用、
        #    アプリのディレクトリ基準）
        mibs_dir = _app_path('mibs')
        if os.path.exists(mibs_dir) and os.path.isdir(mibs_dir):
            # キャッシュを使用して高速化
            cached_mibs = self._load_or_update_mib_cache(mibs_dir)
            
            if cached_mibs:
                # キャッシュから登録
                self.oid_to_name.update(cached_mibs)
                for oid, name in cached_mibs.items():
                    self.name_to_oid[name] = oid
                
                # 「（キャッシュ使用）」は、本当にキャッシュをそのまま
                # 使えたときだけ付ける。常に付けていたので、直前に
                # 「キャッシュを保存できません…次の起動でも解析し直します」
                # と出した後でもこれが続き、打ち消していた（実測）。
                # 初回起動（全ファイルを解析した回）でも同じで、起動が
                # 遅い理由を探している利用者に逆のことを伝えていた
                note = '（キャッシュ使用）' if self._mib_cache_used else ''
                print(f"[MIBResolver] MIBファイルから {len(cached_mibs)}件のOIDを読み込みました{note}")

    def _load_or_update_mib_cache(self, mibs_dir: str) -> dict:
        """
        MIBキャッシュを読み込むか、必要に応じて更新

        解析し直さずにキャッシュをそのまま使えたかを self._mib_cache_used に
        残す（呼び出し側が知らせの文言に使う）。

        Args:
            mibs_dir: MIBファイルのディレクトリ

        Returns:
            OID→名前の辞書
        """
        import json
        import os
        
        # キャッシュは読んだ mibs/ の隣（通常はアプリのディレクトリ）に置く。
        # 作業ディレクトリに書くと起動したフォルダへ散らばる
        cache_file = os.path.join(os.path.dirname(mibs_dir), 'mib_cache.json')
        cached_mibs = {}
        cache_needs_update = False
        custom_fingerprint = _custom_mibs_fingerprint()
        
        # キャッシュファイルの読み込み。MIB ファイルの mtime だけを鍵に
        # すると、custom_mibs.json で親の OID を直しても子が古い親の下に
        # 残り、解析器を直しても古い結果が使われ続ける（どちらも実測）。
        if os.path.exists(cache_file):
            try:
                with open(cache_file, 'r', encoding='utf-8') as f:
                    cache_data = json.load(f)
                    cached_files = cache_data.get('files', {})
                    cached_mibs = cache_data.get('mibs', {})
                # 外から書き換えられて files / mibs の型が違うキャッシュは、
                # 読めないキャッシュと同じく作り直す。素通りさせると下の
                # .get が例外になり、内蔵の名前まで毎回解決できなくなる
                if not (isinstance(cached_files, dict)
                        and isinstance(cached_mibs, dict)
                        and all(isinstance(k, str) and isinstance(v, str)
                                for k, v in cached_mibs.items())):
                    raise ValueError('mib_cache.json has an unexpected shape')
                if (cache_data.get('parser') != MIB_PARSER_VERSION
                        or cache_data.get('custom') != custom_fingerprint):
                    cache_needs_update = True
            except:
                cached_files = {}
                cached_mibs = {}
                cache_needs_update = True
        else:
            cached_files = {}
            cache_needs_update = True
        
        # MIBファイルの変更をチェック（mtime・大きさ・中身の sha1）
        current_files = {}
        try:
            filenames = os.listdir(mibs_dir)
        except OSError as e:
            # os.path.exists / os.path.isdir を通った直後でも、一覧その
            # ものが失敗することがある（起動中の mibs/ の入れ替え、同期
            # クライアント、一覧だけを拒否する ACL）。ここで素通りさせると
            # OSError が MIBResolver.__init__ まで上がり、内蔵の標準 MIB
            # まで 1 件も読めなくなる（実測: 画面には何も出ず、標準出力に
            # 「バックグラウンドMIB読み込みエラー」が 1 行出るだけ）。
            # 読めない MIB ファイルと同じように理由を 1 行残し、前回の
            # 解析結果（読めていれば）で続ける。解析し直していないので
            # キャッシュはそのまま、上書きもしない。
            # ただし解析器の版や custom_mibs.json が変わって無効になった
            # キャッシュは使わない（利用者の決定 2026-09-20）。使うと、
            # 古い解析器の誤対応や、直す前の custom_mibs.json の親で決めた
            # 名前が戻る（実測）
            usable = not cache_needs_update
            stale = bool(cached_mibs) and not usable
            print(f"[MIBResolver] mibs フォルダの一覧を取得できません"
                  f"（{e}）。今回は MIB ファイルを読み込まず、"
                  + ("キャッシュも古い（アプリの更新か custom_mibs.json の"
                     "変更の後）ので使いません" if stale else
                     "キャッシュがあればその内容を使います")
                  + "（フォルダを入れ替え中か、アクセス権が無い可能性が"
                  "あります）")
            self._mib_cache_used = usable
            return cached_mibs if usable else {}
        for filename in filenames:
            # 拡張子は大小を無視して判定する。Windows はファイル名の大小を
            # 保持するので、CASE.MIB のように大文字で配布された MIB が
            # 無言で解析からも監視対象からも外れていた（実測）。
            # current_files の鍵は実ファイル名のままにして mtime 比較と
            # ファイルを開く経路は変えない。
            if filename.lower().endswith(('.mib', '.txt', '.my')):
                filepath = os.path.join(mibs_dir, filename)
                # 名前が合っても通常のファイルでないもの（vendor.mib という
                # フォルダなど）は外す。開けないので「読めなかったファイル」に
                # なり、キャッシュに記録されないまま起動のたびに全ファイルを
                # 解析し直していた（実測）
                if not os.path.isfile(filepath):
                    # os.path.isfile は壊れたリンクや MAX_PATH を超える
                    # パスでも False になる。フォルダ以外の理由で外れた
                    # ものは、名前が合っているのに黙って消えて見えるので
                    # 名前を 1 行出す。フォルダは利用者にできることが
                    # 無いので、これまでどおり黙って外す
                    if not os.path.isdir(filepath):
                        print(f"[MIBResolver] {filename} はファイルとして"
                              f"開けないので読み込みから外します"
                              f"（壊れたリンク、またはパスが長すぎる"
                              f"可能性があります）")
                    continue
                try:
                    stamp = _mib_file_stamp(filepath)
                except OSError as e:
                    # 一覧に出たあと os.stat までの間に消える・読めなく
                    # なることがある（ウイルス対策の隔離、起動中の
                    # mibs/ の入れ替え、同期クライアント）。ここで
                    # 素通りさせると FileNotFoundError が
                    # MIBResolver.__init__ まで上がり、生き残っている
                    # MIB まで 1 件も読めなくなる（実測: 画面には何も
                    # 出ず、標準出力に「バックグラウンドMIB読み込み
                    # エラー」が 1 行出るだけ）。読めない MIB と同じ
                    # ように理由を 1 行残して外し、残りで続ける
                    print(f"[MIBResolver] {filename} の情報を取得でき"
                          f"ません（{e}）。このファイルは読み込みから"
                          f"外します（読み込み中に消えた、またはアクセス"
                          f"できなくなった可能性があります）")
                    continue
                cached = cached_files.get(filename)
                if (stamp['sha1'] is None and isinstance(cached, dict)
                        and cached.get('mtime') == stamp['mtime']
                        and cached.get('size') == stamp['size']):
                    # 今は中身を読めない（排他ロックなど）が、日時と大きさは
                    # 記録どおり。これまでどおり前回の解析結果を使う
                    stamp = cached
                current_files[filename] = stamp

                # キャッシュと比較
                if filename not in cached_files or cached != stamp:
                    cache_needs_update = True
        
        # ファイルが削除された場合もキャッシュ更新
        if set(cached_files.keys()) != set(current_files.keys()):
            cache_needs_update = True
        
        # キャッシュ更新が必要な場合
        if cache_needs_update:
            print(f"[MIBResolver] MIBファイルを解析中...")
            cached_mibs = {}
            
            # ファイルをまたぐ参照があるので、まず全ファイルから定義を集め、
            # そのあとでまとめて解決する。ベンダー MIB は親ノードを別ファイル
            # (Cisco なら CISCO-SMI.my の ciscoMgmt) で定義するのが普通で、
            # 1 ファイルずつ閉じて解決すると、そこにぶら下がる定義が全滅する。
            all_definitions = []
            per_file = {}
            unread = set()
            # 解析し直すたびに取り直す（前回の mibs/ の名前を残さない）
            self._module_local_names = {}
            self._newly_read_definitions = set()
            for filename in current_files.keys():
                filepath = os.path.join(mibs_dir, filename)
                try:
                    definitions = self._extract_mib_definitions(filepath)
                    per_file[filename] = definitions
                    all_definitions.extend(definitions)
                except Exception as e:
                    # 読めなかったファイルは files に記録しない。記録すると
                    # 次の起動で mtime が一致して欠けたキャッシュが使われる
                    unread.add(filename)
                    # 読めるようになったら取り戻すために毎回解析し直すので、
                    # そのことと止め方を伝える
                    print(f"[MIBResolver] {filename} を読めません（{e}）。"
                          f"このファイルの定義は使われず、読めるようになるまで"
                          f"起動のたびに MIB をすべて解析し直します。止めるには、"
                          f"このファイルを読めるようにする（アクセス権や、"
                          f"他のアプリがロックしていないかを確かめる）か、"
                          f"mibs フォルダから取り除いてください")

            cached_mibs = self._resolve_definitions(all_definitions)
            resolved_names = set(cached_mibs.values())
            for filename, definitions in per_file.items():
                got = sum(1 for d in definitions if d[0] in resolved_names)
                print(f"[MIBResolver] {filename}: {got}件")
            
            # キャッシュファイルに保存
            try:
                cache_data = {
                    'parser': MIB_PARSER_VERSION,
                    'custom': custom_fingerprint,
                    'files': {name: stamp
                              for name, stamp in current_files.items()
                              if name not in unread},
                    'mibs': cached_mibs
                }
                with open(cache_file, 'w', encoding='utf-8') as f:
                    json.dump(cache_data, f, indent=2, ensure_ascii=False)
                print(f"[MIBResolver] キャッシュを更新しました")
            except Exception as e:
                # 読めない MIB ファイルと同じ考えで、何が起きているか・
                # 次の起動でもやり直すこと・止め方を伝える。例外だけだと、
                # 書き込めない場所へ Portable 版を置いた利用者に、起動が
                # 毎回遅い理由も直し方も分からない
                print(f"[MIBResolver] キャッシュを保存できません（{e}）。"
                      f"解析した結果は今回の起動でしか使われず、次の起動でも"
                      f"MIB をすべて解析し直します。止めるには、"
                      f"{cache_file} へ書き込めるようにする（アクセス権や、"
                      f"同じ名前のフォルダ・読み取り専用のファイルが無いかを"
                      f"確かめる）か、書き込める場所へアプリを移してください")

        # 解析し直したときは、保存できたかに関わらずキャッシュは使っていない
        self._mib_cache_used = not cache_needs_update
        return cached_mibs
    
    # MIB から拾う定義。現代の MIB はモジュールの根を MODULE-IDENTITY で
    # 定義するので、これを見ないと単一ファイルで完結していても根が解決できず、
    # その配下（Trap が実際に運ぶ通知 OID を含む）が丸ごと落ちる。
    #
    # 名前と親は mib-2 / my-root のようにハイフンを含む（標準 MIB の親は
    # ほぼ全部 mib-2）ので [\w-]+ で拾う。\w+ だと mib-2 が名前 '2' になる。
    #
    # 定義の本体（型キーワードから ::= まで）は、自分の ::= と、別の
    # 定義が始まる行を越えない。最短一致の .*? に任せると、右辺が
    # { 名前 数字 } の形でない（{ x 0 1 } のような複数添字）とき、そこで
    # 止まれずに次の定義の ::= まで伸びて、隣の OID を黙って奪ったうえ
    # 隣の定義を消す。IMPORTS の直後に並ぶ MODULE-IDENTITY も
    # 「名前 MODULE-IDENTITY」に見えるので、同じ理由で根を飲み込む。
    # 右辺を読めない定義（_parse_oid_value を見ること）は、その定義だけ
    # 落とす。
    #
    # ただし「別の定義が始まる行」に節キーワードの行を混ぜてはいけない。
    # `SYNTAX OBJECT IDENTIFIER` は「名前 OBJECT IDENTIFIER」の形なので、
    # 素直に書くと OBJECT-TYPE の本体がその行で打ち切られ、snmpTrapOID /
    # sysObjectID のような標準 MIB の定義が丸ごと抽出から落ちる。節の
    # キーワード（SYNTAX / WRITE-SYNTAX など）は全部大文字なのに対し、
    # 定義の名前は ASN.1 の値定義なので大文字だけということはない。
    # そこで「先頭の語が全部大文字」の行は定義の始まりとみなさない。
    _MIB_DEFINITION_KEYWORDS = (
        r'(?:OBJECT\s+IDENTIFIER|OBJECT-TYPE|NOTIFICATION-TYPE'
        r'|MODULE-IDENTITY|OBJECT-IDENTITY|OBJECT-GROUP|NOTIFICATION-GROUP'
        r'|MODULE-COMPLIANCE|AGENT-CAPABILITIES|TRAP-TYPE|TEXTUAL-CONVENTION)'
    )
    # 名前と型キーワードの間の空白。実 MIB は名前だけを行に置くことが
    # あるので、抽出の開始（`([\w-]+)\s+<キーワード>`）と同じく改行を
    # 1 つ許す。ここだけ `[ \t]+` に狭めていたため、IMPORTS 節の直後の
    # 根が改行で割れていると境界が見えず、IMPORTS から始まった一致が
    # その根の `::=` まで伸びて偽の名前を登録していた（実測）。
    # `\s+` にせず改行 1 つに限るのは、空行をまたいで別の定義まで
    # 届かないようにするため。
    _MIB_NAME_GAP = r'(?:[ \t]+|[ \t]*\r?\n[ \t]*)'
    _MIB_DEFINITION_BODY = (
        r'(?:(?!::=)(?!\n[ \t]*(?![A-Z][A-Z0-9-]*' + _MIB_NAME_GAP
        + r')[\w-]+' + _MIB_NAME_GAP
        + _MIB_DEFINITION_KEYWORDS + r'\b).)*?'
    )
    # 右辺 `{ … }` の中身。`{ 親 添字 }` だけでなく、複数添字
    # （`{ aRoot 0 1 }`）とラベル付きフルパス（`{ iso(1) org(3) …
    # 65001 }`）も読む（_parse_oid_value）。`{ 親 添字 }` しか読まずに
    # いたので、実 MIB にあるこれらの宣言は OID が決まらず、その子が
    # 内蔵表・custom_mibs.json・よそのモジュールの同名を親にして、標準や
    # 他社の OID に自社の名前が付いた（実測: 自社の木に置いた system の
    # 子が標準 sysName の 1.3.6.1.2.1.1.5 に付いた）
    _MIB_ASSIGNMENT = r'::=\s*\{([^{}]*)\}'
    # 右辺の添字 1 つぶん: ラベル付きの `iso(1)`・裸の数字・裸の名前
    _MIB_OID_COMPONENT = (r'\s*(?:([A-Za-z][\w-]*)\s*\(\s*(\d+)\s*\)'
                          r'|(\d+)|([A-Za-z][\w-]*))')
    # 先頭にラベル付きで来たときだけ、OID の根からの数字とみなすラベル
    _MIB_ROOT_LABELS = ('iso', 'ccitt', 'itu-t', 'joint-iso-ccitt',
                        'joint-iso-itu-t')

    @classmethod
    def _parse_oid_value(cls, text: str):
        """右辺 `{ … }` の中身を (親の名前, 添字, ラベル付きか) にする。
        読めなければ None。

        { aRoot 0 1 } → ('aRoot', '0.1', False)、{ mib-2 x(26) 4 } →
        ('mib-2', '26.4', True)、{ iso(1) org(3) 6 } → ('', '1.3.6', True)。
        親 '' は「根から数字だけで書いた OID」。2 つ目以降に裸の名前が来る
        形（{ a b 1 }）は OID にならないので読まない（これまでどおり、その
        定義だけ落とす）。ラベル付きか＝`x(26)` の形の添字が 1 つでも
        あったか。1.3.1 は { 親 番号 } しか読めなかったので、{ system sn(5) }
        のような 1 段も 1.3.1 には無かった宣言として扱う（_resolve_definitions）
        """
        import re

        component = re.compile(cls._MIB_OID_COMPONENT)
        parent, numbers, pos = '', [], 0
        has_label = False
        text = text.rstrip()
        while pos < len(text):
            match = component.match(text, pos)
            if match is None:
                return None
            label, labeled, number, bare = match.groups()
            has_label = has_label or labeled is not None
            if labeled is not None and not (
                    pos == 0 and label not in cls._MIB_ROOT_LABELS):
                numbers.append(labeled)
            elif number is not None:
                numbers.append(number)
            elif pos == 0:
                parent = label or bare
            else:
                return None
            pos = match.end()
        if not numbers:
            return None
        return parent, '.'.join(numbers), has_label

    # 定義の名前。全部大文字の語は名前として認めない。ASN.1 の値参照は
    # 小文字で始まるので、IMPORTS / EXPORTS のような節のキーワードが
    # 定義の名前になること自体が誤り。起点を `([\w-]+)` のまま何でも
    # 通していたため、IMPORTS 節の直後に根があり、名前と型キーワードが
    # 2 行以上離れていると（間に空行や、まるごとコメントの行がある形）、
    # `IMPORTS` から始まった一致がその根の `::=` まで伸びて、企業 OID に
    # `IMPORTS` という名前が付いていた（実測）。名前と型キーワードの
    # 間の許容（_MIB_NAME_GAP）を広げ続けるのではなくここで弾くので、
    # 折り返しの形に依存しない。
    # 大文字の規則だけでは足りない。正規表現は 1 文字ずつ位置を
    # ずらして試すので、全部大文字の語を弾いたあとにその語の途中から
    # 始め直し、切れ端を名前として登録していた（実測: PDU-1 が '-1'、
    # SNMP-TARGET が '-TARGET'、IEEE8021-PAE が '8021-PAE'。親が解決
    # できる形なら、企業 OID に切れ端の名前が実際に付く）。偽名の
    # 経路も全部大文字の語に限らず、IMPORTS 節の `FROM SNMPv2-TC` の
    # ように小文字を含むモジュール名はそのまま名前になっていた
    # （実測）。そこで大文字の規則に頼らず、名前を行頭に錨で留める。
    # 定義の名前は必ず行頭（字下げのみ可）から始まるので、語の途中
    # や行の途中から始め直せなくなる。左の境界を `\b` ではなく
    # `(?![\w-])` で見るのは、`-` の直後にも境界が立つため。
    # 行頭の錨は re.MULTILINE が無いと死ぬ（_MIB_DEFINITION_PATTERNS
    # の finditer には付いている。_MIB_LOCAL_NAME の findall 側にも
    # 渡すこと）。
    _MIB_NAME = r'^[ \t]*(?![A-Z][A-Z0-9-]*(?![\w-]))([\w-]+)'
    _MIB_DEFINITION_PATTERNS = (
        _MIB_NAME + r'\s+OBJECT\s+IDENTIFIER\s*' + _MIB_ASSIGNMENT,
        # 型キーワードから ::= までは「コロンを含まない並び」ではない。
        # 実 MIB はほぼ必ず DESCRIPTION を持ち、そこへ RFC 参照や URL を
        # 書くので、[^:]* にすると本文にコロンが出た時点で定義ごと
        # 取りこぼす。
        _MIB_NAME + r'\s+OBJECT-TYPE\b' + _MIB_DEFINITION_BODY
        + _MIB_ASSIGNMENT,
        _MIB_NAME + r'\s+NOTIFICATION-TYPE\b' + _MIB_DEFINITION_BODY
        + _MIB_ASSIGNMENT,
        _MIB_NAME + r'\s+MODULE-IDENTITY\b' + _MIB_DEFINITION_BODY
        + _MIB_ASSIGNMENT,
        # ベンダー MIB は中間ノードを OBJECT-IDENTITY で置くことが多い。
        # 拾わないと、その節も配下も丸ごと解決できない。
        _MIB_NAME + r'\s+OBJECT-IDENTITY\b' + _MIB_DEFINITION_BODY
        + _MIB_ASSIGNMENT,
    )
    # SMIv1 の Trap（RFC 1215）。`ENTERPRISE 親 … ::= 番号` の Trap は
    # 親の下の 0.番号 として届く（RFC 3584 の v1→v2 変換。pysnmp も同じ
    # OID を snmpTrapOID に置く）。拾わないと、SMIv1 のベンダー Trap が
    # 'acme.0.7' のように番号のまま出る（実測）
    _MIB_TRAP_TYPE = (_MIB_NAME + r'\s+TRAP-TYPE\s+ENTERPRISE\s+([\w-]+)'
                      + _MIB_DEFINITION_BODY + r'::=\s*(\d+)')
    # そのモジュールが宣言している名前。上の抽出は右辺を読めない宣言
    # （`::= { a b 1 }` のように 2 つ目以降に裸の名前がある形。1.3.1 までは
    # 複数添字の `::= { aRoot 0 1 }` もここに入った）を定義の一覧から
    # 落とす。落ちた名前を「このモジュールには無い」とみなすと、全
    # モジュール共通の表にある別モジュールの同名が親になり、その子が
    # よその名前空間へ入る（実測: A-MIB の aAlarm が B-MIB の
    # 1.3.6.1.4.1.2222.1 に登録され、B ベンダーの OID で来た Trap に他社の
    # 名前が出た）。OID を決められなくても「名前 + 型キーワード」の並びは
    # 残るので、そちらから宣言の有無だけを拾う。
    _MIB_LOCAL_NAME = (_MIB_NAME + r'\s+(?:OBJECT\s+IDENTIFIER|OBJECT-TYPE'
                       r'|NOTIFICATION-TYPE|MODULE-IDENTITY'
                       r'|OBJECT-IDENTITY)\b')
    # 前の定義を閉じる `}` と同じ行から始まる定義（実 MIB の DS3-MIB.my:
    # `ds3Conformance 1 } ds3Compliances OBJECT`）。名前は行頭に錨で
    # 留めてあるので、そのままでは拾えない（1.3.1 で v1.3.0 から後退した。
    # 実測: ds3Compliances と、同じ書き方の MIB ではその配下が名前なし）。
    # 錨を外すと語の途中や `FROM SNMPv2-TC` からの始め直しが戻り、正規
    # 表現も重くなるので、この `}` の後ろにだけ改行を差し込んでから抽出
    # する。起点は `}` だけで、全部大文字の語は _MIB_NAME と同じく弾く。
    # こうして拾った定義は 1.3.1 には無かったので、解決では複数添字などと
    # 同じく 1.3.1 では読めなかった形として扱う（_resolve_definitions の
    # preset の説明を見ること）
    _MIB_DEFINITION_AFTER_BRACE = (
        r'\}(?=[ \t]*(?![A-Z][A-Z0-9-]*(?![\w-]))[\w-]+\s+'
        r'(?:OBJECT\s+IDENTIFIER|OBJECT-TYPE|NOTIFICATION-TYPE'
        r'|MODULE-IDENTITY|OBJECT-IDENTITY|TRAP-TYPE)\b)')

    @staticmethod
    def _blank_comments_and_strings(text: str) -> str:
        """コメントと文字列の中身を空白にして返す。

        定義は生のテキストに正規表現を掛けて拾う。DESCRIPTION の中や
        `--` コメントの中に `::= { x n }` と書いてあると、そこで一致が
        止まって偽の親を記録する。コメントアウトされた
        `-- old OBJECT-TYPE` が起点になって次の本物の定義を飲むこともある
        （ベンダー MIB は廃止したオブジェクトをこの形で残す）。
        先に中身を消しておけば、どちらも起こらない。

        文字列は閉じる `"` まで。コメントは `--` から行末まで、または
        同じ行の次の `--` まで（ASN.1 の規則）。文字列の中の `--` は
        コメントではない。改行は残す。
        """
        out = []
        i, n = 0, len(text)
        while i < n:
            ch = text[i]
            if ch == '"':
                j = text.find('"', i + 1)
                if j == -1:
                    j = n
                out.append('"')
                out.append(''.join('\n' if c == '\n' else ' '
                                   for c in text[i + 1:j]))
                out.append('"')
                i = j + 1
            elif ch == '-' and text.startswith('--', i):
                j = i + 2
                while j < n and text[j] != '\n':
                    if text.startswith('--', j):
                        j += 2
                        break
                    j += 1
                out.append(' ' * (j - i))
                i = j
            else:
                out.append(ch)
                i += 1
        return ''.join(out)

    @staticmethod
    def _ends_with_end(text: str, pos: int) -> bool:
        """text の pos の直前が（空白と BOM を除いて）`END` で終わるか。

        コメントの中の BOM を連結の区切りとみなしてよいかの判定に使う。
        text はコメント・文字列を空白にしたもの（位置は元のまま）なので、
        由来を書いたコメントの直前は `STATUS current` などで終わって END に
        ならず、連結の境目だけが END で終わる。

        以前は「直前の BOM からこの位置までに END があるか」を区間で
        見ていたため、2 方向に外れていた（どちらも実測）。1 ファイルに
        並んだ 2 つ目以降のモジュールの中に由来コメントがあると、前の
        モジュールの END が区間に入って区切ってはいけない場所で区切り、
        区切りの BOM が 2 つ続くと区間が空になって区切れなかった。
        pos には呼び出し側が「空白でも BOM でもない最後の文字の次の
        位置」を渡す（_normalize_module_boms が前へ進めるカーソル）。
        そこまで来ていれば直前は必ず実テキストなので、ここでの歩きは
        0 歩で終わる。生の BOM の位置を渡すと、コメントが空白に
        なっているファイルでは 1 個あたり O(n) 歩き、全体が O(n^2)
        になる（実測: 215KB・BOM 4000 個で 16.5 秒）。
        """
        bom = chr(0xFEFF)
        j = pos
        while j > 0 and (text[j - 1].isspace() or text[j - 1] == bom):
            j -= 1
        # END の手前が語の続き（fooEND）でないことまで見る
        return (j >= 3 and text[j - 3:j] == 'END'
                and (j == 3 or not (text[j - 4].isalnum()
                                    or text[j - 4] in '_-')))

    @classmethod
    def _normalize_module_boms(cls, raw: str) -> str:
        """本文に残る BOM（U+FEFF）を、1 文字ずつ改行か空白へ置き換えて返す。

        BOM 付きの MIB を `copy /b A.my+B.my` のように生のまま連結すると、
        A.my に末尾の改行が無ければ `END` の直後に次の BOM が来る。見出しを
        探す正規表現は行頭の BOM しか読み飛ばせないので、そのままでは
        モジュールを区切れず、同じ名前が後勝ちで混ざる（実測: A の Trap が
        B の enterprise の下に付いた）。そこで、直後にモジュールの見出しが
        続く BOM を改行へ置き換える。

        ただし置き換えを本文の見た目だけで決めると、`--` コメントの中の
        `<BOM>NAME DEFINITIONS` でコメントが切れ、その残りが生きたコードに
        なる（実測: 由来を書いたコメントの中の見出しで、直後の定義が区間
        ごと打ち切られて解決できなくなった）。コメント・文字列の中の BOM は、
        その行の残りがモジュールの見出しちょうど（連結したファイルの先頭が
        そのまま続く形）で、かつ「その BOM の直前の実テキストが END で
        終わっている」ときだけ区切りとして扱う。連結の境目は必ず直前の
        ファイルの END の後ろに空白とコメントしか無いのに対し、由来を書いた
        コメントはモジュールの途中にあるので、この 1 点で分けられる。

        見出しにならない BOM は空白にする。どちらも 1 文字→1 文字なので、
        あとで位置を使う処理がずれない。
        """
        import re

        bom = chr(0xFEFF)
        positions = [m.start() for m in re.finditer(bom, raw)]
        if not positions:
            return raw
        # コメント・文字列の中身は空白になるので、ここに BOM が残っていれば
        # 「コメントの外の BOM」。先頭の 1 つだけなら調べるまでもない
        masked = (raw if positions == [0]
                  else cls._blank_comments_and_strings(raw))
        # コメントの外: 見出しを探す _MIB_MODULE_HEADER と同じ広さで見る
        outside = re.compile(r'[ \t' + bom + r']*[\w-]+[\s' + bom
                             + r']+DEFINITIONS\b')
        # コメント・文字列の中: 行の残りが見出しちょうどのときだけ。
        # 広さはコメントの外と揃える。ここだけ 1 行に収まる見出ししか
        # 認めていなかったので、見出しを折り返した MIB が末尾コメントの
        # 後ろに連結されると区切れず、全部が 1 つのモジュールに混ざった
        # （実測: B-MIB の Trap が C-MIB の配下に付いた）。行末ちょうどの
        # 縛りだけは残すので、`::= { bogus 9 }` が続く幽霊の見出しは弾ける
        inside = re.compile(
            r'[ \t]*[\w-]+[\s' + bom + r']+DEFINITIONS\s*::=\s*BEGIN'
            r'[ \t]*(?:--[^\r\n]*)?\r?$', re.MULTILINE)
        out = []
        prev = 0
        # 空白でも BOM でもない最後の文字の次の位置。positions は
        # 昇順なので、masked を 1 回だけ前へ進めながらこれを覚えて
        # おけば、BOM ごとに後ろへ歩き直さずに済む。後ろ向きに歩いて
        # いたときは、BOM 入りの由来コメントの間に実テキストが無い
        # ファイル（コメントは空白になっている）で 1 個あたり O(n) に
        # なり、全体が O(n^2) だった（実測: 215KB・BOM 4000 個で
        # 16.5 秒。BOM の間に実テキストがある同じ大きさの形は 0.027 秒）
        solid = 0
        scan = 0
        for i in positions:
            while scan < i:
                ch = masked[scan]
                if not (ch.isspace() or ch == bom):
                    solid = scan + 1
                scan += 1
            if masked[i] == bom:
                split = outside.match(raw, i + 1) is not None
            else:
                # 直前のモジュールが閉じているか。詳しくは
                # _ends_with_end と docstring を見ること
                split = (inside.match(raw, i + 1) is not None
                         and cls._ends_with_end(masked, solid))
            out.append(raw[prev:i])
            out.append('\n' if split else ' ')
            prev = i + 1
        out.append(raw[prev:])
        return ''.join(out)

    # モジュール名。`FOO-MIB DEFINITIONS ::= BEGIN` の FOO-MIB。
    # 行頭の BOM（U+FEFF）も空白と同じく読み飛ばす。BOM 付きの MIB を
    # 連結すると各モジュールの先頭に BOM が残り、見出しを見落として
    # 複数のモジュールが 1 つに混ざる（実測）。utf-8-sig で開いても
    # 消えるのはファイル先頭の BOM だけなので、ここで許す。
    # 読み込み時に BOM は改行へ正規化してあるので、ここに残る BOM は
    # もう無いはずだが、この式だけを使う経路が増えても壊れないよう残す。
    _MIB_MODULE_HEADER = r'^[ \t\ufeff]*([\w-]+)\s+DEFINITIONS\b'

    def _extract_mib_definitions(self, filepath: str) -> list:
        """
        MIBファイルから (名前, 親の名前, 添字, モジュール名) を抜き出す

        ここでは OID へ解決しない。親が別のファイルで定義されていることが
        普通にあるため、解決は全ファイルを読み終えてからまとめて行う。

        モジュール名は `X DEFINITIONS ::= BEGIN` の X（見出しが複数ある
        ファイルは、その定義が書かれた区間の X）。無いファイルは
        ファイル名をモジュール名の代わりにする（ファイル単位の名前空間）。

        Args:
            filepath: MIBファイルのパス

        Returns:
            (名前, 親の名前, 添字, モジュール名) のリスト

        Raises:
            OSError: ファイルを読めなかったとき
        """
        import re

        definitions = []
        try:
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                raw = f.read()
            # 本文に残る BOM（U+FEFF）を、連結の区切り（改行）か無害な
            # 空白へ振り分ける。詳しくは _normalize_module_boms を見ること
            raw = self._normalize_module_boms(raw)
            content = self._blank_comments_and_strings(raw)
            # 1 ファイルに複数のモジュールを連結して配る MIB があるので、
            # 見出しの位置ごとに本文を区切り、区間ごとにそのモジュール名を
            # 付ける。ファイル全体に最初の見出しの名前を付けると、2 つの
            # モジュールが同じ名前を定義したとき同じモジュールの同名として
            # 後勝ちになり、片方の子がもう一方の親に付く（実測）。最初の
            # 見出しより前は、これまでどおり最初のモジュールに含める。
            headers = list(re.finditer(self._MIB_MODULE_HEADER, content,
                                       re.MULTILINE))
            if headers:
                bounds = ([0] + [h.start() for h in headers[1:]]
                          + [len(content)])
                sections = [(h.group(1), content[bounds[i]:bounds[i + 1]])
                            for i, h in enumerate(headers)]
            else:
                sections = [(os.path.basename(filepath), content)]
            # そのモジュールが宣言している名前。抽出できた定義だけでは
            # なく「名前 + 型キーワード」の並びからも集める。詳しくは
            # _MIB_LOCAL_NAME を見ること
            local_names = getattr(self, '_module_local_names', None)
            if local_names is None:
                # __init__ を通さずに作った（検証用の __new__）ときの保険
                local_names = self._module_local_names = {}
            # 1.3.1 では読めなかった形で抜き出した定義（ラベル付きの添字と、
            # `}` の直後から始まる定義）。解決で 1.3.1 の 1 段と区別する
            # （_resolve_definitions の preset の説明を見ること）
            newly_read = getattr(self, '_newly_read_definitions', None)
            if newly_read is None:
                newly_read = self._newly_read_definitions = set()
            for module, text in sections:
                # `}` の直後から始まる定義を行頭へ。詳しくは
                # _MIB_DEFINITION_AFTER_BRACE を見ること。差し込んだ改行の
                # 次（その定義の行頭）の位置を覚えて印を付ける
                breaks = [m.end() for m in re.finditer(
                    self._MIB_DEFINITION_AFTER_BRACE, text)]
                after_brace = {end + i + 1 for i, end in enumerate(breaks)}
                if breaks:
                    text = '\n'.join(text[a:b] for a, b in zip(
                        [0] + breaks, breaks + [len(text)]))
                local_names.setdefault(module, set()).update(
                    re.findall(self._MIB_LOCAL_NAME, text,
                               re.MULTILINE))
                for pattern in self._MIB_DEFINITION_PATTERNS:
                    # DOTALL が要る。定義は複数行にまたがるので、`.` が改行を
                    # 拾わないと型キーワードから ::= まで届かない
                    for match in re.finditer(pattern, text,
                                             re.MULTILINE | re.DOTALL):
                        value = self._parse_oid_value(match.group(2))
                        if value is not None:
                            definition = (match.group(1), value[0], value[1],
                                          module)
                            definitions.append(definition)
                            if value[2] or match.start() in after_brace:
                                newly_read.add(definition)
                for match in re.finditer(self._MIB_TRAP_TYPE, text,
                                         re.MULTILINE | re.DOTALL):
                    definitions.append((match.group(1), match.group(2),
                                        '0.' + match.group(3), module))
        except OSError:
            # 読めなかった（排他ロック・ACL など）ことは空の結果にせず、
            # 呼び出し側へ返す。空で返すと解析済みとして mtime ごと
            # キャッシュに記録され、読めるようになっても再解析されない。
            raise
        except Exception as e:
            print(f"[MIBResolver] MIBファイル解析エラー: {str(e)}")

        return definitions

    def _resolve_definitions(self, definitions: list) -> dict:
        """
        (名前, 親の名前, 添字, モジュール名) の並びを OID へ解決する

        親が別のファイルで定義されていることがあるので、解決が進まなく
        なるまで繰り返す。一度で終える（＝読んだ順に解決する）と、親が
        後ろのファイルにある定義が os.listdir() の順しだいで落ちる。

        親は同じモジュールの定義を優先する。名前→OID を全モジュール共通の
        1 枚にすると、2 つの MIB が同じ名前（例: 両方に shared）を自分の
        根の下に定義したとき後に書いた方だけが残り、もう一方の子がよその
        親に付く（実測: 2 つの Trap が互いの enterprise に入れ替わった）。
        同じモジュールに親の定義があるのにまだ解決していなければ、よその
        同名を使わずに次の回を待つ。同じモジュールに無い親（IMPORTS）は
        これまでどおりモジュールをまたいで探す。

        「次の回を待つ」は、1 件も進まない回が来るまで続ける。そこで
        初めて 1 回だけよその同名を借りることを許し、進んだらまた自分の
        モジュール優先へ戻す。借用を遅らせずに 1 回目から許すと、抽出の
        順（_MIB_DEFINITION_PATTERNS が種類ごとに finditer するので
        ファイル内の順とは違う）しだいで、自分のモジュールの親がまだ
        未解決のうちに内蔵表の同名で子が確定してしまう。確定した子は
        本当の親が決まっても再計算されない（実測: ベンダーの alarm が
        1.3.6.1.4.1.65001.1.99 ではなく標準 system 配下の
        1.3.6.1.2.1.1.99 に入り、mib_cache.json にも残った）。

        借用を許した回の中でも、その回に残っている定義が親になる名前は
        借りない。1 回の回は残りをリストの順に 1 パスするだけなので、
        これが無いと同じ誤確定がその 1 回の中で起きる（実測: 深さ 2 の鎖
        mib-2 → vendorRoot → system → alarm で、根の vendorRoot が借用
        待ちのあいだに alarm が内蔵の system を借り、
        1.3.6.1.2.1.9999.1.99 ではなく 1.3.6.1.2.1.1.99 になった）。
        借りるのは鎖の根——残りのどれも親にならない側——だけで、進んだら
        借用をまた禁じるので、残りは次の回に自分のモジュールの親で決まる。
        同じパスの中で先に親が決まった子はそのまま解決するので、回数は
        増えない。

        「同じモジュールにあるか」は、抽出できた定義だけでなく
        _MIB_LOCAL_NAME で集めた宣言も見る。そのモジュールの宣言が抽出から
        落ちていると（右辺を読めない宣言）、よその同名が親になって子が別
        ベンダーの名前空間へ入るため（実測）。宣言はあるが OID が決まらない
        親の子は、最後まで解決しないまま残る。利用者の決定（2026-09-20）に
        より、どのモジュールの親か確定できないときは名前を付けず OID の
        まま出す。諦めた件数は標準出力へ 1 行知らせる。

        諦めるのは「よそのモジュールが同名を宣言している」＝本当に
        曖昧なときだけ。宣言があって自分のモジュールで決まらないだけで
        止めると、決定の範囲を超えて曖昧でない親まで捨てる。宣言の有無は
        _MIB_LOCAL_NAME で見るので、抽出できない右辺（複数添字の
        `::= { aRoot 0 1 }`、ラベル付きフルパスの
        `::= { iso(1) org(3) ... 65001 }`）で宣言された節がこの網に入り、
        実 MIB がそのまま当たっていた（実測: SMI 自身の internet が
        抽出から落ちて directory / transmission / snmpDomains が消え、
        custom_mibs.json にベンダー根を置いた一式ではベンダーの木が
        丸ごと消えて、Trap の名前が 'alarmRaised' から 'acme.2.4.2' に
        なった）。曖昧でなければ標準表 / custom_mibs.json / IMPORTS の
        値をこれまでどおり使う。1.3.2 からはこれらの右辺も読む
        （_parse_oid_value）ので、その宣言の OID は自分の右辺で決まり、
        よその同名を借りる場面そのものが無い。

        残る制限: 2 つのモジュールが同じ名前を定義し、第三のモジュールが
        その一方を IMPORTS しているとき、IMPORTS を見ていないのでどちらを
        指すか決められず、後に解決した方になる。「後に解決した方」は
        os.listdir() が返すファイルの順と、その定義が何回目の回で解決した
        かで決まるので、同じ mibs/ でも環境によって結果が変わる。しかも
        結果は mib_cache.json に残るので、一度ずれるとキャッシュを
        作り直すまでそのまま使われる。IMPORTS 節（`IMPORTS ... FROM
        <MODULE>;`）を解析して名前ごとに参照先モジュールを持たない限り、
        ここは直らない。曖昧になったこと自体も知らせていない。1.3.1 では
        読めなかった宣言（1 段でない右辺・ラベル付きの添字・`}` の直後から
        始まる定義）とその子孫は、この候補を増やさないように扱う（preset の
        説明を見ること）。

        Args:
            definitions: (名前, 親の名前, 添字, モジュール名) のリスト。
                親の名前が '' のものは、添字が根からの OID

        Returns:
            解決できた OID→名前 の辞書（同名でも別 OID なら両方残る）
        """
        known = dict(self.name_to_oid)
        declared = {}
        for name, _, _, module in definitions:
            declared.setdefault(module, set()).add(name)
        # 抽出から落ちた宣言（複数添字の右辺など）も「そのモジュールの
        # 宣言」として数える。詳しくは _MIB_LOCAL_NAME を見ること
        local_names = getattr(self, '_module_local_names', {})
        for module in declared:
            declared[module] |= local_names.get(module, set())
        # 名前→その名前を宣言しているモジュールの数。「よそのモジュールも
        # 同じ名前を宣言しているか」を、declared の全モジュールを走らずに
        # 引けるようにする。走査していたときは
        # 回数 x 未解決の定義数 x モジュール数 になり、実 MIB の書き方
        # （親が後ろにある＝1 回目の回では未解決）でそのまま効いた
        # （実測: 400 モジュール 24400 定義の解決が 11.2 秒、3000
        # モジュールの mibs/ の冷えた解析が 8.3 秒）。下の 2 か所は
        # どちらも `parent in declared[module]` が真の場所なので、
        # 件数 2 以上＝よそのモジュールも宣言している、と同値
        declaring = {}
        for _module_names in declared.values():
            for _declared_name in _module_names:
                declaring[_declared_name] = (
                    declaring.get(_declared_name, 0) + 1)
        # 1.3.1 では OID が決まらなかった宣言（fresh）は、同じ名前の候補が
        # ほかにある（内蔵表か custom_mibs.json にある、または別のモジュール
        # も宣言している）とき、よそのモジュールから名前で引く known へ
        # 入れない。fresh は、右辺が 1.3.1 の 1 段（{ 親 番号 }）でない宣言
        # （複数添字・ラベル付きの添字・SMIv1 の Trap。1.3.1 までは抽出
        # できなかった形）と、親が fresh な宣言（子孫まで）。IMPORTS を見ない
        # ので、候補が 2 つ以上あると取り込んだ側の子は後に決まった方に
        # 付く（この関数の説明の「残る制限」）。1.3.1 で決まらなかった宣言が
        # その候補に加わると、1.3.1 で正しく付いていた名前がよその木へ移る
        # （実測: 他社の foo ::= { xRoot 5 1 } があると、Y-MIB の foo を
        # 取り込んだ zLeaf が他社の 1.3.6.1.4.1.1111.5.1.7 に付いた。他社の
        # linkDown TRAP-TYPE があると、内蔵の linkDown の子が他社の Trap の
        # 下に付いた。右辺の形だけを見ていたときは、ラベル付きの根の下に
        # 1 段で置いた system ::= { acmeRoot 9 } が known に入り、SNMPv2-MIB
        # の system を取り込んだ zAlarm が 1.3.6.1.4.1.777.9.99 に付いた）。
        # 自分のモジュールの子の親（in_module）には、これまでどおり使う。
        # { 親 x(26) } も 1.3.1 では読めなかったので、1 段でも fresh に数える
        # （実測: { acmeRoot sys(9) } で置いた system が known に入り、上と
        # 同じく zAlarm が自社の木に付いた）。`}` の直後から始まる定義も
        # 1.3.1 は抜き出さなかったので同じ（実測: `… { enterprises 888 }
        # interfaces … ::= { bxRoot 2 }` の行があると、IF-MIB の interfaces を
        # 取り込んだ bzLeaf が 1.3.6.1.4.1.888.2.50 に付いた）
        preset = set(known)
        newly_read = getattr(self, '_newly_read_definitions', None) or ()
        # fresh な宣言の (モジュール, 名前) と、known の値が fresh な宣言
        # から来た名前。子が fresh かを親から引く
        fresh_in_module = set()
        fresh_known = set()
        # 借用で決まった宣言（子孫まで）の (モジュール, 名前) と、known の値が
        # そうした宣言から来た名前。その下の 1.3.1 では読めなかった形の子は
        # 解決しない（借用の説明を見ること）。後者が無いと、よそのモジュール
        # が取り込んだ親では借用の印が消える（実測: M-MIB の借用で決まった
        # acmeX ::= { system 4 } を取り込んだ N-MIB の { acmeX 6 1 } が、
        # 標準の 1.3.6.1.2.1.1.4.6.1 に付いた）
        borrowed = set()
        borrowed_known = set()
        in_module = {}
        resolved = {}
        pending = list(definitions)
        # よそのモジュール・内蔵表の同名を親にしてよい回か。
        # 自分のモジュールの親が決まる見込みがある間は False
        borrow = False

        while pending:
            still_pending = []
            progressed = False
            # 借用を許す回でも、この回に残っている定義が親になる名前は
            # 借りない。1 回の回は pending をリストの順に 1 パスするだけ
            # なので、これが無いと、パスの後ろで決まる自モジュールの親を
            # 待たずに、前の方の子が内蔵の同名で確定する（実測: 深さ 2 の
            # 鎖の根が借用待ちのとき、alarm が 1.3.6.1.2.1.9999.1.99 では
            # なく標準 system 配下の 1.3.6.1.2.1.1.99 に入った）。鎖の根
            # ——残りのどれも親にならない側——だけが借り、進んだら borrow を
            # また禁じるので、残りは次の回に自分のモジュールの親で決まる
            awaiting = set()
            if borrow:
                for _pending_name, _, _, _pending_module in pending:
                    awaiting.add((_pending_module, _pending_name))
            for name, parent, index, module in pending:
                # 自分の右辺が 1.3.1 では読めなかった形か（preset の説明）
                new_form = not parent or '.' in index or (
                    bool(newly_read)
                    and (name, parent, index, module) in newly_read)
                parent_fresh = False
                parent_borrowed = False
                if parent == 'enterprises':
                    parent_oid = '1.3.6.1.4.1'
                elif parent == '':
                    # 根から数字だけで書いた右辺（ラベル付きフルパスなど）
                    parent_oid = ''
                elif parent in declared[module]:
                    parent_oid = in_module.get(module, {}).get(parent)
                    parent_fresh = (module, parent) in fresh_in_module
                    parent_borrowed = (module, parent) in borrowed
                    if (parent_oid is None and borrow
                            and not new_form
                            and (module, parent) not in awaiting
                            and declaring.get(parent, 0) < 2):
                        # よそのモジュールに同名が無い＝曖昧ではない。
                        # 標準表 / custom_mibs.json / IMPORTS の値を
                        # これまでどおり使う。ただし 1.3.1 と同じ 1 段の
                        # 子だけ。ここへ来る親は宣言があるのに OID が
                        # 決まらない節（右辺を読めない { a b 1 } など）で、
                        # 1.3.2 から抜き出す複数添字・ラベル付きの子と
                        # TRAP-TYPE（添字 0.N）にまで借用を広げない（実測:
                        # 自社が読めない右辺で宣言した system の
                        # { system 5 1 } が標準の 1.3.6.1.2.1.1.5.1 に、
                        # { system sn(5) } が 1.3.6.1.2.1.1.5 に付いた）。
                        # 借りて決まった子の下（子孫まで）の新しい形の子も
                        # 解決しない。解決すると借用を広げたのと同じになる
                        # （実測: { system 4 } の下の { acmeSingle 6 1 } が
                        # 標準の 1.3.6.1.2.1.1.4.6.1 に付いた）
                        parent_oid = known.get(parent)
                        parent_fresh = parent in fresh_known
                        parent_borrowed = True
                else:
                    parent_oid = known.get(parent)
                    parent_fresh = parent in fresh_known
                    parent_borrowed = parent in borrowed_known
                if parent_oid is None or (new_form and parent_borrowed):
                    still_pending.append((name, parent, index, module))
                    continue
                oid = f"{parent_oid}.{index}" if parent_oid else index
                # 1.3.1 では決まらなかった宣言か（preset の説明を見ること）
                fresh = new_form or parent_fresh
                if not fresh or (name not in preset
                                 and declaring.get(name, 0) < 2):
                    known[name] = oid
                    if fresh:
                        fresh_known.add(name)
                    else:
                        fresh_known.discard(name)
                    if parent_borrowed:
                        borrowed_known.add(name)
                    else:
                        borrowed_known.discard(name)
                if fresh:
                    fresh_in_module.add((module, name))
                else:
                    fresh_in_module.discard((module, name))
                if parent_borrowed:
                    borrowed.add((module, name))
                else:
                    borrowed.discard((module, name))
                in_module.setdefault(module, {})[name] = oid
                resolved[oid] = name
                progressed = True
            if not progressed:
                if not borrow:
                    # 自分のモジュールの親はもう決まらない。ここで
                    # 初めて、よその同名を借りることを許す
                    borrow = True
                    pending = still_pending
                    continue
                # これ以上どれも解決できない（親がどこにも無い）
                break
            # 進んだ＝自分のモジュールの親が決まりつつある。
            # 借用はまた禁じて、次の回も自モジュールを優先する
            borrow = False
            pending = still_pending

        # 残ったもののうち、よそのモジュールの同名を親にすれば解決できた
        # ものの数。利用者の決定（2026-09-20）により、どのモジュールの親か
        # 確定できないときは名前を付けずに OID のまま出すので、ここは
        # 「黙って捨てた件数」になる。判断に使った条件と件数を 1 行残す。
        # よその同名は known だけでなく解決済みの名前からも探す。1 段で
        # ない右辺の宣言は known に入れないことがある（preset の説明）ので、
        # known だけを見ると、よその同名が複数添字で決まっているときに
        # 知らせが消える
        named = set(resolved.values()) if pending else set()
        gave_up = sum(1 for _, parent, _, module in pending
                      if parent != 'enterprises' and parent in declared[module]
                      and (parent in known or parent in named)
                      and declaring.get(parent, 0) > 1)
        if gave_up:
            print(f"[MIBResolver] 親の名前を自分のモジュールで解決できない"
                  f"定義が {gave_up}件ありました。同じ名前が別のモジュールに"
                  f"もありますが、どちらの親か決められないので、この定義は"
                  f"解決せず OID のまま表示します（よその名前が付くのを"
                  f"避けるため）")

        return resolved


    def resolve_oid(self, oid: str) -> str:
        """
        OIDを名前に変換
        
        完全一致がない場合は、部分一致で名前を構築
        例: 1.3.6.1.4.1.9.9.41.1.2.3.1.5.1 -> clogHistMsgText.1
        
        Args:
            oid: OID文字列
        
        Returns:
            解決された名前、または元のOID
        """
        # 完全一致チェック
        if oid in self.oid_to_name:
            return self.oid_to_name[oid]
        
        # 部分一致で最長マッチを探す。登録済みの OID より深い前方部分は
        # 辞書に載りえないので、その段数から削り始める（全段から削ると、
        # 毎回 join し直すので段数の二乗になり、Trap に載った数万段の
        # OID 1 つで GUI スレッドが 10 秒ほど固まった）
        parts = oid.split('.')
        for i in range(min(len(parts), self._max_oid_depth()), 0, -1):
            partial_oid = '.'.join(parts[:i])
            if partial_oid in self.oid_to_name:
                # 残りの部分をインデックスとして追加
                remaining = '.'.join(parts[i:])
                if remaining:
                    return f"{self.oid_to_name[partial_oid]}.{remaining}"
                else:
                    return self.oid_to_name[partial_oid]
        
        # 解決できない場合は元のOIDを返す
        return oid
    
    def _max_oid_depth(self) -> int:
        """oid_to_name のキーの最大段数（表が変わったときだけ数え直す）

        表の差し替え（別の dict）と、キーの追加・削除（件数の変化）で
        数え直す。
        """
        table = self.oid_to_name
        cached = getattr(self, '_depth_cache', None)
        if cached is None or cached[0] is not table or cached[1] != len(table):
            depth = max((k.count('.') + 1 for k in table), default=0)
            cached = self._depth_cache = (table, len(table), depth)
        return cached[2]

    def resolve_name(self, name: str) -> Optional[str]:
        """
        名前をOIDに変換
        
        Args:
            name: MIB名
        
        Returns:
            OID文字列、または None
        """
        return self.name_to_oid.get(name)
    
    def add_custom_mib(self, oid: str, name: str):
        """
        カスタムMIBを追加
        
        Args:
            oid: OID文字列
            name: MIB名
        """
        self.oid_to_name[oid] = name
        self.name_to_oid[name] = oid
    
    def load_mib_file(self, filepath: str):
        """
        MIBファイルを読み込み（将来の拡張用）
        
        Args:
            filepath: MIBファイルのパス
        """
        # TODO: MIBファイルのパース実装
        pass
    
    def get_all_names(self):
        """登録されているすべてのMIB名を取得"""
        return sorted(self.name_to_oid.keys())


# グローバルインスタンス
_resolver = None

def get_resolver() -> MIBResolver:
    """MIBResolverのシングルトンインスタンスを取得"""
    global _resolver
    if _resolver is None:
        _resolver = MIBResolver()
    return _resolver