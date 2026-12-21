"""
日本公式エネルギー統計・電力調査統計・設備容量 共通取得・パースモジュール
========================================================================
以下の統計データを保護マージ付きで power_data/jp_stats/ へ自動蓄積する。

1. 資源エネルギー庁「総合エネルギー統計」（e-Stat 00551010・自動取得）
   - 1990〜最新確報年度のエネルギーバランス表（通常表 .xlsx）
   - 一次エネルギー国内供給 (PJ)
   - 全電源の発電電力量 (GWh)：事業用・自家用・自家用売電（逆潮流）・純自家消費・
     太陽光（事業用/自家用/家庭）・風力・水力・地熱・原子力・廃棄物・電力回収・火力他
   - 最終エネルギー消費 (PJ) および電力化率 (%)

2. 資源エネルギー庁「総合エネルギー統計補足調査」（e-Stat 00551011・自動取得）
   - 2016〜最新年度の電気事業者 電源別 発電端／所内用／送電端電力量 (GWh)

3. Ember 日本統計（電力調査統計・IEAベース・自動取得）
   - 月次 電源別発電電力量 (GWh, 2018-04〜最新月)
   - 年次 電源別発電電力量 (GWh, 1985〜最新年) ＆ 電源別設備容量 (GW, 2000〜最新年)

4. 資源エネルギー庁「電力調査統計」ローカルExcel一括取り込み（任意・power_data/meti_ep002/）
   - 1-1-YYYY*.xlsx: 月次・年度末 発電設備容量 (GW)
   - 2-1-YYYY*.xlsx: 月次・年度 電源別発電実績 (GWh)
   - jikahatsuYYYY.xlsx: 年度 自家用発電所 設備容量 (GW) ＆ 発電実績 (GWh)
"""

from __future__ import annotations

import io
import json
import re
import time
import unicodedata
from pathlib import Path

import openpyxl
import pandas as pd
import requests
import xlrd

import power_core as core

JP_STATS_DIR = core.SAVE_DIR / 'jp_stats'
LOCAL_EP002_DIR = core.SAVE_DIR / 'meti_ep002'

ESTAT_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'Accept': '*/*',
}

EMBER_MONTHLY_URL = 'https://files.ember-energy.org/public-downloads/generation/outputs/release_generation_monthly_global.csv'
EMBER_YEARLY_URL = 'https://files.ember-energy.org/public-downloads/generation/outputs/release_generation_yearly_global.csv'


def _to_float(v) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        if pd.isna(v):
            return None
        return float(v)
    s = str(v).strip().replace(',', '').replace(' ', '').replace('\u3000', '')
    if not s or s in ('-', '―', '…', 'X', 'x', '***', 'nan', 'None'):
        return None
    try:
        return float(s)
    except Exception:
        return None


def _norm_txt(v) -> str:
    if v is None:
        return ''
    s = unicodedata.normalize('NFKC', str(v))
    return re.sub(r'\s+', '', s).strip()


def _safe_merge_table(csv_path: Path, new_df: pd.DataFrame, index_col: str) -> tuple[str, dict]:
    """既存CSVを保護しつつ、行・列単位でマージして原子的に書き出す。"""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    new_df = new_df.copy()
    if new_df.empty:
        return 'empty', {'rows': 0}

    new_df = new_df.sort_index()
    if csv_path.exists():
        try:
            old_df = pd.read_csv(csv_path, index_col=index_col)
            old_df.index = old_df.index.astype(new_df.index.dtype)
            # 既存行を保護しつつ新しい値で更新
            combined = new_df.combine_first(old_df).sort_index()
            if len(combined) < len(old_df):
                return 'protected_kept', {'old_rows': len(old_df), 'new_rows': len(new_df)}
            changed = not combined.round(3).equals(old_df.reindex_like(combined).round(3))
            if not changed:
                return 'unchanged', {'rows': len(combined)}
        except Exception:
            combined = new_df
    else:
        combined = new_df

    combined.index.name = index_col
    tmp = csv_path.with_suffix('.csv.tmp')
    combined.to_csv(tmp, encoding='utf-8-sig')
    tmp.replace(csv_path)
    return 'updated', {'rows': len(combined)}


# ══════════════════════════════════════════════════════════
# 1. 総合エネルギー統計（e-Stat 00551010・年次 1990〜最新年度）
# ══════════════════════════════════════════════════════════

def _discover_estat_stte_ids(sess: requests.Session) -> dict[int, str]:
    """e-Stat 00551010 から年度別「エネルギーバランス表 YYYY年度」通常表の stat_infid を取得。"""
    found: dict[int, str] = {}
    for page in range(1, 6):
        url = (
            f'https://www.e-stat.go.jp/stat-search/files'
            f'?page={page}&layout=dataset&toukei=00551010&tstat=000001024835'
        )
        r = core._request_with_retry('GET', url, headers=ESTAT_HEADERS, timeout=30, max_retries=3, session=sess)
        html = r.text
        items = re.findall(r'stat_infid=(\d+)[^>]*>(.*?)</a>', html, re.S)
        if not items:
            break
        page_hits = 0
        for sid, txt in items:
            t = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', txt)).strip()
            m = re.match(r'^エネルギーバランス表\s+(\d{4})年度$', t)
            if m:
                yr = int(m.group(1))
                if yr not in found:
                    found[yr] = sid
                    page_hits += 1
        if page_hits == 0 and page >= 3:
            break
    return found


