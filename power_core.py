"""
電力需給データ 共通コアモジュール（Dash非依存）
==============================================
各社電力需給CSVおよびJEPXスポット価格CSVの取得・データ消失保護マージ・
パース・正規化・キャッシュ管理を提供する。

power_dashboard.py（ローカルDashアプリ）、monthly_summary.py（月次集計CSV）、update_data.py（日次自動取得）、
build_site.py（GitHub Pages静的ダッシュボード生成）の共通基盤。
"""

from __future__ import annotations

import csv
import glob
import io
import json
import os
import re
import time
import warnings
import zipfile
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests

# ── 定数・共通設定 ─────────────────────────────────────────
JST = timezone(timedelta(hours=9))

BASE_DIR = Path(__file__).resolve().parent
SAVE_DIR = BASE_DIR / 'power_data'
JEPX_DIR = SAVE_DIR / 'jepx'
_PCACHE_DIR = SAVE_DIR / '.cache'

DL_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/131.0.0.0 Safari/537.36'
    ),
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,text/csv,*/*;q=0.8',
    'Accept-Language': 'ja,en-US;q=0.9,en;q=0.8',
    'Cache-Control': 'no-cache, no-store, max-age=0',
    'Pragma': 'no-cache',
}

AREA_REFERERS = {
    'hepco': 'https://www.hepco.co.jp/network/con_service/public_document/supply_demand_results/index.html',
    'tohoku': 'https://setsuden.nw.tohoku-epco.co.jp/download.html',
    'tepco': 'https://www.tepco.co.jp/forecast/html/area_data-j.html',
    'chubu': 'https://powergrid.chuden.co.jp/denkiyoho/eriajukyu_data/',
    'hokuriku': 'https://www.rikuden.co.jp/nw/denki-yoho/results_jyukyu.html',
    'kepco': 'https://www.kansai-td.co.jp/denkiyoho/area-performance/',
    'chugoku': 'https://www.energia.co.jp/nw/jukyuu/eria_jukyu.html',
    'shikoku': 'https://www.yonden.co.jp/nw/supply_demand/index.html',
    'kyushu': 'https://www.kyuden.co.jp/td_area_jukyu/jukyu.html',
    'okinawa': 'https://www.okiden.co.jp/business-support/service/supply-and-demand/',
}

AREA_NAMES = {
    'hepco': '北海道電力',
    'tohoku': '東北電力',
    'tepco': '東京電力',
    'chubu': '中部電力',
    'hokuriku': '北陸電力',
    'kepco': '関西電力',
    'chugoku': '中国電力',
    'shikoku': '四国電力',
    'kyushu': '九州電力',
    'okinawa': '沖縄電力',
}

AREA_COORDS = {
    'hepco': (43.06, 141.35, '札幌'),
    'tohoku': (38.27, 140.87, '仙台'),
    'tepco': (35.69, 139.69, '東京'),
    'chubu': (35.18, 136.91, '名古屋'),
    'hokuriku': (36.69, 137.21, '金沢'),
    'kepco': (34.69, 135.50, '大阪'),
    'chugoku': (34.40, 132.46, '広島'),
    'shikoku': (33.84, 132.77, '松山'),
    'kyushu': (33.59, 130.42, '福岡'),
    'okinawa': (26.21, 127.68, '那覇'),
}

COLS_ORDER = [
    '需要', '火力', '火力出力制御量', '原子力', '水力', '太陽光', '太陽光制御',
    '風力', '風力制御', 'バイオマス', 'バイオマス出力制御量', '地熱',
    '揚水発電', '揚水動力', '蓄電池放電', '蓄電池充電',
    '連系線移入', '連系線移出', 'その他',
]

STACK_COLORS = {
    '火力': '#ef5350',
    '原子力': '#ffd43b',
    '水力': '#38bdf8',
    '太陽光': '#ff8c24',
    '風力': '#2dd4bf',
    'バイオマス': '#7cb342',
    '地熱': '#f472b6',
    '揚水発電': '#a78bfa',
    '揚水動力': '#4c1d95',
    '蓄電池放電': '#22d3ee',
    '蓄電池充電': '#0e7490',
    '連系線移入': '#cbd5e1',
    '連系線移出': '#475569',
    '太陽光制御': '#a85200',
    '風力制御': '#115e59',
    '火力出力制御量': '#9b3a3a',
    'バイオマス出力制御量': '#3e6b1e',
    'その他': '#a1887f',
    '需要': '#ffffff',
}

NEG_REAL_COLS = ['揚水動力', '蓄電池充電']
NEG_CTRL_COLS = ['火力出力制御量', '太陽光制御', '風力制御', 'バイオマス出力制御量']

JEPX_AREA_COLS = {
    'hepco': 'エリアプライス北海道(円/kWh)',
    'tohoku': 'エリアプライス東北(円/kWh)',
    'tepco': 'エリアプライス東京(円/kWh)',
    'chubu': 'エリアプライス中部(円/kWh)',
    'hokuriku': 'エリアプライス北陸(円/kWh)',
    'kepco': 'エリアプライス関西(円/kWh)',
    'chugoku': 'エリアプライス中国(円/kWh)',
    'shikoku': 'エリアプライス四国(円/kWh)',
    'kyushu': 'エリアプライス九州(円/kWh)',
}
JEPX_SYSTEM_COL = 'システムプライス(円/kWh)'


def now_jst() -> datetime:
    return datetime.now(JST)


def fy(y: int, m: int) -> int:
    return y if m >= 4 else y - 1


def fq(m: int) -> int:
    return (m - 4) % 12 // 3 + 1


def month_range(sy: int, sm: int, ey: int, em: int):
    y, m = sy, sm
    while (y, m) <= (ey, em):
        yield y, m
        m += 1
        if m > 12:
            y, m = y + 1, 1


def shift_month(y: int, m: int, delta: int) -> tuple[int, int]:
    total = y * 12 + (m - 1) + delta
    return total // 12, total % 12 + 1


def order_for_stacking(cols):
    neg_real = [c for c in cols if c in NEG_REAL_COLS]
    neg_ctrl = [c for c in cols if c in NEG_CTRL_COLS]
    pos = [c for c in cols if c not in NEG_REAL_COLS and c not in NEG_CTRL_COLS]
    return list(reversed(pos)) + neg_real + neg_ctrl


def compute_share_columns(daily):
    """再エネ比率・再エネ+出力制御シェア・VRE制御率・再エネ全体制御率・原発比率を計算。"""
    result = {
        '再エネ比率(%)': None,
        '再エネ+出力制御シェア(%)': None,
        '出力制御率(%)': None,
        '再エネ全体制御率(%)': None,
        '原発比率(%)': None,
    }
    if '需要' not in daily.columns:
        return result
    demand = daily['需要'].replace(0, np.nan)

    re_gen_cols = [c for c in ['太陽光', '風力', '水力', 'バイオマス', '地熱'] if c in daily.columns]
    ctrl_cols_re = [c for c in ['太陽光制御', '風力制御', 'バイオマス出力制御量'] if c in daily.columns]
    if re_gen_cols:
        re_actual = daily[re_gen_cols].clip(lower=0).sum(axis=1)
        result['再エネ比率(%)'] = (re_actual / demand * 100).clip(lower=0)
        re_potential = re_actual.copy()
        if ctrl_cols_re:
            re_potential = re_potential + daily[ctrl_cols_re].abs().sum(axis=1)
        result['再エネ+出力制御シェア(%)'] = (re_potential / demand * 100).clip(lower=0)

    if '原子力' in daily.columns:
        result['原発比率(%)'] = (daily['原子力'].clip(lower=0) / demand * 100).clip(lower=0)

    var_re_cols = [c for c in ['太陽光', '風力'] if c in daily.columns]
    var_ctrl_cols = [c for c in ['太陽光制御', '風力制御'] if c in daily.columns]
    if var_re_cols and var_ctrl_cols:
        var_gen = daily[var_re_cols].clip(lower=0).sum(axis=1)
        var_ctrl = daily[var_ctrl_cols].abs().sum(axis=1)
        denom = var_gen + var_ctrl
        result['出力制御率(%)'] = (var_ctrl / denom.replace(0, np.nan) * 100).fillna(0).clip(0, 100)

    bio_re_cols = [c for c in ['太陽光', '風力', 'バイオマス'] if c in daily.columns]
    bio_ctrl_cols = [c for c in ['太陽光制御', '風力制御', 'バイオマス出力制御量'] if c in daily.columns]
    if bio_re_cols and bio_ctrl_cols:
        bio_gen = daily[bio_re_cols].clip(lower=0).sum(axis=1)
        bio_ctrl = daily[bio_ctrl_cols].abs().sum(axis=1)
        denom_b = bio_gen + bio_ctrl
        result['再エネ全体制御率(%)'] = (bio_ctrl / denom_b.replace(0, np.nan) * 100).fillna(0).clip(0, 100)

    return result


# ══════════════════════════════════════════════════════════
# URL定義 & HTTP取得（リトライ付き）
# ══════════════════════════════════════════════════════════

def area_url(key, y, m):
    if key == 'hepco':
        if (y, m) >= (2024, 4):
            return (f'https://www.hepco.co.jp/network/con_service/public_document/supply_demand_results/csv/eria_jukyu_{y}{m:02d}_01.csv', 'csv', 'shift_jis', f'{y}{m:02d}')
        elif fy(y, m) == 2018 and fq(m) == 2:
            return ('https://www.hepco.co.jp/network/con_service/public_document/supply_demand_results/xls/sup_dem_results_2018_2q.xls', 'xls', None, 'FY2018_Q2')
        else:
            return (f'https://www.hepco.co.jp/network/con_service/public_document/supply_demand_results/csv/sup_dem_results_{fy(y,m)}_{fq(m)}q.csv', 'csv', 'shift_jis', f'FY{fy(y,m)}_Q{fq(m)}')
    elif key == 'tohoku':
        if (y, m) >= (2024, 2):
            return (f'https://setsuden.nw.tohoku-epco.co.jp/common/demand/eria_jukyu_{y}{m:02d}_02.csv', 'csv', 'shift_jis', f'{y}{m:02d}')
        elif (y, m) == (2024, 1):
            return ('https://setsuden.nw.tohoku-epco.co.jp/common/demand/juyo_2023_tohoku_4Q.csv', 'csv', 'shift_jis', 'FY2023_Q4')
        else:
            return (f'https://setsuden.nw.tohoku-epco.co.jp/common/demand/juyo_{fy(y,m)}_tohoku_{fq(m)}Q.csv', 'csv', 'shift_jis', f'FY{fy(y,m)}_Q{fq(m)}')
    elif key == 'tepco':
        if (y, m) >= (2024, 1):
            return (f'https://www.tepco.co.jp/forecast/html/images/eria_jukyu_{y}{m:02d}_03.csv', 'csv', 'utf-8', f'{y}{m:02d}')
        else:
            return (f'https://www.tepco.co.jp/forecast/html/images/area-{y}.csv', 'csv', 'utf-8', f'CAL{y}')
    elif key == 'chubu':
        if (y, m) >= (2024, 4):
            return (f'https://powergrid.chuden.co.jp/denki_yoho_content_data/eria_jukyu_{fy(y,m)}.zip', 'zip', 'cp932', f'FY{fy(y,m)}')
        else:
            return (f'https://powergrid.chuden.co.jp/denki_yoho_content_data/{fy(y,m)}_areabalance_current_term.csv', 'csv', 'cp932', f'FY{fy(y,m)}')
    elif key == 'hokuriku':
        if (y, m) >= (2024, 4):
            return (f'https://www.rikuden.co.jp/nw/denki-yoho/csv/eria_jukyu_{y}{m:02d}_05.csv', 'csv', 'utf-8', f'{y}{m:02d}')
        elif (y, m) >= (2018, 10):
            return (f'https://www.rikuden.co.jp/nw_jyukyudata/attach/area_jisseki_rikuden{y}{m:02d}.csv', 'csv', 'shift_jis', f'{y}{m:02d}')
        else:
            q_months = {1: ('04', '06'), 2: ('07', '09'), 3: ('10', '12'), 4: ('01', '03')}
            s, e = q_months[fq(m)]
            file_y = y if fq(m) == 4 else fy(y, m)
            return (f'https://www.rikuden.co.jp/nw_jyukyudata/attach/area_jisseki_rikuden{file_y}{s}_{e}.csv', 'csv', 'shift_jis', f'FY{fy(y,m)}_Q{fq(m)}')
    elif key == 'kepco':
        if (y, m) >= (2024, 3):
            return (f'https://www.kansai-td.co.jp/interchange/denkiyoho/area-performance/eria_jukyu_{y}{m:02d}_06.csv', 'csv', 'utf-8', f'{y}{m:02d}')
        else:
            return (f'https://www.kansai-td.co.jp/denkiyoho/area-performance/csv/area_jyukyu_jisseki_{fy(y,m)}.csv', 'csv', 'utf-8', f'FY{fy(y,m)}')
    elif key == 'chugoku':
        if (y, m) >= (2024, 4):
            return (f'https://www.energia.co.jp/nw/jukyuu/sys/eria_jukyu_{y}{m:02d}_07.csv', 'csv', 'utf-8', f'{y}{m:02d}')
        else:
            return (f'https://www.energia.co.jp/nw/service/retailer/data/area/csv/kako-{fy(y,m)}.csv', 'csv', 'shift_jis', f'FY{fy(y,m)}')
    elif key == 'shikoku':
        if (y, m) >= (2024, 3):
            return (f'https://www.yonden.co.jp/nw/supply_demand/csv/eria_jukyu_{y}{m:02d}_08.csv', 'csv', 'utf-8', f'{y}{m:02d}')
        else:
            return (f'https://www.yonden.co.jp/nw/supply_demand/jukyu{fy(y,m)}.xlsx', 'xlsx', None, f'FY{fy(y,m)}')
    elif key == 'kyushu':
        def _ky(fy_):
            return f'H{fy_-1988}' if fy_ <= 2018 else str(fy_)
        if (y, m) >= (2024, 4):
            return (f'https://www.kyuden.co.jp/td_area_jukyu/csv/eria_jukyu_{y}{m:02d}_09.csv', 'csv', 'utf-8', f'{y}{m:02d}')
        else:
            return (f'https://www.kyuden.co.jp/td_area_jukyu/csv_area_jyukyu_jisseki/area_jyukyu_jisseki_{_ky(fy(y,m))}_{fq(m)}Q.csv', 'csv', 'utf-8', f'FY{fy(y,m)}_Q{fq(m)}')
    elif key == 'okinawa':
        if (y, m) >= (2024, 2):
            return (f'https://www.okiden.co.jp/business-support/service/supply-and-demand/csv/eria_jukyu_{y}{m:02d}_10.csv', 'csv', 'utf-8', f'{y}{m:02d}')
        else:
            return (f'https://www.okiden.co.jp/business-support/service/supply-and-demand/jukyu/csv/{fy(y,m)}.csv', 'csv', 'utf-8', f'FY{fy(y,m)}')
    raise ValueError(f'不明なエリアキー: {key}')


def _decode(raw: bytes, enc: str | None) -> str:
    candidates = [e for e in (enc, 'utf-8-sig', 'utf-8', 'cp932', 'shift_jis') if e]
    seen = set()
    for e in candidates:
        if e in seen:
            continue
        seen.add(e)
        try:
            return raw.decode(e)
        except Exception:
            pass
    return raw.decode('utf-8', errors='replace')


def _is_valid_csv(text: str) -> bool:
    s = text.strip()
    if len(s) <= 50:
        return False
    head = s[:500].lower()
    if any(tok in head for tok in ('<html', '<!doctype', '<head', '<body', 'メンテナンス', 'error 404', 'not found')):
        return False
    return True


def _request_with_retry(
    method: str,
    url: str,
    *,
    headers=None,
    data=None,
    timeout: int = 45,
    max_retries: int = 3,
    retry_404: bool = False,
    session: requests.Session | None = None,
) -> requests.Response:
    """指数バックオフ付きHTTPリクエスト。
    サイト側のファイル差し替え中（一瞬の404）や一時障害（5xx/タイムアウト）に耐える。
    """
    client = session or requests
    last_exc = None
    for attempt in range(max_retries):
        try:
            if method == 'POST':
                r = client.post(url, headers=headers, data=data, timeout=timeout)
            else:
                r = client.get(url, headers=headers, timeout=timeout)

            if r.status_code == 404:
                if retry_404 and attempt == 0:
                    time.sleep(2.0)
                    continue
                r.raise_for_status()

            if r.status_code in (429, 500, 502, 503, 504):
                last_exc = requests.HTTPError(f'HTTP {r.status_code}', response=r)
                if attempt < max_retries - 1:
                    time.sleep(2.0 * (2 ** attempt))
                    continue
                r.raise_for_status()

            r.raise_for_status()
            return r
        except requests.HTTPError as e:
            last_exc = e
            code = e.response.status_code if e.response is not None else None
            if code == 404 and not (retry_404 and attempt == 0):
                raise
            if attempt >= max_retries - 1:
                raise
            time.sleep(2.0 * (2 ** attempt))
        except (requests.ConnectionError, requests.Timeout) as e:
            last_exc = e
            if attempt >= max_retries - 1:
                raise
            time.sleep(2.0 * (2 ** attempt))
    if last_exc:
        raise last_exc
    raise RuntimeError('リクエスト失敗')


def _fetch_zip_csv(
    url: str,
    enc: str | None,
    *,
    retry_404: bool = False,
    headers=None,
    session: requests.Session | None = None,
) -> str:
    re_d = re.compile(r'^\s*"?\d{4}[/\-]')
    r = _request_with_retry(
        'GET', url, headers=headers or DL_HEADERS, timeout=60,
        retry_404=retry_404, session=session,
    )
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        names = sorted(n for n in zf.namelist() if n.lower().endswith('.csv'))
        if not names:
            raise ValueError('ZIP内にCSVなし')
        texts = [_decode(zf.read(n), enc) for n in names]
    if len(texts) == 1:
        return texts[0]
    result = texts[0].replace('\r\n', '\n').replace('\r', '\n').rstrip('\n')
    for t in texts[1:]:
        norm = t.replace('\r\n', '\n').replace('\r', '\n')
        lines = [l for l in norm.splitlines() if re_d.match(l)]
        if lines:
            result = result + '\n' + '\n'.join(lines)
    return result + '\n'


def _atomic_write_text(path: Path, text: str, encoding: str = 'utf-8-sig') -> None:
    """一時ファイル経由のアトミック書き込み（途中中断でのCSV破損を防止）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}')
    try:
        with open(tmp, 'w', encoding=encoding, newline='') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass


def _atomic_write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}')
    try:
        with open(tmp, 'wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass


# ══════════════════════════════════════════════════════════
# データ消失保護（行単位マージ＆縮小ガード）
# ══════════════════════════════════════════════════════════

_NUM_EMPTY = {'', '-', '−', 'ー', '－', 'nan', 'none', 'null', 'n/a'}


def _canonical_date_key(s: str) -> str | None:
    s = s.strip().strip('"')
    m = re.match(r'^(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})$', s)
    if m:
        return f'{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}'
    m = re.match(r'^(\d{4})(\d{2})(\d{2})$', s)
    if m:
        return f'{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}'
    return None


def _canonical_time_key(s: str) -> str | None:
    s = s.strip().strip('"')
    m = re.match(r'^(\d{1,2}):(\d{2})(?::\d{2})?$', s)
    if m:
        return f'{int(m.group(1)):02d}:{int(m.group(2)):02d}'
    m = re.match(r'^(\d{1,2})時$', s)
    if m:
        return f'{int(m.group(1)):02d}:00'
    return None


def _row_has_numeric_values(fields: list[str], start_idx: int = 2) -> bool:
    for v in fields[start_idx:]:
        t = v.strip().strip('"').replace(',', '')
        if t.lower() in _NUM_EMPTY:
            continue
        try:
            float(t)
            return True
        except ValueError:
            continue
    return False


def _extract_power_csv_parts(text: str):
    """電力需給CSVを (header_lines, header_cols, rows_map, valid_map) に分解する。
    rows_map: {(YYYY-MM-DD, HH:MM): raw_line}
    valid_map: {(YYYY-MM-DD, HH:MM): bool}  # 有効な数値列が1つ以上あるか
    """
    norm = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    raw_lines = [l for l in norm.splitlines() if l.strip()]
    if not raw_lines:
        return [], [], {}, {}

    header_idx = None
    header_cols = []
    for i, line in enumerate(raw_lines[:15]):
        try:
            fields = next(csv.reader([line]))
        except Exception:
            continue
        f0 = fields[0].strip().upper() if len(fields) > 0 else ''
        f1 = fields[1].strip().upper() if len(fields) > 1 else ''
        if f0 in ('DATE', '月日') and f1 in ('TIME', '時刻'):
            header_idx = i
            header_cols = [c.strip() for c in fields]
            break

    if header_idx is None:
        return [], [], {}, {}

    # 東京電力の旧形式のように DATE,TIME 行の下にも見出しが続く場合があるため、最初のデータ行の手前までを見出しとする
    data_idx = next(
        (i for i in range(header_idx + 1, len(raw_lines))
         if _canonical_date_key(raw_lines[i].split(',')[0])),
        header_idx + 1,
    )
    header_lines = raw_lines[:data_idx]
    rows_map: dict[tuple[str, str], str] = {}
    valid_map: dict[tuple[str, str], bool] = {}
    last_date = ''

    for line in raw_lines[data_idx:]:
        try:
            fields = next(csv.reader([line]))
        except Exception:
            continue
        if len(fields) < 3:
            continue
        # 北海道電力の旧形式は月日が各日の先頭行にしか無いため、直前の月日で補う
        if fields[0].strip():
            last_date = fields[0].strip()
        elif last_date and line.startswith(','):
            fields[0] = last_date
            line = last_date + line
        dk = _canonical_date_key(fields[0])
        tk = _canonical_time_key(fields[1])
        if not dk or not tk:
            continue
        key = (dk, tk)
        has_val = _row_has_numeric_values(fields, start_idx=2)
        # 同一CSV内で重複キーがある場合は有効値ありを優先
        if key not in rows_map or has_val or not valid_map.get(key, False):
            rows_map[key] = line
            valid_map[key] = has_val

    return header_lines, header_cols, rows_map, valid_map


def merge_power_csv(existing_text: str | None, new_text: str, *, partial_update: bool = False) -> tuple[str, str, dict]:
    """既存CSVと新CSVを安全にマージする。

    サイト側のデータ処理・一時障害で以下の事象が起きてもローカル既存データを保護する:
      1. 新CSVが空・HTML・有効データ行0件 → 上書き拒否（既存維持）
      2. 新CSVで既存の日付・時間帯の行が消えている／数値が空欄化している
         → 既存行を保持したまま、新CSVにある有効行のみ追加・更新（行単位マージ）
      3. ヘッダ列構造が変わった上に有効行数が10%超減少 → 上書き拒否

    partial_update=True の場合は、北海道電力の日次速報CSVのように月内の一部日付のみを
    既存月次CSVへ追記・補完する用途として扱い、他日付が新CSVに含まれないことを欠落警告にしない。

    戻り値: (保存すべきCSV文字列, status, detail_dict)
      status:
        'new'              : 新規作成
        'unchanged'        : 変更なし
        'updated'          : 正常更新（欠落なし）
        'merged_protected' : 新データを取り込みつつ、サイト側から消えた既存行を保護してマージ
        'protected_kept'   : サイト側で既存行が欠落/空欄化していたため既存データを保護
        'protected_empty'  : 新CSVに有効データ行が無かったため上書き拒否
        'protected_shrunk' : スキーマ変更かつ行数大幅減少のため上書き拒否
    """
    n_hdr, n_cols, n_rows, n_valid = _extract_power_csv_parts(new_text)
    n_valid_cnt = sum(1 for v in n_valid.values() if v)

    if not existing_text:
        if not n_hdr or n_valid_cnt == 0:
            return '', 'protected_empty', {'new_valid': n_valid_cnt, 'existing_valid': 0}
        ordered = [n_rows[k] for k in sorted(n_rows.keys())]
        out = '\n'.join(n_hdr + ordered) + '\n'
        return out, 'new', {
            'new_valid': n_valid_cnt,
            'existing_valid': 0,
            'added': len(ordered),
            'updated': 0,
            'preserved': 0,
        }

    e_hdr, e_cols, e_rows, e_valid = _extract_power_csv_parts(existing_text)
    e_valid_cnt = sum(1 for v in e_valid.values() if v)

    # 新CSVがパース不能・有効行ゼロなら絶対に上書きしない
    if not n_hdr or n_valid_cnt == 0:
        return existing_text, 'protected_empty', {
            'existing_valid': e_valid_cnt,
            'new_valid': n_valid_cnt,
            'preserved': e_valid_cnt,
        }

    # 既存CSVが旧形式などで標準DATE,TIMEヘッダとして分解できない場合のフォールバック
    if not e_hdr or not e_rows:
        norm_new = new_text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
        norm_old = existing_text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
        if norm_new == norm_old:
            return existing_text, 'unchanged', {'existing_valid': 0, 'new_valid': n_valid_cnt}
        return norm_new, 'updated', {'existing_valid': 0, 'new_valid': n_valid_cnt}

    # 列名比較（全角括弧や空白差を吸収）
    def _norm_col(c: str) -> str:
        return c.replace('（', '(').replace('）', ')').replace('　', '').replace(' ', '')

    same_schema = [_norm_col(c) for c in e_cols] == [_norm_col(c) for c in n_cols]

    if not same_schema:
        # スキーマ変更時は、既存有効行の90%未満しか無い不完全データなら拒否
        if e_valid_cnt > 0 and n_valid_cnt < e_valid_cnt * 0.9:
            return existing_text, 'protected_shrunk', {
                'existing_valid': e_valid_cnt,
                'new_valid': n_valid_cnt,
                'preserved': e_valid_cnt,
            }
        ordered = [n_rows[k] for k in sorted(n_rows.keys())]
        out = '\n'.join(n_hdr + ordered) + '\n'
        return out, 'updated', {
            'existing_valid': e_valid_cnt,
            'new_valid': n_valid_cnt,
            'schema_changed': True,
        }

    # 同一スキーマ → 行単位マージ（Union + 新しい有効値優先）
    merged = dict(e_rows)
    added = 0
    updated = 0
    preserved_blanked = 0

    for k, new_line in n_rows.items():
        if k not in merged:
            merged[k] = new_line
            added += 1
        else:
            if n_valid.get(k, False):
                if merged[k] != new_line:
                    merged[k] = new_line
                    updated += 1
            else:
                # 新側が空欄/ハイフン化しているが既存に有効値がある → 既存を保護
                if e_valid.get(k, False):
                    preserved_blanked += 1

    # 既存に有効値があるのに新CSVから丸ごと消えた行数（部分追記モード時は欠落扱いしない）
    preserved_dropped = 0 if partial_update else sum(
        1 for k, is_v in e_valid.items() if is_v and k not in n_rows
    )
    preserved_total = preserved_dropped + preserved_blanked

    ordered = [merged[k] for k in sorted(merged.keys())]
    out = '\n'.join(n_hdr + ordered) + '\n'

    detail = {
        'existing_valid': e_valid_cnt,
        'new_valid': n_valid_cnt,
        'merged_total': len(ordered),
        'added': added,
        'updated': updated,
        'preserved': preserved_total,
        'preserved_dropped': preserved_dropped,
        'preserved_blanked': preserved_blanked,
    }

    if preserved_total > 0:
        if added == 0 and updated == 0:
            return existing_text, 'protected_kept', detail
        return out, 'merged_protected', detail

    if added == 0 and updated == 0:
        return existing_text, 'unchanged', detail

    return out, 'updated', detail


def _extract_jepx_parts(text: str):
    norm = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    raw_lines = [l for l in norm.splitlines() if l.strip()]
    if not raw_lines:
        return '', {}, {}
    header_idx = None
    for i, l in enumerate(raw_lines[:5]):
        if '受渡日' in l and '時刻コード' in l:
            header_idx = i
            break
    if header_idx is None:
        return '', {}, {}

    header = raw_lines[header_idx]
    rows_map: dict[tuple[str, int], str] = {}
    valid_map: dict[tuple[str, int], bool] = {}

    for line in raw_lines[header_idx + 1:]:
        parts = line.split(',')
        if len(parts) < 6:
            continue
        dk = _canonical_date_key(parts[0])
        if not dk:
            continue
        try:
            code = int(parts[1].strip())
        except ValueError:
            continue
        key = (dk, code)
        has_val = _row_has_numeric_values(parts, start_idx=2)
        if key not in rows_map or has_val or not valid_map.get(key, False):
            rows_map[key] = line
            valid_map[key] = has_val

    return header, rows_map, valid_map


def merge_jepx_csv(existing_text: str | None, new_text: str) -> tuple[str, str, dict]:
    """JEPXスポット価格CSVを行単位で安全にマージする。"""
    n_hdr, n_rows, n_valid = _extract_jepx_parts(new_text)
    n_valid_cnt = sum(1 for v in n_valid.values() if v)

    if not existing_text:
        if not n_hdr or n_valid_cnt == 0:
            return '', 'protected_empty', {'new_valid': n_valid_cnt, 'existing_valid': 0}
        ordered = [n_rows[k] for k in sorted(n_rows.keys())]
        return '\n'.join([n_hdr] + ordered) + '\n', 'new', {'added': len(ordered), 'preserved': 0}

    e_hdr, e_rows, e_valid = _extract_jepx_parts(existing_text)
    e_valid_cnt = sum(1 for v in e_valid.values() if v)

    if not n_hdr or n_valid_cnt == 0:
        return existing_text, 'protected_empty', {
            'existing_valid': e_valid_cnt,
            'new_valid': n_valid_cnt,
            'preserved': e_valid_cnt,
        }

    merged = dict(e_rows)
    added = 0
    updated = 0
    preserved_blanked = 0

    for k, new_line in n_rows.items():
        if k not in merged:
            merged[k] = new_line
            added += 1
        elif n_valid.get(k, False):
            if merged[k] != new_line:
                merged[k] = new_line
                updated += 1
        elif e_valid.get(k, False):
            preserved_blanked += 1

    preserved_dropped = sum(1 for k, is_v in e_valid.items() if is_v and k not in n_rows)
    preserved_total = preserved_dropped + preserved_blanked

    ordered = [merged[k] for k in sorted(merged.keys())]
    out = '\n'.join([n_hdr] + ordered) + '\n'
    detail = {
        'existing_valid': e_valid_cnt,
        'new_valid': n_valid_cnt,
        'merged_total': len(ordered),
        'added': added,
        'updated': updated,
        'preserved': preserved_total,
    }

    if preserved_total > 0:
        if added == 0 and updated == 0:
            return existing_text, 'protected_kept', detail
        return out, 'merged_protected', detail

    if added == 0 and updated == 0:
        return existing_text, 'unchanged', detail

    return out, 'updated', detail


_HEPCO_22COL_HEADER = [
    '単位[MW平均],,,供給力,,,,,,,,,,,,,,,,,,',
    'DATE,TIME,エリア需要,原子力,火力(LNG),火力(石炭),火力(石油),火力(その他),火力出力制御量,水力,地熱,バイオマス,バイオマス出力制御量,太陽光発電実績,太陽光出力制御量,風力発電実績,風力出力制御量,揚水,蓄電池,連系線,その他,合計',
]


def _convert_hepco_daily_to_22col(text: str) -> dict[str, list[str]]:
    """北海道電力の日次速報CSV（20列・時刻「0:00～0:30」形式）を
    月次CSV（22列・DATE,TIME形式）の行リストへ変換し、年月(YYYY-MM)ごとに返す。
    """
    norm = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    by_ym: dict[str, list[str]] = {}
    for line in norm.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            fields = next(csv.reader([line]))
        except Exception:
            continue
        if len(fields) < 20:
            continue
        dk = _canonical_date_key(fields[0])
        if not dk:
            continue
        tm = re.match(r'^\s*(\d{1,2}):(\d{2})', fields[1])
        if not tm:
            continue
        if not _row_has_numeric_values(fields, start_idx=2):
            continue
        y_s, m_s, d_s = dk.split('-')
        ym = f'{y_s}-{m_s}'
        date_fmt = f'{y_s}/{m_s}/{d_s}'
        time_fmt = f'{int(tm.group(1)):02d}:{int(tm.group(2)):02d}'
        vals = [c.strip() for c in fields[2:20]]
        # 20列 → 22列: 火力出力制御量(index 8) と バイオマス出力制御量(index 12) を空欄挿入
        row22 = (
            [date_fmt, time_fmt]
            + vals[0:6]   # エリア需要, 原子力, 火力4種
            + ['']        # 火力出力制御量
            + vals[6:9]   # 水力, 地熱, バイオマス
            + ['']        # バイオマス出力制御量
            + vals[9:18]  # 太陽光2, 風力2, 揚水, 蓄電池, 連系線, その他, 合計
        )
        by_ym.setdefault(ym, []).append(','.join(row22))
    return by_ym


def _drop_confirmed_hepco_rows(existing_text: str | None, rows: list[str]) -> list[str]:
    """日次速報の行から、既に週次確定値が入っている日時を除く。

    速報には火力出力制御量の列が無く空欄で保存されるため、この列に値があれば確定値とみなす。
    """
    if not existing_text:
        return rows
    _, cols, e_rows, _ = _extract_power_csv_parts(existing_text)
    if '火力出力制御量' not in cols:
        return rows
    ci = cols.index('火力出力制御量')
    confirmed = set()
    for k, line in e_rows.items():
        cells = line.split(',')
        if len(cells) > ci and cells[ci].strip():
            confirmed.add(k)
    out = []
    for line in rows:
        cells = line.split(',')
        if (_canonical_date_key(cells[0]), _canonical_time_key(cells[1])) not in confirmed:
            out.append(line)
    return out


def _count_unique_dates_in_csv(path: Path) -> int:
    """月次CSV内のユニーク日数を軽量に数える（不完全月の検出用）。"""
    try:
        text = path.read_text(encoding='utf-8-sig', errors='replace')
    except Exception:
        return 0
    _, _, rows_map, valid_map = _extract_power_csv_parts(text)
    return len({k[0] for k, ok in valid_map.items() if ok})


def _days_in_month(y: int, m: int) -> int:
    ny, nm = shift_month(y, m, 1)
    return (date(ny, nm, 1) - date(y, m, 1)).days


# ══════════════════════════════════════════════════════════
# ダウンロード実行エンジン（電力各社 + JEPX）
# ══════════════════════════════════════════════════════════

def run_download(
    save_dir=SAVE_DIR,
    target_areas=None,
    force: bool = False,
    log_cb=None,
    done_cb=None,
    recent_months: int = 4,
    backfill_from=(2024, 4),
    retry_failed_pass: bool = False,
):
    """各社電力需給CSVをダウンロードし、行単位マージ＆データ消失保護付きで保存する。

    工夫点:
    - 直近 `recent_months` ヶ月（既定4ヶ月）を自動再チェックし、東北電力のような
      公開遅延や、サイト側で一時的に非公開→再公開されたデータを自動回収する。
    - `backfill_from`（既定2024/04）以降で未取得の月・日数が不足している過去月も
      自動的に再チェックする。
    - 同一実行内で中部電力などの年度単位ファイルを重複ダウンロードしない。
    - 既存CSVに対して行単位マージを行い、サイト側処理による行欠落・空欄化・
      空ファイル・メンテナンスHTML応答から既存データを保護する。
    - `retry_failed_pass=True` の場合、1パス目でエラーになった対象のみ待機後に再試行する。
    """
    save_dir = Path(save_dir)
    save_dir.mkdir(parents=True, exist_ok=True)
    old_dir = save_dir / 'old_format'
    old_dir.mkdir(exist_ok=True)

    if target_areas is None:
        target_areas = list(AREA_NAMES.keys())

    now = now_jst()
    all_months = list(month_range(2016, 4, now.year, now.month))
    recent_set = {shift_month(now.year, now.month, -i) for i in range(max(1, recent_months))}
    total = len(all_months) * len(target_areas)

    def log(msg: str):
        if log_cb:
            log_cb(msg)

    stats = {
        'new': 0,
        'update': 0,
        'protected': 0,
        'skip': 0,
        'nodata': 0,
        'error': 0,
    }
    area_events: dict[str, list[dict]] = {k: [] for k in target_areas}
    fetched_this_run: set[tuple[str, str]] = set()
    retry_queue: list[tuple[int, int, str]] = []
    sessions: dict[str, requests.Session] = {}
    job = 0

    def _record_error(y: int, m: int, key: str, event: dict, is_retry: bool):
        stats['error'] += 1
        area_events[key].append({'month': f'{y}-{m:02d}', **event})
        if retry_failed_pass and not is_retry and (y, m, key) not in retry_queue:
            retry_queue.append((y, m, key))

    def _get_session(key: str) -> tuple[requests.Session, dict]:
        if key not in sessions:
            s = requests.Session()
            s.headers.update(DL_HEADERS)
            ref = AREA_REFERERS.get(key)
            if ref:
                s.headers['Referer'] = ref
            # Imperva等のWAFがある社は一覧ページを1回だけ訪れて通常Cookieを受け取る
            if key == 'okinawa' and ref:
                try:
                    s.get(ref, timeout=20)
                except Exception:
                    pass
            sessions[key] = s
        hdrs = dict(DL_HEADERS)
        if AREA_REFERERS.get(key):
            hdrs['Referer'] = AREA_REFERERS[key]
        return sessions[key], hdrs

    def _fetch_chubu_recent_monthly(y: int, m: int, label: str, is_retry: bool = False):
        """中部電力の最新月（年度ZIPに未収録の当月・先月）は単独CSVで公開されるため別途取得する。"""
        d = save_dir / f'{y}-{m:02d}'
        d.mkdir(exist_ok=True)
        outpath = d / f'chubu_{y}{m:02d}.csv'
        already = outpath.exists() and outpath.stat().st_size > 100
        m_url = f'https://powergrid.chuden.co.jp/denki_yoho_content_data/eria_jukyu_{y}{m:02d}_04.csv?_ts={int(time.time())}'
        sess, hdrs = _get_session('chubu')
        try:
            r = _request_with_retry('GET', m_url, headers=hdrs, timeout=45, retry_404=False, session=sess)
            text = _decode(r.content, 'cp932')
            if not _is_valid_csv(text):
                raise ValueError('データなし/HTML応答')
            existing_text = outpath.read_text(encoding='utf-8-sig', errors='replace') if already else None
            merged_text, st, detail = merge_power_csv(existing_text, text)
            _apply_merge_result(outpath, merged_text, st, detail, f'{label}(月次)', 'chubu', f'{y}-{m:02d}', is_retry)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            if code == 404:
                # 過去確定月は年度ZIP側へ統合されるため404は正常
                return
            log(f'{label}(月次) ❌ HTTP {code}')
            _record_error(y, m, 'chubu', {'status': f'http_{code}'}, is_retry)
        except Exception as e:
            log(f'{label}(月次) ❌ {str(e)[:100]}')
            _record_error(y, m, 'chubu', {'status': 'error', 'detail': str(e)[:100]}, is_retry)

    def _process_one(y: int, m: int, key: str, label: str, is_recent: bool, is_retry: bool = False):
        try:
            url, ext, enc, file_id = area_url(key, y, m)
        except Exception as e:
            log(f'{label} ❌ URL生成エラー: {e}')
            stats['error'] += 1
            return

        is_monthly = file_id == f'{y}{m:02d}'
        cache_key = (key, file_id)
        save_ext = 'csv' if ext == 'zip' else ext

        if is_monthly:
            d = save_dir / f'{y}-{m:02d}'
            d.mkdir(exist_ok=True)
            outpath = d / f'{key}_{y}{m:02d}.{save_ext}'
        else:
            outpath = old_dir / f'{key}_{file_id}.{save_ext}'

        already = outpath.exists() and outpath.stat().st_size > 100

        # 中部電力は年度ZIPのほかに最新月の単独CSVも存在するため、直近月なら月次CSVも確認する
        if key == 'chubu' and (y, m) >= (2024, 4) and is_recent:
            _fetch_chubu_recent_monthly(y, m, label, is_retry=is_retry)

        if not is_retry and cache_key in fetched_this_run:
            stats['skip'] += 1
            return

        # スキップ判定: 既存ファイルがあり、forceでなく、直近月でもない場合
        need_incomplete_check = False
        if already and not force and not is_recent and is_monthly and (y, m) >= backfill_from:
            # 過去完了月なのに日数が不足している場合は自動バックフィル対象
            if (y, m) < (now.year, now.month):
                exp_days = _days_in_month(y, m)
                got_days = _count_unique_dates_in_csv(outpath)
                if got_days < exp_days:
                    need_incomplete_check = True

        if already and not force and not is_recent and not need_incomplete_check:
            # NOTE: ここで fetched_this_run に追加すると、中部電力のような年度ファイルが
            # 後半の is_recent 月に来たときにもスキップされてしまうため追加しない。
            stats['skip'] += 1
            return

        # 2024/04より前の未取得ファイルでも、既に存在しなければ取得を試みる
        tag = '(再試行)' if is_retry else ('(欠損月補完)' if need_incomplete_check else ('(直近月チェック)' if is_recent and already else ''))
        action = '🔄' if already else '⬇'
        log(f'{label} {action}{tag} ... ')

        req_url = url
        if is_recent or need_incomplete_check or force:
            sep = '&' if '?' in url else '?'
            req_url = f'{url}{sep}_ts={int(time.time())}'

        sess, hdrs = _get_session(key)
        try:
            if ext == 'zip':
                text = _fetch_zip_csv(req_url, enc, retry_404=already or is_recent, headers=hdrs, session=sess)
                if not _is_valid_csv(text):
                    raise ValueError('データなし/HTML応答')
                existing_text = outpath.read_text(encoding='utf-8-sig', errors='replace') if already else None
                merged_text, st, detail = merge_power_csv(existing_text, text)
                _apply_merge_result(outpath, merged_text, st, detail, label, key, f'{y}-{m:02d}', is_retry)
            elif ext in ('xlsx', 'xls'):
                r = _request_with_retry('GET', req_url, headers=hdrs, timeout=45, retry_404=already, session=sess)
                raw = r.content
                if len(raw) < 200 or b'<html' in raw[:300].lower():
                    raise ValueError('不正なExcelレスポンス')
                if already and outpath.read_bytes() == raw:
                    log(f'{label} 変更なし')
                    stats['skip'] += 1
                else:
                    _atomic_write_bytes(outpath, raw)
                    log(f'{label} ✅ 保存({ext})')
                    stats['update' if already else 'new'] += 1
                    area_events[key].append({'month': f'{y}-{m:02d}', 'status': 'updated' if already else 'new'})
            else:
                r = _request_with_retry('GET', req_url, headers=hdrs, timeout=45, retry_404=already or is_recent, session=sess)
                text = _decode(r.content, enc)
                if not _is_valid_csv(text):
                    raise ValueError('データなし/HTML応答')
                existing_text = outpath.read_text(encoding='utf-8-sig', errors='replace') if already else None
                merged_text, st, detail = merge_power_csv(existing_text, text)
                _apply_merge_result(outpath, merged_text, st, detail, label, key, f'{y}-{m:02d}', is_retry)

            fetched_this_run.add(cache_key)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            # 東北電力: 確定月次CSVが404のとき、リアルタイム速報ZIPへ自動フォールバック
            if code == 404 and key == 'tohoku' and (y, m) >= (2024, 2) and (is_recent or need_incomplete_check):
                rt_url = f'https://setsuden.nw.tohoku-epco.co.jp/get_realtime_jukyu.php?year={y}&month={m}&_ts={int(time.time())}'
                try:
                    rt_text = _fetch_zip_csv(rt_url, 'cp932', retry_404=False, headers=hdrs, session=sess)
                    if _is_valid_csv(rt_text):
                        existing_text = outpath.read_text(encoding='utf-8-sig', errors='replace') if already else None
                        merged_text, st, detail = merge_power_csv(existing_text, rt_text)
                        _apply_merge_result(outpath, merged_text, st, detail, f'{label}(速報ZIP)', key, f'{y}-{m:02d}', is_retry)
                        fetched_this_run.add(cache_key)
                        time.sleep(0.8)
                        return
                except Exception as rt_e:
                    log(f'{label}(速報ZIP) － 取得不可: {str(rt_e)[:80]}')

            if code == 404:
                note = '（既存データ保護）' if already else ''
                log(f'{label} － 404(未公開/非公開){note}')
                stats['nodata'] += 1
                area_events[key].append({'month': f'{y}-{m:02d}', 'status': 'nodata_404', 'preserved_local': already})
            else:
                log(f'{label} ❌ HTTP {code}')
                _record_error(y, m, key, {'status': f'http_{code}'}, is_retry)
        except Exception as e:
            log(f'{label} ❌ {str(e)[:100]}')
            _record_error(y, m, key, {'status': 'error', 'detail': str(e)[:100]}, is_retry)

        time.sleep(0.8)

    def _apply_merge_result(outpath: Path, merged_text: str, st: str, detail: dict, label: str, key: str, ym: str, is_retry: bool):
        if st == 'unchanged':
            log(f'{label} 変更なし')
            stats['skip'] += 1
            return
        if st in ('protected_empty', 'protected_kept', 'protected_shrunk'):
            log(f'{label} 🛡 データ保護発動({st}: 既存{detail.get("existing_valid", 0)}行維持 / 新規{detail.get("new_valid", 0)}行)')
            stats['protected'] += 1
            area_events[key].append({'month': ym, 'status': st, **detail})
            return
        if st == 'merged_protected':
            _atomic_write_text(outpath, merged_text, encoding='utf-8-sig')
            log(
                f'{label} 🛡✅ 保護マージ保存(+{detail.get("added", 0)}行 / 更新{detail.get("updated", 0)}行 / '
                f'消失保護{detail.get("preserved", 0)}行)'
            )
            stats['update'] += 1
            stats['protected'] += 1
            area_events[key].append({'month': ym, 'status': st, **detail})
            return
        # new or updated
        _atomic_write_text(outpath, merged_text, encoding='utf-8-sig')
        kb = len(merged_text.encode('utf-8-sig')) // 1024
        log(f'{label} ✅ 保存({kb}KB / +{detail.get("added", 0)}行 更新{detail.get("updated", 0)}行)')
        stats['new' if st == 'new' else 'update'] += 1
        area_events[key].append({'month': ym, 'status': st, **detail})

    for y, m in all_months:
        is_recent = (y, m) in recent_set
        for key in target_areas:
            job += 1
            label = f'[{job:>5}/{total}] {y}/{m:02d} {AREA_NAMES.get(key, key)}'
            _process_one(y, m, key, label, is_recent=is_recent, is_retry=False)

    # エラーが出た対象のみ待機後に2パス目のリトライを実行
    if retry_failed_pass and retry_queue:
        log(f'\n⏳ 一時エラー {len(retry_queue)} 件を 15 秒後に再試行します...')
        time.sleep(15)
        for y, m, key in retry_queue:
            # 1パス目のエラーを取り消し、再試行の結果だけを残す
            keep = [
                ev for ev in area_events[key]
                if not (ev.get('month') == f'{y}-{m:02d}'
                        and (ev['status'] == 'error' or ev['status'].startswith('http_')))
            ]
            stats['error'] -= len(area_events[key]) - len(keep)
            area_events[key] = keep
            label = f'[RETRY] {y}/{m:02d} {AREA_NAMES.get(key, key)}'
            _process_one(y, m, key, label, is_recent=True, is_retry=True)

    # 北海道電力: 週次CSVに統合される前の直近7日分の日次速報CSV（denkiyoho.hepco.co.jp）を補完マージ
    # （日次ファイルは週次CSV統合後に404で消えるため、毎日回収して月次CSVへ保護蓄積する）
    if 'hepco' in target_areas:
        sess, _ = _get_session('hepco')
        hepco_rt_hdrs = dict(DL_HEADERS)
        hepco_rt_hdrs['Referer'] = 'https://denkiyoho.hepco.co.jp/supply_demand_results.html'
        daily_by_ym: dict[str, list[str]] = {}
        today_d = now.date()
        for delta in range(6, -1, -1):
            td = today_d - timedelta(days=delta)
            ymd = td.strftime('%Y%m%d')
            d_url = f'https://denkiyoho.hepco.co.jp/area/data/{ymd}_hokkaido_jukyu.csv?_ts={int(time.time())}'
            try:
                r = _request_with_retry('GET', d_url, headers=hepco_rt_hdrs, timeout=30, max_retries=2, retry_404=False, session=sess)
                txt = _decode(r.content, 'cp932')
                if not _is_valid_csv(txt):
                    continue
                for ym, rows in _convert_hepco_daily_to_22col(txt).items():
                    daily_by_ym.setdefault(ym, []).extend(rows)
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else 0
                if code == 404:
                    continue  # 週次CSVへ統合済みで削除された過去日は正常
                log(f'[HEPCO速報] {ymd} ❌ HTTP {code}')
            except Exception as e:
                log(f'[HEPCO速報] {ymd} ❌ {str(e)[:80]}')
            time.sleep(0.4)

        for ym, rows in sorted(daily_by_ym.items()):
            if not rows:
                continue
            y_s, m_s = ym.split('-')
            d_dir = save_dir / ym
            d_dir.mkdir(exist_ok=True)
            outpath = d_dir / f'hepco_{y_s}{m_s}.csv'
            already = outpath.exists() and outpath.stat().st_size > 100
            existing_text = outpath.read_text(encoding='utf-8-sig', errors='replace') if already else None
            # 週次確定値が入っている日時は確定値を優先し、未収録・空欄・速報値の日時だけ日次速報で更新する
            rows = _drop_confirmed_hepco_rows(existing_text, rows)
            if not rows:
                continue
            synth_csv = '\n'.join(_HEPCO_22COL_HEADER + rows) + '\n'
            merged_text, st, detail = merge_power_csv(existing_text, synth_csv, partial_update=True)
            label = f'[HEPCO速報] {y_s}/{m_s} 北海道電力'
            if st in ('new', 'updated', 'merged_protected'):
                # 同月の nodata_404 イベントが出ていれば速報で補完できたので取り除く
                area_events['hepco'] = [
                    ev for ev in area_events['hepco']
                    if not (ev.get('month') == ym and ev.get('status') == 'nodata_404')
                ]
            _apply_merge_result(outpath, merged_text, st, detail, label, 'hepco', ym, False)

    for _s in sessions.values():
        try:
            _s.close()
        except Exception:
            pass

    summary = (
        f"完了: 新規{stats['new']} 更新{stats['update']} 保護発動{stats['protected']} "
        f"スキップ{stats['skip']} 未公開{stats['nodata']} エラー{stats['error']}"
    )
    log(f'\n{"=" * 50}\n{summary}')
    stats['events'] = area_events
    if done_cb:
        done_cb(stats)
    return stats


def download_jepx(log_cb=None, jepx_dir=JEPX_DIR):
    """JEPXスポット価格CSVを年度別にダウンロード（データ消失保護マージ付き）。"""
    jepx_dir = Path(jepx_dir)
    jepx_dir.mkdir(parents=True, exist_ok=True)
    now = now_jst()
    current_fy = fy(now.year, now.month)
    # 4〜5月は前年度末の確定値反映も再チェックする
    check_fys = {current_fy}
    if now.month in (4, 5):
        check_fys.add(current_fy - 1)

    stats = {'new': 0, 'update': 0, 'protected': 0, 'skip': 0, 'error': 0, 'events': []}
    JEPX_DL_BASE = 'https://www.jepx.jp/_download.php'
    JEPX_REFERER = 'https://www.jepx.jp/electricpower/market-data/spot/'

    def log(msg: str):
        if log_cb:
            log_cb(msg)

    for year_fy in range(2012, current_fy + 1):
        fname = f'spot_summary_{year_fy}.csv'
        outpath = jepx_dir / fname
        already = outpath.exists() and outpath.stat().st_size > 1000
        should_check = year_fy in check_fys

        if already and not should_check:
            stats['skip'] += 1
            continue

        log(f'JEPX FY{year_fy} {"🔄" if already else "⬇"} ...')
        try:
            ts = int(time.time() * 1000)
            url = f'{JEPX_DL_BASE}?timestamp={ts}'
            headers = {
                **DL_HEADERS,
                'Content-Type': 'application/x-www-form-urlencoded',
                'Referer': JEPX_REFERER,
            }
            r = _request_with_retry(
                'POST', url, headers=headers,
                data={'dir': 'spot_summary', 'file': fname},
                timeout=60, retry_404=already,
            )
            text = _decode(r.content, 'cp932')
            if '受渡日' not in text[:300]:
                raise ValueError(f'予期しないレスポンス: {text[:100]}')

            existing_text = outpath.read_text(encoding='cp932', errors='replace') if already else None
            merged_text, st, detail = merge_jepx_csv(existing_text, text)

            if st == 'unchanged':
                log(f'JEPX FY{year_fy} 変更なし')
                stats['skip'] += 1
            elif st in ('protected_empty', 'protected_kept'):
                log(f'JEPX FY{year_fy} 🛡 データ保護発動({st})')
                stats['protected'] += 1
                stats['events'].append({'fy': year_fy, 'status': st, **detail})
            else:
                _atomic_write_text(outpath, merged_text, encoding='cp932')
                kb = outpath.stat().st_size // 1024
                if st == 'merged_protected':
                    log(f'JEPX FY{year_fy} 🛡✅ 保護マージ保存({kb}KB / 保護{detail.get("preserved", 0)}行)')
                    stats['update'] += 1
                    stats['protected'] += 1
                else:
                    log(f'JEPX FY{year_fy} ✅ 保存({kb}KB)')
                    stats['new' if st == 'new' else 'update'] += 1
                stats['events'].append({'fy': year_fy, 'status': st, **detail})
                _jepx_cache.pop(str(year_fy), None)
                _jepx_area_cache.pop(year_fy, None)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            log(f'JEPX FY{year_fy} - HTTP {code}')
            stats['error'] += 1
            stats['events'].append({'fy': year_fy, 'status': f'http_{code}'})
        except Exception as e:
            log(f'JEPX FY{year_fy} ❌ {str(e)[:100]}')
            stats['error'] += 1
            stats['events'].append({'fy': year_fy, 'status': 'error', 'detail': str(e)[:100]})
        time.sleep(1.0)

    log(
        f'JEPX完了: 新規{stats["new"]} 更新{stats["update"]} '
        f'保護{stats["protected"]} スキップ{stats["skip"]} エラー{stats["error"]}'
    )
    return stats


# ══════════════════════════════════════════════════════════
# パーサー・正規化・キャッシュロード
# ══════════════════════════════════════════════════════════

def _parse_dt_series(date_series: pd.Series, time_series: pd.Series | None = None) -> pd.Series:
    """ベクトル化された高速日時パーサー（24:00表記・8桁日付・N時表記対応）。"""
    d = date_series.astype(str).str.strip()
    d = d.str.replace(r'^(\d{4})(\d{2})(\d{2})$', r'\1/\2/\3', regex=True)
    if time_series is None:
        return pd.to_datetime(d, format='mixed', errors='coerce')
    t = time_series.astype(str).str.strip()
    t = t.str.replace(r'^(\d+)時$', r'\1:00', regex=True)
    t = t.str.replace(r'^(\d+:\d+):\d+$', r'\1', regex=True)
    is_24 = t.eq('24:00')
    t_safe = t.where(~is_24, '0:00')
    dt = pd.to_datetime(d + ' ' + t_safe, format='mixed', errors='coerce')
    if is_24.any():
        dt = dt + pd.to_timedelta(is_24.astype(int), unit='D')
    return dt


def _parse_dt(date_str, time_str=None):
    d = str(date_str).strip()
    if re.match(r'^\d{8}$', d):
        d = f'{d[:4]}/{d[4:6]}/{d[6:]}'
    if time_str is not None:
        t = str(time_str).strip()
        t = re.sub(r'^(\d+)時$', r'\1:00', t)
        t = re.sub(r'^(\d+:\d+):\d+$', r'\1', t)
        if re.match(r'^24:00$', t):
            base = pd.to_datetime(d, errors='coerce')
            if pd.isna(base):
                return pd.NaT
            return base + pd.Timedelta(days=1)
        return pd.to_datetime(d + ' ' + t, errors='coerce')
    return pd.to_datetime(d, errors='coerce')


def _to_num(df):
    for c in df.columns:
        df[c] = pd.to_numeric(
            df[c].astype(str)
            .str.replace(',', '', regex=False)
            .str.replace('−', '', regex=False)
            .str.replace('ー', '', regex=False)
            .str.replace('－', '', regex=False)
            .str.strip(),
            errors='coerce',
        )
    return df


def _normalize(df):
    R1 = {
        'エリア需要': '需要', 'エリア需要〔MWh〕': '需要', '東京エリア需要': '需要', 'エリアの需要実績': '需要',
        '太陽光（実績）': '太陽光', '太陽光発電実績': '太陽光', '太陽光実績': '太陽光', '太陽光(実績)': '太陽光',
        '太陽光（出力制御量）': '太陽光制御', '太陽光出力制御量': '太陽光制御', '太陽光抑制量': '太陽光制御', '太陽光(抑制量)': '太陽光制御',
        '風力（実績）': '風力', '風力発電実績': '風力', '風力実績': '風力', '風力(実績)': '風力',
        '風力（出力制御量）': '風力制御', '風力出力制御量': '風力制御', '風力抑制量': '風力制御', '風力(抑制量)': '風力制御',
        '連系線潮流': '連系線',
    }
    df = df.rename(columns=R1)
    df.columns = [re.sub(r'〔.*?〕', '', c).strip() for c in df.columns]
    df.columns = [c.replace('（', '(').replace('）', ')') for c in df.columns]
    R2 = {
        'エリア需要': '需要',
        '太陽光実績': '太陽光', '太陽光抑制量': '太陽光制御',
        '風力実績': '風力', '風力抑制量': '風力制御',
        '火力等': '火力', '揚水等': '揚水', '連系線潮流': '連系線',
    }
    df = df.rename(columns=R2)
    kat = [c for c in df.columns if re.match(r'火力\(', c)]
    if kat and '火力' not in df.columns:
        df['火力'] = df[kat].apply(pd.to_numeric, errors='coerce').sum(axis=1, min_count=1)
        df = df.drop(columns=kat)
    df = df.drop(columns=[c for c in df.columns if c in ('合計', '供給力', '供給力合計', '')], errors='ignore')
    ctrl_pat = re.compile(r'制御|抑制')
    for c in df.columns:
        if ctrl_pat.search(c):
            df[c] = -df[c].abs()
    return df


def _read_xls(p: Path):
    for eng in (['xlrd'] if p.suffix == '.xls' else ['openpyxl', 'xlrd']):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', UserWarning)
                return pd.read_excel(p, sheet_name=0, dtype=str, header=None, engine=eng)
        except Exception:
            continue
    raise ValueError(f'Excelを読めません: {p.name}')


def _is_new(stem: str) -> bool:
    key = stem.split('_')[0]
    # area_url() の新形式（月次CSV）への切り替え年月と一致させること
    new_ym = {
        'tepco': (2024, 1), 'tohoku': (2024, 2), 'okinawa': (2024, 2),
        'kepco': (2024, 3), 'shikoku': (2024, 3),
    }.get(key, (2024, 4))
    m = re.search(r'_(\d{4})(\d{2})$', stem)
    if m:
        return (int(m.group(1)), int(m.group(2))) >= new_ym
    m = re.search(r'_FY(\d{4})', stem)
    if m:
        return int(m.group(1)) >= 2024
    return False


def load_file(filepath):
    p = Path(filepath)
    key = p.stem.split('_')[0]
    if p.suffix == '.csv' and _is_new(p.stem):
        df = pd.read_csv(p, encoding='utf-8-sig', skiprows=1, on_bad_lines='skip', dtype=str)
        df.columns = df.columns.astype(str).str.strip()
        df = df[df['DATE'].astype(str).str.match(r'\d', na=False)].copy()
        df['_dt'] = _parse_dt_series(df['DATE'], df['TIME'])
        if key == 'kyushu':
            df['_dt'] = df['_dt'] - pd.Timedelta(minutes=30)
        out = _normalize(_to_num(df.set_index('_dt').drop(columns=['DATE', 'TIME'], errors='ignore')))
        # 九州電力の新形式（2024/04〜）のみ連系線が移出=正・移入=負のため符号反転する
        # （旧形式 FY2016〜FY2023 は移入=正・移出=負で他社と同一のため反転不要）
        if key == 'kyushu' and '連系線' in out.columns:
            out['連系線'] = -out['連系線']
        return out
    if key in ('kepco', 'kyushu') and p.suffix == '.csv':
        lines = p.read_text(encoding='utf-8-sig').splitlines()
        dtime_idx = next(i for i, l in enumerate(lines[:15]) if 'DATE_TIME' in l or l.startswith('DATE,'))
        solar_idx = next((i for i in range(dtime_idx - 1, -1, -1) if lines[i].strip() and '太陽光' in lines[i]), None)
        h2 = lines[dtime_idx].split(',')
        if solar_idx is not None:
            h0 = lines[solar_idx].split(',')
            cols = []
            for a, b in zip(h0, h2):
                a, b = a.strip(), b.strip()
                if a in ('太陽光', '風力') and '実績' in b:
                    cols.append(a)
                elif a in ('太陽光', '風力') and '抑制量' in b:
                    cols.append(a + '制御')
                else:
                    cols.append(b)
        else:
            cols = [c.strip() for c in h2]
        data = [l for l in lines[dtime_idx + 1:] if re.match(r'\d{4}[/\d]', l)]
        df = pd.read_csv(io.StringIO('\n'.join(data)), header=None, dtype=str)
        df.columns = cols[:len(df.columns)]
        if 'DATE_TIME' in df.columns:
            df['_dt'] = _parse_dt_series(df['DATE_TIME'])
            df = df.set_index('_dt').drop(columns=['DATE_TIME'], errors='ignore')
        else:
            df['_dt'] = _parse_dt_series(df['DATE'], df['TIME'])
            df = df.set_index('_dt').drop(columns=['DATE', 'TIME'], errors='ignore')
        return _normalize(_to_num(df))
    if key == 'tohoku' and p.suffix == '.csv':
        lines = p.read_text(encoding='utf-8-sig').splitlines()
        hidx = next(i for i, l in enumerate(lines[:5]) if l.startswith('DATE_TIME'))
        data = [l for l in lines[hidx + 1:] if re.match(r'\d{4}/', l)]
        df = pd.read_csv(io.StringIO('\n'.join(data)), header=None, dtype=str)
        df.columns = lines[hidx].split(',')[:len(df.columns)]
        df['_dt'] = _parse_dt_series(df['DATE_TIME'])
        return _normalize(_to_num(df.set_index('_dt').drop(columns=['DATE_TIME'], errors='ignore')))
    if key == 'hepco' and p.suffix == '.csv':
        lines = p.read_text(encoding='utf-8-sig').splitlines()
        hidx = next(i for i, l in enumerate(lines[:5]) if '月日' in l or 'DATE' in l)
        last_date = None
        data = []
        for l in lines[hidx + 1:]:
            if not l.strip():
                continue
            parts = l.split(',')
            if re.match(r'\d{4}/', parts[0]):
                last_date = parts[0]
                data.append(l)
            elif last_date is not None:
                parts[0] = last_date
                data.append(','.join(parts))
        df = pd.read_csv(io.StringIO('\n'.join(data)), header=None, dtype=str)
        df.columns = lines[hidx].split(',')[:len(df.columns)]
        dc = next(c for c in df.columns if '月日' in c or c == 'DATE')
        tc = next(c for c in df.columns if '時刻' in c or c == 'TIME')
        df['_dt'] = _parse_dt_series(df[dc], df[tc])
        return _normalize(_to_num(df.set_index('_dt').drop(columns=[dc, tc], errors='ignore')))
    if key == 'hepco' and p.suffix in ('.xls', '.xlsx'):
        raw = _read_xls(p)
        hidx = next(i for i, row in raw.iterrows() if any(k in str(v) for k in ['月日', 'DATE', '時刻', 'TIME'] for v in row))
        raw.columns = raw.iloc[hidx].astype(str).str.strip()
        df = raw.iloc[hidx + 1:].reset_index(drop=True)
        dc = next(c for c in df.columns if '月日' in c or c == 'DATE')
        tc = next(c for c in df.columns if '時刻' in c or c == 'TIME')
        # 月日は各日の先頭行のみ。Excelの日付セルは「2018-07-01 00:00:00」と読まれるため日付部分だけ取り出す
        df[dc] = df[dc].astype(str).str.extract(r'^\s*(\d{4}[/\-]\d{1,2}[/\-]\d{1,2})', expand=False).ffill()
        df = df[df[dc].notna()].copy()
        df['_dt'] = _parse_dt_series(df[dc], df[tc])
        return _normalize(_to_num(df.set_index('_dt').drop(columns=[dc, tc], errors='ignore')))
    if key == 'tepco' and p.suffix == '.csv':
        lines = p.read_text(encoding='utf-8-sig').splitlines()
        didx = next(i for i, l in enumerate(lines[:10]) if re.match(r'DATE', l.strip()))
        h1 = [c.strip() for c in lines[didx].split(',')]
        h2idx = next(i for i in range(didx + 1, didx + 6) if lines[i].strip() and not re.match(r'\d{4}', lines[i].strip()))
        h2 = [c.strip() for c in lines[h2idx].split(',')]
        n = max(len(h1), len(h2))
        cols = [h2[i] if i < len(h2) and h2[i] else (h1[i] if i < len(h1) else '') for i in range(n)]
        data = [l for l in lines[h2idx + 1:] if re.match(r'\d{4}/', l)]
        df = pd.read_csv(io.StringIO('\n'.join(data)), header=None, dtype=str)
        df.columns = cols[:len(df.columns)]
        df['_dt'] = _parse_dt_series(df['DATE'], df['TIME'])
        return _normalize(_to_num(df.set_index('_dt').drop(columns=['DATE', 'TIME'], errors='ignore'))) * 10
    if key == 'chubu' and p.suffix == '.csv':
        lines = p.read_text(encoding='utf-8-sig').splitlines()
        hidx = next(i for i, l in enumerate(lines[:15]) if l.startswith('DATE'))
        df = pd.read_csv(p, encoding='utf-8-sig', skiprows=hidx, on_bad_lines='skip', dtype=str)
        df = df[df['DATE'].astype(str).str.match(r'\d{4}/', na=False)].copy()
        df['_dt'] = _parse_dt_series(df['DATE'], df['TIME'])
        return _normalize(_to_num(df.set_index('_dt').drop(columns=['DATE', 'TIME'], errors='ignore')))
    if key == 'hokuriku' and p.suffix == '.csv':
        lines = p.read_text(encoding='utf-8-sig').splitlines()
        h1idx = next(i for i, l in enumerate(lines[:25]) if l.strip().startswith(',,') and 'エリア需要' in l and '※' not in l)
        h2idx = next(i for i in range(h1idx + 1, h1idx + 5) if lines[i].startswith('DATE'))
        h1 = lines[h1idx].split(',')
        h2 = lines[h2idx].split(',')
        cols = [hd.strip() if he.strip() == '' and hd.strip() in ('DATE', 'TIME') else he.strip() if he.strip() else hd.strip()
                for he, hd in zip(h1, h2)]
        data = [l for l in lines[h2idx + 1:] if re.match(r'\d{4}/', l)]
        df = pd.read_csv(io.StringIO('\n'.join(data)), header=None, dtype=str)
        df.columns = cols[:len(df.columns)]
        df['_dt'] = _parse_dt_series(df['DATE'], df['TIME'])
        return _normalize(_to_num(df.set_index('_dt').drop(columns=['DATE', 'TIME'], errors='ignore')))
    if key == 'chugoku' and p.suffix == '.csv':
        lines = p.read_text(encoding='utf-8-sig').splitlines()
        hidx = next(i for i, l in enumerate(lines[:10]) if l.startswith('DATE'))
        df = pd.read_csv(p, encoding='utf-8-sig', skiprows=hidx, on_bad_lines='skip', dtype=str)
        df = df[df['DATE'].astype(str).str.match(r'\d{4}/', na=False)].copy()
        # 抑制量の「−」は欠測ではなく「出力制御なし」。空欄のままだと日平均が制御のあった時間だけの平均になる
        for col in df.columns:
            if '抑制量' in col:
                df[col] = df[col].replace('−', '0')
        df['_dt'] = _parse_dt_series(df['DATE'], df['TIME'])
        return _normalize(_to_num(df.set_index('_dt').drop(columns=['DATE', 'TIME'], errors='ignore')))
    if key == 'shikoku' and p.suffix in ('.xls', '.xlsx'):
        raw = _read_xls(p)
        h6 = [str(v).strip() if str(v) != 'nan' else '' for v in raw.iloc[6]]
        h7 = [str(v).strip() if str(v) != 'nan' else '' for v in raw.iloc[7]]
        h8 = [str(v).strip() if str(v) != 'nan' else '' for v in raw.iloc[8]]
        cols = []
        for a, b, c in zip(h6, h7, h8):
            if b in ('太陽光', '風力') and c == '実績':
                cols.append(b)
            elif b in ('太陽光', '風力') and c in ('制御量', '抑制量'):
                cols.append(b + '制御')
            elif a and a not in ('供給力',):
                cols.append(a)
            elif b:
                cols.append(b)
            else:
                cols.append('_')
        df = raw.iloc[9:].reset_index(drop=True)
        df.columns = cols[:len(df.columns)]
        df = df[df['DATE'].astype(str).str.match(r'\d{4}', na=False)].copy()
        d_s = df['DATE'].astype(str).str.slice(0, 10)
        t_s = df['TIME'].astype(str).str.replace('nan', '', regex=False).str.strip().str.slice(0, 5) if 'TIME' in df.columns else pd.Series('', index=df.index)
        dt_str = d_s.where(t_s.eq(''), d_s + ' ' + t_s)
        df['_dt'] = pd.to_datetime(dt_str, format='mixed', errors='coerce')
        df = df.set_index('_dt')
        df = df[[c for c in df.columns if c not in ('DATE', 'TIME', '供給力', '合計', '_')]]
        return _normalize(_to_num(df.rename(columns={'エリア需要': '需要'}))) * 10
    if key == 'okinawa' and p.suffix == '.csv':
        lines = p.read_text(encoding='utf-8-sig').splitlines()
        data = [l for l in lines if re.match(r'\d{4}/', l)]
        df = pd.read_csv(io.StringIO('\n'.join(data)), header=None, dtype=str)
        c13 = ['DATE', 'TIME', '需要', '_1', '火力', '水力', 'バイオマス', '太陽光', '太陽光制御', '風力', '風力制御', '合計', '_2']
        df.columns = c13[:len(df.columns)]
        df['_dt'] = _parse_dt_series(df['DATE'], df['TIME'])
        df = df.set_index('_dt')
        df = df[[c for c in df.columns if not c.startswith('_') and c not in ('DATE', 'TIME', '合計')]]
        return _to_num(df)
    raise ValueError(f'パーサー未定義: {p.name}')


def interval_min(df):
    if len(df) < 2:
        return 60
    sample = df.index[:10].to_series().diff().dropna()
    if sample.empty:
        return 60
    med = sample.median().total_seconds() / 60
    return int(round(med / 30) * 30)


def to_30min(df):
    """1時間値を30分値へ補間する。

    補間するのは前後の1時間値が両方ある毎時30分だけで、それより長い欠測は埋めない。
    """
    if interval_min(df) <= 30:
        return df
    out = df.resample('30min').asfreq()
    is_new = ~out.index.isin(df.index)
    mid = (out.shift(1) + out.shift(-1)) / 2
    out.loc[is_new] = mid.loc[is_new]
    return out[~(is_new & out.isna().all(axis=1))]


def split_signed_cols(df):
    if df is None:
        return df
    df = df.copy()
    SPLITS = {
        '揚水': ('揚水発電', '揚水動力'),
        '蓄電池': ('蓄電池放電', '蓄電池充電'),
        '連系線': ('連系線移入', '連系線移出'),
    }
    for orig, (pos_name, neg_name) in SPLITS.items():
        if orig in df.columns:
            s = pd.to_numeric(df[orig], errors='coerce')
            df[pos_name] = s.clip(lower=0)
            df[neg_name] = s.clip(upper=0)
            df = df.drop(columns=[orig])
    for ctrl in ['太陽光制御', '風力制御']:
        if ctrl in df.columns:
            df[ctrl] = -df[ctrl].abs()
    return df


# 読み込めなかったファイル {エリアキー: ['ファイル名: 理由', ...]}（取得状況レポート用）
load_errors: dict[str, list[str]] = {}


def load_area(key, from_ym='', to_ym='', normalize=True, save_dir=SAVE_DIR):
    save_dir = Path(save_dir)
    nf = sorted(glob.glob(str(save_dir / '*-*' / f'{key}_*.*')))
    of = sorted(glob.glob(str(save_dir / 'old_format' / f'{key}_*.*')))
    dfs_old, dfs_new = [], []
    errors: list[str] = []
    load_errors[key] = errors
    for f in of + nf:
        try:
            df = load_file(f)
            if df is None or df.empty:
                raise ValueError('データ行を認識できません')
            df = df[df.index.notna()]
            df = df.dropna(how='all')
            if df.empty:
                continue
            (dfs_old if interval_min(df) > 45 else dfs_new).append(df)
        except Exception as e:
            errors.append(f'{Path(f).name}: {type(e).__name__} {str(e)[:80]}'.rstrip())
            warnings.warn(f'読み込み失敗 {errors[-1]}')
    parts = []
    if dfs_old:
        d = pd.concat(dfs_old).sort_index()
        d = d[~d.index.duplicated(keep='last')]
        parts.append(to_30min(d) if normalize else d)
    if dfs_new:
        d = pd.concat(dfs_new).sort_index()
        parts.append(d[~d.index.duplicated(keep='last')])
    if not parts:
        return None
    # 新旧形式が重なる期間は必ず新形式を採る（ソート前に重複を除く）
    df_all = pd.concat(parts)
    df_all = df_all[~df_all.index.duplicated(keep='last')].sort_index()
    if from_ym:
        df_all = df_all[df_all.index >= from_ym]
    if to_ym:
        df_all = df_all[df_all.index <= to_ym]
    return df_all


_cache: dict[str, pd.DataFrame | None] = {}
_jepx_cache: dict[str, pd.DataFrame] = {}
_jepx_area_cache: dict[int, pd.DataFrame] = {}


def _parquet_path(key, save_dir=SAVE_DIR):
    return Path(save_dir) / '.cache' / f'{key}.parquet'


def _cache_is_fresh(key, save_dir=SAVE_DIR):
    pp = _parquet_path(key, save_dir)
    if not pp.exists():
        return False
    pt = pp.stat().st_mtime
    save_dir = Path(save_dir)
    files = (
        sorted(glob.glob(str(save_dir / '*-*' / f'{key}_*.*')))
        + sorted(glob.glob(str(save_dir / 'old_format' / f'{key}_*.*')))
    )
    if not files:
        return False
    # パーサー自体の修正も反映されるよう、このモジュールの更新時刻とも比較する
    return all(pt >= Path(f).stat().st_mtime for f in [*files, __file__])


def get_data(key, use_parquet=True, save_dir=SAVE_DIR):
    if key in _cache and save_dir == SAVE_DIR:
        return _cache[key]
    pp = _parquet_path(key, save_dir)
    if use_parquet and _cache_is_fresh(key, save_dir):
        try:
            df = pd.read_parquet(pp)
            if save_dir == SAVE_DIR:
                _cache[key] = df
            return df
        except Exception:
            pass
    df = load_area(key, save_dir=save_dir)
    df = split_signed_cols(df)
    # 読み込み失敗がある間はキャッシュせず、毎回エラーを報告する
    if use_parquet and df is not None and not df.empty and not load_errors.get(key):
        try:
            pp.parent.mkdir(parents=True, exist_ok=True)
            df.to_parquet(pp)
        except Exception:
            pass
    if save_dir == SAVE_DIR:
        _cache[key] = df
    return df


def _load_jepx_file(path: Path):
    df = pd.read_csv(path, encoding='cp932', dtype=str)
    df.columns = df.columns.str.strip()
    df = df[df['受渡日'].astype(str).str.match(r'\d{4}/', na=False)].copy()
    df['_dt'] = pd.to_datetime(df['受渡日'], errors='coerce') + pd.to_timedelta(
        (df['時刻コード'].astype(float) - 1) * 30, unit='min'
    )
    df = df.set_index('_dt').drop(columns=['受渡日', '時刻コード'], errors='ignore')
    for c in df.columns:
        df[c] = pd.to_numeric(df[c], errors='coerce')
    return df


def load_jepx(from_dt='', to_dt='', jepx_dir=JEPX_DIR):
    jepx_dir = Path(jepx_dir)
    if not jepx_dir.exists():
        return None
    files = sorted(jepx_dir.glob('spot_summary_*.csv'))
    if not files:
        return None
    dfs = []
    for p in files:
        fy_str = p.stem.replace('spot_summary_', '')
        if fy_str not in _jepx_cache or jepx_dir != JEPX_DIR:
            try:
                loaded = _load_jepx_file(p)
                if jepx_dir == JEPX_DIR:
                    _jepx_cache[fy_str] = loaded
                dfs.append(loaded)
            except Exception:
                continue
        else:
            dfs.append(_jepx_cache[fy_str])
    if not dfs:
        return None
    df = pd.concat(dfs).sort_index()
    df = df[~df.index.duplicated(keep='last')]
    if from_dt:
        df = df[df.index >= from_dt]
    if to_dt:
        df = df[df.index <= to_dt]
    return df


def national_total(frames: dict[str, pd.DataFrame]) -> pd.DataFrame | None:
    """沖縄を除く9エリアの30分値を合計する。

    全エリアの需要が揃っている時刻だけを返す。公開が遅れているエリアがある期間を含めると、
    そのエリア分だけ全国の値が低く見えてしまうため。
    """
    parts = []
    for key in AREA_NAMES:
        if key == 'okinawa':
            continue
        df = frames.get(key)
        if df is None or df.empty or '需要' not in df.columns:
            return None
        parts.append(df[df['需要'].notna()].select_dtypes('number'))
    common = parts[0].index
    for d in parts[1:]:
        common = common.intersection(d.index)
    if common.empty:
        return None
    return pd.concat([d.loc[common] for d in parts]).groupby(level=0).sum(min_count=1).sort_index()