def _parse_stte_workbook(raw_bytes: bytes, fy: int) -> dict | None:
    """総合エネルギー統計（通常表 .xlsx）から主要指標（PJ / GWh）を抽出する。"""
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
    try:
        orig_name = next((s for s in wb.sheetnames if '固有単位' in s), None)
        ener_name = next((s for s in wb.sheetnames if 'ｴﾈﾙｷﾞｰ単位' in s or 'エネルギー単位' in s), None)
        if not orig_name or not ener_name:
            return None

        def load_code_matrix(sname: str) -> tuple[dict[str, int], dict[str, list]]:
            ws = wb[sname]
            col_map: dict[str, int] = {}
            row_map: dict[str, list] = {}
            for r_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if r_idx <= 5:
                    for c_idx, val in enumerate(row):
                        if val is not None:
                            sv = str(val).strip()
                            if sv.startswith('$') and sv not in col_map:
                                col_map[sv] = c_idx
                if r_idx >= 15 and row:
                    rc = str(row[0]).strip() if row[0] is not None else ''
                    if rc.startswith('#') and rc not in row_map:
                        row_map[rc] = list(row)
            return col_map, row_map

        oc, orow = load_code_matrix(orig_name)
        ec, erow = load_code_matrix(ener_name)

        def val(cmap, rmap, rcode, ccode, default=0.0) -> float:
            if rcode not in rmap or ccode not in cmap:
                return default
            ci = cmap[ccode]
            row = rmap[rcode]
            if ci >= len(row):
                return default
            v = _to_float(row[ci])
            return v if v is not None else default

        # ── 一次エネルギー国内供給 (PJ = TJ / 1000) ──
        p_coal = (val(ec, erow, '#190000', '$0100') + val(ec, erow, '#190000', '$0200')) / 1000.0
        p_oil = (val(ec, erow, '#190000', '$0300') + val(ec, erow, '#190000', '$0400')) / 1000.0
        p_gas = val(ec, erow, '#190000', '$0500') / 1000.0
        p_nuc = val(ec, erow, '#190000', '$1100') / 1000.0
        p_hyd = val(ec, erow, '#190000', '$0800') / 1000.0
        p_sol = val(ec, erow, '#190000', '$N110') / 1000.0
        p_wnd = val(ec, erow, '#190000', '$N120') / 1000.0
        p_bio = val(ec, erow, '#190000', '$N130') / 1000.0
        p_geo = val(ec, erow, '#190000', '$N160') / 1000.0
        p_unuse = val(ec, erow, '#190000', '$1000') / 1000.0
        p_tot = val(ec, erow, '#190000', '$1400') / 1000.0

        # ── 発電電力量 (固有単位表: 10^6 kWh = GWh) ──
        # 事業用発電（揚水除く）:
        #   2016年度以降は #240000 = #241000(揚水除く) + #242000(揚水・負値)
        #   2015年度以前は #240000 = #241000(一般) + #245000(外部/卸・PPS) + #242000(揚水・負値)
        # よって全年度共通で #240000 - min(0, #242000) が「揚水除く事業用発電計」となる。
        gen_util_net = val(oc, orow, '#240000', '$1200')
        pump_loss = min(0.0, val(oc, orow, '#242000', '$1200'))
        gen_util = gen_util_net - pump_loss
        if gen_util <= 0:
            gen_util = val(oc, orow, '#241000', '$1200')
        gen_auto = val(oc, orow, '#250000', '$1200')
        gen_tot = gen_util + gen_auto
        # 自家用→事業用への逆潮流・売電振替（#240000 の $1230 が負値で表現される）
        auto_export = abs(min(0.0, val(oc, orow, '#240000', '$1230')))
        auto_pure_self = max(0.0, gen_auto - auto_export)
        gen_home_auto = max(0.0, val(oc, orow, '#259990', '$1200'))
        gen_mfg_auto = max(0.0, val(oc, orow, '#252000', '$1200'))

        # 電源別（固有単位表 $N111 等は #240000/#250000 の投入として負値、#190000 が正値）
        sol_util = abs(val(oc, orow, '#240000', '$N111'))
        sol_auto = abs(val(oc, orow, '#250000', '$N111'))
        sol_home = abs(val(oc, orow, '#259990', '$N111'))
        sol_tot = sol_util + sol_auto
        if sol_tot <= 0:
            sol_tot = max(0.0, val(oc, orow, '#190000', '$N111'))

        wnd_tot = abs(val(oc, orow, '#240000', '$N120')) + abs(val(oc, orow, '#250000', '$N120'))
        hyd_tot = abs(val(oc, orow, '#240000', '$0800')) + abs(val(oc, orow, '#250000', '$0800'))
        geo_tot = abs(val(oc, orow, '#240000', '$N161')) + abs(val(oc, orow, '#250000', '$N161'))
        nuc_tot = abs(val(oc, orow, '#240000', '$1100')) + abs(val(oc, orow, '#250000', '$1100'))
        waste_tot = abs(val(oc, orow, '#240000', '$N221')) + abs(val(oc, orow, '#250000', '$N221'))
        recov_tot = abs(val(oc, orow, '#240000', '$N253')) + abs(val(oc, orow, '#250000', '$N253'))

        # 火力（石炭・LNG・石油・バイオマス火力等の合計：総発電から上記非火力＋廃棄物/電力回収を控除）
        known_non_th = sol_tot + wnd_tot + hyd_tot + geo_tot + nuc_tot + waste_tot + recov_tot
        thermal_bio_tot = max(0.0, gen_tot - known_non_th)

        # ── 最終エネルギー消費 (PJ) ──
        f_tot = val(ec, erow, '#500000', '$1400') / 1000.0
        f_biz = val(ec, erow, '#600000', '$1400') / 1000.0
        f_home = val(ec, erow, '#700000', '$1400') / 1000.0
        f_trans = val(ec, erow, '#800000', '$1400') / 1000.0
        f_elec = val(ec, erow, '#500000', '$1200') / 1000.0
        elec_rate = (f_elec / f_tot * 100.0) if f_tot > 0 else 0.0

        return {
            'FY': fy,
            '一次_石炭_PJ': round(p_coal, 1),
            '一次_石油_PJ': round(p_oil, 1),
            '一次_天然ガス_PJ': round(p_gas, 1),
            '一次_原子力_PJ': round(p_nuc, 1),
            '一次_水力_PJ': round(p_hyd, 1),
            '一次_太陽光_PJ': round(p_sol, 1),
            '一次_風力_PJ': round(p_wnd, 1),
            '一次_バイオマス_PJ': round(p_bio, 1),
            '一次_地熱_PJ': round(p_geo, 1),
            '一次_未活用_PJ': round(p_unuse, 1),
            '一次_合計_PJ': round(p_tot, 1),
            '発電_総計_GWh': round(gen_tot, 1),
            '発電_事業用計_GWh': round(gen_util, 1),
            '発電_自家用計_GWh': round(gen_auto, 1),
            '発電_自家用売電_GWh': round(auto_export, 1),
            '発電_純自家消費_GWh': round(auto_pure_self, 1),
            '発電_家庭自家用_GWh': round(gen_home_auto, 1),
            '発電_製造業自家用_GWh': round(gen_mfg_auto, 1),
            '発電_太陽光_計_GWh': round(sol_tot, 1),
            '発電_太陽光_事業用_GWh': round(sol_util, 1),
            '発電_太陽光_自家用_GWh': round(sol_auto, 1),
            '発電_太陽光_家庭_GWh': round(sol_home, 1),
            '発電_風力_GWh': round(wnd_tot, 1),
            '発電_水力_GWh': round(hyd_tot, 1),
            '発電_地熱_GWh': round(geo_tot, 1),
            '発電_原子力_GWh': round(nuc_tot, 1),
            '発電_廃棄物_GWh': round(waste_tot, 1),
            '発電_電力回収_GWh': round(recov_tot, 1),
            '発電_火力バイオ他_GWh': round(thermal_bio_tot, 1),
            '最終_合計_PJ': round(f_tot, 1),
            '最終_企業事業所_PJ': round(f_biz, 1),
            '最終_家庭_PJ': round(f_home, 1),
            '最終_運輸_PJ': round(f_trans, 1),
            '最終_電力_PJ': round(f_elec, 1),
            '最終_電力化率_pct': round(elec_rate, 2),
        }
    finally:
        wb.close()


def fetch_estat_stte(min_year: int = 1990, log_cb=None) -> dict:
    """e-Stat 00551010（総合エネルギー統計）を差分取得して stte_annual.csv へ保存する。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    JP_STATS_DIR.mkdir(parents=True, exist_ok=True)
    meta_path = JP_STATS_DIR / 'stte_estat_ids.json'
    csv_path = JP_STATS_DIR / 'stte_annual.csv'
    known_ids: dict[str, str] = {}
    if meta_path.exists():
        try:
            known_ids = json.loads(meta_path.read_text(encoding='utf-8'))
        except Exception:
            known_ids = {}

    sess = requests.Session()
    try:
        log('[総合エネルギー統計] e-Stat 00551010 一覧確認中...')
        avail = _discover_estat_stte_ids(sess)
        target_years = sorted(y for y in avail if y >= min_year)
        if not target_years:
            return {'status': 'error', 'detail': 'e-Stat一覧から対象年度を検出できず'}

        to_fetch = [y for y in target_years if known_ids.get(str(y)) != avail[y] or not csv_path.exists()]
        if not to_fetch:
            log(f'[総合エネルギー統計] 変更なし ({target_years[0]}〜{target_years[-1]}年度)')
            return {'status': 'unchanged', 'years': len(target_years), 'latest_fy': target_years[-1]}

        log(f'[総合エネルギー統計] {len(to_fetch)}年度分を取得・パース中 ({to_fetch[0]}〜{to_fetch[-1]}年度)...')
        records = []
        errors = 0
        for y in to_fetch:
            sid = avail[y]
            dl_url = f'https://www.e-stat.go.jp/stat-search/file-download?statInfId={sid}&fileKind=0'
            try:
                r = core._request_with_retry('GET', dl_url, headers=ESTAT_HEADERS, timeout=60, max_retries=3, session=sess)
                rec = _parse_stte_workbook(r.content, y)
                if rec:
                    records.append(rec)
                    known_ids[str(y)] = sid
                else:
                    errors += 1
                    log(f'  ⚠ {y}年度: 該当シート未検出')
            except Exception as e:
                errors += 1
                log(f'  ❌ {y}年度: {str(e)[:80]}')
            time.sleep(0.2)

        if not records:
            return {'status': 'error', 'detail': f'全{len(to_fetch)}年度パース失敗'}

        df_new = pd.DataFrame(records).set_index('FY')
        st, detail = _safe_merge_table(csv_path, df_new, 'FY')
        meta_path.write_text(json.dumps(known_ids, ensure_ascii=False, indent=2), encoding='utf-8')
        log(f'[総合エネルギー統計] → {st} ({len(records)}年度更新, エラー{errors})')
        return {'status': st, 'fetched': len(records), 'errors': errors, 'latest_fy': max(r['FY'] for r in records), **detail}
    finally:
        sess.close()


# ══════════════════════════════════════════════════════════
# 2. 総合エネルギー統計補足調査（e-Stat 00551011・2016〜最新年度）
# ══════════════════════════════════════════════════════════

def _jp_era_to_fy(text: str) -> int | None:
    t = unicodedata.normalize('NFKC', text)
    m = re.search(r'(20\d{2})\s*年度', t)
    if m:
        return int(m.group(1))
    m = re.search(r'令和\s*(元|\d+)\s*年度', t)
    if m:
        n = 1 if m.group(1) == '元' else int(m.group(1))
        return 2018 + n
    m = re.search(r'平成\s*(\d+)\s*年度', t)
    if m:
        return 1988 + int(m.group(1))
    return None


def _parse_hosoku_sheet(ws, fy: int) -> dict | None:
    """総合エネルギー統計補足調査の1年度分シートから発電端・送電端(GWh)を抽出。"""
    rec: dict[str, float | int] = {'FY': fy}
    rows = list(ws.iter_rows(values_only=True))
    # ヘッダー行から A発電端・B所内用・C送電端 列インデックスを特定（タイトル行の「発電端、所内用、送電端電力量実績」を誤検出しないよう同一行内の別列で判定）
    col_gen = col_own = col_send = None
    for row in rows[:20]:
        cg = co = cs = None
        for idx, val in enumerate(row):
            s = _norm_txt(val)
            if not s or ('発電端' in s and '送電端' in s):
                continue
            if '発電端' in s and cg is None:
                cg = idx
            elif '所内用' in s and co is None:
                co = idx
            elif '送電端' in s and cs is None:
                cs = idx
        if cg is not None and cs is not None:
            col_gen, col_own, col_send = cg, co, cs
            break
    if col_gen is None:
        return None

    def gv(row, ci):
        if ci is None or ci >= len(row):
            return 0.0
        v = _to_float(row[ci])
        return round(v / 1000.0, 2) if v is not None else 0.0  # 千kWh -> GWh

    for row in rows:
        labels = [_norm_txt(c) for c in row[:col_gen]]
        l0 = labels[1] if len(labels) > 1 else ''
        l1 = labels[2] if len(labels) > 2 else ''
        l2 = labels[3] if len(labels) > 3 else ''
        joined = '|'.join(labels)

        if '水力' in l0 and '一般' in joined:
            rec['水力_一般_GWh'] = gv(row, col_gen)
        elif '水力' in l0 and '揚水' in joined:
            rec['水力_揚水_GWh'] = gv(row, col_gen)
        elif '火力' in l0 and l1 == '石炭' and l2 == '石炭':
            rec['火力_石炭_GWh'] = gv(row, col_gen)
        elif '火力' in l0 and l1 == 'LNG' and l2 == 'LNG':
            rec['火力_LNG_GWh'] = gv(row, col_gen)
        elif '火力' in l0 and l1 == '石油' and l2 == '石油':
            rec['火力_石油_GWh'] = gv(row, col_gen)
        elif '火力' in l0 and l1 == 'その他ガス' and l2 == 'その他ガス':
            rec['火力_その他ガス_GWh'] = gv(row, col_gen)
        elif '火力' in l0 and l1 == 'その他' and l2 == 'その他':
            rec['火力_その他_GWh'] = gv(row, col_gen)
        elif '火力' in l0 and l1 == '計':
            rec['火力_計_GWh'] = gv(row, col_gen)
        elif '原子力' in l0:
            rec['原子力_GWh'] = gv(row, col_gen)
        elif '新エネルギー' in l0 and l1 == '風力':
            rec['風力_GWh'] = gv(row, col_gen)
        elif '新エネルギー' in l0 and l1 == '太陽光':
            rec['太陽光_GWh'] = gv(row, col_gen)
        elif '新エネルギー' in l0 and l1 == '地熱':
            rec['地熱_GWh'] = gv(row, col_gen)
        elif '新エネルギー' in l0 and l1 == 'バイオマス':
            rec['バイオマス_再掲_GWh'] = gv(row, col_gen)
        elif '新エネルギー' in l0 and l1 == '廃棄物':
            rec['廃棄物_再掲_GWh'] = gv(row, col_gen)
        elif l0 == '計' and l1 == '計':
            rec['発電端_計_GWh'] = gv(row, col_gen)
            rec['所内用_計_GWh'] = gv(row, col_own)
            rec['送電端_計_GWh'] = gv(row, col_send)

    if rec.get('発電端_計_GWh', 0) <= 0:
        return None
    return rec


def fetch_estat_hosoku(log_cb=None) -> dict:
    """e-Stat 00551011（総合エネルギー統計補足調査）を取得して hosoku_annual.csv へ保存。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    JP_STATS_DIR.mkdir(parents=True, exist_ok=True)
    meta_path = JP_STATS_DIR / 'hosoku_estat_ids.json'
    csv_path = JP_STATS_DIR / 'hosoku_annual.csv'
    known_ids: dict[str, str] = {}
    if meta_path.exists():
        try:
            known_ids = json.loads(meta_path.read_text(encoding='utf-8'))
        except Exception:
            known_ids = {}

    sess = requests.Session()
    try:
        url = 'https://www.e-stat.go.jp/stat-search/files?page=1&layout=dataset&toukei=00551011'
        r = core._request_with_retry('GET', url, headers=ESTAT_HEADERS, timeout=30, max_retries=3, session=sess)
        items = re.findall(r'stat_infid=(\d+)[^>]*>(.*?)</a>', r.text, re.S)
        avail: dict[str, str] = {}
        for sid, txt in items:
            t = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', txt)).strip()
            if '発電' in t and sid not in avail:
                avail[sid] = t

        to_fetch = [sid for sid in avail if known_ids.get(sid) != avail[sid] or not csv_path.exists()]
        if not to_fetch:
            log(f'[補足調査] 変更なし ({len(avail)}ファイル)')
            return {'status': 'unchanged', 'files': len(avail)}

        log(f'[補足調査] {len(to_fetch)}ファイル取得・パース中...')
        records = []
        for sid in to_fetch:
            dl_url = f'https://www.e-stat.go.jp/stat-search/file-download?statInfId={sid}&fileKind=0'
            try:
                resp = core._request_with_retry('GET', dl_url, headers=ESTAT_HEADERS, timeout=40, max_retries=3, session=sess)
                wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True, read_only=True)
                try:
                    for sname in wb.sheetnames:
                        if '実績' in sname and '燃料' not in sname:
                            fy = _jp_era_to_fy(sname) or _jp_era_to_fy(avail[sid])
                            if fy:
                                rec = _parse_hosoku_sheet(wb[sname], fy)
                                if rec:
                                    records.append(rec)
                finally:
                    wb.close()
                known_ids[sid] = avail[sid]
            except Exception as e:
                log(f'  ⚠ 補足調査 {sid}: {str(e)[:80]}')
            time.sleep(0.2)

        if not records:
            return {'status': 'empty', 'files': len(to_fetch)}

        df_new = pd.DataFrame(records).drop_duplicates(subset=['FY'], keep='last').set_index('FY')
        st, detail = _safe_merge_table(csv_path, df_new, 'FY')
        meta_path.write_text(json.dumps(known_ids, ensure_ascii=False, indent=2), encoding='utf-8')
        log(f'[補足調査] → {st} ({len(df_new)}年度分)')
        return {'status': st, 'years': len(df_new), 'latest_fy': int(df_new.index.max()), **detail}
    finally:
        sess.close()


# ══════════════════════════════════════════════════════════
# 3. Ember 日本統計（月次全電源発電量 ＋ 年次発電量＆設備容量GW）
# ══════════════════════════════════════════════════════════

def fetch_ember_japan(log_cb=None) -> dict:
    """Ember公式グローバルCSVから日本の月次発電量(GWh)・年次発電量(GWh)・年次設備容量(GW)を取得。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    JP_STATS_DIR.mkdir(parents=True, exist_ok=True)
    res: dict = {}

    # (a) 月次全電源発電電力量 (GWh)
    try:
        log('[Ember日本] 月次CSV取得中...')
        r = core._request_with_retry('GET', EMBER_MONTHLY_URL, headers=core.DL_HEADERS, timeout=90, max_retries=3)
        df = pd.read_csv(io.BytesIO(r.content), usecols=['Area', 'Date', 'Electricity source', 'Generation (TWh)'])
        jp = df[df['Area'] == 'Japan'].copy()
        jp['GWh'] = pd.to_numeric(jp['Generation (TWh)'], errors='coerce') * 1000.0
        jp['YM'] = pd.to_datetime(jp['Date'], errors='coerce').dt.strftime('%Y-%m')
        jp = jp[jp['YM'].notna()]
        piv = jp.pivot_table(index='YM', columns='Electricity source', values='GWh', aggfunc='first').sort_index()

        col_map = {
            'Demand': '需要_GWh',
            'Total generation': '総発電_GWh',
            'Coal': '石炭_GWh',
            'Gas': 'ガス_GWh',
            'Other fossil': 'その他火力_GWh',
            'Nuclear': '原子力_GWh',
            'Hydro': '水力_GWh',
            'Solar': '太陽光_GWh',
            'Wind': '風力_GWh',
            'Bioenergy': 'バイオマス_GWh',
            'Other renewables': '地熱他再エネ_GWh',
        }
        out = pd.DataFrame(index=piv.index)
        for src, dst in col_map.items():
            if src in piv.columns:
                out[dst] = piv[src].round(1)
        st, detail = _safe_merge_table(JP_STATS_DIR / 'ember_jp_monthly.csv', out, 'YM')
        log(f'[Ember日本:月次] → {st} ({out.index.min()}〜{out.index.max()}, {len(out)}か月)')
        res['monthly'] = {'status': st, 'first': str(out.index.min()), 'last': str(out.index.max()), **detail}
    except Exception as e:
        log(f'[Ember日本:月次] ❌ {str(e)[:100]}')
        res['monthly'] = {'status': 'error', 'detail': str(e)[:100]}

    # (b) 年次全電源発電電力量 (GWh) ＋ 設備容量 (GW)
    try:
        log('[Ember日本] 年次CSV（発電量＋設備容量GW）取得中...')
        r = core._request_with_retry('GET', EMBER_YEARLY_URL, headers=core.DL_HEADERS, timeout=90, max_retries=3)
        df = pd.read_csv(
            io.BytesIO(r.content),
            usecols=['Area', 'Year', 'Electricity source', 'Generation (TWh)', 'Capacity (GW)'],
        )
        jp = df[df['Area'] == 'Japan'].copy()
        jp['Year'] = pd.to_numeric(jp['Year'], errors='coerce').astype('Int64')
        jp = jp[jp['Year'].notna()]
        jp['GWh'] = pd.to_numeric(jp['Generation (TWh)'], errors='coerce') * 1000.0
        jp['GW'] = pd.to_numeric(jp['Capacity (GW)'], errors='coerce')

        piv_g = jp.pivot_table(index='Year', columns='Electricity source', values='GWh', aggfunc='first').sort_index()
        piv_c = jp.pivot_table(index='Year', columns='Electricity source', values='GW', aggfunc='first').sort_index()

        out_y = pd.DataFrame(index=piv_g.index.astype(int))
        gen_map = {
            'Demand': 'gen_需要_GWh',
            'Total generation': 'gen_総発電_GWh',
            'Coal': 'gen_石炭_GWh',
            'Gas': 'gen_ガス_GWh',
            'Other fossil': 'gen_その他火力_GWh',
            'Nuclear': 'gen_原子力_GWh',
            'Hydro': 'gen_水力_GWh',
            'Solar': 'gen_太陽光_GWh',
            'Wind': 'gen_風力_GWh',
            'Bioenergy': 'gen_バイオマス_GWh',
            'Other renewables': 'gen_地熱他再エネ_GWh',
        }
        cap_map = {
            'Total generation': 'cap_合計_GW',
            'Coal': 'cap_石炭_GW',
            'Gas': 'cap_ガス_GW',
            'Other fossil': 'cap_その他火力_GW',
            'Nuclear': 'cap_原子力_GW',
            'Hydro': 'cap_水力_GW',
            'Solar': 'cap_太陽光_GW',
            'Wind': 'cap_風力_GW',
            'Bioenergy': 'cap_バイオマス_GW',
            'Other renewables': 'cap_地熱他再エネ_GW',
        }
        for src, dst in gen_map.items():
            if src in piv_g.columns:
                out_y[dst] = piv_g[src].round(1)
        for src, dst in cap_map.items():
            if src in piv_c.columns:
                out_y[dst] = piv_c[src].reindex(out_y.index).round(2)

        st, detail = _safe_merge_table(JP_STATS_DIR / 'ember_jp_yearly.csv', out_y, 'Year')
        cap_years = out_y[out_y.get('cap_合計_GW', pd.Series(dtype=float)).notna()].index
        log(f'[Ember日本:年次] → {st} (発電:{out_y.index.min()}〜{out_y.index.max()}, 設備容量:{cap_years.min()}〜{cap_years.max()})')
        res['yearly'] = {
            'status': st,
            'gen_range': f'{out_y.index.min()}-{out_y.index.max()}',
            'cap_range': f'{cap_years.min()}-{cap_years.max()}' if len(cap_years) else '',
            **detail,
        }
    except Exception as e:
        log(f'[Ember日本:年次] ❌ {str(e)[:100]}')
        res['yearly'] = {'status': 'error', 'detail': str(e)[:100]}

    return res


# ══════════════════════════════════════════════════════════
# 4. ローカル投入：電力調査統計 Excel（2014 H26〜2026 全フォーマット対応）
#    - 1-1-H26/H27.xls, 1-H28/H29/2018.xlsx, 1-1-2019..2026.xlsx -> 電気事業者 月次設備容量 (GW)
#    - 2-1-H26/H27.xls, 2-1-H28..2026.xlsx                      -> 電気事業者 月次発電実績 (GWh)
#    - 5-1 / 5-2 / jikahatsu2024..2025                          -> 自家用発電所 年度設備容量(GW)・発電/自家消費(GWh)
# ══════════════════════════════════════════════════════════

def _extract_fy_from_filename(name: str) -> int | None:
    s = unicodedata.normalize('NFKC', name)
    m = re.search(r'(20\d{2})', s)
    if m:
        return int(m.group(1))
    m = re.search(r'[hH](\d{2})', s)
    if m:
        return 1988 + int(m.group(1))
    m = re.search(r'[rR](\d{1,2})', s)
    if m:
        return 2018 + int(m.group(1))
    return None


def _extract_fy_from_xls_workbook(wb) -> int | None:
    """ファイル名に年度がない steleep002_*.xls からシート名・先頭行で年度(西暦)を推定。"""
    for sn in wb.sheet_names():
        s = unicodedata.normalize('NFKC', sn).strip()
        m = re.search(r'[hH](\d{2})\.4', s)
        if m:
            return 1988 + int(m.group(1))
        m = re.search(r'[hH]?(\d{2})年4月', s)
        if m:
            return 1988 + int(m.group(1))
        m = re.search(r'(\d{2})年度', s)
        if m:
            n = int(m.group(1))
            if 10 <= n <= 31:
                return 1988 + n
    ws = wb.sheet_by_index(0)
    for r in range(min(4, ws.nrows)):
        for c in range(min(15, ws.ncols)):
            t = unicodedata.normalize('NFKC', str(ws.cell_value(r, c)))
            m = re.search(r'平成\s*(\d{1,2})\s*年', t)
            if m:
                n = int(m.group(1))
                # 「9月末現在」「4月」「年度」はその平成年が年度
                return 1988 + n
    return None


def _month_from_sheet_name(sname: str, fy: int | None) -> str | None:
    s = unicodedata.normalize('NFKC', sname).strip()
    if any(k in s for k in ('Sheet', '年度計', '参考', '訂正', '合計', '卸電気')):
        return None
    m = re.match(r'^(20\d{2})\.(\d{1,2})$', s)
    if m:
        return f'{int(m.group(1)):04d}-{int(m.group(2)):02d}'
    m = re.match(r'^[hH](\d{2})\.(\d{1,2})$', s)
    if m:
        return f'{1988 + int(m.group(1)):04d}-{int(m.group(2)):02d}'
    m = re.match(r'^[rR](\d{1,2})\.(\d{1,2})$', s)
    if m:
        return f'{2018 + int(m.group(1)):04d}-{int(m.group(2)):02d}'
    m = re.match(r'^[hH]?(\d{2})年(\d{1,2})月$', s)
    if m:
        n = int(m.group(1))
        if 10 <= n <= 31:
            return f'{1988 + n:04d}-{int(m.group(2)):02d}'
    m = re.search(r'(20\d{2})年(\d{1,2})月', s)
    if m:
        return f'{int(m.group(1)):04d}-{int(m.group(2)):02d}'
    m = re.search(r'^(\d{1,2})月', s)
    if m and fy:
        mo = int(m.group(1))
        y = fy if mo >= 4 else fy + 1
        return f'{y:04d}-{mo:02d}'
    return None


def _parse_ep002_1_1_xlsx_sheet(ws) -> dict[str, float] | None:
    """2016〜2026年度 (1-H28/H29/2018, 1-1-2019..2026 .xlsx) の1か月シートから最大出力(GW)を抽出。"""
    rows = list(ws.iter_rows(values_only=True))
    if len(rows) < 6:
        return None

    r1 = [_norm_txt(v) for v in rows[1]]
    r2 = [_norm_txt(v) for v in rows[2]]
    r3 = [_norm_txt(v) for v in rows[3]]
    ncols = max(len(r1), len(r2), len(r3))
    r1 += [''] * (ncols - len(r1))
    r2 += [''] * (ncols - len(r2))
    r3 += [''] * (ncols - len(r3))

    # 大区分・小区分の右方向フォワードフィル（結合セル展開）
    grp = ''
    sub = ''
    col_map: dict[str, int] = {}
    for c in range(ncols):
        if r1[c]:
            grp = r1[c]
            sub = ''
        if r2[c]:
            sub = r2[c]
        if '最大出力' not in r3[c]:
            continue
        if '水力' in grp:
            if '一般' in sub:
                col_map['水力_一般_GW'] = c
            elif '揚水' in sub:
                col_map['水力_揚水_GW'] = c
            elif sub == '計':
                col_map['水力_計_GW'] = c
        elif '火力' in grp:
            if '石炭' in sub:
                col_map['火力_石炭_GW'] = c
            elif 'LNG' in sub:
                col_map['火力_LNG_GW'] = c
            elif '石油' in sub:
                col_map['火力_石油_GW'] = c
            elif 'LPG' in sub:
                col_map['火力_LPG_GW'] = c
            elif 'その他ガス' in sub:
                col_map['火力_その他ガス_GW'] = c
            elif '歴青' in sub or '瀝青' in sub:
                col_map['火力_歴青質_GW'] = c
            elif sub == 'その他':
                col_map['火力_その他_GW'] = c
            elif sub == '計':
                col_map['火力_計_GW'] = c
        elif '原子力' in grp and '原子力_GW' not in col_map:
            col_map['原子力_GW'] = c
        elif '新エネルギー' in grp:
            if '風力' in sub and '風力_GW' not in col_map:
                col_map['風力_GW'] = c
            elif '太陽光' in sub and '太陽光_GW' not in col_map:
                col_map['太陽光_GW'] = c
            elif '地熱' in sub and '地熱_GW' not in col_map:
                col_map['地熱_GW'] = c
            elif 'バイオマス' in sub and 'バイオマス_再掲_GW' not in col_map:
                col_map['バイオマス_再掲_GW'] = c
            elif '廃棄物' in sub and '廃棄物_再掲_GW' not in col_map:
                col_map['廃棄物_再掲_GW'] = c
            elif '蓄電池' in sub and '蓄電池_GW' not in col_map:
                col_map['蓄電池_GW'] = c
            elif sub == '計' and '新エネ_計_GW' not in col_map:
                col_map['新エネ_計_GW'] = c
        elif grp == 'その他' and 'その他_GW' not in col_map:
            col_map['その他_GW'] = c
        elif grp == '計' and '合計_GW' not in col_map:
            col_map['合計_GW'] = c

    if '合計_GW' not in col_map and '火力_計_GW' not in col_map:
        return None

    tot_row = None
    for row in reversed(rows[4:]):
        head = _norm_txt(row[0] if row else '')
        if head in ('合計', '総計', '計'):
            tot_row = row
            break
    # H28.4/H28.5/2024.3等、A列の「合計」文字が抜けているシートのフォールバック
    if tot_row is None and '合計_GW' in col_map:
        ci_tot = col_map['合計_GW']
        best_v = 0.0
        for row in rows[4:]:
            head = _norm_txt(row[0] if row else '')
            if not head and ci_tot < len(row):
                v = _to_float(row[ci_tot])
                if v is not None and v > best_v:
                    best_v = v
                    tot_row = row
    if tot_row is not None:
        out: dict[str, float] = {}
        for k, ci in col_map.items():
            if ci < len(tot_row):
                v = _to_float(tot_row[ci])
                if v is not None:
                    out[k] = round(v / 1e6, 3)  # kW -> GW
        if out.get('合計_GW', 0) > 0:
            return out
    return None


def _parse_ep002_2_1_xlsx_sheet(ws) -> dict[str, float] | None:
    """2016〜2026年度 (2-1-H28..2026 .xlsx) の1か月シートから発電実績(GWh)を抽出。"""
    rows = list(ws.iter_rows(values_only=True))
    if len(rows) < 5:
        return None

    r1 = [_norm_txt(v) for v in rows[1]]
    r2 = [_norm_txt(v) for v in rows[2]]
    ncols = max(len(r1), len(r2))
    r1 += [''] * (ncols - len(r1))
    r2 += [''] * (ncols - len(r2))

    grp = ''
    col_map: dict[str, int] = {}
    for c in range(ncols):
        if r1[c]:
            grp = r1[c]
        sub = r2[c]
        if '水力' in grp:
            if '一般' in sub:
                col_map['水力_一般_GWh'] = c
            elif '揚水' in sub:
                col_map['水力_揚水_GWh'] = c
            elif sub == '計':
                col_map['水力_計_GWh'] = c
        elif '火力' in grp:
            if '石炭' in sub:
                col_map['火力_石炭_GWh'] = c
            elif 'LNG' in sub:
                col_map['火力_LNG_GWh'] = c
            elif '石油' in sub:
                col_map['火力_石油_GWh'] = c
            elif 'LPG' in sub:
                col_map['火力_LPG_GWh'] = c
            elif 'その他ガス' in sub:
                col_map['火力_その他ガス_GWh'] = c
            elif '歴青' in sub or '瀝青' in sub:
                col_map['火力_歴青質_GWh'] = c
            elif sub == 'その他':
                col_map['火力_その他_GWh'] = c
            elif sub == '計':
                col_map['火力_計_GWh'] = c
        elif '原子力' in grp and '原子力_GWh' not in col_map:
            col_map['原子力_GWh'] = c
        elif '新エネルギー' in grp:
            if '風力' in sub and '風力_GWh' not in col_map:
                col_map['風力_GWh'] = c
            elif '太陽光' in sub and '太陽光_GWh' not in col_map:
                col_map['太陽光_GWh'] = c
            elif '地熱' in sub and '地熱_GWh' not in col_map:
                col_map['地熱_GWh'] = c
            elif 'バイオマス' in sub and 'バイオマス_再掲_GWh' not in col_map:
                col_map['バイオマス_再掲_GWh'] = c
            elif '廃棄物' in sub and '廃棄物_再掲_GWh' not in col_map:
                col_map['廃棄物_再掲_GWh'] = c
            elif '蓄電池' in sub and '蓄電池_GWh' not in col_map:
                col_map['蓄電池_GWh'] = c
            elif sub == '計' and '新エネ_計_GWh' not in col_map:
                col_map['新エネ_計_GWh'] = c
        elif grp == 'その他' and 'その他_GWh' not in col_map:
            col_map['その他_GWh'] = c
        elif grp == '計' and '合計_GWh' not in col_map:
            col_map['合計_GWh'] = c

    if '合計_GWh' not in col_map and '火力_計_GWh' not in col_map:
        return None

    tot_row = None
    for row in reversed(rows[3:]):
        head = _norm_txt(row[0] if row else '')
        if head in ('合計', '総計', '計'):
            tot_row = row
            break
    if tot_row is None and '合計_GWh' in col_map:
        ci_tot = col_map['合計_GWh']
        best_v = 0.0
        for row in rows[3:]:
            head = _norm_txt(row[0] if row else '')
            if not head and ci_tot < len(row):
                # 末尾の「電気事業者以外からの受電」行(備考の後)より上を優先
                if any('備考' in _norm_txt(x) for x in row[:5]):
                    break
                v = _to_float(row[ci_tot])
                if v is not None and v > best_v:
                    best_v = v
                    tot_row = row
    if tot_row is not None:
        out: dict[str, float] = {}
        for k, ci in col_map.items():
            if ci < len(tot_row):
                v = _to_float(tot_row[ci])
                if v is not None:
                    out[k] = round(v / 1e3, 2)  # 1,000kWh -> GWh
        if out.get('合計_GWh', 0) > 0:
            return out
    return None


def _parse_ep002_1_1_xls_sheet(ws) -> dict[str, float] | None:
    """2004〜2015年度 (H16〜H27 .xls, 単位: 1,000kW) の1か月シートから認可出力(GW)を抽出。"""
    if ws.nrows < 10:
        return None

    # 「最大出力」がある行を動的に検出（H16〜H18はR05、H19〜H27はR03）
    out_row = None
    for r in range(min(8, ws.nrows)):
        if any('最大出力' in _norm_txt(ws.cell_value(r, c)) for c in range(ws.ncols)):
            out_row = r
            break
    if out_row is None:
        return None

    # out_row より上のヘッダー行を列ごとに結合・フォワードフィル
    grp_rows = list(range(max(0, out_row - 3), out_row))
    # 大区分行（合計・水力・火力・原子力がある行）と小区分行（計・風力・太陽光がある行）を特定
    top_r = next((r for r in grp_rows if any('水力' in _norm_txt(ws.cell_value(r, c)) for c in range(ws.ncols))), grp_rows[0])
    sub_r = next((r for r in range(top_r + 1, out_row) if any('汽力' in _norm_txt(ws.cell_value(r, c)) or '風力' in _norm_txt(ws.cell_value(r, c)) for c in range(ws.ncols))), None)

    r_top = [_norm_txt(ws.cell_value(top_r, c)) for c in range(ws.ncols)]
    r_sub = [_norm_txt(ws.cell_value(sub_r, c)) for c in range(ws.ncols)] if sub_r is not None else [''] * ws.ncols
    r_out = [_norm_txt(ws.cell_value(out_row, c)) for c in range(ws.ncols)]

    grp = ''
    sub = ''
    col_map: dict[str, int] = {}
    for c in range(ws.ncols):
        if r_top[c]:
            grp = r_top[c]
            sub = ''
        if r_sub[c]:
            sub = r_sub[c]
        if '最大出力' not in r_out[c]:
            continue
        if grp == '合計' and '合計_GW' not in col_map:
            col_map['合計_GW'] = c
        elif '水力' in grp and '水力_計_GW' not in col_map:
            col_map['水力_計_GW'] = c
        elif '地熱' in grp and '地熱_GW' not in col_map:
            col_map['地熱_GW'] = c
        elif '火力' in grp and sub == '計' and '火力_計_GW' not in col_map:
            col_map['火力_計_GW'] = c
        elif '原子力' in grp and '原子力_GW' not in col_map:
            col_map['原子力_GW'] = c
        elif '新エネルギー' in grp or grp == 'その他':
            if '風力' in sub and '風力_GW' not in col_map:
                col_map['風力_GW'] = c
            elif ('太陽光' in sub or '太陽電池' in sub) and '太陽光_GW' not in col_map:
                col_map['太陽光_GW'] = c
            elif '地熱' in sub and '地熱_GW' not in col_map:
                col_map['地熱_GW'] = c

    if '合計_GW' not in col_map:
        return None

    # 合計行（col 0 または col 1 が「合計」の行、その直後の行に全社合計がある場合は大きい方を採用）
    for r in range(ws.nrows - 1, out_row, -1):
        h0 = _norm_txt(ws.cell_value(r, 0))
        h1 = _norm_txt(ws.cell_value(r, 1)) if ws.ncols > 1 else ''
        if h0 == '合計' or h1 == '合計':
            cand_rows = [r]
            if r + 1 < ws.nrows:
                nh0 = _norm_txt(ws.cell_value(r + 1, 0))
                nh1 = _norm_txt(ws.cell_value(r + 1, 1)) if ws.ncols > 1 else ''
                if not nh0 and not nh1:
                    cand_rows.append(r + 1)
            best_row = max(cand_rows, key=lambda ri: _to_float(ws.cell_value(ri, col_map['合計_GW'])) or 0.0)
            out: dict[str, float] = {}
            for k, ci in col_map.items():
                v = _to_float(ws.cell_value(best_row, ci))
                if v is not None:
                    out[k] = round(v / 1e3, 3)  # 1,000kW -> GW
            if out.get('合計_GW', 0) > 0:
                return out
    return None


def _parse_ep002_2_1_xls_sheet(ws) -> dict[str, float] | None:
    """2004〜2015年度 (H16〜H27 .xls, 単位: 1,000kWh) の1か月シートから発電実績(GWh)を抽出。"""
    if ws.nrows < 8:
        return None
    tot_col = None
    for c in range(ws.ncols - 1, 0, -1):
        if any('合計' in _norm_txt(ws.cell_value(r, c)) for r in range(min(4, ws.nrows))):
            tot_col = c
            break
    if tot_col is None:
        return None

    row_key_map = {
        '水力': '水力_計_GWh',
        '火力': '火力_計_GWh',
        '原子力': '原子力_GWh',
        '風力': '風力_GWh',
        '太陽光': '太陽光_GWh',
        '地熱': '地熱_GWh',
        'バイオマス': 'バイオマス_再掲_GWh',
        '廃棄物': '廃棄物_再掲_GWh',
        'その他': 'その他_GWh',
        '合計': '合計_GWh',
    }
    out: dict[str, float] = {}
    for r in range(2, ws.nrows):
        lbl = _norm_txt(ws.cell_value(r, 0))
        if lbl in row_key_map:
            v = _to_float(ws.cell_value(r, tot_col))
            if v is not None:
                out[row_key_map[lbl]] = round(v / 1e3, 2)  # 1,000kWh -> GWh
    return out if out.get('合計_GWh', 0) > 0 else None


def _parse_jikahatsu_2024plus(fp: Path, fy: int) -> dict[str, float | int] | None:
    """jikahatsu2024.xlsx / jikahatsu2025.xlsx から自家用発電所 年度実績(GW / GWh)を抽出。"""
    wb = openpyxl.load_workbook(fp, data_only=True, read_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        rec: dict[str, float | int] = {'FY': fy}
        in_nat = False
        for row in ws.iter_rows(values_only=True):
            c0 = _norm_txt(row[0] if row else '')
            if c0 == '全国合計':
                in_nat = True
                continue
            if not in_nat:
                continue
            if c0 == '北海道':
                break
            cap = _to_float(row[2] if len(row) > 2 else None)   # kW -> GW (/1e6)
            gen = _to_float(row[3] if len(row) > 3 else None)   # kWh -> GWh (/1e6)
            sell = _to_float(row[5] if len(row) > 5 else None)  # kWh -> GWh (/1e6)
            slf = _to_float(row[10] if len(row) > 10 else None) # kWh -> GWh (/1e6)

            def put(pfx: str):
                if cap is not None:
                    rec[f'cap_{pfx}_GW'] = round(cap / 1e6, 3)
                if gen is not None:
                    rec[f'gen_{pfx}_GWh'] = round(gen / 1e6, 2)
                if slf is not None:
                    rec[f'self_{pfx}_GWh'] = round(slf / 1e6, 2)
                if sell is not None:
                    rec[f'sell_{pfx}_GWh'] = round(sell / 1e6, 2)

            if c0 == '(1)水力':
                put('水力')
            elif c0 == '(2)火力':
                put('火力')
            elif '(a)石炭' in c0:
                put('石炭')
            elif '(d)天然ガス' in c0:
                put('天然ガス')
            elif '(b)石油' in c0:
                put('石油')
            elif '(g)バイオマス' in c0:
                put('バイオマス')
            elif '(a)風力' in c0:
                put('風力')
            elif '(b)太陽光' in c0:
                put('太陽光')
            elif '(c)地熱' in c0:
                put('地熱')
            elif '(7)蓄電池' in c0:
                put('蓄電池')
            elif c0 == '合計':
                put('合計')
                break
        return rec if rec.get('gen_合計_GWh', 0) > 0 else None
    finally:
        wb.close()


def _parse_5_1_cap(fp: Path, fy: int) -> dict[str, float | int] | None:
    """5-1-H16..2023 から年度末(3月末)の自家用発電所 認可出力(GW)を抽出。"""
    rec: dict[str, float | int] = {'FY': fy}
    if fp.suffix.lower() == '.xls':
        wb = xlrd.open_workbook(str(fp))
        sn = next((s for s in wb.sheet_names() if '下' in s or '3月' in s), wb.sheet_names()[-1])
        ws = wb.sheet_by_name(sn)
        # 「全国」列の下にある「認可出力」/「出力」列を動的に特定（H16=col3, H25〜H27=col4）
        out_col = 4
        nat_c = None
        for r in range(min(5, ws.nrows)):
            for c in range(min(8, ws.ncols)):
                if '全国' in _norm_txt(ws.cell_value(r, c)):
                    nat_c = c
                    break
            if nat_c is not None:
                break
        if nat_c is not None:
            for r in range(min(6, ws.nrows)):
                for c in range(nat_c, min(nat_c + 3, ws.ncols)):
                    if '出力' in _norm_txt(ws.cell_value(r, c)):
                        out_col = c
                        break
        for r in range(3, ws.nrows):
            c0 = _norm_txt(ws.cell_value(r, 0))
            c1 = _norm_txt(ws.cell_value(r, 1))
            v = _to_float(ws.cell_value(r, out_col))
            if v is None:
                continue
            gw = round(v / 1e6, 3)
            if c0 == '水力':
                rec['cap_水力_GW'] = gw
            elif c0 == '地熱' or c1 == '地熱':
                rec['cap_地熱_GW'] = gw
            elif c1 == '計' and 'cap_火力_GW' not in rec:
                rec['cap_火力_GW'] = gw
            elif c1 == '風力':
                rec['cap_風力_GW'] = gw
            elif c1 in ('太陽光', '太陽電池'):
                rec['cap_太陽光_GW'] = gw
            elif c0 == '合計':
                rec['cap_合計_GW'] = gw
        return rec if rec.get('cap_合計_GW', 0) > 0 else None
    else:
        wb = openpyxl.load_workbook(fp, data_only=True, read_only=True)
        try:
            sn = wb.sheetnames[-1]  # 3月末シート (YYYY.3)
            ws = wb[sn]
            rows = list(ws.iter_rows(values_only=True))
            # 2つ目の表「最大出力（kW）」の全国合計行を探す
            sec_out = False
            hdr = []
            for r in rows:
                c0 = _norm_txt(r[0] if r else '')
                if '最大出力' in c0 or '認可出力' in c0 or '5-(1)-2' in c0:
                    sec_out = True
                if sec_out and ('水力' in [_norm_txt(x) for x in r] or '太陽光' in [_norm_txt(x) for x in r]):
                    hdr = [_norm_txt(x) for x in r]
                if sec_out and c0 in ('全国合計', '合計') and hdr:
                    for ci, h in enumerate(hdr):
                        if ci >= len(r):
                            continue
                        v = _to_float(r[ci])
                        if v is None:
                            continue
                        gw = round(v / 1e6, 3)
                        if h == '水力':
                            rec['cap_水力_GW'] = gw
                        elif h == '計' and ci <= 6:
                            rec['cap_火力_GW'] = gw
                        elif h == '風力':
                            rec['cap_風力_GW'] = gw
                        elif h == '太陽光':
                            rec['cap_太陽光_GW'] = gw
                        elif h == '地熱':
                            rec['cap_地熱_GW'] = gw
                        elif h == '合計':
                            rec['cap_合計_GW'] = gw
                    break
            return rec if rec.get('cap_合計_GW', 0) > 0 else None
        finally:
            wb.close()


def _parse_5_2_gen(fp: Path, fy: int) -> dict[str, float | int] | None:
    """5-2-H26..2023 の年度計シートから自家用発電電力量・自家消費電力量(GWh)を抽出。"""
    rec: dict[str, float | int] = {'FY': fy}
    rows: list[list] = []
    if fp.suffix.lower() == '.xls':
        wb = xlrd.open_workbook(str(fp))
        sn = next((s for s in wb.sheet_names() if '年度' in s and '上期' not in s and '下期' not in s), None)
        if not sn:
            return None
        ws = wb.sheet_by_name(sn)
        rows = [[ws.cell_value(r, c) for c in range(ws.ncols)] for r in range(ws.nrows)]
    else:
        wb = openpyxl.load_workbook(fp, data_only=True, read_only=True)
        try:
            sn = next((s for s in wb.sheetnames if '年度' in s and '上期' not in s and '下期' not in s), None)
            if not sn:
                return None
            rows = [list(r) for r in wb[sn].iter_rows(values_only=True)]
        finally:
            wb.close()

    # 「全国合計」/「全国計」/「全国」ブロックの開始列を特定
    nat_col = None
    for r in rows[:5]:
        for ci, v in enumerate(r):
            tv = _norm_txt(v)
            if '全国合計' in tv or '全国計' in tv or tv == '全国':
                nat_col = ci
                break
        if nat_col is not None:
            break
    if nat_col is None:
        return None

    gen_col = nat_col
    self_col = None
    sell_col = None
    for r in rows[1:5]:
        for ci in range(nat_col, min(len(r), nat_col + 12)):
            t = _norm_txt(r[ci])
            if '自家消費' in t and self_col is None:
                self_col = ci
            elif (t in ('合計', '計', '送電') or '送電' in t) and ci > nat_col + 1 and sell_col is None:
                sell_col = ci

    in_fuel = False
    for r in rows[3:]:
        c1 = _norm_txt(r[1] if len(r) > 1 else '')
        c2 = _norm_txt(r[2] if len(r) > 2 else '')
        c3 = _norm_txt(r[3] if len(r) > 3 else '')
        if '燃料別' in c2:
            in_fuel = True
        if c1 in ('原子力', '新エネルギー等', 'その他', '合計'):
            in_fuel = False

        def put(pfx: str):
            gv = _to_float(r[gen_col] if gen_col < len(r) else None)
            if gv is not None:
                rec[f'gen_{pfx}_GWh'] = round(gv / 1e3, 2)  # 千kWh -> GWh
            if self_col is not None and self_col < len(r):
                sv = _to_float(r[self_col])
                if sv is not None:
                    rec[f'self_{pfx}_GWh'] = round(sv / 1e3, 2)
            if sell_col is not None and sell_col < len(r):
                ev = _to_float(r[sell_col])
                if ev is not None:
                    rec[f'sell_{pfx}_GWh'] = round(ev / 1e3, 2)

        if c1 == '水力':
            put('水力')
        elif not in_fuel and (c2 == '計' or c3 == '計') and 'gen_火力_GWh' not in rec:
            put('火力')
        elif in_fuel and c3 == '石炭':
            put('石炭')
        elif in_fuel and ('LNG' in c3 or '天然ガス' in c3):
            put('天然ガス')
        elif in_fuel and c3 == '石油':
            put('石油')
        elif c2 == '風力' or c3 == '風力':
            put('風力')
        elif c2 in ('太陽光', '太陽電池') or c3 in ('太陽光', '太陽電池'):
            put('太陽光')
        elif c1 == '地熱' or c2 == '地熱' or c3 == '地熱':
            put('地熱')
        elif c2 == 'バイオマス' or c3 == 'バイオマス':
            put('バイオマス')
        elif c1 == '合計':
            put('合計')
            break

    return rec if rec.get('gen_合計_GWh', 0) > 0 else None


def parse_local_ep002(ep_dir: Path | None = None, log_cb=None) -> dict:
    """power_data/meti_ep002/ に置かれた電力調査統計 Excel（2014 H26〜2026全形式）を一括パース。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    ep_dir = ep_dir or LOCAL_EP002_DIR
    if not ep_dir.exists():
        return {'status': 'no_local_files'}

    all_files = sorted(list(ep_dir.glob('*.xlsx')) + list(ep_dir.glob('*.xls')))
    if not all_files:
        return {'status': 'no_local_files'}

    cap_rows = []
    gen_rows = []
    jika_by_fy: dict[int, dict] = {}
    parsed_files = 0

    for fp in all_files:
        if fp.stat().st_size < 1000:
            continue
        name = fp.name.lower()
        fy = _extract_fy_from_filename(name)
        try:
            # ファイル名に年度がない steleep002_*.xls は中身から年度推定
            if fy is None and fp.suffix.lower() == '.xls' and name.startswith('steleep002_'):
                wb_tmp = xlrd.open_workbook(str(fp))
                fy = _extract_fy_from_xls_workbook(wb_tmp)
            if not fy:
                continue

            is_1_1 = bool(re.match(r'^(?:steleep002_)?1-(?:1-)?(?:20\d{2}|h\d{2}|r\d{1,2})', name) or name.startswith('steleep002_1-1'))
            is_2_1 = bool(re.match(r'^(?:steleep002_)?2-1-(?:20\d{2}|h\d{2}|r\d{1,2})', name) or name.startswith('steleep002_2-1'))
            is_5_1 = name.startswith('5-1-') or name.startswith('steleep002_5-1')
            # 2016年度のみ 5-2-H28(速報) と 5-3-H28(確報) に分離。アルファベット順で 5-3-* が後勝ちとなるため確報が優先される。
            is_5_2 = (
                name.startswith('5-2-')
                or name.startswith('steleep002_5-2')
                or (name.startswith('5-3-') and fp.suffix.lower() == '.xlsx')
            )

            # (A) 1-1-* / 1-h28 / 1-h29 / 1-2018 / steleep002_1-1* -> 電気事業者 設備容量(GW)
            if is_1_1:
                if fp.suffix.lower() == '.xls':
                    wb = xlrd.open_workbook(str(fp))
                    for sname in wb.sheet_names():
                        ym = _month_from_sheet_name(sname, fy)
                        if not ym:
                            continue
                        rec = _parse_ep002_1_1_xls_sheet(wb.sheet_by_name(sname))
                        if rec:
                            rec['YM'] = ym
                            cap_rows.append(rec)
                else:
                    wb = openpyxl.load_workbook(fp, data_only=True, read_only=True)
                    try:
                        for sname in wb.sheetnames:
                            ym = _month_from_sheet_name(sname, fy)
                            if not ym:
                                continue
                            rec = _parse_ep002_1_1_xlsx_sheet(wb[sname])
                            if rec:
                                rec['YM'] = ym
                                cap_rows.append(rec)
                    finally:
                        wb.close()
                parsed_files += 1

            # (B) 2-1-* / steleep002_2-1* -> 電気事業者 発電実績(GWh)
            elif is_2_1:
                if fp.suffix.lower() == '.xls':
                    wb = xlrd.open_workbook(str(fp))
                    for sname in wb.sheet_names():
                        ym = _month_from_sheet_name(sname, fy)
                        if not ym:
                            continue
                        rec = _parse_ep002_2_1_xls_sheet(wb.sheet_by_name(sname))
                        if rec:
                            rec['YM'] = ym
                            gen_rows.append(rec)
                else:
                    wb = openpyxl.load_workbook(fp, data_only=True, read_only=True)
                    try:
                        for sname in wb.sheetnames:
                            ym = _month_from_sheet_name(sname, fy)
                            if not ym:
                                continue
                            rec = _parse_ep002_2_1_xlsx_sheet(wb[sname])
                            if rec:
                                rec['YM'] = ym
                                gen_rows.append(rec)
                    finally:
                        wb.close()
                parsed_files += 1

            # (C) jikahatsu2024+ -> 自家用 統合シート
            elif name.startswith('jikahatsu'):
                rec = _parse_jikahatsu_2024plus(fp, fy)
                if rec:
                    jika_by_fy.setdefault(fy, {'FY': fy}).update(rec)
                    parsed_files += 1

            # (D) 5-1-* / steleep002_5-1* -> 自家用 設備容量
            elif is_5_1:
                rec = _parse_5_1_cap(fp, fy)
                if rec:
                    jika_by_fy.setdefault(fy, {'FY': fy}).update(rec)
                    parsed_files += 1

            # (E) 5-2-* / steleep002_5-2* -> 自家用 発電実績・自家消費
            elif is_5_2:
                rec = _parse_5_2_gen(fp, fy)
                if rec:
                    jika_by_fy.setdefault(fy, {'FY': fy}).update(rec)
                    parsed_files += 1
        except Exception as e:
            log(f'[電力調査統計ローカル] ⚠ {fp.name}: {str(e)[:90]}')

    res: dict = {'parsed_files': parsed_files}
    if cap_rows:
        df_c = pd.DataFrame(cap_rows).drop_duplicates(subset=['YM'], keep='last').set_index('YM').sort_index()
        st, detail = _safe_merge_table(JP_STATS_DIR / 'ep002_capacity_monthly.csv', df_c, 'YM')
        log(f'[電力調査統計:設備容量] → {st} ({df_c.index.min()}〜{df_c.index.max()}, {len(df_c)}か月)')
        res['capacity'] = {'status': st, 'first': str(df_c.index.min()), 'last': str(df_c.index.max()), **detail}
    if gen_rows:
        df_g = pd.DataFrame(gen_rows).drop_duplicates(subset=['YM'], keep='last').set_index('YM').sort_index()
        st, detail = _safe_merge_table(JP_STATS_DIR / 'ep002_gen_monthly.csv', df_g, 'YM')
        log(f'[電力調査統計:発電実績] → {st} ({df_g.index.min()}〜{df_g.index.max()}, {len(df_g)}か月)')
        res['generation'] = {'status': st, 'first': str(df_g.index.min()), 'last': str(df_g.index.max()), **detail}
    if jika_by_fy:
        df_j = pd.DataFrame(list(jika_by_fy.values())).set_index('FY').sort_index()
        st, detail = _safe_merge_table(JP_STATS_DIR / 'ep002_jikahatsu_annual.csv', df_j, 'FY')
        log(f'[電力調査統計:自家用] → {st} ({df_j.index.min()}〜{df_j.index.max()}年度, {len(df_j)}年度)')
        res['jikahatsu'] = {'status': st, 'first': int(df_j.index.min()), 'last': int(df_j.index.max()), **detail}
    return res


def update_all_jp_stats(log_cb=None) -> dict:
    """日本の公式統計（e-Stat総合エネルギー統計＋補足調査＋Ember日本＋ローカル電力調査統計）を一括更新。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    # 1つの統計サイトの障害で、他の統計や後続のコミット・サイト更新まで止めない
    def safe(label: str, func, **kwargs) -> dict:
        try:
            return func(log_cb=log_cb, **kwargs)
        except Exception as e:
            log(f'[{label}] ❌ {str(e)[:100]}')
            return {'status': 'error', 'detail': str(e)[:100]}

    JP_STATS_DIR.mkdir(parents=True, exist_ok=True)
    results = {
        'updated_at_jst': core.now_jst().strftime('%Y-%m-%d %H:%M JST'),
        'stte': safe('総合エネルギー統計', fetch_estat_stte, min_year=1990),
        'hosoku': safe('補足調査', fetch_estat_hosoku),
        'ember_jp': safe('Ember日本', fetch_ember_japan),
        'local_ep002': safe('電力調査統計', parse_local_ep002),
    }
    status_path = JP_STATS_DIR / 'fetch_status.json'
    status_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    return results
