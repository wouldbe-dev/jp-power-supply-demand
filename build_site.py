"""
GitHub Pages 向け 静的検索ダッシュボード生成スクリプト
=====================================================
power_data/ 配下のCSVデータから、ブラウザだけで期間・エリア・粒度（30分/日次/週次/月次）・
JEPX価格重ね合わせ・エリア比較・年別推移・データ取得状況を検索閲覧できる静的サイトを生成する。

検索エンジン除けとして以下を自動生成する:
  - robots.txt (Disallow: /)
  - HTML <meta name="robots" content="noindex, nofollow, noarchive, nosnippet, noimageindex">
  - .nojekyll

使い方:
    python build_site.py               # site/ に生成
    python build_site.py --out site    # 出力先を指定
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

BASE_DIR = Path(__file__).resolve().parent
os.chdir(BASE_DIR)
sys.path.insert(0, str(BASE_DIR))

import numpy as np
import pandas as pd
import power_core as core
import overseas_core as ocore
import jp_stats_core as jcore


def _clean_list(series: pd.Series, ndigits: int = 1) -> list:
    arr = series.to_numpy()
    out = []
    for v in arr:
        if pd.isna(v) or not np.isfinite(v):
            out.append(None)
        elif ndigits == 0:
            out.append(int(round(float(v))))
        else:
            out.append(round(float(v), ndigits))
    return out


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, separators=(',', ':'))
    path.write_text(text, encoding='utf-8')


def _export_area_datasets(
    key: str,
    df: pd.DataFrame,
    jepx_df: pd.DataFrame | None,
    out_data_dir: Path,
    min_30min_ym: str | None = None,
    full_days_only: bool = False,
) -> dict:
    """1エリア（またはnational）の日次JSON・月別30分JSONを出力し、メタ情報を返す。"""
    cols = [c for c in core.COLS_ORDER if c in df.columns and df[c].notna().any()]
    df_use = df[cols].dropna(how='all').sort_index()

    # JEPX 30分シリーズの準備
    jp_sys_30 = None
    jp_area_30 = None
    if jepx_df is not None and not jepx_df.empty:
        if core.JEPX_SYSTEM_COL in jepx_df.columns:
            jp_sys_30 = jepx_df[core.JEPX_SYSTEM_COL]
        area_col = core.JEPX_AREA_COLS.get(key)
        if area_col and area_col in jepx_df.columns:
            jp_area_30 = jepx_df[area_col]

    # 1) 日次平均JSON（全期間）＋ 30分値ベースの日次最大需要（ピーク値・発生時刻）
    daily = df_use.resample('D').mean()
    if full_days_only:
        # 途中までの日は日平均が偏るため日次集計から除く（形式切り替わりの1コマ欠けは許容）
        daily = daily[df_use['需要'].resample('D').count() >= 47]
    daily = daily.dropna(how='all')
    daily_payload = {
        'd': [ts.strftime('%Y-%m-%d') for ts in daily.index],
        'c': {c: _clean_list(daily[c], ndigits=1) for c in cols},
    }
    if '需要' in df_use.columns:
        dem_s = df_use['需要'].dropna()
        if not dem_s.empty:
            dem_max = dem_s.resample('D').max().reindex(daily.index)
            daily_payload['dem_max'] = _clean_list(dem_max, ndigits=0)
            peak_idx = dem_s.groupby(dem_s.index.normalize()).idxmax()
            daily_payload['dem_max_t'] = [
                peak_idx[ts].strftime('%H:%M') if ts in peak_idx.index and pd.notna(peak_idx[ts]) else None
                for ts in daily.index
            ]
    if jp_sys_30 is not None:
        s_day = jp_sys_30.resample('D').mean().reindex(daily.index)
        if s_day.notna().any():
            daily_payload['jp_sys'] = _clean_list(s_day, ndigits=2)
    if jp_area_30 is not None:
        a_day = jp_area_30.resample('D').mean().reindex(daily.index)
        if a_day.notna().any():
            daily_payload['jp_area'] = _clean_list(a_day, ndigits=2)

    _write_json(out_data_dir / 'daily' / f'{key}.json', daily_payload)

    # 2) 月別30分JSON（検索時に必要な月だけオンデマンド取得）
    months = []
    df_30 = df_use
    if min_30min_ym:
        df_30 = df_30[df_30.index >= pd.Timestamp(f'{min_30min_ym}-01')]

    if not df_30.empty:
        ym_groups = df_30.groupby(df_30.index.strftime('%Y-%m'))
        for ym, g in ym_groups:
            if g.empty:
                continue
            months.append(ym)
            # タイムスタンプは "DD HH:MM" 形式で軽量化（JS側で ym + "-" を前置）
            g_cols = [c for c in cols if g[c].notna().any()]
            m_payload = {
                'ym': ym,
                't': [ts.strftime('%d %H:%M') for ts in g.index],
                'c': {c: _clean_list(g[c], ndigits=0) for c in g_cols},
            }
            if jp_sys_30 is not None:
                s_m = jp_sys_30.reindex(g.index)
                if s_m.notna().any():
                    m_payload['jp_sys'] = _clean_list(s_m, ndigits=2)
            if jp_area_30 is not None:
                a_m = jp_area_30.reindex(g.index)
                if a_m.notna().any():
                    m_payload['jp_area'] = _clean_list(a_m, ndigits=2)
            _write_json(out_data_dir / '30min' / key / f'{ym}.json', m_payload)

    return {
        'first': df_use.index.min().strftime('%Y-%m-%d'),
        'last': df_use.index.max().strftime('%Y-%m-%d'),
        'last_ts': df_use.index.max().strftime('%Y-%m-%d %H:%M'),
        'rows': int(len(df_use)),
        'cols': cols,
        'months': sorted(months),
    }


def _export_cbpf_country(cc: str, out_ov_dir: Path) -> dict | None:
    """ENTSO-E 隣接国別クロスボーダー物理潮流(MW)を daily.json + 月別JSON へ書き出す。"""
    df = ocore.load_overseas_cbpf(cc)
    if df is None or df.empty:
        return None
    df = df.dropna(how='all').sort_index()
    if df.empty:
        return None
    # 全期間ずっと0のみの相手国（例: ウクライナのRussia/Belarus）はグラフをすっきりさせるため除外
    active_cols = [c for c in df.columns if c == 'sum' or (df[c].abs().max() > 0.5)]
    if not active_cols:
        return None
    df = df[active_cols]
    cbpf_dir = out_ov_dir / 'cbpf' / cc

    daily = df.resample('D').mean().dropna(how='all')
    _write_json(cbpf_dir / 'daily.json', {
        'd': [ts.strftime('%Y-%m-%d') for ts in daily.index],
        'c': {c: _clean_list(daily[c], ndigits=1) for c in active_cols},
    })
    months = []
    for ym, g in df.groupby(df.index.strftime('%Y-%m')):
        if g.empty:
            continue
        months.append(ym)
        _write_json(cbpf_dir / f'{ym}.json', {
            'ym': ym,
            't': [ts.strftime('%d %H:%M') for ts in g.index],
            'c': {c: _clean_list(g[c], ndigits=0) for c in active_cols},
        })
    return {
        'country': cc,
        'neighbors': [c for c in active_cols if c != 'sum'],
        'months': sorted(months),
        'first': df.index.min().strftime('%Y-%m-%d'),
        'last': df.index.max().strftime('%Y-%m-%d'),
        'last_ts': df.index.max().strftime('%Y-%m-%d %H:%M'),
        'rows': int(len(df)),
    }


def _curtail_states_payload(country: str) -> dict | None:
    st = ocore.load_curtail_states(country)
    if st is None or st.empty:
        return None
    st = st[[c for c in st.columns if st[c].sum() > 0]].dropna(how='all')
    return {
        'd': [ts.strftime('%Y-%m-%d') for ts in st.index],
        'c': {c: _clean_list(st[c], ndigits=2) for c in st.columns},
    }


def _export_curtail(country: str, out_ov_dir: Path) -> dict | None:
    """再エネ出力抑制（日次GWh）を curtail/<国>.json へ書き出す。"""
    df = ocore.load_curtail(country)
    if df is None or df.empty:
        return None
    _write_json(out_ov_dir / 'curtail' / f'{country}.json', {
        'd': [ts.strftime('%Y-%m-%d') for ts in df.index],
        'c': {c: _clean_list(df[c], ndigits=2) for c in ocore.CURTAIL_COLS},
        'states': _curtail_states_payload(country),
    })
    return {
        'country': country,
        'first': df.index.min().strftime('%Y-%m-%d'),
        'last': df.index.max().strftime('%Y-%m-%d'),
    }


def _export_overseas_datasets(out_data_dir: Path) -> dict:
    """power_data/overseas/ 配下の海外データを site/data/overseas/ へ書き出し、メタ辞書を返す。"""
    ov_dir = out_data_dir / 'overseas'
    regions_meta = {}
    power_cols_order = [c for c in core.COLS_ORDER if c in ocore.OVERSEAS_COLS]

    # 先にENTSO-Eクロスボーダー物理潮流(/cbpf)を書き出しておく
    cbpf_meta_map: dict[str, dict] = {}
    for cc in ocore.CBPF_COUNTRIES:
        cm = _export_cbpf_country(cc, ov_dir)
        if cm:
            cbpf_meta_map[cc] = cm

    curtail_meta_map: dict[str, dict] = {}
    for cc in {cfg['curtail'] for cfg in ocore.OVERSEAS_REGIONS.values() if cfg.get('curtail')}:
        cm = _export_curtail(cc, ov_dir)
        if cm:
            curtail_meta_map[cc] = cm

    for rkey, cfg in ocore.OVERSEAS_REGIONS.items():
        if cfg['source'] == 'cbpf_only':
            cm = cbpf_meta_map.get(cfg['country'])
            if not cm:
                continue
            regions_meta[rkey] = {
                'name': cfg['name'],
                'group': cfg['group'],
                'resolution': cfg['resolution'],
                'tz_label': cfg['tz_label'],
                'price_unit': None,
                'note': cfg.get('note', ''),
                'first': cm['first'],
                'last': cm['last'],
                'last_ts': cm['last_ts'],
                'rows': cm['rows'],
                'cols': [],
                'has_price': False,
                'months': cm['months'],
                'is_cbpf_only': True,
                'cbpf_country': cfg['country'],
                'cbpf_months': cm['months'],
            }
            continue

        df = ocore.load_overseas_region(rkey)
        if df is None or df.empty:
            continue
        cols = [c for c in power_cols_order if c in df.columns and bool(df[c].notna().any())]
        has_price = bool('価格' in df.columns and df['価格'].notna().any())
        df_use = df[cols + (['価格'] if has_price else [])].dropna(how='all').sort_index()
        if df_use.empty:
            continue

        res_type = cfg['resolution']  # '30min', '1h', 'monthly', 'yearly'
        if res_type in ('monthly', 'yearly'):
            payload = {
                'd': [ts.strftime('%Y-%m-%d') for ts in df_use.index],
                'c': {c: _clean_list(df_use[c], ndigits=1) for c in cols},
            }
            if has_price:
                payload['price'] = _clean_list(df_use['価格'], ndigits=2)
            _write_json(ov_dir / 'monthly' / f'{rkey}.json', payload)
            regions_meta[rkey] = {
                'name': cfg['name'],
                'group': cfg['group'],
                'resolution': res_type,
                'tz_label': cfg['tz_label'],
                'price_unit': cfg.get('price_unit'),
                'note': cfg.get('note', ''),
                'first': df_use.index.min().strftime('%Y-%m-%d'),
                'last': df_use.index.max().strftime('%Y-%m-%d'),
                'last_ts': df_use.index.max().strftime('%Y' if res_type == 'yearly' else '%Y-%m'),
                'rows': int(len(df_use)),
                'cols': cols,
                'has_price': has_price,
                'months': [],
                'is_cbpf_only': False,
                'cbpf_country': None,
                'cbpf_months': [],
            }
        else:
            # 高解像度（30min / 1h）: 日次JSON＋月別詳細JSON
            daily = df_use[cols].resample('D').mean().dropna(how='all')
            daily_payload = {
                'd': [ts.strftime('%Y-%m-%d') for ts in daily.index],
                'c': {c: _clean_list(daily[c], ndigits=1) for c in cols},
            }
            if '需要' in df_use.columns:
                dem_s = df_use['需要'].dropna()
                if not dem_s.empty:
                    dem_max = dem_s.resample('D').max().reindex(daily.index)
                    daily_payload['dem_max'] = _clean_list(dem_max, ndigits=0)
                    peak_idx = dem_s.groupby(dem_s.index.normalize()).idxmax()
                    daily_payload['dem_max_t'] = [
                        peak_idx[ts].strftime('%H:%M') if ts in peak_idx.index and pd.notna(peak_idx[ts]) else None
                        for ts in daily.index
                    ]
            if has_price:
                p_day = df_use['価格'].resample('D').mean().reindex(daily.index)
                if p_day.notna().any():
                    daily_payload['price'] = _clean_list(p_day, ndigits=2)
            _write_json(ov_dir / 'daily' / f'{rkey}.json', daily_payload)

            months = []
            for ym, g in df_use.groupby(df_use.index.strftime('%Y-%m')):
                if g.empty:
                    continue
                months.append(ym)
                g_cols = [c for c in cols if g[c].notna().any()]
                m_payload = {
                    'ym': ym,
                    't': [ts.strftime('%d %H:%M') for ts in g.index],
                    'c': {c: _clean_list(g[c], ndigits=0) for c in g_cols},
                }
                if has_price and g['価格'].notna().any():
                    m_payload['price'] = _clean_list(g['価格'], ndigits=2)
                _write_json(ov_dir / 'fine' / rkey / f'{ym}.json', m_payload)

            cc = cfg.get('country')
            cm = cbpf_meta_map.get(cc) if cc else None
            regions_meta[rkey] = {
                'name': cfg['name'],
                'group': cfg['group'],
                'resolution': res_type,
                'tz_label': cfg['tz_label'],
                'price_unit': cfg.get('price_unit'),
                'note': cfg.get('note', ''),
                'first': df_use.index.min().strftime('%Y-%m-%d'),
                'last': df_use.index.max().strftime('%Y-%m-%d'),
                'last_ts': df_use.index.max().strftime('%Y-%m-%d %H:%M'),
                'rows': int(len(df_use)),
                'cols': cols,
                'has_price': has_price,
                'months': sorted(months),
                'is_cbpf_only': False,
                'cbpf_country': cc if cm else None,
                'cbpf_months': cm['months'] if cm else [],
                'curtail': curtail_meta_map.get(cfg.get('curtail')),
            }

    ov_status = None
    ov_status_path = ocore.OVERSEAS_DIR / 'fetch_status.json'
    if ov_status_path.exists():
        try:
            ov_status = json.loads(ov_status_path.read_text(encoding='utf-8'))
        except Exception:
            ov_status = None

    return {
        'regions': regions_meta,
        'eia_configured': bool((ov_status or {}).get('eia_configured', False)),
        'fetch_status': ov_status,
    }


def _df_to_records_dict(csv_path: Path) -> dict | None:
    if not csv_path.exists():
        return None
    try:
        df = pd.read_csv(csv_path)
        if df.empty:
            return None
        idx_col = df.columns[0]
        x = [str(v) for v in df[idx_col].tolist()]
        cols = {}
        for c in df.columns[1:]:
            s = pd.to_numeric(df[c], errors='coerce')
            cols[c] = _clean_list(s, ndigits=2)
        return {'index_col': idx_col, 'x': x, 'c': cols}
    except Exception:
        return None


def _export_jp_stats_datasets(out_data_dir: Path) -> dict:
    """power_data/jp_stats/ の公式統計CSVを data/jp_stats/all.json へ書き出す。"""
    jdir = jcore.JP_STATS_DIR
    payload = {
        'stte': _df_to_records_dict(jdir / 'stte_annual.csv'),
        'hosoku': _df_to_records_dict(jdir / 'hosoku_annual.csv'),
        'ember_monthly': _df_to_records_dict(jdir / 'ember_jp_monthly.csv'),
        'ember_yearly': _df_to_records_dict(jdir / 'ember_jp_yearly.csv'),
        'ep002_cap': _df_to_records_dict(jdir / 'ep002_capacity_monthly.csv'),
        'ep002_gen': _df_to_records_dict(jdir / 'ep002_gen_monthly.csv'),
        'ep002_jika': _df_to_records_dict(jdir / 'ep002_jikahatsu_annual.csv'),
    }
    has_any = any(v is not None for v in payload.values())
    if has_any:
        _write_json(out_data_dir / 'jp_stats' / 'all.json', payload)

    status = None
    sp = jdir / 'fetch_status.json'
    if sp.exists():
        try:
            status = json.loads(sp.read_text(encoding='utf-8'))
        except Exception:
            status = None

    def _rng(d):
        if not d or not d.get('x'):
            return None
        return {'first': d['x'][0], 'last': d['x'][-1], 'rows': len(d['x'])}

    return {
        'available': bool(has_any),
        'stte': _rng(payload['stte']),
        'hosoku': _rng(payload['hosoku']),
        'ember_monthly': _rng(payload['ember_monthly']),
        'ember_yearly': _rng(payload['ember_yearly']),
        'ep002_cap': _rng(payload['ep002_cap']),
        'ep002_gen': _rng(payload['ep002_gen']),
        'ep002_jika': _rng(payload['ep002_jika']),
        'fetch_status': status,
    }


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex, nofollow, noarchive, nosnippet, noimageindex">
  <meta name="googlebot" content="noindex, nofollow, noarchive, nosnippet">
  <meta name="bingbot" content="noindex, nofollow">
  <title>電力需給ダッシュボード</title>
  <script src="https://cdn.plot.ly/plotly-2.35.2.min.js" defer></script>
  <style>
    :root {
      --bg: #0b0d14;
      --panel: #151926;
      --panel-2: #1d2233;
      --border: #2b3248;
      --text: #e6ebf5;
      --muted: #9aa4bf;
      --accent: #00d4ff;
      --ok: #39d98a;
      --warn: #ffb347;
      --err: #ff6b6b;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Kaku Gothic ProN", "Yu Gothic", sans-serif;
      font-size: 14px;
      line-height: 1.5;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 14px 20px;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
    }
    header h1 {
      margin: 0;
      font-size: 18px;
      color: var(--accent);
      letter-spacing: 0.02em;
    }
    .meta-badge {
      font-size: 12px;
      color: var(--muted);
      display: flex;
      gap: 12px;
      flex-wrap: wrap;
      align-items: center;
    }
    .tabs {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      padding: 10px 20px 0;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
    }
    .tab-btn {
      background: transparent;
      color: var(--muted);
      border: 1px solid transparent;
      border-bottom: none;
      padding: 8px 16px;
      border-radius: 8px 8px 0 0;
      cursor: pointer;
      font-size: 13px;
      font-weight: 600;
    }
    .tab-btn:hover { color: var(--text); background: var(--panel-2); }
    .tab-btn.active {
      color: var(--accent);
      background: var(--bg);
      border-color: var(--border);
    }
    main {
      max-width: 1480px;
      margin: 0 auto;
      padding: 16px 20px 40px;
    }
    .controls {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px 16px;
      margin-bottom: 14px;
      display: flex;
      flex-wrap: wrap;
      gap: 12px 16px;
      align-items: flex-end;
    }
    .ctrl-group {
      display: flex;
      flex-direction: column;
      gap: 4px;
      min-width: 130px;
    }
    .ctrl-group label {
      font-size: 11px;
      color: var(--muted);
      font-weight: 600;
    }
    select, input[type="date"] {
      background: var(--panel-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 6px 10px;
      font-size: 13px;
    }
    .btn {
      background: var(--panel-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 6px 12px;
      cursor: pointer;
      font-size: 12px;
      font-weight: 600;
    }
    .btn:hover { border-color: var(--accent); color: var(--accent); }
    .btn-primary {
      background: #0d4b6e;
      border-color: var(--accent);
      color: #fff;
    }
    .btn-primary:hover { background: #13638f; color: #fff; }
    .preset-row {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }
    .checkbox-row {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
    }
    .checkbox-row label {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 13px;
      color: var(--text);
      cursor: pointer;
    }
    .kpis {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 10px;
      margin-bottom: 14px;
    }
    .kpi {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 14px;
    }
    .kpi .k-label { font-size: 11px; color: var(--muted); }
    .kpi .k-val { font-size: 20px; font-weight: 700; margin-top: 2px; color: var(--text); }
    .kpi .k-sub { font-size: 11px; color: var(--muted); }
    .chart-card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px;
      margin-bottom: 14px;
    }
    .chart-box { width: 100%; min-height: 480px; }
    .chart-box.sub { min-height: 300px; }
    .notice {
      padding: 8px 12px;
      border-radius: 8px;
      margin-bottom: 12px;
      font-size: 12px;
      background: #1b2438;
      border: 1px solid #2f436b;
      color: #c8dcff;
    }
    .notice.warn {
      background: #2b2113;
      border-color: #70501b;
      color: #ffd89b;
    }
    .hidden { display: none !important; }
    table {
      width: 100%;
      border-collapse: collapse;
      background: var(--panel);
      border-radius: 10px;
      overflow: hidden;
      border: 1px solid var(--border);
    }
    th, td {
      padding: 9px 12px;
      text-align: left;
      border-bottom: 1px solid var(--border);
      font-size: 13px;
    }
    th { background: var(--panel-2); color: var(--muted); font-weight: 600; }
    .pill {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
    }
    .pill-ok { background: rgba(57,217,138,.18); color: var(--ok); }
    .pill-warn { background: rgba(255,179,71,.18); color: var(--warn); }
    .pill-err { background: rgba(255,107,107,.18); color: var(--err); }
    .energy-summary {
      width: 100%;
    }
    .energy-summary summary {
      cursor: pointer;
      font-weight: 600;
      font-size: 14px;
      color: var(--accent);
      padding: 4px 2px 10px;
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .energy-summary summary::-webkit-details-marker { display: none; }
    .energy-summary summary .sum-hint {
      font-size: 11px;
      color: var(--muted);
      font-weight: 400;
    }
    .energy-table {
      width: 100%;
      border-collapse: collapse;
      background: #0f1320;
      border-radius: 8px;
      overflow: hidden;
      border: 1px solid var(--border);
    }
    .energy-table th, .energy-table td {
      padding: 7px 12px;
      font-size: 13px;
      border-bottom: 1px solid #1e2436;
    }
    .energy-table th.num, .energy-table td.num {
      text-align: right;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }
    .energy-table tr.row-total {
      background: rgba(255,255,255,0.03);
      font-weight: 600;
    }
    .energy-table tr.row-re {
      background: rgba(124,179,66,0.12);
      font-weight: 600;
    }
    .energy-table tr.row-vre {
      background: rgba(56,189,248,0.10);
      font-weight: 600;
    }
    .energy-table tr.row-ctrl {
      background: rgba(255,140,36,0.12);
      font-weight: 600;
    }
    .energy-subhead {
      margin: 14px 0 6px;
      font-size: 13px;
      font-weight: 600;
      color: #ffb347;
    }
    .energy-table .indent-1 { padding-left: 24px; }
    .energy-table .indent-2 { padding-left: 42px; color: #d7e0f2; }
    .swatch {
      display: inline-block;
      width: 10px;
      height: 10px;
      border-radius: 2px;
      margin-right: 7px;
      vertical-align: -1px;
    }
    .energy-note {
      font-size: 11px;
      color: var(--muted);
      margin-top: 8px;
      line-height: 1.5;
    }
    .loading {
      color: var(--accent);
      font-size: 13px;
      padding: 8px 0;
    }
  </style>
</head>
<body>
  <header>
    <h1>⚡ 電力需給ダッシュボード</h1>
    <div class="meta-badge">
      <span id="hdr-updated">読み込み中...</span>
      <span>🔒 noindex（検索エンジン非公開）</span>
    </div>
  </header>

  <nav class="tabs">
    <button class="tab-btn active" data-tab="stack">📊 積み上げ（電源構成）</button>
    <button class="tab-btn" data-tab="compare">📈 エリア比較</button>
    <button class="tab-btn" data-tab="yearly">📅 年別推移</button>
    <button class="tab-btn" data-tab="overseas">🌍 海外グリッド</button>
    <button class="tab-btn" data-tab="jpstats">📑 公式統計・設備容量</button>
    <button class="tab-btn" data-tab="status">🩺 データ取得状況</button>
  </nav>

  <main>
    <!-- ── TAB 1: 積み上げ ── -->
    <section id="tab-stack">
      <div class="controls">
        <div class="ctrl-group">
          <label for="st-area">エリア</label>
          <select id="st-area"></select>
        </div>
        <div class="ctrl-group">
          <label for="st-from">開始日</label>
          <input type="date" id="st-from">
        </div>
        <div class="ctrl-group">
          <label for="st-to">終了日</label>
          <input type="date" id="st-to">
        </div>
        <div class="ctrl-group">
          <label for="st-grain">粒度</label>
          <select id="st-grain">
            <option value="30min">30分値（MW）</option>
            <option value="D" selected>日次平均（MW）</option>
            <option value="W">週次平均（MW）</option>
            <option value="M">月次平均（MW）</option>
          </select>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>クイック期間</label>
          <div class="preset-row">
            <button class="btn" data-preset="7">直近7日</button>
            <button class="btn" data-preset="30">直近30日</button>
            <button class="btn" data-preset="90">直近90日</button>
            <button class="btn" data-preset="365">直近1年</button>
            <button class="btn" data-preset="all">全期間</button>
          </div>
        </div>
        <div class="ctrl-group">
          <label for="st-order">積み上げ順</label>
          <select id="st-order">
            <option value="default" selected>標準（火力が上）</option>
            <option value="base">原子力・水力が下、太陽光が上</option>
            <option value="thermal">火力が下</option>
            <option value="re">再エネが下</option>
          </select>
        </div>
        <div class="ctrl-group">
          <label for="st-mode">積み上げ表示</label>
          <select id="st-mode">
            <option value="mw" selected>実量（MW）</option>
            <option value="pct">割合（合計100%）</option>
          </select>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>JEPX価格</label>
          <div class="checkbox-row">
            <label><input type="checkbox" id="st-jepx"> 重ね表示</label>
            <select id="st-jepx-type">
              <option value="sys">システムP</option>
              <option value="area">エリアP</option>
            </select>
          </div>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>操作</label>
          <div class="preset-row">
            <button class="btn btn-primary" id="st-run">表示更新</button>
            <button class="btn" id="st-csv">CSV出力</button>
          </div>
        </div>
      </div>

      <div id="st-msg" class="notice hidden"></div>
      <div id="st-kpis" class="kpis"></div>
      <div class="chart-card"><div id="st-chart" class="chart-box"></div></div>
      <div class="chart-card"><div id="st-share-chart" class="chart-box sub"></div></div>
      <div id="st-energy-table" class="chart-card hidden"></div>
    </section>

    <!-- ── TAB 2: エリア比較 ── -->
    <section id="tab-compare" class="hidden">
      <div class="controls">
        <div class="ctrl-group" style="flex:1 1 100%">
          <label>比較エリア</label>
          <div id="cmp-areas" class="checkbox-row"></div>
        </div>
        <div class="ctrl-group">
          <label for="cmp-col">項目</label>
          <select id="cmp-col"></select>
        </div>
        <div class="ctrl-group">
          <label for="cmp-from">開始日</label>
          <input type="date" id="cmp-from">
        </div>
        <div class="ctrl-group">
          <label for="cmp-to">終了日</label>
          <input type="date" id="cmp-to">
        </div>
        <div class="ctrl-group">
          <label for="cmp-grain">粒度</label>
          <select id="cmp-grain">
            <option value="30min">30分値（MW）</option>
            <option value="D" selected>日次平均（MW）</option>
            <option value="W">週次平均（MW）</option>
            <option value="M">月次平均（MW）</option>
          </select>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>&nbsp;</label>
          <button class="btn btn-primary" id="cmp-run">比較表示</button>
        </div>
      </div>
      <div id="cmp-msg" class="notice hidden"></div>
      <div class="chart-card"><div id="cmp-chart" class="chart-box"></div></div>
    </section>

    <!-- ── TAB 3: 年別推移 ── -->
    <section id="tab-yearly" class="hidden">
      <div class="controls">
        <div class="ctrl-group">
          <label for="yr-area">エリア</label>
          <select id="yr-area"></select>
        </div>
        <div class="ctrl-group">
          <label for="yr-col">項目</label>
          <select id="yr-col"></select>
        </div>
        <div class="ctrl-group">
          <label for="yr-smooth">平滑化</label>
          <select id="yr-smooth">
            <option value="1">日次値そのまま</option>
            <option value="7" selected>7日移動平均</option>
            <option value="30">30日移動平均</option>
          </select>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>&nbsp;</label>
          <button class="btn btn-primary" id="yr-run">表示更新</button>
        </div>
      </div>
      <div class="chart-card"><div id="yr-chart" class="chart-box"></div></div>
    </section>

    <!-- ── TAB 4: 海外グリッド ── -->
    <section id="tab-overseas" class="hidden">
      <div class="controls">
        <div class="ctrl-group" style="min-width:230px">
          <label for="ov-region">海外地域</label>
          <select id="ov-region"></select>
        </div>
        <div class="ctrl-group">
          <label for="ov-from">開始日</label>
          <input type="date" id="ov-from">
        </div>
        <div class="ctrl-group">
          <label for="ov-to">終了日</label>
          <input type="date" id="ov-to">
        </div>
        <div class="ctrl-group">
          <label for="ov-grain">粒度</label>
          <select id="ov-grain">
            <option value="fine">詳細（30分/1時間）</option>
            <option value="D" selected>日次平均（MW）</option>
            <option value="W">週次平均（MW）</option>
            <option value="M">月次平均（MW）</option>
          </select>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>クイック期間</label>
          <div class="preset-row">
            <button class="btn" data-ov-preset="7">直近7日</button>
            <button class="btn" data-ov-preset="30">直近30日</button>
            <button class="btn" data-ov-preset="365">直近1年</button>
            <button class="btn" data-ov-preset="all">全期間</button>
          </div>
        </div>
        <div class="ctrl-group">
          <label for="ov-order">積み上げ順</label>
          <select id="ov-order">
            <option value="default" selected>標準（火力が上）</option>
            <option value="base">原子力・水力が下、太陽光が上</option>
            <option value="thermal">火力が下</option>
            <option value="re">再エネが下</option>
          </select>
        </div>
        <div class="ctrl-group">
          <label for="ov-mode">積み上げ表示</label>
          <select id="ov-mode">
            <option value="mw" selected>実量（MW）</option>
            <option value="pct">割合（合計100%）</option>
          </select>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>スポット価格</label>
          <div class="checkbox-row">
            <label><input type="checkbox" id="ov-price"> 重ね表示</label>
          </div>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>操作</label>
          <div class="preset-row">
            <button class="btn btn-primary" id="ov-run">表示更新</button>
            <button class="btn" id="ov-csv">CSV出力</button>
          </div>
        </div>
      </div>

      <div id="ov-info" class="notice"></div>
      <div id="ov-msg" class="notice warn hidden"></div>
      <div id="ov-kpis" class="kpis"></div>
      <div id="ov-main-card" class="chart-card"><div id="ov-chart" class="chart-box"></div></div>
      <div id="ov-share-card" class="chart-card"><div id="ov-share-chart" class="chart-box sub"></div></div>
      <div id="ov-energy-table" class="chart-card hidden"></div>
      <div id="ov-cbpf-card" class="chart-card hidden"><div id="ov-cbpf-chart" class="chart-box"></div></div>
      <div id="ov-curtail-card" class="chart-card hidden">
        <div id="ov-curtail-chart" class="chart-box sub"></div>
        <div id="ov-curtail-note" class="notice" style="margin:8px 0 0"></div>
        <div id="ov-curtail-rate" class="chart-box sub" style="margin-top:14px"></div>
        <div id="ov-curtail-state" class="chart-box sub" style="margin-top:14px"></div>
        <div id="ov-curtail-state-note" class="notice" style="margin:8px 0 0"></div>
      </div>
      <div id="ov-fetch-note" class="notice hidden"></div>
      <div id="ov-eia-note" class="notice hidden">
        ℹ️ 米国 <strong>全米 US48・PJM・ERCOT（1時間値）</strong> を追加するには、<a href="https://www.eia.gov/opendata/" target="_blank" rel="noopener" style="color:#00d4ff">EIA Open Data</a> で無料APIキーを発行し、GitHub リポジトリの <code>Settings → Secrets and variables → Actions</code> に <code>EIA_API_KEY</code> として登録してください（次回自動実行から自動で取り込まれます）。
      </div>
    </section>

    <!-- ── TAB 5: 公式統計・設備容量 ── -->
    <section id="tab-jpstats" class="hidden">
      <div class="controls">
        <div class="ctrl-group" style="min-width:300px">
          <label for="js-view">統計ビュー</label>
          <select id="js-view">
            <option value="ep002_total" selected>🔗 電力調査統計：電気事業者＋自家用 合計（2004〜2025年度・制度段差なし）</option>
            <option value="ep002_gen">⚡ 電力調査統計 2-(1)：電気事業者 発電実績（月次・年度計 / 2004〜2026）</option>
            <option value="ep002_cap">🏭 電力調査統計 1-(1)：電気事業者 設備容量・蓄電池（月次 / GW）</option>
            <option value="ep002_jika">🏠 電力調査統計 5：自家用発電所 設備容量・発電量・自家消費（2004〜2025年度）</option>
            <option value="stte_gen">📊 総合エネルギー統計：年次 発電電力量（事業用＋自家消費込み / 1990〜2024年度）</option>
            <option value="capacity">🌐 全国累積 設備容量（住宅・自家消費含む / 2000〜2025年・Ember）</option>
            <option value="monthly_gen">🗓️ 全国 月次・年次 発電実績（石炭・ガス・原子力・再エネ / Ember）</option>
            <option value="stte_energy">🔥 総合エネルギー統計：一次エネルギー供給・最終消費・電力化率（PJ）</option>
            <option value="hosoku">🧾 補足調査：電気事業者 発電端・所内用・送電端（2016〜2025年度）</option>
          </select>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>表示期間</label>
          <select id="js-span">
            <option value="all" selected>全期間</option>
            <option value="2004">2004年/年度以降</option>
            <option value="2010">2010年/年度以降</option>
            <option value="2016">2016年/年度以降（自由化後）</option>
          </select>
        </div>
        <div class="ctrl-group" style="min-width:auto">
          <label>操作</label>
          <div class="preset-row">
            <button class="btn btn-primary" id="js-run">表示更新</button>
            <button class="btn" id="js-csv">CSV出力</button>
          </div>
        </div>
      </div>

      <div id="js-info" class="notice"></div>
      <div id="js-kpis" class="kpis"></div>
      <div class="chart-card"><div id="js-chart-1" class="chart-box"></div></div>
      <div class="chart-card"><div id="js-chart-2" class="chart-box sub"></div></div>
      <div id="js-chart-3-card" class="chart-card hidden"><div id="js-chart-3" class="chart-box sub"></div></div>
      <div id="js-table-card" class="chart-card hidden"></div>
    </section>

    <!-- ── TAB 6: データ取得状況 ── -->
    <section id="tab-status" class="hidden">
      <div id="status-summary" class="kpis"></div>
      <div id="status-note" class="notice">
        サイト側のデータ処理・一時非公開が発生した場合でも、既存ローカルデータを保護（行単位マージ＆縮小ガード）し、後日自動で再取得します。
      </div>
      <h3 style="margin:14px 0 8px;font-size:15px;color:#00d4ff">🇯🇵 日本国内（10エリア ＋ JEPX）</h3>
      <table>
        <thead>
          <tr>
            <th>エリア</th>
            <th>収録期間</th>
            <th>最新データ日時</th>
            <th>30分レコード数</th>
            <th>直近の取得イベント</th>
          </tr>
        </thead>
        <tbody id="status-tbody"></tbody>
      </table>
      <h3 style="margin:22px 0 8px;font-size:15px;color:#00d4ff">🌍 海外グリッド（CAISO・ENTSO-E・アジア・アフリカ・米国）</h3>
      <table>
        <thead>
          <tr>
            <th>地域</th>
            <th>区分 / 粒度</th>
            <th>収録期間</th>
            <th>最新データ</th>
            <th>レコード数</th>
          </tr>
        </thead>
        <tbody id="status-overseas-tbody"></tbody>
      </table>
    </section>
  </main>

<script>
const STATE = {
  meta: null,
  dailyCache: {},
  m30Cache: {},
  ovDailyCache: {},
  ovFineCache: {},
  ovMonthlyCache: {},
  ovCbpfCache: {},
  lastStackRows: null,
  lastOvRows: null,
};

const COMPARE_PALETTE = [
  '#00d4ff','#ff6b6b','#ffe066','#39ff14','#b39ddb',
  '#ffb347','#80ffdb','#ff85c0','#4fc3f7','#a8e063','#cfd8dc'
];

function $(id) { return document.getElementById(id); }

async function fetchJson(url) {
  const res = await fetch(url, { cache: 'no-cache' });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${url}`);
  return res.json();
}

async function loadDaily(area) {
  if (!STATE.dailyCache[area]) {
    STATE.dailyCache[area] = await fetchJson(`data/daily/${area}.json`);
  }
  return STATE.dailyCache[area];
}

function monthsBetween(fromDate, toDate) {
  const [fy, fm] = fromDate.split('-').map(Number);
  const [ty, tm] = toDate.split('-').map(Number);
  const out = [];
  let y = fy, m = fm;
  while (y < ty || (y === ty && m <= tm)) {
    out.push(`${y}-${String(m).padStart(2, '0')}`);
    m += 1;
    if (m > 12) { y += 1; m = 1; }
  }
  return out;
}

async function load30MinRange(area, fromDate, toDate) {
  const avail = new Set((STATE.meta.areas[area]?.months) || []);
  const targets = monthsBetween(fromDate, toDate).filter(ym => avail.has(ym));
  const chunks = await Promise.all(targets.map(async ym => {
    const ck = `${area}/${ym}`;
    if (!STATE.m30Cache[ck]) {
      STATE.m30Cache[ck] = await fetchJson(`data/30min/${area}/${ym}.json`);
    }
    return STATE.m30Cache[ck];
  }));

  const ts = [];
  const colsMap = {};
  const jpSys = [];
  const jpArea = [];
  let hasSys = false, hasArea = false;

  const allCols = new Set();
  for (const ch of chunks) Object.keys(ch.c || {}).forEach(c => allCols.add(c));
  allCols.forEach(c => colsMap[c] = []);

  for (const ch of chunks) {
    const n = ch.t.length;
    for (let i = 0; i < n; i++) {
      const fullTs = `${ch.ym}-${ch.t[i]}`;
      const dPart = fullTs.slice(0, 10);
      if (dPart < fromDate || dPart > toDate) continue;
      ts.push(fullTs);
      for (const c of allCols) {
        const arr = ch.c[c];
        colsMap[c].push(arr ? arr[i] : null);
      }
      if (ch.jp_sys) { jpSys.push(ch.jp_sys[i]); hasSys = true; } else { jpSys.push(null); }
      if (ch.jp_area) { jpArea.push(ch.jp_area[i]); hasArea = true; } else { jpArea.push(null); }
    }
  }
  return {
    x: ts,
    c: colsMap,
    jp_sys: hasSys ? jpSys : null,
    jp_area: hasArea ? jpArea : null,
  };
}

function aggregateDaily(daily, fromDate, toDate, grain) {
  const idx = [];
  for (let i = 0; i < daily.d.length; i++) {
    const d = daily.d[i];
    if (d >= fromDate && d <= toDate) idx.push(i);
  }
  const cols = Object.keys(daily.c);

  if (grain === 'D') {
    const x = idx.map(i => daily.d[i]);
    const c = {};
    for (const col of cols) c[col] = idx.map(i => daily.c[col][i]);
    const dem_max = daily.dem_max ? idx.map(i => daily.dem_max[i]) : null;
    const dem_max_ts = daily.dem_max ? idx.map(i => {
      const hm = daily.dem_max_t ? daily.dem_max_t[i] : null;
      return hm ? `${daily.d[i]} ${hm}` : daily.d[i];
    }) : null;
    return {
      x,
      c,
      bucket_days: idx.map(() => 1),
      dem_max,
      dem_max_ts,
      jp_sys: daily.jp_sys ? idx.map(i => daily.jp_sys[i]) : null,
      jp_area: daily.jp_area ? idx.map(i => daily.jp_area[i]) : null,
    };
  }

  // 週次(月曜開始) or 月次(YYYY-MM-01)
  const buckets = new Map();
  const keyFn = (dStr) => {
    if (grain === 'M') return dStr.slice(0, 7) + '-01';
    const dt = new Date(dStr + 'T00:00:00Z');
    const day = (dt.getUTCDay() + 6) % 7; // Mon=0
    dt.setUTCDate(dt.getUTCDate() - day);
    return dt.toISOString().slice(0, 10);
  };

  for (const i of idx) {
    const bk = keyFn(daily.d[i]);
    if (!buckets.has(bk)) buckets.set(bk, []);
    buckets.get(bk).push(i);
  }

  const keys = Array.from(buckets.keys()).sort();
  const avgArr = (arr, idxs) => {
    if (!arr) return null;
    let sum = 0, cnt = 0;
    for (const i of idxs) {
      const v = arr[i];
      if (v !== null && v !== undefined && Number.isFinite(v)) { sum += v; cnt++; }
    }
    return cnt ? Math.round((sum / cnt) * 100) / 100 : null;
  };
  const maxPeak = (idxs) => {
    if (!daily.dem_max) return { val: null, ts: null };
    let best = -Infinity, bestIdx = -1;
    for (const i of idxs) {
      const v = daily.dem_max[i];
      if (v !== null && v !== undefined && Number.isFinite(v) && v > best) {
        best = v; bestIdx = i;
      }
    }
    if (bestIdx < 0) return { val: null, ts: null };
    const hm = daily.dem_max_t ? daily.dem_max_t[bestIdx] : null;
    return { val: best, ts: hm ? `${daily.d[bestIdx]} ${hm}` : daily.d[bestIdx] };
  };

  const c = {};
  for (const col of cols) c[col] = keys.map(k => avgArr(daily.c[col], buckets.get(k)));
  const peaks = daily.dem_max ? keys.map(k => maxPeak(buckets.get(k))) : null;
  return {
    x: keys,
    c,
    bucket_days: keys.map(k => buckets.get(k).length),
    dem_max: peaks ? peaks.map(p => p.val) : null,
    dem_max_ts: peaks ? peaks.map(p => p.ts) : null,
    jp_sys: daily.jp_sys ? keys.map(k => avgArr(daily.jp_sys, buckets.get(k))) : null,
    jp_area: daily.jp_area ? keys.map(k => avgArr(daily.jp_area, buckets.get(k))) : null,
  };
}

const GEN_POSITIVE_COLS = ['火力','原子力','水力','太陽光','風力','バイオマス','地熱','揚水発電','蓄電池放電','その他'];
const RE_ALL_COLS = ['太陽光','風力','水力','バイオマス','地熱'];

function stepHours(xLabel, grain, resolution, bucketDays, idx) {
  if (resolution === 'yearly') {
    const y = parseInt(String(xLabel).slice(0, 4), 10);
    const leap = (y % 4 === 0 && y % 100 !== 0) || (y % 400 === 0);
    return (leap ? 366 : 365) * 24;
  }
  if (resolution === 'monthly') {
    const s = String(xLabel);
    const y = parseInt(s.slice(0, 4), 10);
    const m = parseInt(s.slice(5, 7), 10);
    if (Number.isFinite(y) && Number.isFinite(m) && m >= 1 && m <= 12) {
      return new Date(Date.UTC(y, m, 0)).getUTCDate() * 24;
    }
    return 30 * 24;
  }
  if (grain === '30min') return 0.5;
  if (grain === 'fine') {
    if (resolution === '30min') return 0.5;
    if (resolution === '15min') return 0.25;
    return 1.0;
  }
  if (bucketDays && bucketDays[idx] > 0) return bucketDays[idx] * 24;
  if (grain === 'D') return 24;
  if (grain === 'W') return 168;
  return 720;
}

function fmtEnergyCard(gwh) {
  if (gwh === null || gwh === undefined || !Number.isFinite(gwh)) return '—';
  if (Math.abs(gwh) >= 100000) {
    return (gwh / 1000).toLocaleString(undefined, { maximumFractionDigits: 1, minimumFractionDigits: 1 }) + ' TWh';
  }
  const digits = Math.abs(gwh) >= 10 ? 1 : 2;
  return gwh.toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: digits }) + ' GWh';
}

function fmtGWh(gwh) {
  if (gwh === null || gwh === undefined || !Number.isFinite(gwh)) return '—';
  const digits = Math.abs(gwh) >= 10 ? 1 : 2;
  return gwh.toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: digits });
}

function fmtPct(num, denom, digits = 1) {
  if (!denom || denom <= 0 || num === null || num === undefined || !Number.isFinite(num)) return '—';
  return (num / denom * 100).toFixed(digits) + '%';
}

function computeEnergySummary(data, grain, resolution) {
  const n = data.x.length;
  const cols = Object.keys(data.c || {});
  const byCol = {};
  const hasCol = {};
  for (const col of cols) {
    byCol[col] = 0;
    hasCol[col] = data.c[col].some(v => v !== null && v !== undefined);
  }
  const genCols = GEN_POSITIVE_COLS.filter(c => data.c[c]);
  const reCols = RE_ALL_COLS.filter(c => data.c[c]);

  let demGWh = 0, demHours = 0, genGWh = 0, reGWh = 0;
  let solGWh = 0, wndGWh = 0, bioGWh = 0, nucGWh = 0;
  let solCtrlGWh = 0, wndCtrlGWh = 0, bioCtrlGWh = 0, totalHours = 0;

  for (let i = 0; i < n; i++) {
    const hrs = stepHours(data.x[i], grain, resolution, data.bucket_days, i);
    const toGWh = hrs / 1000;
    totalHours += hrs;

    const dem = data.c['需要']?.[i];
    if (dem !== null && dem !== undefined && Number.isFinite(dem) && dem > 0) {
      demGWh += dem * toGWh;
      demHours += hrs;
    }

    for (const col of genCols) {
      const v = data.c[col][i];
      if (v !== null && v !== undefined && Number.isFinite(v) && v > 0) {
        const e = v * toGWh;
        byCol[col] += e;
        genGWh += e;
      }
    }
    if (data.c['連系線移入']) {
      const v = data.c['連系線移入'][i];
      if (v !== null && v !== undefined && Number.isFinite(v) && v > 0) {
        byCol['連系線移入'] += v * toGWh;
      }
    }
    for (const col of reCols) {
      const v = data.c[col][i];
      if (v !== null && v !== undefined && Number.isFinite(v) && v > 0) {
        reGWh += v * toGWh;
      }
    }
    const sv = data.c['太陽光']?.[i];
    if (sv > 0) solGWh += sv * toGWh;
    const wv = data.c['風力']?.[i];
    if (wv > 0) wndGWh += wv * toGWh;
    const bv = data.c['バイオマス']?.[i];
    if (bv > 0) bioGWh += bv * toGWh;
    const nv = data.c['原子力']?.[i];
    if (nv > 0) nucGWh += nv * toGWh;

    const sc = data.c['太陽光制御']?.[i];
    if (sc !== null && sc !== undefined && Number.isFinite(sc)) solCtrlGWh += Math.abs(sc) * toGWh;
    const wc = data.c['風力制御']?.[i];
    if (wc !== null && wc !== undefined && Number.isFinite(wc)) wndCtrlGWh += Math.abs(wc) * toGWh;
    const bc = data.c['バイオマス出力制御量']?.[i];
    if (bc !== null && bc !== undefined && Number.isFinite(bc)) bioCtrlGWh += Math.abs(bc) * toGWh;
  }

  const vreCtrlGWh = solCtrlGWh + wndCtrlGWh;
  const allReCtrlGWh = vreCtrlGWh + bioCtrlGWh;
  const hasCtrl = Boolean(hasCol['太陽光制御'] || hasCol['風力制御'] || hasCol['バイオマス出力制御量']);

  return {
    demGWh,
    demHours,
    genGWh,
    reGWh,
    solGWh,
    wndGWh,
    bioGWh,
    vreGWh: solGWh + wndGWh,
    bioGenGWh: solGWh + wndGWh + bioGWh,
    nucGWh,
    solCtrlGWh,
    wndCtrlGWh,
    bioCtrlGWh,
    vreCtrlGWh,
    allReCtrlGWh,
    hasCtrl,
    totalHours,
    byCol,
    hasCol,
  };
}

function renderEnergyTable(elId, s, opts) {
  const box = $(elId);
  if (!box) return;
  box.classList.remove('hidden');
  const colors = STATE.meta.stack_colors || {};
  const dot = (c, fallback) => `<span class="swatch" style="background:${colors[c] || fallback || '#888'}"></span>`;
  const rows = [];

  if (s.demGWh > 0) {
    rows.push(`<tr class="row-total">
      <td>${dot('需要', '#ffffff')}総需要（期間計）</td>
      <td class="num">${fmtGWh(s.demGWh)}</td>
      <td class="num">100.0%</td>
      <td class="num">—</td>
      <td class="num">—</td>
    </tr>`);
  }
  rows.push(`<tr class="row-total">
    <td><span class="swatch" style="background:#94a3b8"></span>総発電電力量（エリア内計）</td>
    <td class="num">${fmtGWh(s.genGWh)}</td>
    <td class="num">${fmtPct(s.genGWh, s.demGWh)}</td>
    <td class="num">100.0%</td>
    <td class="num">—</td>
  </tr>`);
  rows.push(`<tr class="row-re">
    <td><span class="swatch" style="background:#7cb342"></span>再エネ計（太陽+風力+水力+バイオ+地熱）</td>
    <td class="num">${fmtGWh(s.reGWh)}</td>
    <td class="num">${fmtPct(s.reGWh, s.demGWh)}</td>
    <td class="num">${fmtPct(s.reGWh, s.genGWh)}</td>
    <td class="num">${s.reGWh > 0 ? '100.0%' : '—'}</td>
  </tr>`);
  rows.push(`<tr class="row-vre">
    <td class="indent-1"><span class="swatch" style="background:#38bdf8"></span>├ 太陽＋風力（VRE計）</td>
    <td class="num">${fmtGWh(s.vreGWh)}</td>
    <td class="num">${fmtPct(s.vreGWh, s.demGWh)}</td>
    <td class="num">${fmtPct(s.vreGWh, s.genGWh)}</td>
    <td class="num">${fmtPct(s.vreGWh, s.reGWh)}</td>
  </tr>`);
  rows.push(`<tr>
    <td class="indent-2">${dot('太陽光', '#ff8c24')}├ 太陽光</td>
    <td class="num">${fmtGWh(s.solGWh)}</td>
    <td class="num">${fmtPct(s.solGWh, s.demGWh)}</td>
    <td class="num">${fmtPct(s.solGWh, s.genGWh)}</td>
    <td class="num">${fmtPct(s.solGWh, s.reGWh)}</td>
  </tr>`);
  rows.push(`<tr>
    <td class="indent-2">${dot('風力', '#1fb574')}└ 風力</td>
    <td class="num">${fmtGWh(s.wndGWh)}</td>
    <td class="num">${fmtPct(s.wndGWh, s.demGWh)}</td>
    <td class="num">${fmtPct(s.wndGWh, s.genGWh)}</td>
    <td class="num">${fmtPct(s.wndGWh, s.reGWh)}</td>
  </tr>`);

  const subRe = [
    ['水力', '├ 水力'],
    ['バイオマス', '├ バイオマス'],
    ['地熱', '└ 地熱'],
  ];
  for (const [col, label] of subRe) {
    if (s.hasCol[col] || (s.byCol[col] || 0) > 0) {
      const v = s.byCol[col] || 0;
      rows.push(`<tr>
        <td class="indent-1">${dot(col)}${label}</td>
        <td class="num">${fmtGWh(v)}</td>
        <td class="num">${fmtPct(v, s.demGWh)}</td>
        <td class="num">${fmtPct(v, s.genGWh)}</td>
        <td class="num">${fmtPct(v, s.reGWh)}</td>
      </tr>`);
    }
  }

  const otherGen = ['原子力', '火力', '揚水発電', '蓄電池放電', 'その他'];
  for (const col of otherGen) {
    if (s.hasCol[col] || (s.byCol[col] || 0) > 0) {
      const v = s.byCol[col] || 0;
      rows.push(`<tr>
        <td>${dot(col)}${col}</td>
        <td class="num">${fmtGWh(v)}</td>
        <td class="num">${fmtPct(v, s.demGWh)}</td>
        <td class="num">${fmtPct(v, s.genGWh)}</td>
        <td class="num">—</td>
      </tr>`);
    }
  }

  if (!opts?.isNational && s.hasCol['連系線移入'] && (s.byCol['連系線移入'] || 0) > 0) {
    const v = s.byCol['連系線移入'];
    rows.push(`<tr>
      <td style="color:var(--muted)">${dot('連系線移入')}連系線移入（参考・総発電外）</td>
      <td class="num">${fmtGWh(v)}</td>
      <td class="num">${fmtPct(v, s.demGWh)}</td>
      <td class="num">—</td>
      <td class="num">—</td>
    </tr>`);
  }

  let ctrlHtml = '';
  if (s.hasCtrl) {
    const ctrlRows = [];
    const addCtrlRow = (cls, indentCls, labelHtml, ctrlVal, genVal) => {
      const pot = genVal + ctrlVal;
      ctrlRows.push(`<tr class="${cls}">
        <td class="${indentCls}">${labelHtml}</td>
        <td class="num">${fmtGWh(ctrlVal)}</td>
        <td class="num">${fmtGWh(genVal)}</td>
        <td class="num">${fmtGWh(pot)}</td>
        <td class="num">${fmtPct(ctrlVal, pot, 2)}</td>
      </tr>`);
    };
    addCtrlRow('row-ctrl', '', `<span class="swatch" style="background:#ff8c24"></span>VRE出力制御 計（太陽＋風力）`, s.vreCtrlGWh, s.vreGWh);
    addCtrlRow('', 'indent-1', `${dot('太陽光制御', '#b45309')}├ 太陽光`, s.solCtrlGWh, s.solGWh);
    addCtrlRow('', 'indent-1', `${dot('風力制御', '#14532d')}└ 風力`, s.wndCtrlGWh, s.wndGWh);
    if (s.hasCol['バイオマス出力制御量'] || s.bioCtrlGWh > 0) {
      addCtrlRow('', '', `${dot('バイオマス出力制御量', '#55591a')}バイオマス`, s.bioCtrlGWh, s.bioGWh);
      addCtrlRow('row-total', '', `<span class="swatch" style="background:#f472b6"></span>再エネ出力制御 合計（太陽＋風力＋バイオ）`, s.allReCtrlGWh, s.bioGenGWh);
    }
    ctrlHtml = `
      <div class="energy-subhead">🔻 出力制御量の内訳（太陽光・風力・バイオマス）</div>
      <div style="overflow-x:auto">
        <table class="energy-table">
          <thead>
            <tr>
              <th>出力制御区分</th>
              <th class="num">制御電力量 (GWh)</th>
              <th class="num">発電実績 (GWh)</th>
              <th class="num">発電可能量 (GWh)</th>
              <th class="num">出力制御率 (%)</th>
            </tr>
          </thead>
          <tbody>${ctrlRows.join('')}</tbody>
        </table>
      </div>
    `;
  }

  box.innerHTML = `
    <details open class="energy-summary">
      <summary>
        <span>⚡ ${opts?.title || '電源別 発電電力量・構成比サマリー'}</span>
        <span class="sum-hint">クリックで開閉（単位: GWh / %）</span>
      </summary>
      <div style="overflow-x:auto">
        <table class="energy-table">
          <thead>
            <tr>
              <th>電源区分</th>
              <th class="num">発電電力量 (GWh)</th>
              <th class="num">対需要比率 (%)</th>
              <th class="num">対総発電比率 (%)</th>
              <th class="num">再エネ内比率 (%)</th>
            </tr>
          </thead>
          <tbody>${rows.join('')}</tbody>
        </table>
      </div>
      ${ctrlHtml}
      <div class="energy-note">
        ※発電電力量は各ステップ・集計バケットの実時間（30分=0.5h、1時間=1h、日次=24h、週次/月次は実日数×24h、月次/年次統計は暦日数×24h）を掛けて積算。<br>
        ※総発電電力量＝エリア内電源の正値合計（連系線移入・揚水動力・蓄電池充電・出力制御は除く）。出力制御率＝制御電力量 ÷ 発電可能量（発電実績＋制御電力量）。
      </div>
    </details>
  `;
}

// 積み上げ順の選択肢（下から上の順）。ここに無い電源は一番上に積む
const STACK_ORDERS = {
  base: ['原子力', '地熱', '水力', 'バイオマス', '火力', 'その他', '連系線移入', '揚水発電', '蓄電池放電', '風力', '太陽光'],
  thermal: ['火力', '原子力', '水力', '地熱', 'バイオマス', '風力', '太陽光', '揚水発電', '蓄電池放電', '連系線移入', 'その他'],
  re: ['太陽光', '風力', '水力', '地熱', 'バイオマス', '原子力', '火力', '揚水発電', '蓄電池放電', '連系線移入', 'その他'],
};

function orderForStacking(cols, orderKey = 'default') {
  const negReal = new Set(['連系線移出', ...STATE.meta.neg_real_cols]);
  const negCtrl = new Set(STATE.meta.neg_ctrl_cols);
  const pos = cols.filter(c => c !== '需要' && !negReal.has(c) && !negCtrl.has(c)).reverse();
  const order = STACK_ORDERS[orderKey];
  if (order) {
    const rank = c => (order.includes(c) ? order.indexOf(c) : order.length);
    pos.sort((a, b) => rank(a) - rank(b));
  }
  const nr = ['連系線移出', ...STATE.meta.neg_real_cols].filter(c => cols.includes(c));
  const nc = cols.filter(c => negCtrl.has(c));
  return [...pos, ...nr, ...nc];
}

function showMsg(elId, text, isWarn = false) {
  const el = $(elId);
  if (!text) { el.classList.add('hidden'); return; }
  el.textContent = text;
  el.classList.toggle('warn', isWarn);
  el.classList.remove('hidden');
}

function daysDiff(a, b) {
  return Math.round((new Date(b + 'T00:00:00Z') - new Date(a + 'T00:00:00Z')) / 86400000);
}

function addDays(dateStr, delta) {
  const dt = new Date(dateStr + 'T00:00:00Z');
  dt.setUTCDate(dt.getUTCDate() + delta);
  return dt.toISOString().slice(0, 10);
}

// 日次データをこの日数より長く表示すると、平日・休日の上下で線が塗りつぶしに見えるため、
// 需要は7日移動平均、最大需要は7日間の最大値（ピークを低く見せないため）で描く
const DEMAND_SMOOTH_DAYS = 400;

function rolling7(vals, fn) {
  return vals.map((_, i) => {
    if (i < 3 || i + 3 >= vals.length) return null;
    const w = vals.slice(i - 3, i + 4);
    return w.every(v => Number.isFinite(v)) ? fn(w) : null;
  });
}
const mean7 = w => w.reduce((a, b) => a + b, 0) / 7;
const max7 = w => Math.max(...w);

// 線のスタイル [日次の線, 7日集計の縁取り, 7日集計の線]。
// 日次の線は長期間でも透明のまま残し、ホバーでその日の実際の値を表示する
function smoothLineStyle(smooth, color) {
  const none = 'rgba(255,255,255,0)';
  return {
    'line.color': [smooth ? none : color, smooth ? 'rgba(11,13,20,0.85)' : none, smooth ? color : none],
    showlegend: [!smooth, false, smooth],
  };
}

// 日次の線 raw に7日集計の線を重ねて追加し、切り替え対象の {idx, color} を返す
function pushSmoothed(traces, raw, smoothY, smoothName, group) {
  const color = raw.line.color;
  const first = traces.length;
  const base = { x: raw.x, y: smoothY, type: 'scatter', mode: 'lines', hoverinfo: 'skip', legendgroup: group };
  if (raw.visible) base.visible = raw.visible;
  traces.push({ ...raw, legendgroup: group });
  traces.push({ ...base, name: smoothName + ' (outline)', line: { width: 3.6 } });
  traces.push({ ...base, name: smoothName, line: { width: 1.6 } });
  const idx = [first, first + 1, first + 2];
  const st = smoothLineStyle(true, color);
  idx.forEach((t, i) => {
    traces[t].line.color = st['line.color'][i];
    traces[t].showlegend = st.showlegend[i];
  });
  return { idx, color };
}

// 積み上げ面のトレースを作る。割合表示では供給側（正の値）の合計を100%とし、合計MWの透明トレースも加える
function stackTraces(data, stackCols, negSet, isPct) {
  const colors = STATE.meta.stack_colors;
  const total = isPct ? data.x.map((_, i) =>
    stackCols.reduce((sum, c) => sum + Math.max(0, data.c[c][i] || 0), 0)) : null;
  const traces = stackCols.map(c => {
    const isNeg = negSet.has(c);
    // stackgroup内で異符号が混ざると軸ズレを起こすため、posは>=0・negは<=0に揃える
    const mw = data.c[c].map(v => {
      if (v === null || v === undefined) return null;
      return isNeg ? Math.min(0, v) : Math.max(0, v);
    });
    return {
      x: data.x,
      y: isPct ? mw.map((v, i) => (v === null || !total[i] ? null : v / total[i] * 100)) : mw,
      customdata: isPct ? mw : undefined,
      name: c,
      type: 'scatter',
      mode: 'lines',
      stackgroup: isNeg ? 'neg' : 'pos',
      line: { width: 0.6, color: colors[c] || '#888' },
      fillcolor: colors[c] || '#888',
      hovertemplate: isPct ? '%{y:.1f}%（%{customdata:,.0f} MW）' : '%{y:,.0f} MW',
    };
  });
  if (isPct) {
    traces.push({
      x: data.x,
      y: total.map(v => (v ? 100 : null)),
      customdata: total,
      name: '供給合計',
      type: 'scatter',
      mode: 'lines',
      showlegend: false,
      line: { color: 'rgba(255,255,255,0)', width: 0 },
      hovertemplate: '<b>%{customdata:,.0f} MW</b>',
    });
  }
  return traces;
}

// 需要・最大需要の線を追加する。日次の長期間では7日集計の線を重ね、その切り替え対象を返す
function pushDemandTraces(traces, data, { isFine, grain, maxName }) {
  const canSmooth = grain === 'D' && daysDiff(data.x[0], data.x[data.x.length - 1]) > DEMAND_SMOOTH_DAYS;
  const smoothed = [];
  if (data.c['需要']) {
    const raw = {
      x: data.x,
      y: data.c['需要'],
      name: isFine ? '需要' : '需要（平均）',
      type: 'scatter',
      mode: 'lines',
      line: { color: '#ffffff', width: 2 },
      hovertemplate: '%{y:,.0f} MW',
    };
    if (canSmooth) smoothed.push(pushSmoothed(traces, raw, rolling7(raw.y, mean7), '需要（7日移動平均）', 'demand'));
    else traces.push(raw);
  }
  if (!isFine && data.dem_max && data.dem_max.some(v => v !== null)) {
    const raw = {
      x: data.x,
      y: data.dem_max,
      name: maxName,
      type: 'scatter',
      mode: 'lines',
      visible: 'legendonly',
      line: { color: '#ffeb3b', width: 1.8, dash: 'dash' },
      customdata: data.dem_max_ts || data.x,
      hovertemplate: '%{y:,.0f} MW (%{customdata})',
    };
    if (canSmooth) smoothed.push(pushSmoothed(traces, raw, rolling7(raw.y, max7), '最大需要（7日間の最大）', 'demand_max'));
    else traces.push(raw);
  }
  return smoothed;
}

// 拡大して短い期間を見ているときは、7日集計ではなく日次の線に切り替える
function attachSmoothToggle(chart, smoothed) {
  if (!smoothed.length) return;
  let smooth = true;
  chart.on('plotly_relayout', async () => {
    const [r0, r1] = chart.layout.xaxis.range.map(v => new Date(v).getTime());
    const want = (r1 - r0) / 86400000 > DEMAND_SMOOTH_DAYS;
    if (want === smooth) return;
    smooth = want;
    const st = smoothed.map(g => smoothLineStyle(want, g.color));
    await Plotly.restyle(chart, {
      'line.color': st.flatMap(t => t['line.color']),
      showlegend: st.flatMap(t => t.showlegend),
    }, smoothed.flatMap(g => g.idx));
  });
}

function stackYAxis(isPct) {
  return {
    title: isPct ? '供給合計に占める割合（%）' : 'MW（平均）',
    gridcolor: '#252c40',
    zerolinecolor: '#555',
    ...(isPct ? { range: [0, 100] } : {}),
  };
}

async function renderStack() {
  const area = $('st-area').value;
  let fromDate = $('st-from').value;
  let toDate = $('st-to').value;
  let grain = $('st-grain').value;
  const showJepx = $('st-jepx').checked;
  const isPct = $('st-mode').value === 'pct';
  const jepxType = $('st-jepx-type').value;
  const areaNote = STATE.meta.areas[area]?.note || '';

  if (!fromDate || !toDate || fromDate > toDate) {
    showMsg('st-msg', '開始日は終了日以前の日付を指定してください。', true);
    return;
  }

  let data;
  try {
    if (grain === '30min') {
      const span = daysDiff(fromDate, toDate);
      if (span > 95) {
        showMsg('st-msg', `30分値表示は動作軽量化のため最大95日までに制限しています（現在 ${span} 日間）。日次または90日以内の期間を指定してください。`, true);
        return;
      }
      showMsg('st-msg', '30分値データを読み込み中...');
      data = await load30MinRange(area, fromDate, toDate);
      showMsg('st-msg', areaNote);
    } else {
      showMsg('st-msg', areaNote);
      const daily = await loadDaily(area);
      data = aggregateDaily(daily, fromDate, toDate, grain);
    }
  } catch (e) {
    showMsg('st-msg', `データ読み込みエラー: ${e.message}`, true);
    return;
  }

  if (!data.x.length) {
    showMsg('st-msg', '指定期間のデータがありません。', true);
    return;
  }

  STATE.lastStackRows = { area, grain, data };

  let availableCols = STATE.meta.cols_order.filter(c =>
    data.c[c] && data.c[c].some(v => v !== null && v !== undefined)
  );
  // 全国合計ではエリア間で相殺される連系線移入・移出を積み上げから除外（power_dashboard.pyと同仕様）
  if (area === 'national') {
    availableCols = availableCols.filter(c => c !== '連系線移入' && c !== '連系線移出');
  }
  const negSet = new Set(['連系線移出', ...STATE.meta.neg_real_cols, ...STATE.meta.neg_ctrl_cols]);
  // 割合表示では供給側（正の値）だけを合計100%で積み、揚水動力・充電・出力制御などは除く
  if (isPct) availableCols = availableCols.filter(c => !negSet.has(c));
  const stackCols = orderForStacking(availableCols, $('st-order').value);
  const traces = stackTraces(data, stackCols, negSet, isPct);

  // ホバー時に積み上げ発電合計（MW）も表示する透明トレース
  const stPosGenCols = GEN_POSITIVE_COLS.filter(c => data.c[c]);
  if (!isPct && stPosGenCols.length) {
    const stGenSum = data.x.map((_, i) => {
      let s = 0, any = false;
      for (const c of stPosGenCols) {
        const v = data.c[c][i];
        if (v !== null && v !== undefined && Number.isFinite(v)) { s += Math.max(0, v); any = true; }
      }
      return any ? Math.round(s) : null;
    });
    traces.push({
      x: data.x,
      y: stGenSum,
      name: '総発電計（エリア内）',
      type: 'scatter',
      mode: 'lines',
      showlegend: false,
      line: { color: 'rgba(255,255,255,0)', width: 0 },
      hovertemplate: '<b>%{y:,.0f} MW</b>',
    });
  }

  // 需要・最大需要はMWの線なので、割合表示では描かない
  const smoothed = isPct ? [] : pushDemandTraces(traces, data, { isFine: grain === '30min', grain, maxName: '最大需要(30分ピーク)' });

  const jpSeries = (jepxType === 'area' && data.jp_area) ? data.jp_area : data.jp_sys;
  const jpLabel = (jepxType === 'area' && data.jp_area) ? 'JEPXエリアP (円/kWh)' : 'JEPXシステムP (円/kWh)';
  const useJepx = showJepx && jpSeries && jpSeries.some(v => v !== null);
  if (useJepx) {
    // どの面グラフ（赤・オレンジ・黄・青・緑）の上でも視認できるよう黒縁取り＋ネオンシアン実線にする
    traces.push({
      x: data.x,
      y: jpSeries,
      name: jpLabel + ' (outline)',
      type: 'scatter',
      mode: 'lines',
      yaxis: 'y2',
      showlegend: false,
      hoverinfo: 'skip',
      line: { color: 'rgba(11, 13, 20, 0.85)', width: 5.5 },
    });
    traces.push({
      x: data.x,
      y: jpSeries,
      name: jpLabel,
      type: 'scatter',
      mode: 'lines',
      yaxis: 'y2',
      line: { color: '#00f5ff', width: 2.6 },
      hovertemplate: '%{y:.2f} 円/kWh',
    });
  }

  const areaName = STATE.meta.areas[area].name;
  const layout = {
    template: 'plotly_dark',
    paper_bgcolor: '#151926',
    plot_bgcolor: '#0f1320',
    font: { color: '#e6ebf5' },
    title: `${areaName} 電源構成${isPct ? '比' : ''}（${fromDate} 〜 ${toDate} / ${grain}）`,
    hovermode: 'x unified',
    margin: { t: 54, b: 46, l: 64, r: useJepx ? 64 : 20 },
    yaxis: stackYAxis(isPct),
    xaxis: { gridcolor: '#252c40' },
    legend: { orientation: 'h', y: -0.18 },
  };
  if (useJepx) {
    layout.yaxis2 = {
      title: '円/kWh',
      overlaying: 'y',
      side: 'right',
      showgrid: false,
      color: '#00f5ff',
      tickfont: { color: '#00f5ff' },
    };
  }
  layout.legend.traceorder = 'reversed';  // legendgroupを使うと既定の並び（需要が先頭）が変わるため明示
  layout.xaxis.hoverformat = { '30min': '%Y-%m-%d %H:%M', M: '%Y-%m' }[grain] || '%Y-%m-%d';
  await Plotly.newPlot('st-chart', traces, layout, { responsive: true });
  attachSmoothToggle($('st-chart'), smoothed);

  // KPI & シェア推移（再エネ比率・VRE/太陽/風力比率・出力制御率・原発比率・発電電力量GWh）
  const n = data.x.length;
  const reCols = ['太陽光','風力','水力','バイオマス','地熱'].filter(c => data.c[c]);
  const vreCtrlCols = ['太陽光制御','風力制御'].filter(c => data.c[c]);
  const bioGenCols = ['太陽光','風力','バイオマス'].filter(c => data.c[c]);
  const bioCtrlCols = ['太陽光制御','風力制御','バイオマス出力制御量'].filter(c => data.c[c]);

  const reShare = [], vreShare = [], solShare = [], wndShare = [];
  const vreCtrlRate = [], solCtrlRate = [], wndCtrlRate = [], allReCtrlRate = [], nucShare = [];
  let sumJp = 0, cntJp = 0;

  for (let i = 0; i < n; i++) {
    const dem = data.c['需要']?.[i];
    let re = 0, bioGen = 0, bioCtrl = 0;
    for (const c of reCols) { const v = data.c[c][i]; if (v > 0) re += v; }
    const sol = Math.max(0, data.c['太陽光']?.[i] || 0);
    const wnd = Math.max(0, data.c['風力']?.[i] || 0);
    const vre = sol + wnd;
    const solCtrl = Math.abs(data.c['太陽光制御']?.[i] || 0);
    const wndCtrl = Math.abs(data.c['風力制御']?.[i] || 0);
    const vreCtrl = solCtrl + wndCtrl;
    for (const c of bioGenCols) { const v = data.c[c][i]; if (v > 0) bioGen += v; }
    for (const c of bioCtrlCols) { const v = data.c[c][i]; if (v !== null && v !== undefined) bioCtrl += Math.abs(v); }
    const nuc = Math.max(0, data.c['原子力']?.[i] || 0);

    if (dem > 0) {
      // 100%上限クリップなし（送電側エリアでエリア需要を超える再エネ余剰もそのまま表示）
      reShare.push(Math.round((re / dem) * 1000) / 10);
      vreShare.push(Math.round((vre / dem) * 1000) / 10);
      solShare.push(Math.round((sol / dem) * 1000) / 10);
      wndShare.push(Math.round((wnd / dem) * 1000) / 10);
      nucShare.push(Math.round((nuc / dem) * 1000) / 10);
    } else {
      reShare.push(null); vreShare.push(null); solShare.push(null); wndShare.push(null); nucShare.push(null);
    }
    const vreDenom = vre + vreCtrl;
    vreCtrlRate.push(vreDenom > 0 ? Math.min(100, Math.round((vreCtrl / vreDenom) * 1000) / 10) : 0);
    const solDenom = sol + solCtrl;
    solCtrlRate.push(solDenom > 0 ? Math.min(100, Math.round((solCtrl / solDenom) * 1000) / 10) : 0);
    const wndDenom = wnd + wndCtrl;
    wndCtrlRate.push(wndDenom > 0 ? Math.min(100, Math.round((wndCtrl / wndDenom) * 1000) / 10) : 0);
    const bioDenom = bioGen + bioCtrl;
    allReCtrlRate.push(bioDenom > 0 ? Math.min(100, Math.round((bioCtrl / bioDenom) * 1000) / 10) : 0);

    if (jpSeries && jpSeries[i] !== null && jpSeries[i] !== undefined) {
      sumJp += jpSeries[i]; cntJp++;
    }
  }

  const energy = computeEnergySummary(data, grain, '30min');
  const avgDem = energy.demHours > 0 ? (energy.demGWh * 1000 / energy.demHours) : 0;
  let peakDem = null, peakDemTs = '';
  if (grain === '30min' && data.c['需要']) {
    for (let i = 0; i < n; i++) {
      const v = data.c['需要'][i];
      if (v !== null && v !== undefined && (peakDem === null || v > peakDem)) {
        peakDem = v; peakDemTs = data.x[i];
      }
    }
  } else if (data.dem_max) {
    for (let i = 0; i < n; i++) {
      const v = data.dem_max[i];
      if (v !== null && v !== undefined && (peakDem === null || v > peakDem)) {
        peakDem = v; peakDemTs = (data.dem_max_ts && data.dem_max_ts[i]) || data.x[i];
      }
    }
  } else if (data.c['需要']) {
    for (let i = 0; i < n; i++) {
      const v = data.c['需要'][i];
      if (v !== null && v !== undefined && (peakDem === null || v > peakDem)) {
        peakDem = v; peakDemTs = data.x[i];
      }
    }
  }

  const kpiRe = energy.demGWh > 0 ? (energy.reGWh / energy.demGWh * 100) : 0;
  const kpiVre = energy.demGWh > 0 ? (energy.vreGWh / energy.demGWh * 100) : 0;
  const kpiVreCtrl = (energy.vreGWh + energy.vreCtrlGWh) > 0 ? (energy.vreCtrlGWh / (energy.vreGWh + energy.vreCtrlGWh) * 100) : 0;
  const kpiSolCtrl = (energy.solGWh + energy.solCtrlGWh) > 0 ? (energy.solCtrlGWh / (energy.solGWh + energy.solCtrlGWh) * 100) : 0;
  const kpiWndCtrl = (energy.wndGWh + energy.wndCtrlGWh) > 0 ? (energy.wndCtrlGWh / (energy.wndGWh + energy.wndCtrlGWh) * 100) : 0;
  const kpiBioCtrl = (energy.bioGWh + energy.bioCtrlGWh) > 0 ? (energy.bioCtrlGWh / (energy.bioGWh + energy.bioCtrlGWh) * 100) : 0;
  const kpiAllReCtrl = (energy.bioGenGWh + energy.allReCtrlGWh) > 0 ? (energy.allReCtrlGWh / (energy.bioGenGWh + energy.allReCtrlGWh) * 100) : 0;
  const kpiNuc = energy.demGWh > 0 ? (energy.nucGWh / energy.demGWh * 100) : 0;
  const avgJp = cntJp ? (sumJp / cntJp) : null;

  $('st-kpis').innerHTML = `
    <div class="kpi"><div class="k-label">平均需要</div><div class="k-val">${Math.round(avgDem).toLocaleString()} MW</div><div class="k-sub">データ点数: ${n.toLocaleString()}</div></div>
    <div class="kpi"><div class="k-label">最大需要（30分ピーク）</div><div class="k-val" style="color:#ffffff">${peakDem !== null ? Math.round(peakDem).toLocaleString() + ' MW' : '—'}</div><div class="k-sub">${peakDemTs ? 'ピーク: ' + peakDemTs : ''}</div></div>
    <div class="kpi"><div class="k-label">期間総需要</div><div class="k-val">${fmtEnergyCard(energy.demGWh)}</div><div class="k-sub">${fromDate} 〜 ${toDate}</div></div>
    <div class="kpi"><div class="k-label">総発電電力量</div><div class="k-val" style="color:#e2e8f0">${fmtEnergyCard(energy.genGWh)}</div><div class="k-sub">エリア内計（対需要 ${fmtPct(energy.genGWh, energy.demGWh)}）</div></div>
    <div class="kpi"><div class="k-label">再エネ（対需要比率 / 発電量）</div><div class="k-val" style="color:#7cb342">${kpiRe.toFixed(1)}%</div><div class="k-sub">${fmtEnergyCard(energy.reGWh)} ｜ 対総発電 ${fmtPct(energy.reGWh, energy.genGWh)}</div></div>
    <div class="kpi"><div class="k-label">太陽＋風力 VRE（対需要 / 発電量）</div><div class="k-val" style="color:#38bdf8">${kpiVre.toFixed(1)}%</div><div class="k-sub">${fmtEnergyCard(energy.vreGWh)} ｜ 再エネ内 ${fmtPct(energy.vreGWh, energy.reGWh)}</div></div>
    <div class="kpi"><div class="k-label">☀ 太陽光（発電量 / 比率）</div><div class="k-val" style="color:#ff8c24">${fmtEnergyCard(energy.solGWh)}</div><div class="k-sub">対需要 ${fmtPct(energy.solGWh, energy.demGWh)} ｜ 再エネ内 ${fmtPct(energy.solGWh, energy.reGWh)}</div></div>
    <div class="kpi"><div class="k-label">🌀 風力（発電量 / 比率）</div><div class="k-val" style="color:#1fb574">${fmtEnergyCard(energy.wndGWh)}</div><div class="k-sub">対需要 ${fmtPct(energy.wndGWh, energy.demGWh)} ｜ 再エネ内 ${fmtPct(energy.wndGWh, energy.reGWh)}</div></div>
    <div class="kpi"><div class="k-label">原子力（対需要比率 / 発電量）</div><div class="k-val" style="color:#ffd43b">${kpiNuc.toFixed(1)}%</div><div class="k-sub">${fmtEnergyCard(energy.nucGWh)} ｜ 対総発電 ${fmtPct(energy.nucGWh, energy.genGWh)}</div></div>
    <div class="kpi"><div class="k-label">VRE出力制御率（太陽＋風力）</div><div class="k-val" style="color:#ff8c24">${kpiVreCtrl.toFixed(2)}%</div><div class="k-sub">計 ${fmtEnergyCard(energy.vreCtrlGWh)}（☀ ${fmtEnergyCard(energy.solCtrlGWh)} / ${kpiSolCtrl.toFixed(2)}% ｜ 🌀 ${fmtEnergyCard(energy.wndCtrlGWh)} / ${kpiWndCtrl.toFixed(2)}%）</div></div>
    <div class="kpi"><div class="k-label">再エネ全体制御率（+バイオ）</div><div class="k-val" style="color:#f472b6">${kpiAllReCtrl.toFixed(2)}%</div><div class="k-sub">計 ${fmtEnergyCard(energy.allReCtrlGWh)}（バイオ ${fmtEnergyCard(energy.bioCtrlGWh)} / ${kpiBioCtrl.toFixed(2)}%）</div></div>
    <div class="kpi"><div class="k-label">JEPX平均価格</div><div class="k-val" style="color:#00f5ff">${avgJp !== null ? avgJp.toFixed(2) + ' 円' : '—'}</div><div class="k-sub">円/kWh（${jepxType === 'area' ? 'エリアP' : 'システムP'}）</div></div>
  `;

  const maxShareVal = Math.max(
    100,
    ...reShare.filter(v => v !== null),
    ...vreShare.filter(v => v !== null),
    ...nucShare.filter(v => v !== null),
  );
  const shareTraces = [
    { x: data.x, y: reShare, name: '再エネ比率(%)', type: 'scatter', mode: 'lines', line: { color: '#7cb342', width: 2 } },
    { x: data.x, y: vreShare, name: '太陽+風力(VRE)比率(%)', type: 'scatter', mode: 'lines', line: { color: '#38bdf8', width: 1.8 } },
    { x: data.x, y: solShare, name: '太陽光比率(%)', type: 'scatter', mode: 'lines', visible: 'legendonly', line: { color: '#ff8c24', width: 1.5, dash: 'dot' } },
    { x: data.x, y: wndShare, name: '風力比率(%)', type: 'scatter', mode: 'lines', visible: 'legendonly', line: { color: '#1fb574', width: 1.5, dash: 'dot' } },
    { x: data.x, y: nucShare, name: '原発比率(%)', type: 'scatter', mode: 'lines', line: { color: '#ffd43b', width: 1.8 } },
    { x: data.x, y: vreCtrlRate, name: 'VRE制御率(太陽+風力)(%)', type: 'scatter', mode: 'lines', line: { color: '#ff8c24', width: 1.8 } },
    { x: data.x, y: solCtrlRate, name: '太陽光制御率(%)', type: 'scatter', mode: 'lines', visible: 'legendonly', line: { color: '#d97706', width: 1.5, dash: 'dot' } },
    { x: data.x, y: wndCtrlRate, name: '風力制御率(%)', type: 'scatter', mode: 'lines', visible: 'legendonly', line: { color: '#14b8a6', width: 1.5, dash: 'dot' } },
    { x: data.x, y: allReCtrlRate, name: '再エネ全体制御率(太陽+風力+バイオ)(%)', type: 'scatter', mode: 'lines', line: { color: '#f472b6', width: 1.6, dash: 'dash' } },
  ];
  const shareShapes = maxShareVal > 100 ? [{
    type: 'line', xref: 'paper', x0: 0, x1: 1, y0: 100, y1: 100,
    line: { color: 'rgba(255,255,255,0.35)', width: 1, dash: 'dot' },
  }] : [];
  Plotly.newPlot('st-share-chart', shareTraces, {
    template: 'plotly_dark',
    paper_bgcolor: '#151926',
    plot_bgcolor: '#0f1320',
    font: { color: '#e6ebf5' },
    title: `${areaName} 再エネ・VRE(太陽/風力)・原発比率と出力制御率の推移`,
    hovermode: 'x unified',
    margin: { t: 48, b: 40, l: 64, r: 20 },
    yaxis: { title: '%', rangemode: 'tozero', range: [0, Math.ceil(maxShareVal / 10) * 10], gridcolor: '#252c40' },
    xaxis: { gridcolor: '#252c40' },
    shapes: shareShapes,
    legend: { orientation: 'h', y: -0.26 },
  }, { responsive: true });

  renderEnergyTable('st-energy-table', energy, {
    title: `${areaName} 電源別 発電電力量・構成比サマリー（${fromDate} 〜 ${toDate}）`,
    isNational: area === 'national',
  });
}

function downloadStackCsv() {
  if (!STATE.lastStackRows) return;
  const { area, grain, data } = STATE.lastStackRows;
  const cols = STATE.meta.cols_order.filter(c => data.c[c]);
  const hdr = ['DATETIME', ...cols];
  if (data.dem_max) hdr.push('最大需要(30分ピークMW)');
  if (data.jp_sys) hdr.push('JEPXシステムP(円/kWh)');
  if (data.jp_area) hdr.push('JEPXエリアP(円/kWh)');

  const lines = [hdr.join(',')];
  for (let i = 0; i < data.x.length; i++) {
    const row = [data.x[i]];
    for (const c of cols) row.push(data.c[c][i] ?? '');
    if (data.dem_max) row.push(data.dem_max[i] ?? '');
    if (data.jp_sys) row.push(data.jp_sys[i] ?? '');
    if (data.jp_area) row.push(data.jp_area[i] ?? '');
    lines.push(row.join(','));
  }
  const blob = new Blob(['\uFEFF' + lines.join('\n')], { type: 'text/csv;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `power_${area}_${grain}_${$('st-from').value}_${$('st-to').value}.csv`;
  a.click();
  URL.revokeObjectURL(a.href);
}

async function renderCompare() {
  const checked = Array.from(document.querySelectorAll('#cmp-areas input:checked')).map(el => el.value);
  const col = $('cmp-col').value;
  const fromDate = $('cmp-from').value;
  const toDate = $('cmp-to').value;
  const grain = $('cmp-grain').value;

  if (!checked.length) { showMsg('cmp-msg', '比較するエリアを1つ以上選択してください。', true); return; }
  if (grain === '30min' && daysDiff(fromDate, toDate) > 95) {
    showMsg('cmp-msg', '30分値比較は最大95日までにしてください。', true);
    return;
  }

  const colLabel = col === '__dem_max__' ? '需要（最大ピーク）' : col;
  showMsg('cmp-msg', '読み込み中...');
  const traces = [];
  for (let i = 0; i < checked.length; i++) {
    const k = checked[i];
    const data = grain === '30min'
      ? await load30MinRange(k, fromDate, toDate)
      : aggregateDaily(await loadDaily(k), fromDate, toDate, grain);
    const ySeries = col === '__dem_max__'
      ? (grain === '30min' ? data.c['需要'] : data.dem_max)
      : data.c[col];
    if (!ySeries) continue;
    traces.push({
      x: data.x,
      y: ySeries,
      name: STATE.meta.areas[k].name,
      type: 'scatter',
      mode: 'lines',
      line: { width: 2, color: COMPARE_PALETTE[i % COMPARE_PALETTE.length] },
      hovertemplate: '%{y:,.1f} MW',
    });
  }
  showMsg('cmp-msg', '');
  Plotly.newPlot('cmp-chart', traces, {
    template: 'plotly_dark',
    paper_bgcolor: '#151926',
    plot_bgcolor: '#0f1320',
    font: { color: '#e6ebf5' },
    title: `エリア比較：${colLabel}（${fromDate} 〜 ${toDate} / ${grain}）`,
    hovermode: 'x unified',
    margin: { t: 54, b: 46, l: 64, r: 20 },
    yaxis: { title: 'MW', gridcolor: '#252c40' },
    xaxis: { gridcolor: '#252c40' },
    legend: { orientation: 'h', y: -0.18 },
  }, { responsive: true });
}

async function renderYearly() {
  const area = $('yr-area').value;
  const col = $('yr-col').value;
  const colLabel = col === '__dem_max__' ? '需要（日次最大ピーク）' : col;
  const win = Number($('yr-smooth').value);
  const daily = await loadDaily(area);
  const vals = col === '__dem_max__' ? daily.dem_max : daily.c[col];
  if (!vals) {
    Plotly.newPlot('yr-chart', [], { template: 'plotly_dark', title: 'このエリアには該当項目のデータがありません' });
    return;
  }

  // 移動平均
  const smoothed = vals.map((_, i) => {
    if (win <= 1) return vals[i];
    let s = 0, cnt = 0;
    for (let j = Math.max(0, i - win + 1); j <= i; j++) {
      if (vals[j] !== null && vals[j] !== undefined) { s += vals[j]; cnt++; }
    }
    return cnt ? Math.round((s / cnt) * 10) / 10 : null;
  });

  const byYear = new Map();
  for (let i = 0; i < daily.d.length; i++) {
    const d = daily.d[i];
    const yr = d.slice(0, 4);
    const md = '2024-' + d.slice(5); // 閏年基準で1/1〜12/31に揃える
    if (!byYear.has(yr)) byYear.set(yr, { x: [], y: [] });
    byYear.get(yr).x.push(md);
    byYear.get(yr).y.push(smoothed[i]);
  }

  const years = Array.from(byYear.keys()).sort();
  const traces = years.map((yr, idx) => ({
    x: byYear.get(yr).x,
    y: byYear.get(yr).y,
    name: `${yr}年`,
    type: 'scatter',
    mode: 'lines',
    line: {
      width: idx === years.length - 1 ? 2.8 : 1.5,
      color: COMPARE_PALETTE[idx % COMPARE_PALETTE.length],
    },
    hovertemplate: `${yr}年: %{y:,.0f} MW`,
  }));

  Plotly.newPlot('yr-chart', traces, {
    template: 'plotly_dark',
    paper_bgcolor: '#151926',
    plot_bgcolor: '#0f1320',
    font: { color: '#e6ebf5' },
    title: `${STATE.meta.areas[area].name} 年別推移：${colLabel}（${win > 1 ? win + '日移動平均' : (col === '__dem_max__' ? '日次最大' : '日次平均')}）`,
    hovermode: 'x unified',
    margin: { t: 54, b: 46, l: 64, r: 20 },
    xaxis: { tickformat: '%m/%d', gridcolor: '#252c40' },
    yaxis: { title: 'MW', gridcolor: '#252c40' },
    legend: { orientation: 'h', y: -0.18 },
  }, { responsive: true });
}

function renderStatus() {
  const fs = STATE.meta.fetch_status || {};
  const ps = fs.power_stats || {};
  const js = fs.jepx_stats || {};
  $('status-summary').innerHTML = `
    <div class="kpi"><div class="k-label">最終自動更新</div><div class="k-val" style="font-size:16px">${fs.updated_at_jst || STATE.meta.built_at_jst}</div><div class="k-sub">毎日 06:05 JST に自動実行</div></div>
    <div class="kpi"><div class="k-label">各社CSV 新規/更新</div><div class="k-val" style="color:#39d98a">${ps.new ?? '—'} / ${ps.update ?? '—'}</div><div class="k-sub">スキップ: ${ps.skip ?? '—'}</div></div>
    <div class="kpi"><div class="k-label">🛡 消失保護発動</div><div class="k-val" style="color:#ffb347">${(ps.protected ?? 0) + (js.protected ?? 0)}</div><div class="k-sub">サイト欠落時に既存データ維持</div></div>
    <div class="kpi"><div class="k-label">未公開 / エラー</div><div class="k-val" style="color:#ff6b6b">${ps.nodata ?? 0} / ${(ps.error ?? 0) + (js.error ?? 0)}</div><div class="k-sub">公開遅延・一時障害を含む</div></div>
  `;

  const tbody = $('status-tbody');
  const eventsMap = fs.area_events || {};
  const rows = [];
  for (const [k, info] of Object.entries(STATE.meta.areas)) {
    if (k === 'national') continue;
    const evs = eventsMap[k] || [];
    const loadErrs = (fs.latest?.[k]?.load_errors || []).map(m =>
      `<span class="pill pill-err">読み込み失敗 ${m.split(':')[0]}</span>`).join(' ');
    const evHtml = evs.length ? evs.map(e => {
      const st = e.status || '';
      if (st === 'local_only') {
        return '<span class="pill pill-warn">ローカル更新対象（海外IP制限）</span>';
      }
      const cls = st.includes('protect') ? 'pill-warn' : (st.includes('error') || st.includes('http_') ? 'pill-err' : 'pill-ok');
      return `<span class="pill ${cls}">${e.month || ''}:${st}</span>`;
    }).join(' ') : '<span class="pill pill-ok">正常 / 変更なし</span>';

    rows.push(`
      <tr>
        <td><strong>${info.name}</strong></td>
        <td>${info.first} 〜 ${info.last}</td>
        <td><code>${info.last_ts}</code></td>
        <td>${info.rows.toLocaleString()}</td>
        <td>${loadErrs} ${evHtml}</td>
      </tr>
    `);
  }
  if (STATE.meta.jepx) {
    const j = STATE.meta.jepx;
    const jevs = (js.events || []).map(e => `<span class="pill pill-ok">FY${e.fy}:${e.status}</span>`).join(' ') || '<span class="pill pill-ok">正常 / 変更なし</span>';
    rows.push(`
      <tr>
        <td><strong>JEPXスポット価格</strong></td>
        <td>${j.first} 〜 ${j.last}</td>
        <td><code>${j.last_ts}</code></td>
        <td>${j.rows.toLocaleString()}</td>
        <td>${jevs}</td>
      </tr>
    `);
  }
  tbody.innerHTML = rows.join('');

  // 海外グリッド取得状況テーブル
  const ovTbody = $('status-overseas-tbody');
  const ovRegions = STATE.meta.overseas?.regions || {};
  const ovRows = [];
  for (const [k, info] of Object.entries(ovRegions)) {
    ovRows.push(`
      <tr>
        <td><strong>${info.name}</strong></td>
        <td>${info.group} / <code>${info.resolution}</code></td>
        <td>${info.first} 〜 ${info.last}</td>
        <td><code>${info.last_ts}</code></td>
        <td>${info.rows.toLocaleString()}</td>
      </tr>
    `);
  }
  if (!ovRows.length) {
    ovRows.push('<tr><td colspan="5" style="color:#9aa4bf">海外データ未取得</td></tr>');
  }
  ovTbody.innerHTML = ovRows.join('');
}

// ── 海外グリッド タブ処理 ──
async function loadOvDaily(rkey) {
  if (!STATE.ovDailyCache[rkey]) {
    STATE.ovDailyCache[rkey] = await fetchJson(`data/overseas/daily/${rkey}.json`);
  }
  return STATE.ovDailyCache[rkey];
}

async function loadOvMonthly(rkey) {
  if (!STATE.ovMonthlyCache[rkey]) {
    STATE.ovMonthlyCache[rkey] = await fetchJson(`data/overseas/monthly/${rkey}.json`);
  }
  return STATE.ovMonthlyCache[rkey];
}

async function loadOvFineRange(rkey, fromDate, toDate) {
  const info = STATE.meta.overseas.regions[rkey];
  const avail = new Set(info.months || []);
  const targets = monthsBetween(fromDate, toDate).filter(ym => avail.has(ym));
  const chunks = await Promise.all(targets.map(async ym => {
    const ck = `${rkey}/${ym}`;
    if (!STATE.ovFineCache[ck]) {
      STATE.ovFineCache[ck] = await fetchJson(`data/overseas/fine/${rkey}/${ym}.json`);
    }
    return STATE.ovFineCache[ck];
  }));

  const ts = [];
  const colsMap = {};
  const priceArr = [];
  let hasPrice = false;
  const allCols = new Set();
  for (const ch of chunks) Object.keys(ch.c || {}).forEach(c => allCols.add(c));
  allCols.forEach(c => colsMap[c] = []);

  for (const ch of chunks) {
    const n = ch.t.length;
    for (let i = 0; i < n; i++) {
      const fullTs = `${ch.ym}-${ch.t[i]}`;
      const dPart = fullTs.slice(0, 10);
      if (dPart < fromDate || dPart > toDate) continue;
      ts.push(fullTs);
      for (const c of allCols) {
        const arr = ch.c[c];
        colsMap[c].push(arr ? arr[i] : null);
      }
      if (ch.price) { priceArr.push(ch.price[i]); hasPrice = true; } else { priceArr.push(null); }
    }
  }
  return { x: ts, c: colsMap, price: hasPrice ? priceArr : null };
}

async function loadOvCbpfRange(cc, availMonths, fromDate, toDate, grain) {
  if (grain !== 'fine') {
    const dk = `${cc}/daily`;
    if (!STATE.ovCbpfCache[dk]) {
      STATE.ovCbpfCache[dk] = await fetchJson(`data/overseas/cbpf/${cc}/daily.json`);
    }
    return aggregateDaily(STATE.ovCbpfCache[dk], fromDate, toDate, grain);
  }
  const avail = new Set(availMonths || []);
  const targets = monthsBetween(fromDate, toDate).filter(ym => avail.has(ym));
  const chunks = await Promise.all(targets.map(async ym => {
    const ck = `${cc}/${ym}`;
    if (!STATE.ovCbpfCache[ck]) {
      STATE.ovCbpfCache[ck] = await fetchJson(`data/overseas/cbpf/${cc}/${ym}.json`);
    }
    return STATE.ovCbpfCache[ck];
  }));
  const ts = [];
  const colsMap = {};
  const allCols = new Set();
  for (const ch of chunks) Object.keys(ch.c || {}).forEach(c => allCols.add(c));
  allCols.forEach(c => colsMap[c] = []);
  for (const ch of chunks) {
    const n = ch.t.length;
    for (let i = 0; i < n; i++) {
      const fullTs = `${ch.ym}-${ch.t[i]}`;
      const dPart = fullTs.slice(0, 10);
      if (dPart < fromDate || dPart > toDate) continue;
      ts.push(fullTs);
      for (const c of allCols) {
        const arr = ch.c[c];
        colsMap[c].push(arr ? arr[i] : null);
      }
    }
  }
  return { x: ts, c: colsMap };
}

function renderCbpfChart(cbpfData, titleText) {
  const neighbors = Object.keys(cbpfData.c).filter(c => c !== 'sum').sort();
  const traces = neighbors.map((nb, idx) => ({
    x: cbpfData.x,
    y: cbpfData.c[nb],
    name: nb,
    type: 'bar',
    marker: { color: COMPARE_PALETTE[idx % COMPARE_PALETTE.length] },
    hovertemplate: `${nb}: %{y:+,.0f} MW`,
  }));
  if (cbpfData.c.sum) {
    traces.push({
      x: cbpfData.x,
      y: cbpfData.c.sum,
      name: '純潮流合計 (正=輸入 / 負=輸出)',
      type: 'scatter',
      mode: 'lines',
      line: { color: '#ffffff', width: 2.2 },
      hovertemplate: '合計: %{y:+,.0f} MW',
    });
  }
  Plotly.newPlot('ov-cbpf-chart', traces, {
    template: 'plotly_dark',
    paper_bgcolor: '#151926',
    plot_bgcolor: '#0f1320',
    font: { color: '#e6ebf5' },
    barmode: 'relative',
    bargap: 0,
    title: titleText,
    hovermode: 'x unified',
    margin: { t: 54, b: 46, l: 64, r: 20 },
    yaxis: { title: 'MW（正=輸入 / 負=輸出）', gridcolor: '#252c40', zerolinecolor: '#888', zerolinewidth: 1.5 },
    xaxis: { gridcolor: '#252c40' },
    legend: { orientation: 'h', y: -0.22 },
  }, { responsive: true });
}

function onOverseasRegionChange() {
  const rkey = $('ov-region').value;
  const info = STATE.meta.overseas?.regions?.[rkey];
  if (!info) return;
  const isCoarse = info.resolution === 'monthly' || info.resolution === 'yearly';
  const grainSel = $('ov-grain');
  if (isCoarse) {
    grainSel.value = 'M';
    grainSel.disabled = true;
    $('ov-from').value = info.first;
    $('ov-to').value = info.last;
  } else {
    grainSel.disabled = false;
    $('ov-to').value = info.last;
    const span = daysDiff(info.first, info.last);
    if (span <= 14) {
      $('ov-from').value = info.first;
      grainSel.value = 'fine';
    } else {
      $('ov-from').value = addDays(info.last, -7) < info.first ? info.first : addDays(info.last, -7);
      grainSel.value = 'fine';
    }
  }
  $('ov-price').disabled = !info.has_price;
  if (!info.has_price) $('ov-price').checked = false;
  renderOverseas();
}

// インドの緊急抑制(TRAS)を含む日次データ。ライセンスの記載がないため複製せず、閲覧時に元データを直接読む
const IRPR_CURTAIL_URL = 'https://raw.githubusercontent.com/insightLegion/india-renewable-power-research/HEAD/data/processed/curtailment_forecast/curtailment_timeseries.csv';

function parseCsv(text) {
  const rows = [];
  let row = [], cell = '', quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quoted) {
      if (ch !== '"') cell += ch;
      else if (text[i + 1] === '"') { cell += '"'; i++; }
      else quoted = false;
    } else if (ch === '"') quoted = true;
    else if (ch === ',') { row.push(cell); cell = ''; }
    else if (ch === '\n') { row.push(cell); rows.push(row); row = []; cell = ''; }
    else if (ch !== '\r') cell += ch;
  }
  if (cell || row.length) { row.push(cell); rows.push(row); }
  return rows;
}

// 返り値: Map(日付 → [通常太陽光, 通常風力, 緊急太陽光, 緊急風力])（単位 GWh）
function parseIrprCurtail(text) {
  const rows = parseCsv(text);
  const head = rows[0].map(h => h.replace('\ufeff', ''));
  const col = Object.fromEntries(['period_start', 'granularity', 'metric', 'value', 'unit'].map(k => [k, head.indexOf(k)]));
  if (Object.values(col).some(i => i < 0)) throw new Error('列が見つかりません');
  const out = new Map();
  for (const r of rows.slice(1)) {
    if (r[col.granularity] !== 'daily' || r[col.unit] !== 'MU' || !r[col.value]) continue;
    const m = r[col.metric], v = Number(r[col.value]);
    const base = m.includes('Section 8') ? 0 : (m.includes('Section 9') ? 2 : -1);
    const fuel = m.endsWith('solar') ? 0 : (m.endsWith('wind') ? 1 : -1);
    if (base < 0 || fuel < 0 || !Number.isFinite(v)) continue;
    const d = r[col.period_start].slice(0, 10);
    if (!out.has(d)) out.set(d, [null, null, null, null]);
    out.get(d)[base + fuel] = v;
  }
  for (const [d, v] of out) if (v[0] == null && v[1] == null) out.delete(d);
  if (!out.size) throw new Error('日次データが見つかりません');
  return out;
}

async function loadIrprCurtail() {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 15000);
  try {
    const r = await fetch(IRPR_CURTAIL_URL, { signal: ctl.signal });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return parseIrprCurtail(await r.text());
  } finally {
    clearTimeout(timer);
  }
}

// 日ごとに IRPR を優先し、ない日だけ保存済みの ELJ（通常抑制のみ）で補う
async function loadCurtail(cc) {
  STATE.ovCurtailCache = STATE.ovCurtailCache || {};
  if (STATE.ovCurtailCache[cc]) return STATE.ovCurtailCache[cc];
  const [saved, live] = await Promise.all([
    fetchJson(`data/overseas/curtail/${cc}.json`),
    loadIrprCurtail().catch(() => null),
  ]);
  const days = new Map(saved.d.map((d, i) => [d, { v: [saved.c['通常_太陽光'][i], saved.c['通常_風力'][i], null, null], elj: true }]));
  let emFirst = null, emLast = null;
  for (const [d, v] of live || []) {
    days.set(d, { v, elj: false });
    if (v[2] == null && v[3] == null) continue;
    if (!emFirst || d < emFirst) emFirst = d;
    if (!emLast || d > emLast) emLast = d;
  }
  const res = { days, live: !!live, emFirst, emLast, states: saved.states };
  if (live) STATE.ovCurtailCache[cc] = res;  // 読めなかったときは次の表示で再試行する
  return res;
}

// 再エネ出力抑制（日次GWh）。詳細・日次表示は日ごと、週次・月次表示は期間合計の棒グラフ
async function renderCurtail(rkey, info, fromDate, toDate, grain) {
  const card = $('ov-curtail-card');
  card.classList.add('hidden');
  if (!info.curtail) return;
  const cc = info.curtail.country;
  let cur, daily;
  try {
    [cur, daily] = await Promise.all([loadCurtail(cc), loadOvDaily(rkey)]);
  } catch (e) {
    return;
  }
  // 読み込み中に別の地域へ切り替えられていたら描かない
  if ($('ov-region').value !== rkey || $('ov-from').value !== fromDate || $('ov-to').value !== toDate) return;

  const vreGWh = new Map(daily.d.map((d, i) => {
    const s = daily.c['太陽光']?.[i], w = daily.c['風力']?.[i];
    return [d, s == null || w == null ? null : [s * 24 / 1000, w * 24 / 1000]];
  }));
  const bucketOf = d => {
    if (grain === 'M') return d.slice(0, 7) + '-01';
    if (grain !== 'W') return d;
    const dt = new Date(d + 'T00:00:00Z');
    dt.setUTCDate(dt.getUTCDate() - ((dt.getUTCDay() + 6) % 7));
    return dt.toISOString().slice(0, 10);
  };
  const buckets = new Map();
  const tot = { normal: 0, emergency: 0, days: 0, emDays: 0, rateCut: 0, rateGen: 0, elj: 0, parts: [0, 0, 0, 0] };
  cur.days.forEach(({ v, elj }, d) => {
    if (d < fromDate || d > toDate) return;
    const key = bucketOf(d);
    if (!buckets.has(key)) buckets.set(key, { days: 0, emDays: 0, v: [null, null, null, null], cut: [0, 0], gen: [0, 0], nCut: 0, nGen: 0 });
    const b = buckets.get(key);
    v.forEach((x, k) => { if (x != null) b.v[k] = (b.v[k] || 0) + x; });
    const normal = (v[0] || 0) + (v[1] || 0), hasEm = v[2] != null || v[3] != null;
    const em = (v[2] || 0) + (v[3] || 0);
    b.days++; tot.days++; tot.normal += normal;
    if (elj) tot.elj++;
    const g = vreGWh.get(d);
    if (g != null) { b.nCut += normal; b.nGen += g[0] + g[1]; }
    if (hasEm) {
      b.emDays++; tot.emDays++; tot.emergency += em;
      v.forEach((x, k) => { tot.parts[k] += x || 0; });
      if (g != null) {
        tot.rateCut += normal + em; tot.rateGen += g[0] + g[1];
        for (const f of [0, 1]) { b.cut[f] += (v[f] || 0) + (v[f + 2] || 0); b.gen[f] += g[f]; }
      }
    }
  });
  if (!tot.days) return;

  const keys = [...buckets.keys()].sort();
  const style = [
    ['通常抑制：太陽光', '#ff8c24'], ['通常抑制：風力', '#1fb574'],
    ['緊急抑制(TRAS)：太陽光', '#e0457b'], ['緊急抑制(TRAS)：風力', '#8f7bff'],
  ];
  const traces = style.map(([name, color], k) => ({
    x: keys, y: keys.map(x => buckets.get(x).v[k]), name, type: 'bar', marker: { color },
    customdata: keys.map(x => (k < 2 ? buckets.get(x).days : buckets.get(x).emDays)),
    hovertemplate: grain === 'W' || grain === 'M' ? '%{y:,.1f} GWh（%{customdata}日分）' : '%{y:,.1f} GWh',
  }));
  card.classList.remove('hidden');
  const unit = { W: '週合計', M: '月合計' }[grain] || '日量';
  await Plotly.newPlot('ov-curtail-chart', traces, {
    template: 'plotly_dark', paper_bgcolor: '#151926', plot_bgcolor: '#0f1320', font: { color: '#e6ebf5' },
    title: `${info.name} 再エネ出力抑制（${fromDate} 〜 ${toDate} / ${unit}）`,
    barmode: 'stack', hovermode: 'x unified', margin: { t: 48, b: 40, l: 64, r: 20 },
    yaxis: { title: 'GWh', rangemode: 'tozero', gridcolor: '#252c40' },
    xaxis: { gridcolor: '#252c40', type: 'date', range: [fromDate, addDays(toDate, 1)], hoverformat: grain === 'M' ? '%Y-%m' : '%Y-%m-%d' },
    legend: { orientation: 'h', y: -0.24, traceorder: 'normal' },
  }, { responsive: true });

  const gwh = v => v.toLocaleString(undefined, { maximumFractionDigits: 0 });
  const span = daysDiff(fromDate, toDate) + 1;
  const parts = [
    `期間 ${span}日のうち、通常抑制 ${tot.days}日分 計 ${gwh(tot.normal)} GWh、緊急抑制 ` +
      (tot.emDays ? `${tot.emDays}日分 計 ${gwh(tot.emergency)} GWh` : '<strong>データなし（0ではありません）</strong>'),
  ];
  if (tot.rateGen > 0) {
    parts.push(`抑制率 ${(tot.rateCut / (tot.rateCut + tot.rateGen) * 100).toFixed(1)}%（両方のデータがある日だけで計算。抑制量 ÷（太陽光・風力の発電量＋抑制量））`);
  }
  const emTotal = tot.parts.reduce((a, b) => a + b, 0);
  if (emTotal > 0) {
    const share = k => (tot.parts[k] / emTotal * 100).toFixed(0);
    parts.push(`抑制量の内訳（両方のデータがある日）: 緊急・太陽光 ${share(2)}% ／ 通常・太陽光 ${share(0)}% ／ 緊急・風力 ${share(3)}% ／ 通常・風力 ${share(1)}%`);
  }
  parts.push(cur.live
    ? `緊急抑制の収録は ${cur.emFirst} 〜 ${cur.emLast}。それ以外の日は通常抑制だけなので、実際の抑制より小さく見えます`
    : '<strong>緊急抑制の元データを読み込めませんでした。</strong>通常抑制だけの表示なので、実際の抑制より小さく見えます。時間をおいて「表示更新」を押してください');
  parts.push('日報の集計値で、政府が国会で示した値（2026年4〜6月の太陽光 8,133 GWh）よりかなり小さく、集計範囲が違う可能性があります');
  parts.push('出典: Grid-India 日報。<a href="https://github.com/insightLegion/india-renewable-power-research" target="_blank" rel="noopener" style="color:#00d4ff">india-renewable-power-research</a> を閲覧時に直接読み込んで優先し、ない日は <a href="https://github.com/honeybeesquad/every-last-joule-dashboard" target="_blank" rel="noopener" style="color:#00d4ff">Every Last Joule</a>（CC BY 4.0、州別値を合計）で補完' + (tot.elj ? `（この期間は${tot.elj}日）` : ''));
  $('ov-curtail-note').innerHTML = parts.map(t => `・${t}`).join('<br>');

  // 抑制率 = 抑制量 ÷（発電量＋抑制量）。緊急抑制のない日は過小になるため、合計の線は両方ある日だけで計算する
  const pct = (c, g) => (c + g > 0 ? Math.round(c / (c + g) * 1000) / 10 : null);
  // 欠けた日をまたいで線がつながらないよう、日次表示では空の日も軸に入れる
  let rateKeys = keys;
  if (grain !== 'W' && grain !== 'M') {
    rateKeys = [];
    for (let d = keys[0]; d <= keys[keys.length - 1]; d = addDays(d, 1)) rateKeys.push(d);
  }
  const rate = fn => rateKeys.map(k => (buckets.has(k) ? fn(buckets.get(k)) : null));
  const both = fn => rate(b => (b.emDays ? fn(b) : null));
  const line = (name, y, color, extra = {}) => ({
    x: rateKeys, y, name, type: 'scatter', mode: rateKeys.length <= 60 ? 'lines+markers' : 'lines',
    line: { color, width: 2, ...extra }, marker: { size: 5 }, hovertemplate: '%{y:.1f}%',
  });
  await Plotly.newPlot('ov-curtail-rate', [
    line('太陽光（通常＋緊急）', both(b => pct(b.cut[0], b.gen[0])), '#ff8c24'),
    line('風力（通常＋緊急）', both(b => pct(b.cut[1], b.gen[1])), '#1fb574'),
    line('太陽光＋風力（通常抑制だけ）', rate(b => pct(b.nCut, b.nGen)), '#9aa4bf', { dash: 'dot', width: 1.6 }),
  ], {
    template: 'plotly_dark', paper_bgcolor: '#151926', plot_bgcolor: '#0f1320', font: { color: '#e6ebf5' },
    title: `${info.name} 再エネ抑制率（抑制量 ÷ 本来の発電量）`,
    hovermode: 'x unified', margin: { t: 48, b: 40, l: 64, r: 20 },
    yaxis: { title: '%', rangemode: 'tozero', gridcolor: '#252c40' },
    xaxis: { gridcolor: '#252c40', type: 'date', range: [fromDate, addDays(toDate, 1)], hoverformat: grain === 'M' ? '%Y-%m' : '%Y-%m-%d' },
    legend: { orientation: 'h', y: -0.24 },
  }, { responsive: true });

  // 州別シェア（通常抑制のみ。緊急抑制は発電所単位の公表で、州ごとに分けられない）
  const st = cur.states;
  const stIdx = st ? st.d.map((d, i) => (d >= fromDate && d <= toDate ? i : -1)).filter(i => i >= 0) : [];
  const stSum = stIdx.length ? Object.entries(st.c).map(([name, a]) => [name, stIdx.reduce((s, i) => s + (a[i] || 0), 0)]).filter(e => e[1] > 0) : [];
  const stTotal = stSum.reduce((s, e) => s + e[1], 0);
  $('ov-curtail-state').classList.toggle('hidden', !stTotal);
  $('ov-curtail-state-note').classList.toggle('hidden', !stTotal);
  if (!stTotal) return;
  stSum.sort((a, b) => a[1] - b[1]);
  await Plotly.newPlot('ov-curtail-state', [{
    type: 'bar', orientation: 'h', y: stSum.map(e => e[0]), x: stSum.map(e => e[1] / stTotal * 100),
    customdata: stSum.map(e => e[1]), marker: { color: '#00b8d9' },
    text: stSum.map(e => `${(e[1] / stTotal * 100).toFixed(1)}%（${gwh(e[1])} GWh）`), textposition: 'auto', cliponaxis: false,
    hovertemplate: '%{y}: %{x:.1f}%（%{customdata:,.1f} GWh）<extra></extra>',
  }], {
    template: 'plotly_dark', paper_bgcolor: '#151926', plot_bgcolor: '#0f1320', font: { color: '#e6ebf5' },
    title: `${info.name} 州別シェア（通常抑制のみ / ${fromDate} 〜 ${toDate}）`,
    margin: { t: 48, b: 40, l: 10, r: 20 },
    yaxis: { automargin: true }, xaxis: { title: '%', range: [0, 100], gridcolor: '#252c40' },
  }, { responsive: true });
  $('ov-curtail-state-note').innerHTML = `・${stIdx.length}日分・計 ${gwh(stTotal)} GWh の内訳です。緊急抑制は発電所単位の公表で州別に分けられないため、含みません<br>・出典: Every Last Joule（CC BY 4.0）。上のグラフとは優先するデータが違うため、合計は一致しません`;
}

async function renderOverseas() {
  const ovRegions = STATE.meta.overseas?.regions || {};
  const rkey = $('ov-region').value;
  const info = ovRegions[rkey];
  if (!info) {
    showMsg('ov-msg', '表示できる海外データがありません。', true);
    return;
  }
  $('ov-info').textContent = `${info.name} ｜ 粒度: ${info.resolution} ｜ 時刻基準: ${info.tz_label} ｜ 収録: ${info.first} 〜 ${info.last} ｜ ${info.note}`;
  $('ov-eia-note').classList.toggle('hidden', !!STATE.meta.overseas?.eia_configured);
  const fst = STATE.meta.overseas?.fetch_status;
  const fres = fst?.results || {};
  const failed = [fres.energy_charts?.[rkey], fres.eia?.[rkey], rkey === 'caiso' ? fres.caiso : null, rkey === 'kr' ? fres.kpx : null, rkey === 'uk' ? fres.elexon : null, rkey === 'in' ? fres.india : null]
    .find(r => r?.status === 'error');
  $('ov-fetch-note').classList.toggle('hidden', !failed);
  if (failed) {
    $('ov-fetch-note').textContent = `⚠️ 直近の自動取得（${fst.updated_at_jst}）に失敗したため、保存済みの ${info.last} までを表示しています。理由: ${failed.detail || '取得元から取得できませんでした'}`;
  }

  const fromDate = $('ov-from').value;
  const toDate = $('ov-to').value;
  const isCoarse = info.resolution === 'monthly' || info.resolution === 'yearly';
  const grain = isCoarse ? 'M' : $('ov-grain').value;
  const isPct = $('ov-mode').value === 'pct';
  const showPrice = $('ov-price').checked && info.has_price;

  if (!fromDate || !toDate || fromDate > toDate) {
    showMsg('ov-msg', '開始日は終了日以前の日付を指定してください。', true);
    return;
  }

  // ── クロスボーダー専用地域（例: ウクライナ ライブ越境潮流）──
  if (info.is_cbpf_only) {
    $('ov-curtail-card').classList.add('hidden');
    $('ov-main-card').classList.add('hidden');
    $('ov-share-card').classList.add('hidden');
    $('ov-energy-table').classList.add('hidden');
    $('ov-cbpf-card').classList.remove('hidden');
    if (grain === 'fine' && daysDiff(fromDate, toDate) > 95) {
      showMsg('ov-msg', '詳細表示は最大95日までです。日次または90日以内を指定してください。', true);
      return;
    }
    try {
      showMsg('ov-msg', 'クロスボーダー潮流データを読み込み中...');
      const cbpf = await loadOvCbpfRange(info.cbpf_country, info.cbpf_months, fromDate, toDate, grain);
      showMsg('ov-msg', '');
      if (!cbpf.x.length) {
        showMsg('ov-msg', '指定期間のデータがありません。', true);
        return;
      }
      STATE.lastOvRows = { rkey, grain, data: cbpf, info, isCbpfOnly: true };
      const sums = (cbpf.c.sum || []).filter(v => v !== null && v !== undefined);
      const avgNet = sums.length ? sums.reduce((a, b) => a + b, 0) / sums.length : 0;
      const maxImp = sums.length ? Math.max(...sums) : 0;
      const maxExp = sums.length ? Math.min(...sums) : 0;
      const nbCnt = Object.keys(cbpf.c).filter(c => c !== 'sum').length;
      $('ov-kpis').innerHTML = `
        <div class="kpi"><div class="k-label">平均純潮流（正=輸入/負=輸出）</div><div class="k-val" style="color:${avgNet >= 0 ? '#39d98a' : '#ffb347'}">${avgNet >= 0 ? '+' : ''}${Math.round(avgNet).toLocaleString()} MW</div><div class="k-sub">データ点数: ${cbpf.x.length.toLocaleString()}</div></div>
        <div class="kpi"><div class="k-label">最大純輸入ピーク</div><div class="k-val" style="color:#00d4ff">+${Math.round(Math.max(0, maxImp)).toLocaleString()} MW</div><div class="k-sub">隣接国からの受電最大</div></div>
        <div class="kpi"><div class="k-label">最大純輸出ピーク</div><div class="k-val" style="color:#ff8c24">${Math.round(Math.min(0, maxExp)).toLocaleString()} MW</div><div class="k-sub">隣接国への送電最大</div></div>
        <div class="kpi"><div class="k-label">連系相手国数</div><div class="k-val">${nbCnt} か国</div><div class="k-sub">${Object.keys(cbpf.c).filter(c => c !== 'sum').join(' / ')}</div></div>
      `;
      const gDisp = grain === 'fine' ? info.resolution : grain;
      renderCbpfChart(cbpf, `🔀 ${info.name}（${fromDate} 〜 ${toDate} / ${gDisp}）`);
    } catch (e) {
      showMsg('ov-msg', `潮流データ読み込みエラー: ${e.message}`, true);
    }
    return;
  }

  $('ov-main-card').classList.remove('hidden');
  $('ov-share-card').classList.remove('hidden');

  let data;
  try {
    if (isCoarse) {
      showMsg('ov-msg', '');
      const mon = await loadOvMonthly(rkey);
      const idx = [];
      for (let i = 0; i < mon.d.length; i++) {
        if (mon.d[i] >= fromDate && mon.d[i] <= toDate) idx.push(i);
      }
      const c = {};
      for (const col of Object.keys(mon.c)) c[col] = idx.map(i => mon.c[col][i]);
      data = { x: idx.map(i => mon.d[i]), c, price: mon.price ? idx.map(i => mon.price[i]) : null };
    } else if (grain === 'fine') {
      const span = daysDiff(fromDate, toDate);
      if (span > 95) {
        showMsg('ov-msg', `詳細表示は最大95日までです（現在 ${span} 日間）。日次または90日以内を指定してください。`, true);
        return;
      }
      showMsg('ov-msg', '海外詳細データを読み込み中...');
      data = await loadOvFineRange(rkey, fromDate, toDate);
      showMsg('ov-msg', '');
    } else {
      showMsg('ov-msg', '');
      const daily = await loadOvDaily(rkey);
      const agg = aggregateDaily(daily, fromDate, toDate, grain);
      // 価格の日次/週次/月次集計
      let priceOut = null;
      if (daily.price) {
        const idx = [];
        for (let i = 0; i < daily.d.length; i++) {
          if (daily.d[i] >= fromDate && daily.d[i] <= toDate) idx.push(i);
        }
        if (grain === 'D') {
          priceOut = idx.map(i => daily.price[i]);
        } else {
          const buckets = new Map();
          const keyFn = dStr => {
            if (grain === 'M') return dStr.slice(0, 7) + '-01';
            const dt = new Date(dStr + 'T00:00:00Z');
            dt.setUTCDate(dt.getUTCDate() - ((dt.getUTCDay() + 6) % 7));
            return dt.toISOString().slice(0, 10);
          };
          for (const i of idx) {
            const bk = keyFn(daily.d[i]);
            if (!buckets.has(bk)) buckets.set(bk, []);
            buckets.get(bk).push(daily.price[i]);
          }
          priceOut = agg.x.map(k => {
            const arr = (buckets.get(k) || []).filter(v => v !== null && v !== undefined);
            return arr.length ? Math.round((arr.reduce((a, b) => a + b, 0) / arr.length) * 100) / 100 : null;
          });
        }
      }
      data = { ...agg, price: priceOut };
    }
  } catch (e) {
    showMsg('ov-msg', `データ読み込みエラー: ${e.message}`, true);
    return;
  }

  if (!data.x.length) {
    showMsg('ov-msg', '指定期間のデータがありません。', true);
    return;
  }
  STATE.lastOvRows = { rkey, grain, data, info };

  const availableCols = STATE.meta.cols_order.filter(c =>
    data.c[c] && data.c[c].some(v => v !== null && v !== undefined)
  );
  const negSet = new Set(['連系線移出', ...STATE.meta.neg_real_cols, ...STATE.meta.neg_ctrl_cols]);
  const stackCols = orderForStacking(isPct ? availableCols.filter(c => !negSet.has(c)) : availableCols, $('ov-order').value);
  const traces = stackTraces(data, stackCols, negSet, isPct);

  // ホバー時に積み上げ発電合計（MW）も表示する透明トレース
  const ovPosGenCols = GEN_POSITIVE_COLS.filter(c => data.c[c]);
  if (!isPct && ovPosGenCols.length) {
    const ovGenSum = data.x.map((_, i) => {
      let s = 0, any = false;
      for (const c of ovPosGenCols) {
        const v = data.c[c][i];
        if (v !== null && v !== undefined && Number.isFinite(v)) { s += Math.max(0, v); any = true; }
      }
      return any ? Math.round(s) : null;
    });
    traces.push({
      x: data.x,
      y: ovGenSum,
      name: '総発電計',
      type: 'scatter',
      mode: 'lines',
      showlegend: false,
      line: { color: 'rgba(255,255,255,0)', width: 0 },
      hovertemplate: '<b>%{y:,.0f} MW</b>',
    });
  }

  // 需要・最大需要はMWの線なので、割合表示では描かない
  const smoothed = isPct ? [] : pushDemandTraces(traces, data, { isFine: grain === 'fine', grain, maxName: '最大需要(ピーク)' });

  const usePrice = showPrice && data.price && data.price.some(v => v !== null);
  const pUnit = info.price_unit || 'EUR/MWh';
  if (usePrice) {
    traces.push({
      x: data.x, y: data.price, name: `スポット価格 (outline)`,
      type: 'scatter', mode: 'lines', yaxis: 'y2', showlegend: false, hoverinfo: 'skip',
      line: { color: 'rgba(11, 13, 20, 0.85)', width: 5.5 },
    });
    traces.push({
      x: data.x, y: data.price, name: `スポット価格 (${pUnit})`,
      type: 'scatter', mode: 'lines', yaxis: 'y2',
      line: { color: '#00f5ff', width: 2.6 },
      hovertemplate: `%{y:.2f} ${pUnit}`,
    });
  }

  const grainDisp = grain === 'fine' ? info.resolution : grain;
  const layout = {
    template: 'plotly_dark',
    paper_bgcolor: '#151926',
    plot_bgcolor: '#0f1320',
    font: { color: '#e6ebf5' },
    title: `${info.name} 電源構成${isPct ? '比' : ''}（${fromDate} 〜 ${toDate} / ${grainDisp}）`,
    hovermode: 'x unified',
    margin: { t: 54, b: 46, l: 64, r: usePrice ? 68 : 20 },
    yaxis: stackYAxis(isPct),
    xaxis: { gridcolor: '#252c40' },
    legend: { orientation: 'h', y: -0.18 },
  };
  if (usePrice) {
    layout.yaxis2 = {
      title: pUnit, overlaying: 'y', side: 'right', showgrid: false,
      color: '#00f5ff', tickfont: { color: '#00f5ff' },
    };
  }
  layout.legend.traceorder = 'reversed';
  layout.xaxis.hoverformat = info.resolution === 'yearly' ? '%Y' : ({ fine: '%Y-%m-%d %H:%M', M: '%Y-%m' }[grain] || '%Y-%m-%d');
  await Plotly.newPlot('ov-chart', traces, layout, { responsive: true });
  attachSmoothToggle($('ov-chart'), smoothed);

  // KPI & 再エネ/VRE(太陽・風力)/原発比率推移・発電電力量(GWh)
  const n = data.x.length;
  const reCols = ['太陽光','風力','水力','バイオマス','地熱'].filter(c => data.c[c]);
  const genCols = GEN_POSITIVE_COLS.filter(c => data.c[c]);
  const reShare = [], vreShare = [], solShare = [], wndShare = [], nucShare = [];
  let sumP = 0, cntP = 0;
  let peakDem = null, peakTs = '';

  for (let i = 0; i < n; i++) {
    const dem = data.c['需要']?.[i];
    let re = 0, gen = 0;
    for (const c of reCols) { const v = data.c[c][i]; if (v > 0) re += v; }
    for (const c of genCols) { const v = data.c[c][i]; if (v > 0) gen += v; }
    const sol = Math.max(0, data.c['太陽光']?.[i] || 0);
    const wnd = Math.max(0, data.c['風力']?.[i] || 0);
    const vre = sol + wnd;
    const nuc = Math.max(0, data.c['原子力']?.[i] || 0);
    const denom = (dem > 0) ? dem : (gen > 0 ? gen : 0);
    if (denom > 0) {
      reShare.push(Math.round((re / denom) * 1000) / 10);
      vreShare.push(Math.round((vre / denom) * 1000) / 10);
      solShare.push(Math.round((sol / denom) * 1000) / 10);
      wndShare.push(Math.round((wnd / denom) * 1000) / 10);
      nucShare.push(Math.round((nuc / denom) * 1000) / 10);
    } else {
      reShare.push(null); vreShare.push(null); solShare.push(null); wndShare.push(null); nucShare.push(null);
    }
    const pv = (grain !== 'fine' && data.dem_max) ? data.dem_max[i] : dem;
    const pts = (grain !== 'fine' && data.dem_max_ts) ? data.dem_max_ts[i] : data.x[i];
    if (pv !== null && pv !== undefined && (peakDem === null || pv > peakDem)) {
      peakDem = pv; peakTs = pts;
    }
    if (data.price && data.price[i] !== null && data.price[i] !== undefined) {
      sumP += data.price[i]; cntP++;
    }
  }

  const energy = computeEnergySummary(data, grain, info.resolution);
  const ratioDenom = energy.demGWh > 0 ? energy.demGWh : energy.genGWh;
  const denomLabel = energy.demGWh > 0 ? '対需要' : '対総発電';
  const avgDem = energy.demHours > 0 ? (energy.demGWh * 1000 / energy.demHours) : 0;
  const kpiRe = ratioDenom > 0 ? (energy.reGWh / ratioDenom * 100) : 0;
  const kpiVre = ratioDenom > 0 ? (energy.vreGWh / ratioDenom * 100) : 0;
  const kpiNuc = ratioDenom > 0 ? (energy.nucGWh / ratioDenom * 100) : 0;
  const avgP = cntP ? (sumP / cntP) : null;

  $('ov-kpis').innerHTML = `
    <div class="kpi"><div class="k-label">平均需要</div><div class="k-val">${Math.round(avgDem).toLocaleString()} MW</div><div class="k-sub">データ点数: ${n.toLocaleString()}</div></div>
    <div class="kpi"><div class="k-label">${info.resolution === 'yearly' ? '最大需要（年次平均）' : (info.resolution === 'monthly' ? '最大需要（月次平均）' : '最大需要（ピーク）')}</div><div class="k-val" style="color:#ffffff">${peakDem !== null ? Math.round(peakDem).toLocaleString() + ' MW' : '—'}</div><div class="k-sub">${peakTs ? 'ピーク: ' + peakTs : ''}</div></div>
    <div class="kpi"><div class="k-label">期間総需要</div><div class="k-val">${energy.demGWh > 0 ? fmtEnergyCard(energy.demGWh) : '—'}</div><div class="k-sub">${fromDate} 〜 ${toDate}</div></div>
    <div class="kpi"><div class="k-label">総発電電力量</div><div class="k-val" style="color:#e2e8f0">${fmtEnergyCard(energy.genGWh)}</div><div class="k-sub">${energy.demGWh > 0 ? '対需要 ' + fmtPct(energy.genGWh, energy.demGWh) : '期間合計'}</div></div>
    <div class="kpi"><div class="k-label">再エネ（${denomLabel}比率 / 発電量）</div><div class="k-val" style="color:#7cb342">${kpiRe.toFixed(1)}%</div><div class="k-sub">${fmtEnergyCard(energy.reGWh)} ｜ 対総発電 ${fmtPct(energy.reGWh, energy.genGWh)}</div></div>
    <div class="kpi"><div class="k-label">太陽＋風力 VRE（${denomLabel} / 発電量）</div><div class="k-val" style="color:#38bdf8">${kpiVre.toFixed(1)}%</div><div class="k-sub">${fmtEnergyCard(energy.vreGWh)} ｜ 再エネ内 ${fmtPct(energy.vreGWh, energy.reGWh)}</div></div>
    <div class="kpi"><div class="k-label">☀ 太陽光（発電量 / 比率）</div><div class="k-val" style="color:#ff8c24">${fmtEnergyCard(energy.solGWh)}</div><div class="k-sub">${denomLabel} ${fmtPct(energy.solGWh, ratioDenom)} ｜ 再エネ内 ${fmtPct(energy.solGWh, energy.reGWh)}</div></div>
    <div class="kpi"><div class="k-label">🌀 風力（発電量 / 比率）</div><div class="k-val" style="color:#1fb574">${fmtEnergyCard(energy.wndGWh)}</div><div class="k-sub">${denomLabel} ${fmtPct(energy.wndGWh, ratioDenom)} ｜ 再エネ内 ${fmtPct(energy.wndGWh, energy.reGWh)}</div></div>
    <div class="kpi"><div class="k-label">原子力（${denomLabel}比率 / 発電量）</div><div class="k-val" style="color:#ffd43b">${kpiNuc.toFixed(1)}%</div><div class="k-sub">${fmtEnergyCard(energy.nucGWh)} ｜ 対総発電 ${fmtPct(energy.nucGWh, energy.genGWh)}</div></div>
    <div class="kpi"><div class="k-label">スポット平均価格</div><div class="k-val" style="color:#00f5ff">${avgP !== null ? avgP.toFixed(1) + ' ' + pUnit : '—'}</div><div class="k-sub">${info.has_price ? pUnit : '価格データ対象外'}</div></div>
  `;

  const maxShareVal = Math.max(
    100,
    ...reShare.filter(v => v !== null),
    ...vreShare.filter(v => v !== null),
    ...nucShare.filter(v => v !== null),
  );
  const shareShapes = maxShareVal > 100 ? [{
    type: 'line', xref: 'paper', x0: 0, x1: 1, y0: 100, y1: 100,
    line: { color: 'rgba(255,255,255,0.35)', width: 1, dash: 'dot' },
  }] : [];
  Plotly.newPlot('ov-share-chart', [
    { x: data.x, y: reShare, name: '再エネ比率(%)', type: 'scatter', mode: 'lines', line: { color: '#7cb342', width: 2 } },
    { x: data.x, y: vreShare, name: '太陽+風力(VRE)比率(%)', type: 'scatter', mode: 'lines', line: { color: '#38bdf8', width: 1.8 } },
    { x: data.x, y: solShare, name: '太陽光比率(%)', type: 'scatter', mode: 'lines', visible: 'legendonly', line: { color: '#ff8c24', width: 1.5, dash: 'dot' } },
    { x: data.x, y: wndShare, name: '風力比率(%)', type: 'scatter', mode: 'lines', visible: 'legendonly', line: { color: '#1fb574', width: 1.5, dash: 'dot' } },
    { x: data.x, y: nucShare, name: '原発比率(%)', type: 'scatter', mode: 'lines', line: { color: '#ffd43b', width: 1.8 } },
  ], {
    template: 'plotly_dark',
    paper_bgcolor: '#151926',
    plot_bgcolor: '#0f1320',
    font: { color: '#e6ebf5' },
    title: `${info.name} 再エネ・VRE(太陽/風力)・原発比率の推移`,
    hovermode: 'x unified',
    margin: { t: 48, b: 40, l: 64, r: 20 },
    yaxis: { title: '%', rangemode: 'tozero', range: [0, Math.ceil(maxShareVal / 10) * 10], gridcolor: '#252c40' },
    xaxis: { gridcolor: '#252c40' },
    shapes: shareShapes,
    legend: { orientation: 'h', y: -0.24 },
  }, { responsive: true });

  renderEnergyTable('ov-energy-table', energy, {
    title: `${info.name} 電源別 発電電力量・構成比サマリー（${fromDate} 〜 ${toDate}）`,
    isNational: false,
  });

  // 外部サイトの応答を待つ間も、ほかのグラフの表示は止めない
  renderCurtail(rkey, info, fromDate, toDate, grain);

  // DE/FR/ESなど隣接国別クロスボーダー物理潮流(/cbpf)がある地域は3枚目のグラフを自動表示
  if (info.cbpf_country) {
    $('ov-cbpf-card').classList.remove('hidden');
    try {
      const cbpf = await loadOvCbpfRange(info.cbpf_country, info.cbpf_months, fromDate, toDate, grain);
      if (cbpf.x.length) {
        renderCbpfChart(cbpf, `🔀 ${info.name} 隣接国別 クロスボーダー物理潮流（${fromDate} 〜 ${toDate} / ${grainDisp}）`);
      } else {
        $('ov-cbpf-card').classList.add('hidden');
      }
    } catch (e) {
      $('ov-cbpf-card').classList.add('hidden');
    }
  } else {
    $('ov-cbpf-card').classList.add('hidden');
  }
}

function downloadOverseasCsv() {
  if (!STATE.lastOvRows) return;
  const { rkey, grain, data, info, isCbpfOnly } = STATE.lastOvRows;
  const cols = isCbpfOnly ? Object.keys(data.c) : STATE.meta.cols_order.filter(c => data.c[c]);
  const hdr = ['DATETIME', ...cols];
  if (data.dem_max) hdr.push('最大需要(ピークMW)');
  if (data.price) hdr.push(`スポット価格(${info.price_unit || 'EUR/MWh'})`);
  const lines = [hdr.join(',')];
  for (let i = 0; i < data.x.length; i++) {
    const row = [data.x[i]];
    for (const c of cols) row.push(data.c[c][i] ?? '');
    if (data.dem_max) row.push(data.dem_max[i] ?? '');
    if (data.price) row.push(data.price[i] ?? '');
    lines.push(row.join(','));
  }
  const blob = new Blob(['\uFEFF' + lines.join('\n')], { type: 'text/csv;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `overseas_${rkey}_${grain}_${$('ov-from').value}_${$('ov-to').value}.csv`;
  a.click();
  URL.revokeObjectURL(a.href);
}

// ══════════════════════════════════════════════════════════
// TAB 5: 公式統計・設備容量（総合エネルギー統計・補足調査・Ember日本・電力調査統計ローカル）
// ══════════════════════════════════════════════════════════
async function loadJpStats() {
  if (!STATE.jpStatsData) {
    STATE.jpStatsData = await fetchJson('data/jp_stats/all.json');
  }
  return STATE.jpStatsData;
}

function sliceBySpan(ds, spanVal) {
  if (!ds || !ds.x) return null;
  if (!spanVal || spanVal === 'all') return ds;
  const minY = Number(spanVal);
  const idx = [];
  for (let i = 0; i < ds.x.length; i++) {
    const y = parseInt(String(ds.x[i]).slice(0, 4), 10);
    if (Number.isFinite(y) && y >= minY) idx.push(i);
  }
  const c = {};
  for (const k of Object.keys(ds.c)) c[k] = idx.map(i => ds.c[k][i]);
  return { index_col: ds.index_col, x: idx.map(i => ds.x[i]), c };
}

function renderJpTable(title, headers, rows, noteHtml) {
  const card = $('js-table-card');
  card.classList.remove('hidden');
  const ths = headers.map((h, i) => `<th class="${i === 0 ? '' : 'num'}">${h}</th>`).join('');
  const trs = rows.map(r => '<tr>' + r.map((v, i) => `<td class="${i === 0 ? '' : 'num'}">${v}</td>`).join('') + '</tr>').join('');
  card.innerHTML = `
    <details open class="energy-summary">
      <summary>
        <span>📋 ${title}</span>
        <span class="sum-hint">最新順（クリックで開閉）</span>
      </summary>
      <div style="overflow-x:auto;max-height:440px;overflow-y:auto">
        <table class="energy-table">
          <thead><tr>${ths}</tr></thead>
          <tbody>${trs}</tbody>
        </table>
      </div>
      ${noteHtml ? `<div class="energy-note">${noteHtml}</div>` : ''}
    </details>
  `;
}

async function renderJpStats() {
  const view = $('js-view').value;
  const span = $('js-span').value;
  $('js-chart-3-card').classList.add('hidden');
  $('js-table-card').classList.add('hidden');

  if (!STATE.meta.jp_stats?.available) {
    $('js-info').textContent = '公式統計データがまだ生成されていません。update_jp_stats.py を実行してください。';
    return;
  }

  let all;
  try {
    all = await loadJpStats();
  } catch (e) {
    $('js-info').textContent = '公式統計データ読み込みエラー: ' + e.message;
    return;
  }

  const baseLayout = (title, yTitle, barmode) => ({
    template: 'plotly_dark',
    paper_bgcolor: '#151926',
    plot_bgcolor: '#0f1320',
    font: { color: '#e6ebf5' },
    title,
    hovermode: 'x unified',
    barmode: barmode || 'stack',
    margin: { t: 52, b: 44, l: 68, r: 24 },
    yaxis: { title: yTitle, gridcolor: '#252c40' },
    xaxis: { gridcolor: '#252c40', type: 'category' },
    legend: { orientation: 'h', y: -0.22 },
  });

  const fmt1 = v => (v === null || v === undefined || !Number.isFinite(v)) ? '—' : v.toLocaleString(undefined, { maximumFractionDigits: 1, minimumFractionDigits: 1 });
  const fmt2 = v => (v === null || v === undefined || !Number.isFinite(v)) ? '—' : v.toLocaleString(undefined, { maximumFractionDigits: 2, minimumFractionDigits: 2 });
  const totalLine = (x, y, unit, name = '合計', dec = 1) => ({
    x,
    y,
    name,
    type: 'scatter',
    mode: 'lines',
    line: { color: '#ffffff', width: 1.8 },
    hovertemplate: `<b>%{y:,.${dec}f} ${unit}</b>`,
  });
  const lastVal = (ds, col) => {
    if (!ds || !ds.c[col]) return null;
    for (let i = ds.x.length - 1; i >= 0; i--) {
      if (ds.c[col][i] !== null && ds.c[col][i] !== undefined) return ds.c[col][i];
    }
    return null;
  };

  // ── 0. 電力調査統計：電気事業者＋自家用 合計（2004〜2025年度・制度変更段差を解消）──
  if (view === 'ep002_total') {
    const capDs = all.ep002_cap;
    const genDs = all.ep002_gen;
    const jikDs = all.ep002_jika;
    if (!capDs || !genDs || !jikDs) {
      $('js-info').textContent = '電気事業者（1-1/2-1）および自家用（5-1/5-2/jikahatsu）データが必要です。';
      return;
    }
    // 年度別に 3月末設備容量(GW) と 年度計発電電力量(TWh) を突合合算
    const capByYm = new Map();
    for (let i = 0; i < capDs.x.length; i++) capByYm.set(capDs.x[i], i);
    const jikByFy = new Map();
    for (let i = 0; i < jikDs.x.length; i++) jikByFy.set(Number(jikDs.x[i]), i);
    const genByFy = new Map();
    for (let i = 0; i < genDs.x.length; i++) {
      const [yy, mm] = genDs.x[i].split('-').map(Number);
      const fy = mm >= 4 ? yy : yy - 1;
      if (!genByFy.has(fy)) genByFy.set(fy, { cnt: 0, tot: 0, th: 0, nuc: 0, hyd: 0, sol: 0, wnd: 0, geo: 0, oth: 0 });
      const b = genByFy.get(fy);
      b.cnt++;
      b.tot += genDs.c['合計_GWh']?.[i] || 0;
      b.th += genDs.c['火力_計_GWh']?.[i] || 0;
      b.nuc += genDs.c['原子力_GWh']?.[i] || 0;
      b.hyd += genDs.c['水力_計_GWh']?.[i] || 0;
      b.sol += genDs.c['太陽光_GWh']?.[i] || 0;
      b.wnd += genDs.c['風力_GWh']?.[i] || 0;
      b.geo += genDs.c['地熱_GWh']?.[i] || 0;
      b.oth += (genDs.c['その他_GWh']?.[i] || 0) + (genDs.c['蓄電池_GWh']?.[i] || 0);
    }

    const minY = span === 'all' ? 0 : Number(span);
    const fys = Array.from(jikByFy.keys()).filter(y => y >= minY).sort((a, b) => a - b);
    if (!fys.length) { $('js-info').textContent = '指定期間のデータがありません。'; return; }

    const rowsObj = fys.map(fy => {
      const ci = capByYm.get(`${fy + 1}-03`);
      const ji = jikByFy.get(fy);
      const gb = genByFy.get(fy);
      const cv = col => (ci !== undefined ? (capDs.c[col]?.[ci] || 0) : 0);
      const jv = col => (ji !== undefined ? (jikDs.c[col]?.[ji] ?? null) : null);
      const jv0 = col => jv(col) || 0;

      const capUtil = cv('合計_GW'), capJika = jv0('cap_合計_GW');
      const capTh = cv('火力_計_GW') + jv0('cap_火力_GW');
      const capNuc = cv('原子力_GW');
      const capHyd = cv('水力_計_GW') + jv0('cap_水力_GW');
      const capSolU = cv('太陽光_GW'), capSolJ = jv0('cap_太陽光_GW');
      const capWndU = cv('風力_GW'), capWndJ = jv0('cap_風力_GW');
      const capGeo = cv('地熱_GW') + jv0('cap_地熱_GW');
      const capBat = cv('蓄電池_GW') + jv0('cap_蓄電池_GW');
      const capTot = capUtil + capJika;

      const hasJikaGen = jv('gen_合計_GWh') !== null;
      const genUtil = gb ? gb.tot : 0;
      const genJika = hasJikaGen ? jv('gen_合計_GWh') : null;
      const genTot = hasJikaGen ? (genUtil + genJika) : null;
      const genTh = hasJikaGen ? ((gb ? gb.th : 0) + jv0('gen_火力_GWh')) : null;
      const genNuc = hasJikaGen ? (gb ? gb.nuc : 0) : null;
      const genHyd = hasJikaGen ? ((gb ? gb.hyd : 0) + jv0('gen_水力_GWh')) : null;
      const genSol = hasJikaGen ? ((gb ? gb.sol : 0) + jv0('gen_太陽光_GWh')) : null;
      const genWnd = hasJikaGen ? ((gb ? gb.wnd : 0) + jv0('gen_風力_GWh')) : null;
      const genGeo = hasJikaGen ? ((gb ? gb.geo : 0) + jv0('gen_地熱_GWh')) : null;

      return {
        fy, capTot, capUtil, capJika, capTh, capNuc, capHyd,
        capSol: capSolU + capSolJ, capSolU, capSolJ,
        capWnd: capWndU + capWndJ, capWndU, capWndJ,
        capGeo, capBat,
        genTot, genUtil, genJika, genTh, genNuc, genHyd, genSol, genWnd, genGeo,
      };
    });

    // CSV出力用にまとめる
    const csvDs = { index_col: 'FY', x: rowsObj.map(r => String(r.fy)), c: {
      '合計設備容量_GW': rowsObj.map(r => Math.round(r.capTot * 100) / 100),
      '電気事業者容量_GW': rowsObj.map(r => Math.round(r.capUtil * 100) / 100),
      '自家用容量_GW': rowsObj.map(r => Math.round(r.capJika * 100) / 100),
      '火力容量_GW': rowsObj.map(r => Math.round(r.capTh * 100) / 100),
      '原子力容量_GW': rowsObj.map(r => Math.round(r.capNuc * 100) / 100),
      '水力容量_GW': rowsObj.map(r => Math.round(r.capHyd * 100) / 100),
      '太陽光容量_GW': rowsObj.map(r => Math.round(r.capSol * 100) / 100),
      '風力容量_GW': rowsObj.map(r => Math.round(r.capWnd * 100) / 100),
      '地熱容量_GW': rowsObj.map(r => Math.round(r.capGeo * 100) / 100),
      '蓄電池容量_GW': rowsObj.map(r => Math.round(r.capBat * 1000) / 1000),
      '合計発電量_GWh': rowsObj.map(r => r.genTot !== null ? Math.round(r.genTot * 10) / 10 : null),
      '電気事業者発電量_GWh': rowsObj.map(r => Math.round(r.genUtil * 10) / 10),
      '自家用発電量_GWh': rowsObj.map(r => r.genJika !== null ? Math.round(r.genJika * 10) / 10 : null),
    }};
    STATE.lastJpCsv = { name: `ep002_combined_${span}.csv`, ds: csvDs };

    const L = rowsObj[rowsObj.length - 1];
    $('js-info').innerHTML = `📌 <strong>電力調査統計 電気事業者（1-1/2-1）＋ 自家用発電所（5-1/5-2/jikahatsu）合算（${fys[0]}〜${L.fy}年度）</strong> — 2010年（卸みなし期限）や2016年（電力自由化）の事業者区分移管による<strong>段差を解消</strong>し、1,000kW以上の全発電所を一貫した基準で連続表示しています。`;

    $('js-kpis').innerHTML = `
      <div class="kpi"><div class="k-label">合算 設備容量計（${L.fy}年度末）</div><div class="k-val">${L.capTot.toFixed(1)} GW</div><div class="k-sub">電気事業者 ${L.capUtil.toFixed(1)} ＋ 自家用 ${L.capJika.toFixed(1)} GW</div></div>
      <div class="kpi"><div class="k-label">合算 発電電力量計（${L.fy}年度）</div><div class="k-val">${L.genTot !== null ? (L.genTot/1000).toFixed(1) + ' TWh' : '—'}</div><div class="k-sub">電気事業者 ${(L.genUtil/1000).toFixed(1)} ＋ 自家用 ${L.genJika !== null ? (L.genJika/1000).toFixed(1) : '—'} TWh</div></div>
      <div class="kpi"><div class="k-label">☀ 太陽光（1,000kW以上合算）</div><div class="k-val" style="color:#ff8c24">${L.capSol.toFixed(2)} GW</div><div class="k-sub">事業者 ${L.capSolU.toFixed(2)} ＋ 自家用 ${L.capSolJ.toFixed(2)} GW ｜ 発電 ${L.genSol !== null ? (L.genSol/1000).toFixed(1)+' TWh' : '—'}</div></div>
      <div class="kpi"><div class="k-label">🌀 風力（1,000kW以上合算）</div><div class="k-val" style="color:#1fb574">${L.capWnd.toFixed(2)} GW</div><div class="k-sub">事業者 ${L.capWndU.toFixed(2)} ＋ 自家用 ${L.capWndJ.toFixed(2)} GW ｜ 発電 ${L.genWnd !== null ? (L.genWnd/1000).toFixed(1)+' TWh' : '—'}</div></div>
      <div class="kpi"><div class="k-label">🔥 火力 合算</div><div class="k-val" style="color:#ff4f4f">${L.capTh.toFixed(1)} GW</div><div class="k-sub">発電 ${L.genTh !== null ? (L.genTh/1000).toFixed(1)+' TWh' : '—'}</div></div>
      <div class="kpi"><div class="k-label">☢ 原子力 / 💧 水力</div><div class="k-val" style="color:#ffd43b">${L.capNuc.toFixed(1)} / ${L.capHyd.toFixed(1)} GW</div><div class="k-sub">発電 原子力 ${L.genNuc !== null ? (L.genNuc/1000).toFixed(1) : '—'} ｜ 水力 ${L.genHyd !== null ? (L.genHyd/1000).toFixed(1) : '—'} TWh</div></div>
      <div class="kpi"><div class="k-label">🔋 蓄電池 合算（${L.fy}年度末）</div><div class="k-val" style="color:#00f5ff">${(L.capBat * 1000).toFixed(0)} MW</div><div class="k-sub">${L.capBat.toFixed(3)} GW</div></div>
    `;

    const xLab = rowsObj.map(r => r.fy + '年度');
    const r2 = v => v === null ? null : Math.round(v * 100) / 100;
    const rT = v => v === null ? null : Math.round(v / 100) / 10;

    Plotly.newPlot('js-chart-1', [
      { x: xLab, y: rowsObj.map(r => r2(r.capSol)), name: '太陽光（事業者+自家用）', type: 'bar', marker: { color: '#ff8c24' } },
      { x: xLab, y: rowsObj.map(r => r2(r.capWnd)), name: '風力（事業者+自家用）', type: 'bar', marker: { color: '#1fb574' } },
      { x: xLab, y: rowsObj.map(r => r2(r.capHyd)), name: '水力（事業者+自家用）', type: 'bar', marker: { color: '#3f74f6' } },
      { x: xLab, y: rowsObj.map(r => r2(r.capGeo)), name: '地熱（事業者+自家用）', type: 'bar', marker: { color: '#f06292' } },
      { x: xLab, y: rowsObj.map(r => r2(r.capBat)), name: '蓄電池（事業者+自家用）', type: 'bar', marker: { color: '#00f5ff' } },
      { x: xLab, y: rowsObj.map(r => r2(r.capNuc)), name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: xLab, y: rowsObj.map(r => r2(r.capTh)), name: '火力（事業者+自家用）', type: 'bar', marker: { color: '#ef4444' } },
      totalLine(xLab, rowsObj.map(r => r2(r.capTot)), 'GW', '合計設備容量', 1),
    ], baseLayout(`電力調査統計 合算：電源別 設備容量推移（${fys[0]}〜${L.fy}年度末 / 電気事業者＋自家用 / GW）`, 'GW', 'stack'), { responsive: true });

    Plotly.newPlot('js-chart-2', [
      { x: xLab, y: rowsObj.map(r => rT(r.genSol)), name: '太陽光（事業者+自家用）', type: 'bar', marker: { color: '#ff8c24' } },
      { x: xLab, y: rowsObj.map(r => rT(r.genWnd)), name: '風力（事業者+自家用）', type: 'bar', marker: { color: '#1fb574' } },
      { x: xLab, y: rowsObj.map(r => rT(r.genHyd)), name: '水力（事業者+自家用）', type: 'bar', marker: { color: '#3f74f6' } },
      { x: xLab, y: rowsObj.map(r => rT(r.genGeo)), name: '地熱（事業者+自家用）', type: 'bar', marker: { color: '#f06292' } },
      { x: xLab, y: rowsObj.map(r => rT(r.genNuc)), name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: xLab, y: rowsObj.map(r => rT(r.genTh)), name: '火力（事業者+自家用）', type: 'bar', marker: { color: '#ef4444' } },
      totalLine(xLab, rowsObj.map(r => rT(r.genTot)), 'TWh', '合計発電電力量', 1),
    ], baseLayout(`電力調査統計 合算：電源別 発電電力量推移（${fys[0]}〜${L.fy}年度 / 電気事業者＋自家用 / TWh）`, 'TWh / 年度', 'stack'), { responsive: true });

    $('js-chart-3-card').classList.remove('hidden');
    Plotly.newPlot('js-chart-3', [
      { x: xLab, y: rowsObj.map(r => r2(r.capSolU)), name: '太陽光（電気事業者）', type: 'bar', marker: { color: '#ff8c24' } },
      { x: xLab, y: rowsObj.map(r => r2(r.capSolJ)), name: '太陽光（自家用1,000kW+）', type: 'bar', marker: { color: '#ffb347' } },
      { x: xLab, y: rowsObj.map(r => r2(r.capWndU)), name: '風力（電気事業者）', type: 'bar', marker: { color: '#1fb574' } },
      { x: xLab, y: rowsObj.map(r => r2(r.capWndJ)), name: '風力（自家用1,000kW+）', type: 'bar', marker: { color: '#5eead4' } },
      totalLine(xLab, rowsObj.map(r => r2(r.capSol + r.capWnd)), 'GW', '太陽＋風力 合計', 2),
    ], baseLayout(`太陽光・風力（1,000kW以上）の電気事業者＋自家用 合算設備容量推移（GW）`, 'GW', 'stack'), { responsive: true });

    const tRows = [];
    for (let i = rowsObj.length - 1; i >= 0; i--) {
      const r = rowsObj[i];
      tRows.push([
        r.fy + '年度', fmt1(r.capTot), fmt1(r.capUtil), fmt1(r.capJika),
        fmt1(r.capTh), fmt1(r.capNuc), fmt1(r.capHyd), fmt2(r.capSol), fmt2(r.capWnd),
        r.genTot !== null ? fmt1(r.genTot / 1000) : '—', fmt1(r.genUtil / 1000), r.genJika !== null ? fmt1(r.genJika / 1000) : '—',
      ]);
    }
    renderJpTable(
      `電力調査統計 電気事業者＋自家用 合算一覧（設備容量 GW / 発電量 TWh）`,
      ['年度','容量計(GW)','事業者容量','自家用容量','火力容量','原子力','水力','太陽光','風力','発電計(TWh)','事業者発電','自家用発電'],
      tRows,
      '※設備容量は各年度3月末時点の電気事業者1-(1)と自家用5-(1)/jikahatsuの合算。発電量は4月〜翌3月の電気事業者2-(1)累計と自家用5-(2)（2016年度は確報5-(3)）/jikahatsuの合算です。'
    );
    return;
  }

  // ── 0A. 電力調査統計 2-(1)：電気事業者 発電実績（月次・年度計 2014〜2026）──
  if (view === 'ep002_gen') {
    const ds = sliceBySpan(all.ep002_gen, span);
    if (!ds || !ds.x.length) {
      $('js-info').textContent = '電力調査統計 2-(1) データがまだ取り込まれていません。sync_meti.bat を実行してください。';
      return;
    }
    STATE.lastJpCsv = { name: `ep002_gen_monthly_${span}.csv`, ds };
    const n = ds.x.length;
    const tail = Math.min(12, n);
    const sumTail = col => {
      let s = 0;
      for (let i = n - tail; i < n; i++) s += (ds.c[col]?.[i] || 0);
      return s;
    };
    const tot12 = sumTail('合計_GWh');
    const coal12 = sumTail('火力_石炭_GWh');
    const lng12 = sumTail('火力_LNG_GWh');
    const oil12 = sumTail('火力_石油_GWh');
    const thTot12 = sumTail('火力_計_GWh');
    const nuc12 = sumTail('原子力_GWh');
    const hyd12 = sumTail('水力_計_GWh');
    const sol12 = sumTail('太陽光_GWh');
    const wnd12 = sumTail('風力_GWh');
    const geo12 = sumTail('地熱_GWh');
    const bio12 = sumTail('バイオマス_再掲_GWh');
    const range12 = `${ds.x[n - tail]} 〜 ${ds.x[n - 1]}`;

    $('js-info').innerHTML = `📌 <strong>出典: 資源エネルギー庁「電力調査統計 2-(1) 発電実績」（公式Excel取り込み / ${ds.x[0]} 〜 ${ds.x[n - 1]} / ${n}か月）</strong> — 電気事業者の月次・年度別 電源別発電実績（GWh）です。2016年4月以降は火力の燃料別（石炭・LNG・石油・その他ガス・その他）も分解表示されます。`;

    $('js-kpis').innerHTML = `
      <div class="kpi"><div class="k-label">直近12か月 総発電（電気事業者）</div><div class="k-val">${(tot12/1000).toFixed(1)} TWh</div><div class="k-sub">${range12}</div></div>
      <div class="kpi"><div class="k-label">火力 計（直近12か月）</div><div class="k-val" style="color:#ff4f4f">${(thTot12/1000).toFixed(1)} TWh</div><div class="k-sub">石炭 ${(coal12/1000).toFixed(1)} ｜ LNG ${(lng12/1000).toFixed(1)} ｜ 石油 ${(oil12/1000).toFixed(1)} TWh</div></div>
      <div class="kpi"><div class="k-label">原子力（直近12か月）</div><div class="k-val" style="color:#ffd43b">${(nuc12/1000).toFixed(1)} TWh</div><div class="k-sub">全体の ${fmtPct(nuc12, tot12)}</div></div>
      <div class="kpi"><div class="k-label">水力 計（一般＋揚水）</div><div class="k-val" style="color:#3f74f6">${(hyd12/1000).toFixed(1)} TWh</div><div class="k-sub">全体の ${fmtPct(hyd12, tot12)}</div></div>
      <div class="kpi"><div class="k-label">☀ 太陽光 / 🌀 風力（電気事業者）</div><div class="k-val" style="color:#ff8c24">${(sol12/1000).toFixed(1)} / ${(wnd12/1000).toFixed(1)} TWh</div><div class="k-sub">地熱 ${(geo12/1000).toFixed(2)} TWh</div></div>
      <div class="kpi"><div class="k-label">バイオマス（火力内再掲）</div><div class="k-val" style="color:#8a8f2a">${(bio12/1000).toFixed(1)} TWh</div><div class="k-sub">廃棄物再掲 ${(sumTail('廃棄物_再掲_GWh')/1000).toFixed(1)} TWh</div></div>
    `;

    // 2014-2015は燃料別なし -> 火力_計_GWh を別トレースで補完
    const thUnbroken = ds.x.map((_, i) => (ds.c['火力_石炭_GWh']?.[i] === null || ds.c['火力_石炭_GWh']?.[i] === undefined) ? (ds.c['火力_計_GWh']?.[i] ?? null) : null);
    const thOther = ds.x.map((_, i) => {
      if (ds.c['火力_石炭_GWh']?.[i] === null || ds.c['火力_石炭_GWh']?.[i] === undefined) return null;
      return Math.round(((ds.c['火力_LPG_GWh']?.[i] || 0) + (ds.c['火力_その他ガス_GWh']?.[i] || 0) + (ds.c['火力_歴青質_GWh']?.[i] || 0) + (ds.c['火力_その他_GWh']?.[i] || 0)) * 10) / 10;
    });
    Plotly.newPlot('js-chart-1', [
      { x: ds.x, y: ds.c['太陽光_GWh'], name: '太陽光', type: 'bar', marker: { color: '#ff8c24' } },
      { x: ds.x, y: ds.c['風力_GWh'], name: '風力', type: 'bar', marker: { color: '#1fb574' } },
      { x: ds.x, y: ds.c['水力_計_GWh'], name: '水力', type: 'bar', marker: { color: '#3f74f6' } },
      { x: ds.x, y: ds.c['地熱_GWh'], name: '地熱', type: 'bar', marker: { color: '#f06292' } },
      { x: ds.x, y: ds.c['原子力_GWh'], name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: ds.x, y: thUnbroken, name: '火力計（2015年度以前）', type: 'bar', marker: { color: '#ff4f4f' } },
      { x: ds.x, y: ds.c['火力_石炭_GWh'], name: '火力（石炭）', type: 'bar', marker: { color: '#78716c' } },
      { x: ds.x, y: ds.c['火力_LNG_GWh'], name: '火力（LNG）', type: 'bar', marker: { color: '#ef4444' } },
      { x: ds.x, y: ds.c['火力_石油_GWh'], name: '火力（石油）', type: 'bar', marker: { color: '#991b1b' } },
      { x: ds.x, y: thOther, name: '火力（他ガス・バイオ等）', type: 'bar', marker: { color: '#fb7185' } },
      totalLine(ds.x, ds.c['合計_GWh'], 'GWh', '合計', 1),
    ], baseLayout(`電力調査統計 2-(1)：月次 電源別 発電実績（${ds.x[0]} 〜 ${ds.x[n - 1]} / GWh）`, 'GWh / 月', 'stack'), { responsive: true });

    // 年度計（4月〜翌3月）自動集計（12か月揃った年度＋進行中年度）
    const fyMap = new Map();
    for (let i = 0; i < n; i++) {
      const [yy, mm] = ds.x[i].split('-').map(Number);
      const fy = mm >= 4 ? yy : yy - 1;
      if (!fyMap.has(fy)) fyMap.set(fy, { cnt: 0, tot: 0, sol: 0, wnd: 0, hyd: 0, geo: 0, nuc: 0, coal: 0, lng: 0, oil: 0, thOth: 0, thAll: 0, hasSplit: false });
      const b = fyMap.get(fy);
      b.cnt++;
      b.tot += ds.c['合計_GWh']?.[i] || 0;
      b.sol += ds.c['太陽光_GWh']?.[i] || 0;
      b.wnd += ds.c['風力_GWh']?.[i] || 0;
      b.hyd += ds.c['水力_計_GWh']?.[i] || 0;
      b.geo += ds.c['地熱_GWh']?.[i] || 0;
      b.nuc += ds.c['原子力_GWh']?.[i] || 0;
      b.thAll += ds.c['火力_計_GWh']?.[i] || 0;
      if (ds.c['火力_石炭_GWh']?.[i] !== null && ds.c['火力_石炭_GWh']?.[i] !== undefined) {
        b.hasSplit = true;
        b.coal += ds.c['火力_石炭_GWh'][i] || 0;
        b.lng += ds.c['火力_LNG_GWh']?.[i] || 0;
        b.oil += ds.c['火力_石油_GWh']?.[i] || 0;
        b.thOth += (ds.c['火力_LPG_GWh']?.[i] || 0) + (ds.c['火力_その他ガス_GWh']?.[i] || 0) + (ds.c['火力_歴青質_GWh']?.[i] || 0) + (ds.c['火力_その他_GWh']?.[i] || 0);
      }
    }
    const fys = Array.from(fyMap.keys()).sort((a, b) => a - b);
    const fyLabs = fys.map(y => y + '年度' + (fyMap.get(y).cnt < 12 ? `(${fyMap.get(y).cnt}ヶ月)` : ''));
    const rT = v => Math.round(v / 100) / 10;
    Plotly.newPlot('js-chart-2', [
      { x: fyLabs, y: fys.map(y => rT(fyMap.get(y).sol)), name: '太陽光', type: 'bar', marker: { color: '#ff8c24' } },
      { x: fyLabs, y: fys.map(y => rT(fyMap.get(y).wnd)), name: '風力', type: 'bar', marker: { color: '#1fb574' } },
      { x: fyLabs, y: fys.map(y => rT(fyMap.get(y).hyd)), name: '水力', type: 'bar', marker: { color: '#3f74f6' } },
      { x: fyLabs, y: fys.map(y => rT(fyMap.get(y).geo)), name: '地熱', type: 'bar', marker: { color: '#f06292' } },
      { x: fyLabs, y: fys.map(y => rT(fyMap.get(y).nuc)), name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: fyLabs, y: fys.map(y => fyMap.get(y).hasSplit ? null : rT(fyMap.get(y).thAll)), name: '火力計（2015年度以前）', type: 'bar', marker: { color: '#ff4f4f' } },
      { x: fyLabs, y: fys.map(y => fyMap.get(y).hasSplit ? rT(fyMap.get(y).coal) : null), name: '火力（石炭）', type: 'bar', marker: { color: '#78716c' } },
      { x: fyLabs, y: fys.map(y => fyMap.get(y).hasSplit ? rT(fyMap.get(y).lng) : null), name: '火力（LNG）', type: 'bar', marker: { color: '#ef4444' } },
      { x: fyLabs, y: fys.map(y => fyMap.get(y).hasSplit ? rT(fyMap.get(y).oil) : null), name: '火力（石油）', type: 'bar', marker: { color: '#991b1b' } },
      { x: fyLabs, y: fys.map(y => fyMap.get(y).hasSplit ? rT(fyMap.get(y).thOth) : null), name: '火力（他ガス・バイオ等）', type: 'bar', marker: { color: '#fb7185' } },
      totalLine(fyLabs, fys.map(y => rT(fyMap.get(y).tot)), 'TWh', '合計', 1),
    ], baseLayout(`電力調査統計 2-(1)：年度計 電源別 発電実績（${fys[0]}〜${fys[fys.length-1]}年度 / TWh）`, 'TWh / 年度', 'stack'), { responsive: true });

    const tRows = [];
    for (let i = n - 1; i >= 0; i--) {
      const g = col => ds.c[col]?.[i];
      tRows.push([
        ds.x[i], fmt1(g('合計_GWh')), fmt1(g('火力_計_GWh')), fmt1(g('火力_石炭_GWh')), fmt1(g('火力_LNG_GWh')),
        fmt1(g('火力_石油_GWh')), fmt1(g('原子力_GWh')), fmt1(g('水力_計_GWh')),
        fmt1(g('太陽光_GWh')), fmt1(g('風力_GWh')), fmt1(g('バイオマス_再掲_GWh')),
      ]);
    }
    renderJpTable(
      `電力調査統計 2-(1) 月次 発電実績一覧（単位: GWh）`,
      ['年月','合計','火力計','石炭','LNG','石油','原子力','水力計','太陽光','風力','バイオ(再掲)'],
      tRows,
      '※電気事業者の発電実績（1,000kWh→GWh換算）。バイオマス・廃棄物は火力発電の内数（再掲）です。自家用発電は「電力調査統計 5：自家用発電所」ビューをご覧ください。'
    );
    return;
  }

  // ── 0B. 電力調査統計 1-(1)：電気事業者 設備容量（月次・年度末 2014〜2026 / GW）──
  if (view === 'ep002_cap') {
    const ds = sliceBySpan(all.ep002_cap, span);
    if (!ds || !ds.x.length) {
      $('js-info').textContent = '電力調査統計 1-(1) データがまだ取り込まれていません。sync_meti.bat を実行してください。';
      return;
    }
    STATE.lastJpCsv = { name: `ep002_capacity_monthly_${span}.csv`, ds };
    const n = ds.x.length;
    const lx = ds.x[n - 1];
    const gL = col => ds.c[col]?.[n - 1] ?? 0;
    const tot = gL('合計_GW');
    const thTot = gL('火力_計_GW');
    const coal = gL('火力_石炭_GW');
    const lng = gL('火力_LNG_GW');
    const oil = gL('火力_石油_GW');
    const nuc = gL('原子力_GW');
    const hyd = gL('水力_計_GW');
    const hydGen = gL('水力_一般_GW');
    const hydPump = gL('水力_揚水_GW');
    const sol = gL('太陽光_GW');
    const wnd = gL('風力_GW');
    const geo = gL('地熱_GW');
    const bio = gL('バイオマス_再掲_GW');
    const bat = gL('蓄電池_GW');

    $('js-info').innerHTML = `📌 <strong>出典: 資源エネルギー庁「電力調査統計 1-(1) 電気事業者の発電所数・出力」（公式Excel取り込み / ${ds.x[0]} 〜 ${lx} / ${n}か月）</strong> — 電気事業者の認可最大出力（GW）の月次推移です。2016年4月以降は燃料別火力・一般水力/揚水、近年は<strong>系統用蓄電池</strong>も収録されています。`;

    $('js-kpis').innerHTML = `
      <div class="kpi"><div class="k-label">総認可出力（${lx}）</div><div class="k-val">${tot.toFixed(1)} GW</div><div class="k-sub">電気事業者合計</div></div>
      <div class="kpi"><div class="k-label">火力 計</div><div class="k-val" style="color:#ff4f4f">${thTot.toFixed(1)} GW</div><div class="k-sub">LNG ${lng.toFixed(1)} ｜ 石炭 ${coal.toFixed(1)} ｜ 石油 ${oil.toFixed(1)} GW</div></div>
      <div class="kpi"><div class="k-label">水力 計（一般＋揚水）</div><div class="k-val" style="color:#3f74f6">${hyd.toFixed(1)} GW</div><div class="k-sub">一般 ${hydGen.toFixed(1)} ｜ 揚水 ${hydPump.toFixed(1)} GW</div></div>
      <div class="kpi"><div class="k-label">原子力</div><div class="k-val" style="color:#ffd43b">${nuc.toFixed(1)} GW</div><div class="k-sub">全体の ${fmtPct(nuc, tot)}</div></div>
      <div class="kpi"><div class="k-label">☀ 太陽光 / 🌀 風力（電気事業者）</div><div class="k-val" style="color:#ff8c24">${sol.toFixed(2)} / ${wnd.toFixed(2)} GW</div><div class="k-sub">地熱 ${geo.toFixed(2)} ｜ バイオ再掲 ${bio.toFixed(2)} GW</div></div>
      <div class="kpi"><div class="k-label">🔋 蓄電池（電気事業者）</div><div class="k-val" style="color:#00f5ff">${(bat * 1000).toFixed(0)} MW</div><div class="k-sub">${bat.toFixed(3)} GW（${lx}時点）</div></div>
    `;

    const thUnbroken = ds.x.map((_, i) => (ds.c['火力_石炭_GW']?.[i] === null || ds.c['火力_石炭_GW']?.[i] === undefined) ? (ds.c['火力_計_GW']?.[i] ?? null) : null);
    const thOther = ds.x.map((_, i) => {
      if (ds.c['火力_石炭_GW']?.[i] === null || ds.c['火力_石炭_GW']?.[i] === undefined) return null;
      return Math.round(((ds.c['火力_LPG_GW']?.[i] || 0) + (ds.c['火力_その他ガス_GW']?.[i] || 0) + (ds.c['火力_歴青質_GW']?.[i] || 0) + (ds.c['火力_その他_GW']?.[i] || 0)) * 100) / 100;
    });
    Plotly.newPlot('js-chart-1', [
      { x: ds.x, y: ds.c['太陽光_GW'], name: '太陽光', type: 'bar', marker: { color: '#ff8c24' } },
      { x: ds.x, y: ds.c['風力_GW'], name: '風力', type: 'bar', marker: { color: '#1fb574' } },
      { x: ds.x, y: ds.c['水力_計_GW'], name: '水力計', type: 'bar', marker: { color: '#3f74f6' } },
      { x: ds.x, y: ds.c['地熱_GW'], name: '地熱', type: 'bar', marker: { color: '#f06292' } },
      { x: ds.x, y: ds.c['蓄電池_GW'], name: '蓄電池', type: 'bar', marker: { color: '#00f5ff' } },
      { x: ds.x, y: ds.c['原子力_GW'], name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: ds.x, y: thUnbroken, name: '火力計（2015年度以前）', type: 'bar', marker: { color: '#ff4f4f' } },
      { x: ds.x, y: ds.c['火力_石炭_GW'], name: '火力（石炭）', type: 'bar', marker: { color: '#78716c' } },
      { x: ds.x, y: ds.c['火力_LNG_GW'], name: '火力（LNG）', type: 'bar', marker: { color: '#ef4444' } },
      { x: ds.x, y: ds.c['火力_石油_GW'], name: '火力（石油）', type: 'bar', marker: { color: '#991b1b' } },
      { x: ds.x, y: thOther, name: '火力（他ガス・バイオ等）', type: 'bar', marker: { color: '#fb7185' } },
      totalLine(ds.x, ds.c['合計_GW'], 'GW', '合計', 1),
    ], baseLayout(`電力調査統計 1-(1)：電気事業者 電源別 設備容量推移（${ds.x[0]} 〜 ${lx} / GW）`, 'GW', 'stack'), { responsive: true });

    // 新エネ・蓄電池・バイオマス再掲の拡大推移
    Plotly.newPlot('js-chart-2', [
      { x: ds.x, y: ds.c['太陽光_GW'], name: '太陽光 (GW)', type: 'scatter', mode: 'lines', line: { color: '#ff8c24', width: 2.2 } },
      { x: ds.x, y: ds.c['風力_GW'], name: '風力 (GW)', type: 'scatter', mode: 'lines', line: { color: '#1fb574', width: 2.2 } },
      { x: ds.x, y: ds.c['バイオマス_再掲_GW'], name: 'バイオマス再掲 (GW)', type: 'scatter', mode: 'lines', line: { color: '#8a8f2a', width: 2 } },
      { x: ds.x, y: ds.c['地熱_GW'], name: '地熱 (GW)', type: 'scatter', mode: 'lines', line: { color: '#f06292', width: 1.8 } },
      { x: ds.x, y: ds.c['蓄電池_GW'], name: '蓄電池 (GW)', type: 'scatter', mode: 'lines', line: { color: '#00f5ff', width: 2.2 } },
    ], baseLayout(`電気事業者 再エネ・バイオマス・蓄電池 設備容量の詳細推移（GW）`, 'GW', 'group'), { responsive: true });

    const tRows = [];
    for (let i = n - 1; i >= 0; i--) {
      const g = col => ds.c[col]?.[i];
      tRows.push([
        ds.x[i], fmt2(g('合計_GW')), fmt2(g('火力_計_GW')), fmt2(g('火力_石炭_GW')), fmt2(g('火力_LNG_GW')),
        fmt2(g('火力_石油_GW')), fmt2(g('原子力_GW')), fmt2(g('水力_計_GW')),
        fmt2(g('太陽光_GW')), fmt2(g('風力_GW')), fmt2(g('バイオマス_再掲_GW')), fmt2(g('蓄電池_GW')),
      ]);
    }
    renderJpTable(
      `電力調査統計 1-(1) 月次 設備容量一覧（単位: GW）`,
      ['年月','合計','火力計','石炭','LNG','石油','原子力','水力計','太陽光','風力','バイオ(再掲)','蓄電池'],
      tRows,
      '※電気事業者の認可最大出力（住宅用太陽光や自家用発電所は含まれません。自家用は「電力調査統計 5：自家用発電所」、住宅込み全国累積は「全国累積 設備容量」ビューをご覧ください）。'
    );
    return;
  }

  // ── 0C. 電力調査統計 5：自家用発電所（1,000kW以上）設備容量・発電量・自家消費 ──
  if (view === 'ep002_jika') {
    const ds = sliceBySpan(all.ep002_jika, span);
    if (!ds || !ds.x.length) {
      $('js-info').textContent = '自家用発電所データ（5-1 / 5-2 / jikahatsu）がまだ取り込まれていません。';
      return;
    }
    STATE.lastJpCsv = { name: `ep002_jikahatsu_annual_${span}.csv`, ds };
    const n = ds.x.length;
    const lx = ds.x[n - 1];
    const gL = col => ds.c[col]?.[n - 1] ?? 0;
    const capTot = gL('cap_合計_GW');
    const capSol = gL('cap_太陽光_GW');
    const genTot = gL('gen_合計_GWh');
    const selfTot = gL('self_合計_GWh');
    const sellTot = gL('sell_合計_GWh');
    const genSol = gL('gen_太陽光_GWh');
    const selfSol = gL('self_太陽光_GWh');
    const capBat = gL('cap_蓄電池_GW');

    $('js-info').innerHTML = `📌 <strong>出典: 資源エネルギー庁「電力調査統計 5 自家用発電所等実績（1,000kW以上）」（公式Excel取り込み / ${ds.x[0]}〜${lx}年度）</strong> — 工場・事業所・大規模オンサイトPPA等の自家用発電所における<strong>設備容量(GW)・発電電力量(GWh)・自家消費電力量(GWh)・売電量(GWh)</strong>の推移です。`;

    $('js-kpis').innerHTML = `
      <div class="kpi"><div class="k-label">自家用 設備容量計（${lx}年度）</div><div class="k-val">${capTot.toFixed(2)} GW</div><div class="k-sub">火力 ${gL('cap_火力_GW').toFixed(1)} ｜ 太陽 ${capSol.toFixed(2)} ｜ 風力 ${gL('cap_風力_GW').toFixed(2)} GW</div></div>
      <div class="kpi"><div class="k-label">自家用 発電電力量計</div><div class="k-val">${(genTot/1000).toFixed(1)} TWh</div><div class="k-sub">自家消費 ${(selfTot/1000).toFixed(1)} TWh（自家消費率 ${fmtPct(selfTot, genTot)}）</div></div>
      <div class="kpi"><div class="k-label">自家用 系統売電（送電）</div><div class="k-val" style="color:#38bdf8">${(sellTot/1000).toFixed(1)} TWh</div><div class="k-sub">発電量の ${fmtPct(sellTot, genTot)}</div></div>
      <div class="kpi"><div class="k-label">☀ 自家用 太陽光（設備容量）</div><div class="k-val" style="color:#ff8c24">${capSol.toFixed(2)} GW</div><div class="k-sub">発電量 ${fmt1(genSol)} GWh</div></div>
      <div class="kpi"><div class="k-label">☀ 自家用 太陽光の自家消費</div><div class="k-val" style="color:#ffb347">${fmt1(selfSol)} GWh</div><div class="k-sub">自家用太陽光のうち ${fmtPct(selfSol, genSol)} を構内消費</div></div>
      <div class="kpi"><div class="k-label">🔋 自家用 蓄電池（${lx}年度）</div><div class="k-val" style="color:#00f5ff">${(capBat * 1000).toFixed(0)} MW</div><div class="k-sub">放電量 ${fmt1(gL('gen_蓄電池_GWh'))} GWh</div></div>
    `;

    const xLab = ds.x.map(y => y + '年度');
    const toT = col => (ds.c[col] || []).map(v => v === null ? null : Math.round(v / 100) / 10);
    Plotly.newPlot('js-chart-1', [
      { x: xLab, y: toT('self_合計_GWh'), name: '自家消費電力量 (TWh)', type: 'bar', marker: { color: '#a78bfa' } },
      { x: xLab, y: toT('sell_合計_GWh'), name: '電気事業者等への送電・売電 (TWh)', type: 'bar', marker: { color: '#38bdf8' } },
      { x: xLab, y: toT('gen_合計_GWh'), name: '自家用 総発電量 (TWh)', type: 'scatter', mode: 'lines+markers', line: { color: '#ffffff', width: 2 } },
    ], baseLayout(`自家用発電所（1,000kW以上）：発電量・自家消費量・売電量の推移（${ds.x[0]}〜${lx}年度）`, 'TWh', 'stack'), { responsive: true });

    const lay2 = baseLayout(`自家用 太陽光（1,000kW以上）：設備容量(GW) ＆ 自家消費電力量(GWh) の推移`, 'GWh', 'group');
    lay2.yaxis2 = { title: '設備容量 (GW)', overlaying: 'y', side: 'right', showgrid: false, color: '#ff8c24', tickfont: { color: '#ff8c24' } };
    lay2.margin.r = 64;
    Plotly.newPlot('js-chart-2', [
      { x: xLab, y: ds.c['gen_太陽光_GWh'], name: '自家用太陽光 発電量 (GWh)', type: 'bar', marker: { color: 'rgba(255,140,36,0.45)' } },
      { x: xLab, y: ds.c['self_太陽光_GWh'], name: 'うち自家消費電力量 (GWh)', type: 'bar', marker: { color: '#ffb347' } },
      { x: xLab, y: ds.c['cap_太陽光_GW'], name: '自家用太陽光 設備容量 (GW)', type: 'scatter', mode: 'lines+markers', yaxis: 'y2', line: { color: '#00f5ff', width: 2.5 } },
    ], lay2, { responsive: true });

    const tRows = [];
    for (let i = n - 1; i >= 0; i--) {
      const g = col => ds.c[col]?.[i];
      tRows.push([
        ds.x[i] + '年度', fmt2(g('cap_合計_GW')), fmt2(g('cap_火力_GW')), fmt2(g('cap_太陽光_GW')), fmt2(g('cap_風力_GW')),
        fmt1(g('gen_合計_GWh')), fmt1(g('self_合計_GWh')), fmt1(g('sell_合計_GWh')),
        fmt1(g('gen_太陽光_GWh')), fmt1(g('self_太陽光_GWh')),
      ]);
    }
    renderJpTable(
      `電力調査統計 5 自家用発電所 年度実績一覧（GW / GWh）`,
      ['年度','容量計(GW)','火力容量','太陽容量','風力容量','発電計(GWh)','自家消費計','売電計','太陽発電','太陽自家消費'],
      tRows,
      '※1発電所あたり最大出力1,000kW以上の自家用発電所が対象（住宅用太陽光や小規模屋根置きは「総合エネルギー統計」ビューの家庭自家用・自家用計に含まれます）。'
    );
    return;
  }

  // ── 1. 総合エネルギー統計：年次 発電電力量（事業用＋自家用・自家消費込み）──
  if (view === 'stte_gen') {
    const ds = sliceBySpan(all.stte, span);
    if (!ds || !ds.x.length) { $('js-info').textContent = '総合エネルギー統計データがありません。'; return; }
    STATE.lastJpCsv = { name: `stte_gen_${span}.csv`, ds };
    const lx = ds.x[ds.x.length - 1];
    const tot = lastVal(ds, '発電_総計_GWh') || 0;
    const util = lastVal(ds, '発電_事業用計_GWh') || 0;
    const auto = lastVal(ds, '発電_自家用計_GWh') || 0;
    const pureSelf = lastVal(ds, '発電_純自家消費_GWh') || 0;
    const solTot = lastVal(ds, '発電_太陽光_計_GWh') || 0;
    const solAuto = lastVal(ds, '発電_太陽光_自家用_GWh') || 0;
    const solHome = lastVal(ds, '発電_太陽光_家庭_GWh') || 0;
    const wnd = lastVal(ds, '発電_風力_GWh') || 0;
    const hyd = lastVal(ds, '発電_水力_GWh') || 0;
    const geo = lastVal(ds, '発電_地熱_GWh') || 0;
    const nuc = lastVal(ds, '発電_原子力_GWh') || 0;
    const elecRate = lastVal(ds, '最終_電力化率_pct') || 0;

    $('js-info').innerHTML = `📌 <strong>出典: 資源エネルギー庁「総合エネルギー統計」（e-Stat 00551010 自動取得 / ${ds.x[0]}〜${lx}年度）</strong> — 系統売電だけでなく、<strong>工場自家発・オンサイトPPA・住宅用太陽光（卒FIT含む）の自家消費分を含めた日本全体の年間発電電力量</strong>です。`;

    $('js-kpis').innerHTML = `
      <div class="kpi"><div class="k-label">国内総発電電力量（${lx}年度）</div><div class="k-val">${(tot/1000).toFixed(1)} TWh</div><div class="k-sub">事業用 ${(util/1000).toFixed(1)} ＋ 自家用 ${(auto/1000).toFixed(1)} TWh</div></div>
      <div class="kpi"><div class="k-label">自家用発電 計（${lx}年度）</div><div class="k-val" style="color:#38bdf8">${(auto/1000).toFixed(1)} TWh</div><div class="k-sub">総発電の ${fmtPct(auto, tot)}（売電 ${(lastVal(ds,'発電_自家用売電_GWh')/1000).toFixed(1)} TWh）</div></div>
      <div class="kpi"><div class="k-label">系統外・純自家消費電力</div><div class="k-val" style="color:#a78bfa">${(pureSelf/1000).toFixed(1)} TWh</div><div class="k-sub">自家発 − 系統逆潮流（家庭自家用 ${(lastVal(ds,'発電_家庭自家用_GWh')/1000).toFixed(1)} TWh）</div></div>
      <div class="kpi"><div class="k-label">☀ 太陽光 計（自家消費込み）</div><div class="k-val" style="color:#ff8c24">${(solTot/1000).toFixed(1)} TWh</div><div class="k-sub">総発電の ${fmtPct(solTot, tot)}（うち自家用 ${(solAuto/1000).toFixed(1)} / 家庭 ${(solHome/1000).toFixed(1)} TWh）</div></div>
      <div class="kpi"><div class="k-label">🌀 風力＋水力＋地熱</div><div class="k-val" style="color:#1fb574">${((wnd+hyd+geo)/1000).toFixed(1)} TWh</div><div class="k-sub">水力 ${(hyd/1000).toFixed(1)} ｜ 風力 ${(wnd/1000).toFixed(1)} ｜ 地熱 ${(geo/1000).toFixed(1)} TWh</div></div>
      <div class="kpi"><div class="k-label">原子力（${lx}年度）</div><div class="k-val" style="color:#ffd43b">${(nuc/1000).toFixed(1)} TWh</div><div class="k-sub">総発電の ${fmtPct(nuc, tot)}</div></div>
      <div class="kpi"><div class="k-label">最終消費 電力化率</div><div class="k-val" style="color:#00f5ff">${elecRate.toFixed(1)}%</div><div class="k-sub">最終エネルギー消費に占める電力割合</div></div>
    `;

    const toTWh = col => (ds.c[col] || []).map(v => v === null ? null : Math.round(v / 100) / 10);
    const xLab = ds.x.map(y => y + '年度');
    Plotly.newPlot('js-chart-1', [
      { x: xLab, y: toTWh('発電_太陽光_事業用_GWh'), name: '太陽光（事業用）', type: 'bar', marker: { color: '#ff8c24' } },
      { x: xLab, y: toTWh('発電_太陽光_自家用_GWh'), name: '太陽光（自家用・住宅/PPA等）', type: 'bar', marker: { color: '#ffb347' } },
      { x: xLab, y: toTWh('発電_風力_GWh'), name: '風力', type: 'bar', marker: { color: '#1fb574' } },
      { x: xLab, y: toTWh('発電_水力_GWh'), name: '水力（揚水除く）', type: 'bar', marker: { color: '#3f74f6' } },
      { x: xLab, y: toTWh('発電_地熱_GWh'), name: '地熱', type: 'bar', marker: { color: '#f06292' } },
      { x: xLab, y: toTWh('発電_廃棄物_GWh'), name: '廃棄物発電', type: 'bar', marker: { color: '#7cb342' } },
      { x: xLab, y: toTWh('発電_電力回収_GWh'), name: '電力回収', type: 'bar', marker: { color: '#94a3b8' } },
      { x: xLab, y: toTWh('発電_原子力_GWh'), name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: xLab, y: toTWh('発電_火力バイオ他_GWh'), name: '火力・バイオマス等', type: 'bar', marker: { color: '#ff4f4f' } },
      totalLine(xLab, toTWh('発電_総計_GWh'), 'TWh', '総発電計', 1),
    ], baseLayout(`総合エネルギー統計：日本全体の電源別 発電電力量推移（${ds.x[0]}〜${lx}年度 / 自家発込み）`, 'TWh', 'stack'), { responsive: true });

    Plotly.newPlot('js-chart-2', [
      { x: xLab, y: toTWh('発電_純自家消費_GWh'), name: '系統外・純自家消費電力計(TWh)', type: 'scatter', mode: 'lines+markers', line: { color: '#a78bfa', width: 2.2 } },
      { x: xLab, y: toTWh('発電_太陽光_自家用_GWh'), name: '太陽光（自家用計: FIT/PPA/住宅）', type: 'scatter', mode: 'lines+markers', line: { color: '#ffb347', width: 2.2 } },
      { x: xLab, y: toTWh('発電_太陽光_事業用_GWh'), name: '太陽光（事業用）', type: 'scatter', mode: 'lines+markers', line: { color: '#ff6b00', width: 1.8 } },
      { x: xLab, y: toTWh('発電_太陽光_家庭_GWh'), name: 'うち家庭自家用（住宅太陽光）', type: 'scatter', mode: 'lines+markers', line: { color: '#38bdf8', width: 2, dash: 'dash' } },
    ], baseLayout(`系統外・自家用発電 ＆ 太陽光（事業用 vs 自家用・家庭）の年度推移`, 'TWh', 'group'), { responsive: true });

    const tRows = [];
    for (let i = ds.x.length - 1; i >= 0; i--) {
      const g = col => ds.c[col]?.[i];
      tRows.push([
        ds.x[i] + '年度',
        fmt1(g('発電_総計_GWh')), fmt1(g('発電_事業用計_GWh')), fmt1(g('発電_自家用計_GWh')),
        fmt1(g('発電_純自家消費_GWh')), fmt1(g('発電_太陽光_計_GWh')), fmt1(g('発電_太陽光_自家用_GWh')),
        fmt1(g('発電_太陽光_家庭_GWh')), fmt1(g('発電_風力_GWh')), fmt1(g('発電_水力_GWh')),
        fmt1(g('発電_原子力_GWh')), fmt1(g('発電_火力バイオ他_GWh')),
      ]);
    }
    renderJpTable(
      `総合エネルギー統計 発電電力量一覧（単位: GWh）`,
      ['年度','総発電計','事業用計','自家用計','純自家消費','太陽光計','太陽(自家用)','太陽(家庭)','風力','水力','原子力','火力・バイオ他'],
      tRows,
      '※「純自家消費」＝自家用発電計 − 自家用から事業用系統への逆潮流（売電振替）。太陽光（自家用）には住宅用・オンサイトPPA・自家用FIT案件が含まれます。'
    );
    return;
  }

  // ── 2. 電源別 設備容量（GW）の推移 ──
  if (view === 'capacity') {
    const raw = all.ember_yearly;
    if (!raw || !raw.x.length) { $('js-info').textContent = '設備容量データがありません。'; return; }
    // 設備容量がある年のみ抽出
    const idxCap = [];
    const minY = span === 'all' ? 0 : Number(span);
    for (let i = 0; i < raw.x.length; i++) {
      const y = Number(raw.x[i]);
      if (y >= minY && raw.c['cap_合計_GW']?.[i] !== null && raw.c['cap_合計_GW']?.[i] !== undefined) idxCap.push(i);
    }
    const ds = { index_col: 'Year', x: idxCap.map(i => raw.x[i]), c: {} };
    for (const k of Object.keys(raw.c)) if (k.startsWith('cap_')) ds.c[k] = idxCap.map(i => raw.c[k][i]);
    STATE.lastJpCsv = { name: `jp_capacity_${span}.csv`, ds };

    const lx = ds.x[ds.x.length - 1];
    const n = ds.x.length;
    const capTot = ds.c['cap_合計_GW'][n - 1] || 0;
    const capSol = ds.c['cap_太陽光_GW']?.[n - 1] || 0;
    const capSolPrev = n >= 2 ? (ds.c['cap_太陽光_GW']?.[n - 2] || 0) : capSol;
    const capWnd = ds.c['cap_風力_GW']?.[n - 1] || 0;
    const capHyd = ds.c['cap_水力_GW']?.[n - 1] || 0;
    const capBio = ds.c['cap_バイオマス_GW']?.[n - 1] || 0;
    const capRe = capSol + capWnd + capHyd + capBio;
    const capNuc = ds.c['cap_原子力_GW']?.[n - 1] || 0;
    const capCoal = ds.c['cap_石炭_GW']?.[n - 1] || 0;
    const capGas = ds.c['cap_ガス_GW']?.[n - 1] || 0;
    const capOth = ds.c['cap_その他火力_GW']?.[n - 1] || 0;
    const capFossil = capCoal + capGas + capOth;

    const epNote = all.ep002_cap ? ` ＋ 電力調査統計 1-(1) ローカル月次（${all.ep002_cap.x[0]}〜${all.ep002_cap.x[all.ep002_cap.x.length-1]}）` : '（資源エネルギー庁 電力調査統計 1-1 Excel を sync_meti.bat で取り込むと月次認可出力も下に表示されます）';
    $('js-info').innerHTML = `📌 <strong>出典: Ember（日本公式統計ベース・自動取得 / ${ds.x[0]}〜${lx}年）</strong>${epNote}`;

    $('js-kpis').innerHTML = `
      <div class="kpi"><div class="k-label">総設備容量（${lx}年）</div><div class="k-val">${capTot.toFixed(1)} GW</div><div class="k-sub">全電源合計</div></div>
      <div class="kpi"><div class="k-label">再エネ設備容量</div><div class="k-val" style="color:#7cb342">${capRe.toFixed(1)} GW</div><div class="k-sub">全体の ${fmtPct(capRe, capTot)}（太陽+風力+水力+バイオ）</div></div>
      <div class="kpi"><div class="k-label">☀ 太陽光 設備容量</div><div class="k-val" style="color:#ff8c24">${capSol.toFixed(2)} GW</div><div class="k-sub">前年比 ${(capSol-capSolPrev)>=0?'+':''}${(capSol-capSolPrev).toFixed(2)} GW ｜ 全体の ${fmtPct(capSol, capTot)}</div></div>
      <div class="kpi"><div class="k-label">🌀 風力 設備容量</div><div class="k-val" style="color:#1fb574">${capWnd.toFixed(2)} GW</div><div class="k-sub">全体の ${fmtPct(capWnd, capTot)}</div></div>
      <div class="kpi"><div class="k-label">水力 ＋ バイオマス</div><div class="k-val" style="color:#3f74f6">${(capHyd+capBio).toFixed(1)} GW</div><div class="k-sub">水力 ${capHyd.toFixed(1)} GW ｜ バイオ ${capBio.toFixed(1)} GW</div></div>
      <div class="kpi"><div class="k-label">原子力 設備容量</div><div class="k-val" style="color:#ffd43b">${capNuc.toFixed(2)} GW</div><div class="k-sub">全体の ${fmtPct(capNuc, capTot)}</div></div>
      <div class="kpi"><div class="k-label">火力 設備容量計</div><div class="k-val" style="color:#ff4f4f">${capFossil.toFixed(1)} GW</div><div class="k-sub">ガス ${capGas.toFixed(1)} ｜ 石炭 ${capCoal.toFixed(1)} ｜ 石油他 ${capOth.toFixed(1)} GW</div></div>
    `;

    Plotly.newPlot('js-chart-1', [
      { x: ds.x, y: ds.c['cap_太陽光_GW'], name: '太陽光', type: 'bar', marker: { color: '#ff8c24' } },
      { x: ds.x, y: ds.c['cap_風力_GW'], name: '風力', type: 'bar', marker: { color: '#1fb574' } },
      { x: ds.x, y: ds.c['cap_水力_GW'], name: '水力', type: 'bar', marker: { color: '#3f74f6' } },
      { x: ds.x, y: ds.c['cap_バイオマス_GW'], name: 'バイオマス', type: 'bar', marker: { color: '#8a8f2a' } },
      { x: ds.x, y: ds.c['cap_原子力_GW'], name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: ds.x, y: ds.c['cap_石炭_GW'], name: '石炭火力', type: 'bar', marker: { color: '#78716c' } },
      { x: ds.x, y: ds.c['cap_ガス_GW'], name: 'ガス火力', type: 'bar', marker: { color: '#ef4444' } },
      { x: ds.x, y: ds.c['cap_その他火力_GW'], name: '石油・その他火力', type: 'bar', marker: { color: '#991b1b' } },
      totalLine(ds.x, ds.c['cap_合計_GW'], 'GW', '合計', 1),
    ], baseLayout(`日本の電源別 設備容量推移（${ds.x[0]}〜${lx}年 / GW）`, 'GW', 'stack'), { responsive: true });

    // 純増量（ΔGW）
    const diffArr = col => ds.x.map((_, i) => i === 0 ? null : Math.round(((ds.c[col]?.[i] || 0) - (ds.c[col]?.[i - 1] || 0)) * 100) / 100);
    Plotly.newPlot('js-chart-2', [
      { x: ds.x, y: diffArr('cap_太陽光_GW'), name: '太陽光 純増 (ΔGW/年)', type: 'bar', marker: { color: '#ff8c24' } },
      { x: ds.x, y: diffArr('cap_風力_GW'), name: '風力 純増 (ΔGW/年)', type: 'bar', marker: { color: '#1fb574' } },
      { x: ds.x, y: diffArr('cap_バイオマス_GW'), name: 'バイオマス 純増 (ΔGW/年)', type: 'bar', marker: { color: '#8a8f2a' } },
      { x: ds.x, y: diffArr('cap_石炭_GW'), name: '石炭 純増 (ΔGW/年)', type: 'bar', visible: 'legendonly', marker: { color: '#78716c' } },
      { x: ds.x, y: diffArr('cap_ガス_GW'), name: 'ガス 純増 (ΔGW/年)', type: 'bar', visible: 'legendonly', marker: { color: '#ef4444' } },
    ], baseLayout(`再エネ設備容量の年間純増量（前年比 ΔGW）`, 'ΔGW / 年', 'group'), { responsive: true });

    if (all.ep002_cap && all.ep002_cap.x.length) {
      $('js-chart-3-card').classList.remove('hidden');
      const ep = all.ep002_cap;
      const epCols = [['太陽光_GW','太陽光','#ff8c24'],['風力_GW','風力','#1fb574'],['水力_計_GW','水力','#3f74f6'],['地熱_GW','地熱','#f06292'],['蓄電池_GW','蓄電池','#00f5ff'],['原子力_GW','原子力','#ffd43b'],['火力_計_GW','火力計','#ff4f4f']];
      Plotly.newPlot('js-chart-3', [
        ...epCols.filter(([c]) => ep.c[c]).map(([c, nm, col]) => ({
          x: ep.x, y: ep.c[c], name: nm, type: 'bar', marker: { color: col }
        })),
        totalLine(ep.x, ep.c['合計_GW'], 'GW', '合計', 1),
      ], baseLayout(`電力調査統計 1-(1) 電気事業者 認可最大出力（月次推移 / GW）`, 'GW', 'stack'), { responsive: true });
    }

    const tRows = [];
    for (let i = n - 1; i >= 0; i--) {
      const g = col => ds.c[col]?.[i];
      const solDelta = i > 0 ? ((g('cap_太陽光_GW') || 0) - (ds.c['cap_太陽光_GW']?.[i - 1] || 0)) : null;
      tRows.push([
        ds.x[i] + '年', fmt2(g('cap_合計_GW')), fmt2(g('cap_太陽光_GW')),
        solDelta === null ? '—' : ((solDelta >= 0 ? '+' : '') + solDelta.toFixed(2)),
        fmt2(g('cap_風力_GW')), fmt2(g('cap_水力_GW')), fmt2(g('cap_バイオマス_GW')),
        fmt2(g('cap_原子力_GW')), fmt2(g('cap_石炭_GW')), fmt2(g('cap_ガス_GW')), fmt2(g('cap_その他火力_GW')),
      ]);
    }
    renderJpTable(
      `日本の電源別 設備容量一覧（単位: GW）`,
      ['年','合計','太陽光','太陽(前年比)','風力','水力','バイオマス','原子力','石炭','ガス','石油・他火力'],
      tRows,
      '※Ember年次データ（IRENA・資源エネルギー庁統計準拠）。太陽光は住宅・自家消費を含む国内累積導入容量（GW）です。'
    );
    return;
  }

  // ── 3. 月次・年次 全電源発電実績（石炭・ガス・原子力・再エネ）──
  if (view === 'monthly_gen') {
    const dm = sliceBySpan(all.ember_monthly, span);
    const dy = sliceBySpan(all.ember_yearly, span);
    if (!dm || !dm.x.length) { $('js-info').textContent = '月次発電実績データがありません。'; return; }
    STATE.lastJpCsv = { name: `jp_monthly_gen_${span}.csv`, ds: dm };

    const n = dm.x.length;
    const tail = Math.min(12, n);
    const sumTail = col => {
      let s = 0;
      for (let i = n - tail; i < n; i++) s += (dm.c[col]?.[i] || 0);
      return s;
    };
    const tot12 = sumTail('総発電_GWh');
    const sol12 = sumTail('太陽光_GWh');
    const wnd12 = sumTail('風力_GWh');
    const hyd12 = sumTail('水力_GWh');
    const bio12 = sumTail('バイオマス_GWh');
    const geo12 = sumTail('地熱他再エネ_GWh');
    const re12 = sol12 + wnd12 + hyd12 + bio12 + geo12;
    const nuc12 = sumTail('原子力_GWh');
    const coal12 = sumTail('石炭_GWh');
    const gas12 = sumTail('ガス_GWh');
    const oth12 = sumTail('その他火力_GWh');
    const range12 = `${dm.x[n - tail]} 〜 ${dm.x[n - 1]}`;

    const epNote = all.ep002_gen ? ` ＋ 電力調査統計 2-(1) ローカル月次（${all.ep002_gen.x[0]}〜${all.ep002_gen.x[all.ep002_gen.x.length-1]}）` : '';
    $('js-info').innerHTML = `📌 <strong>出典: Ember月次・年次（日本の電力調査統計ベース・自動取得 / 月次 ${dm.x[0]}〜${dm.x[n-1]}、年次 ${dy ? dy.x[0]+'〜'+dy.x[dy.x.length-1]+'年' : '—'}）</strong>${epNote} — 火力も<strong>石炭・ガス・石油他</strong>に分解して確認できます。`;

    $('js-kpis').innerHTML = `
      <div class="kpi"><div class="k-label">直近12か月 総発電</div><div class="k-val">${(tot12/1000).toFixed(1)} TWh</div><div class="k-sub">${range12}</div></div>
      <div class="kpi"><div class="k-label">再エネ（直近12か月）</div><div class="k-val" style="color:#7cb342">${fmtPct(re12, tot12)}</div><div class="k-sub">${(re12/1000).toFixed(1)} TWh（太陽+風力 ${((sol12+wnd12)/1000).toFixed(1)} TWh）</div></div>
      <div class="kpi"><div class="k-label">☀ 太陽光 / 🌀 風力</div><div class="k-val" style="color:#ff8c24">${(sol12/1000).toFixed(1)} / ${(wnd12/1000).toFixed(1)} TWh</div><div class="k-sub">太陽 ${fmtPct(sol12, tot12)} ｜ 風力 ${fmtPct(wnd12, tot12)}</div></div>
      <div class="kpi"><div class="k-label">原子力（直近12か月）</div><div class="k-val" style="color:#ffd43b">${fmtPct(nuc12, tot12)}</div><div class="k-sub">${(nuc12/1000).toFixed(1)} TWh</div></div>
      <div class="kpi"><div class="k-label">石炭火力（直近12か月）</div><div class="k-val" style="color:#a8a29e">${fmtPct(coal12, tot12)}</div><div class="k-sub">${(coal12/1000).toFixed(1)} TWh</div></div>
      <div class="kpi"><div class="k-label">ガス火力（直近12か月）</div><div class="k-val" style="color:#ef4444">${fmtPct(gas12, tot12)}</div><div class="k-sub">${(gas12/1000).toFixed(1)} TWh（石油他 ${(oth12/1000).toFixed(1)} TWh）</div></div>
    `;

    Plotly.newPlot('js-chart-1', [
      { x: dm.x, y: dm.c['太陽光_GWh'], name: '太陽光', type: 'bar', marker: { color: '#ff8c24' } },
      { x: dm.x, y: dm.c['風力_GWh'], name: '風力', type: 'bar', marker: { color: '#1fb574' } },
      { x: dm.x, y: dm.c['水力_GWh'], name: '水力', type: 'bar', marker: { color: '#3f74f6' } },
      { x: dm.x, y: dm.c['バイオマス_GWh'], name: 'バイオマス', type: 'bar', marker: { color: '#8a8f2a' } },
      { x: dm.x, y: dm.c['地熱他再エネ_GWh'], name: '地熱・他再エネ', type: 'bar', marker: { color: '#f06292' } },
      { x: dm.x, y: dm.c['原子力_GWh'], name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: dm.x, y: dm.c['石炭_GWh'], name: '石炭火力', type: 'bar', marker: { color: '#78716c' } },
      { x: dm.x, y: dm.c['ガス_GWh'], name: 'ガス火力', type: 'bar', marker: { color: '#ef4444' } },
      { x: dm.x, y: dm.c['その他火力_GWh'], name: '石油・その他火力', type: 'bar', marker: { color: '#991b1b' } },
      totalLine(dm.x, dm.c['総発電_GWh'], 'GWh', '総発電計', 1),
    ], baseLayout(`日本の月次 電源別 発電電力量推移（${dm.x[0]} 〜 ${dm.x[n-1]} / GWh）`, 'GWh / 月', 'stack'), { responsive: true });

    if (dy && dy.x.length) {
      const toT = col => (dy.c[col] || []).map(v => v === null ? null : Math.round(v / 100) / 10);
      Plotly.newPlot('js-chart-2', [
        { x: dy.x, y: toT('gen_太陽光_GWh'), name: '太陽光', type: 'bar', marker: { color: '#ff8c24' } },
        { x: dy.x, y: toT('gen_風力_GWh'), name: '風力', type: 'bar', marker: { color: '#1fb574' } },
        { x: dy.x, y: toT('gen_水力_GWh'), name: '水力', type: 'bar', marker: { color: '#3f74f6' } },
        { x: dy.x, y: toT('gen_バイオマス_GWh'), name: 'バイオマス', type: 'bar', marker: { color: '#8a8f2a' } },
        { x: dy.x, y: toT('gen_地熱他再エネ_GWh'), name: '地熱・他', type: 'bar', marker: { color: '#f06292' } },
        { x: dy.x, y: toT('gen_原子力_GWh'), name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
        { x: dy.x, y: toT('gen_石炭_GWh'), name: '石炭火力', type: 'bar', marker: { color: '#78716c' } },
        { x: dy.x, y: toT('gen_ガス_GWh'), name: 'ガス火力', type: 'bar', marker: { color: '#ef4444' } },
        { x: dy.x, y: toT('gen_その他火力_GWh'), name: '石油・他火力', type: 'bar', marker: { color: '#991b1b' } },
        totalLine(dy.x, toT('gen_総発電_GWh'), 'TWh', '総発電計', 1),
      ], baseLayout(`日本の年次 電源別 発電電力量推移（${dy.x[0]} 〜 ${dy.x[dy.x.length-1]}年 / TWh）`, 'TWh / 年', 'stack'), { responsive: true });
    }

    if (all.ep002_gen && all.ep002_gen.x.length) {
      $('js-chart-3-card').classList.remove('hidden');
      const ep = all.ep002_gen;
      const epCols = [['太陽光_GWh','太陽光','#ff8c24'],['風力_GWh','風力','#1fb574'],['水力_計_GWh','水力','#3f74f6'],['地熱_GWh','地熱','#f06292'],['原子力_GWh','原子力','#ffd43b'],['火力_計_GWh','火力計','#ff4f4f']];
      Plotly.newPlot('js-chart-3', [
        ...epCols.filter(([c]) => ep.c[c]).map(([c, nm, col]) => ({
          x: ep.x, y: ep.c[c], name: nm, type: 'bar', marker: { color: col }
        })),
        totalLine(ep.x, ep.c['合計_GWh'], 'GWh', '合計', 1),
      ], baseLayout(`電力調査統計 2-(1) 電気事業者 発電実績（公式月次 / GWh）`, 'GWh / 月', 'stack'), { responsive: true });
    }

    const tRows = [];
    for (let i = n - 1; i >= 0; i--) {
      const g = col => dm.c[col]?.[i];
      tRows.push([
        dm.x[i], fmt1(g('総発電_GWh')), fmt1(g('太陽光_GWh')), fmt1(g('風力_GWh')),
        fmt1(g('水力_GWh')), fmt1(g('バイオマス_GWh')), fmt1(g('原子力_GWh')),
        fmt1(g('石炭_GWh')), fmt1(g('ガス_GWh')), fmt1(g('その他火力_GWh')),
      ]);
    }
    renderJpTable(
      `月次 電源別発電電力量一覧（単位: GWh）`,
      ['年月','総発電','太陽光','風力','水力','バイオマス','原子力','石炭','ガス','石油・他火力'],
      tRows,
      '※資源エネルギー庁の電力調査統計 Excel（1-1 / 2-1）をローカルの sync_meti.bat で取り込むと、電気事業者別の公式月次グラフも併記されます。'
    );
    return;
  }

  // ── 4. 総合エネルギー統計：一次エネルギー供給・最終消費・電力化率 ──
  if (view === 'stte_energy') {
    const ds = sliceBySpan(all.stte, span);
    if (!ds || !ds.x.length) { $('js-info').textContent = '総合エネルギー統計データがありません。'; return; }
    STATE.lastJpCsv = { name: `stte_energy_${span}.csv`, ds };
    const lx = ds.x[ds.x.length - 1];
    const pTot = lastVal(ds, '一次_合計_PJ') || 0;
    const pFossil = (lastVal(ds, '一次_石炭_PJ') || 0) + (lastVal(ds, '一次_石油_PJ') || 0) + (lastVal(ds, '一次_天然ガス_PJ') || 0);
    const pNuc = lastVal(ds, '一次_原子力_PJ') || 0;
    const pRe = (lastVal(ds, '一次_水力_PJ') || 0) + (lastVal(ds, '一次_太陽光_PJ') || 0) + (lastVal(ds, '一次_風力_PJ') || 0) + (lastVal(ds, '一次_バイオマス_PJ') || 0) + (lastVal(ds, '一次_地熱_PJ') || 0);
    const fTot = lastVal(ds, '最終_合計_PJ') || 0;
    const eRate = lastVal(ds, '最終_電力化率_pct') || 0;

    $('js-info').innerHTML = `📌 <strong>出典: 資源エネルギー庁「総合エネルギー統計」（e-Stat 00551010 / ${ds.x[0]}〜${lx}年度）</strong> — 電力だけでなく、熱・運輸燃料を含めた日本全体のエネルギー構造（PJ＝ペタジュール）です。`;

    $('js-kpis').innerHTML = `
      <div class="kpi"><div class="k-label">一次エネルギー国内供給（${lx}年度）</div><div class="k-val">${fmt1(pTot)} PJ</div><div class="k-sub">化石燃料依存度 ${fmtPct(pFossil, pTot)}</div></div>
      <div class="kpi"><div class="k-label">再エネ一次供給</div><div class="k-val" style="color:#7cb342">${fmt1(pRe)} PJ</div><div class="k-sub">一次供給の ${fmtPct(pRe, pTot)}</div></div>
      <div class="kpi"><div class="k-label">原子力一次供給</div><div class="k-val" style="color:#ffd43b">${fmt1(pNuc)} PJ</div><div class="k-sub">一次供給の ${fmtPct(pNuc, pTot)}</div></div>
      <div class="kpi"><div class="k-label">最終エネルギー消費（${lx}年度）</div><div class="k-val">${fmt1(fTot)} PJ</div><div class="k-sub">うち電力 ${fmt1(lastVal(ds,'最終_電力_PJ'))} PJ</div></div>
      <div class="kpi"><div class="k-label">電力化率（最終消費）</div><div class="k-val" style="color:#00f5ff">${eRate.toFixed(1)}%</div><div class="k-sub">電化の進展指標</div></div>
    `;

    const xLab = ds.x.map(y => y + '年度');
    Plotly.newPlot('js-chart-1', [
      { x: xLab, y: ds.c['一次_太陽光_PJ'], name: '太陽光', type: 'bar', marker: { color: '#ff8c24' } },
      { x: xLab, y: ds.c['一次_風力_PJ'], name: '風力', type: 'bar', marker: { color: '#1fb574' } },
      { x: xLab, y: ds.c['一次_水力_PJ'], name: '水力', type: 'bar', marker: { color: '#3f74f6' } },
      { x: xLab, y: ds.c['一次_バイオマス_PJ'], name: 'バイオマス', type: 'bar', marker: { color: '#8a8f2a' } },
      { x: xLab, y: ds.c['一次_地熱_PJ'], name: '地熱', type: 'bar', marker: { color: '#f06292' } },
      { x: xLab, y: ds.c['一次_未活用_PJ'], name: '未活用エネルギー', type: 'bar', marker: { color: '#94a3b8' } },
      { x: xLab, y: ds.c['一次_原子力_PJ'], name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: xLab, y: ds.c['一次_天然ガス_PJ'], name: '天然ガス', type: 'bar', marker: { color: '#ef4444' } },
      { x: xLab, y: ds.c['一次_石炭_PJ'], name: '石炭', type: 'bar', marker: { color: '#78716c' } },
      { x: xLab, y: ds.c['一次_石油_PJ'], name: '石油', type: 'bar', marker: { color: '#7f1d1d' } },
      totalLine(xLab, ds.c['一次_合計_PJ'], 'PJ', '一次供給 合計', 1),
    ], baseLayout(`総合エネルギー統計：一次エネルギー国内供給推移（${ds.x[0]}〜${lx}年度 / PJ）`, 'PJ', 'stack'), { responsive: true });

    const lay2 = baseLayout(`最終エネルギー消費（部門別 PJ）と電力化率（%）`, 'PJ', 'stack');
    lay2.yaxis2 = { title: '電力化率 (%)', overlaying: 'y', side: 'right', showgrid: false, color: '#00f5ff', tickfont: { color: '#00f5ff' } };
    lay2.margin.r = 64;
    Plotly.newPlot('js-chart-2', [
      { x: xLab, y: ds.c['最終_企業事業所_PJ'], name: '企業・事業所他', type: 'bar', marker: { color: '#3b82f6' } },
      { x: xLab, y: ds.c['最終_運輸_PJ'], name: '運輸', type: 'bar', marker: { color: '#f59e0b' } },
      { x: xLab, y: ds.c['最終_家庭_PJ'], name: '家庭', type: 'bar', marker: { color: '#10b981' } },
      totalLine(xLab, ds.c['最終_合計_PJ'], 'PJ', '最終消費 合計', 1),
      { x: xLab, y: ds.c['最終_電力化率_pct'], name: '電力化率 (%)', type: 'scatter', mode: 'lines+markers', yaxis: 'y2', line: { color: '#00f5ff', width: 2.5 } },
    ], lay2, { responsive: true });

    const tRows = [];
    for (let i = ds.x.length - 1; i >= 0; i--) {
      const g = col => ds.c[col]?.[i];
      tRows.push([
        ds.x[i] + '年度', fmt1(g('一次_合計_PJ')), fmt1(g('一次_石油_PJ')), fmt1(g('一次_石炭_PJ')),
        fmt1(g('一次_天然ガス_PJ')), fmt1(g('一次_原子力_PJ')), fmt1(g('一次_水力_PJ')),
        fmt1(g('一次_太陽光_PJ')), fmt1(g('一次_バイオマス_PJ')), fmt1(g('最終_合計_PJ')),
        g('最終_電力化率_pct') !== null ? g('最終_電力化率_pct').toFixed(1) + '%' : '—',
      ]);
    }
    renderJpTable(
      `一次エネルギー国内供給・最終エネルギー消費一覧（単位: PJ / %）`,
      ['年度','一次計','石油','石炭','天然ガス','原子力','水力','太陽光','バイオマス','最終消費計','電力化率'],
      tRows, ''
    );
    return;
  }

  // ── 5. 総合エネルギー統計補足調査（電気事業者 発電端・所内用・送電端）──
  if (view === 'hosoku') {
    const ds = all.hosoku;
    if (!ds || !ds.x.length) { $('js-info').textContent = '補足調査データがありません。'; return; }
    STATE.lastJpCsv = { name: `hosoku_annual.csv`, ds };
    const lx = ds.x[ds.x.length - 1];
    const genTot = lastVal(ds, '発電端_計_GWh') || 0;
    const ownTot = lastVal(ds, '所内用_計_GWh') || 0;
    const sndTot = lastVal(ds, '送電端_計_GWh') || 0;
    const coal = lastVal(ds, '火力_石炭_GWh') || 0;
    const lng = lastVal(ds, '火力_LNG_GWh') || 0;
    const oil = lastVal(ds, '火力_石油_GWh') || 0;
    const nuc = lastVal(ds, '原子力_GWh') || 0;
    const bio = lastVal(ds, 'バイオマス_再掲_GWh') || 0;

    $('js-info').innerHTML = `📌 <strong>出典: 資源エネルギー庁「総合エネルギー統計補足調査（電気事業者の発電量内訳等調査）」（e-Stat 00551011 自動取得 / ${ds.x[0]}〜${lx}年度）</strong> — 電気事業者の<strong>発電端・所内用・送電端</strong>および燃料種別火力（石炭・LNG・石油等）とバイオマス・廃棄物（混焼含む再掲）の公式実績です。`;

    $('js-kpis').innerHTML = `
      <div class="kpi"><div class="k-label">発電端電力量 計（${lx}年度）</div><div class="k-val">${(genTot/1000).toFixed(1)} TWh</div><div class="k-sub">電気事業者合計</div></div>
      <div class="kpi"><div class="k-label">送電端電力量 計</div><div class="k-val" style="color:#00f5ff">${(sndTot/1000).toFixed(1)} TWh</div><div class="k-sub">所内用 ${(ownTot/1000).toFixed(1)} TWh（所内率 ${fmtPct(ownTot, genTot)}）</div></div>
      <div class="kpi"><div class="k-label">石炭火力（発電端）</div><div class="k-val" style="color:#a8a29e">${(coal/1000).toFixed(1)} TWh</div><div class="k-sub">発電端の ${fmtPct(coal, genTot)}</div></div>
      <div class="kpi"><div class="k-label">LNG火力（発電端）</div><div class="k-val" style="color:#ef4444">${(lng/1000).toFixed(1)} TWh</div><div class="k-sub">発電端の ${fmtPct(lng, genTot)}（石油 ${(oil/1000).toFixed(1)} TWh）</div></div>
      <div class="kpi"><div class="k-label">原子力（発電端）</div><div class="k-val" style="color:#ffd43b">${(nuc/1000).toFixed(1)} TWh</div><div class="k-sub">発電端の ${fmtPct(nuc, genTot)}</div></div>
      <div class="kpi"><div class="k-label">バイオマス（再掲・混焼含む）</div><div class="k-val" style="color:#8a8f2a">${(bio/1000).toFixed(1)} TWh</div><div class="k-sub">廃棄物再掲 ${(lastVal(ds,'廃棄物_再掲_GWh')/1000).toFixed(1)} TWh</div></div>
    `;

    const toT = col => (ds.c[col] || []).map(v => v === null ? null : Math.round(v / 100) / 10);
    const xLab = ds.x.map(y => y + '年度');
    const thUnbroken = ds.x.map((_, i) => {
      const hasSplit = ds.c['火力_石炭_GWh']?.[i] !== null && ds.c['火力_石炭_GWh']?.[i] !== undefined;
      const totTh = ds.c['火力_計_GWh']?.[i];
      return (!hasSplit && totTh !== null && totTh !== undefined) ? Math.round(totTh / 100) / 10 : null;
    });
    Plotly.newPlot('js-chart-1', [
      { x: xLab, y: toT('太陽光_GWh'), name: '太陽光（電気事業者）', type: 'bar', marker: { color: '#ff8c24' } },
      { x: xLab, y: toT('風力_GWh'), name: '風力', type: 'bar', marker: { color: '#1fb574' } },
      { x: xLab, y: toT('水力_一般_GWh'), name: '水力（一般）', type: 'bar', marker: { color: '#3f74f6' } },
      { x: xLab, y: toT('水力_揚水_GWh'), name: '水力（揚水）', type: 'bar', marker: { color: '#a78bfa' } },
      { x: xLab, y: toT('地熱_GWh'), name: '地熱', type: 'bar', marker: { color: '#f06292' } },
      { x: xLab, y: toT('原子力_GWh'), name: '原子力', type: 'bar', marker: { color: '#ffd43b' } },
      { x: xLab, y: thUnbroken, name: '火力（合計・2022年度以前）', type: 'bar', marker: { color: '#ff4f4f' } },
      { x: xLab, y: toT('火力_石炭_GWh'), name: '火力（石炭）', type: 'bar', marker: { color: '#78716c' } },
      { x: xLab, y: toT('火力_LNG_GWh'), name: '火力（LNG）', type: 'bar', marker: { color: '#ef4444' } },
      { x: xLab, y: toT('火力_石油_GWh'), name: '火力（石油）', type: 'bar', marker: { color: '#991b1b' } },
      { x: xLab, y: toT('火力_その他ガス_GWh'), name: '火力（その他ガス）', type: 'bar', marker: { color: '#fb7185' } },
      { x: xLab, y: toT('火力_その他_GWh'), name: '火力（その他・専焼バイオ等）', type: 'bar', marker: { color: '#8a8f2a' } },
      totalLine(xLab, toT('発電端_計_GWh'), 'TWh', '発電端 合計', 1),
    ], baseLayout(`補足調査：電気事業者 電源別 発電端電力量（${ds.x[0]}〜${lx}年度 / TWh）`, 'TWh', 'stack'), { responsive: true });

    const ownPct = ds.x.map((_, i) => {
      const g = ds.c['発電端_計_GWh']?.[i], o = ds.c['所内用_計_GWh']?.[i];
      return (g > 0 && o !== null) ? Math.round(o / g * 10000) / 100 : null;
    });
    const lay2 = baseLayout(`バイオマス・廃棄物（混焼含む再掲 TWh）と所内消費率（%）`, 'TWh', 'group');
    lay2.yaxis2 = { title: '所内消費率 (%)', overlaying: 'y', side: 'right', showgrid: false, color: '#00f5ff', tickfont: { color: '#00f5ff' } };
    lay2.margin.r = 64;
    Plotly.newPlot('js-chart-2', [
      { x: xLab, y: toT('バイオマス_再掲_GWh'), name: 'バイオマス（再掲 TWh）', type: 'bar', marker: { color: '#8a8f2a' } },
      { x: xLab, y: toT('廃棄物_再掲_GWh'), name: '廃棄物（再掲 TWh）', type: 'bar', marker: { color: '#94a3b8' } },
      { x: xLab, y: ownPct, name: '所内消費率 (%)', type: 'scatter', mode: 'lines+markers', yaxis: 'y2', line: { color: '#00f5ff', width: 2.2 } },
    ], lay2, { responsive: true });

    const tRows = [];
    for (let i = ds.x.length - 1; i >= 0; i--) {
      const g = col => ds.c[col]?.[i];
      tRows.push([
        ds.x[i] + '年度', fmt1(g('発電端_計_GWh')), fmt1(g('送電端_計_GWh')), fmt1(g('火力_石炭_GWh')),
        fmt1(g('火力_LNG_GWh')), fmt1(g('火力_石油_GWh')), fmt1(g('原子力_GWh')),
        fmt1(g('水力_一般_GWh')), fmt1(g('太陽光_GWh')), fmt1(g('風力_GWh')), fmt1(g('バイオマス_再掲_GWh')),
      ]);
    }
    renderJpTable(
      `補足調査：電気事業者 発電端・送電端一覧（単位: GWh）`,
      ['年度','発電端計','送電端計','石炭','LNG','石油','原子力','一般水力','太陽光','風力','バイオ(再掲)'],
      tRows,
      '※電気事業者対象の集計のため、住宅用太陽光などの自家用発電は含まれません（自家消費込み全体像は「総合エネルギー統計」ビューをご覧ください）。'
    );
  }
}

function downloadJpStatsCsv() {
  const cur = STATE.lastJpCsv;
  if (!cur || !cur.ds) return;
  const { name, ds } = cur;
  const cols = Object.keys(ds.c);
  const lines = [[ds.index_col, ...cols].join(',')];
  for (let i = 0; i < ds.x.length; i++) {
    lines.push([ds.x[i], ...cols.map(c => ds.c[c][i] ?? '')].join(','));
  }
  const blob = new Blob(['\uFEFF' + lines.join('\n')], { type: 'text/csv;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  a.click();
  URL.revokeObjectURL(a.href);
}

async function init() {
  STATE.meta = await fetchJson('data/meta.json');
  $('hdr-updated').textContent = `最終ビルド: ${STATE.meta.built_at_jst}`;

  const areaEntries = Object.entries(STATE.meta.areas);
  for (const selId of ['st-area', 'yr-area']) {
    $(selId).innerHTML = areaEntries.map(([k, v]) => `<option value="${k}">${v.name}</option>`).join('');
  }
  $('st-area').value = STATE.meta.areas.national ? 'national' : 'tepco';
  $('yr-area').value = STATE.meta.areas.tepco ? 'tepco' : areaEntries[0][0];

  const defaultCmp = new Set(['tepco', 'kepco', 'chubu', 'kyushu']);
  $('cmp-areas').innerHTML = areaEntries
    .filter(([k]) => k !== 'national')
    .map(([k, v]) => `<label><input type="checkbox" value="${k}" ${defaultCmp.has(k) ? 'checked' : ''}>${v.name}</label>`)
    .join('');

  const colOpts = STATE.meta.cols_order.map(c =>
    c === '需要'
      ? `<option value="需要">需要（平均）</option><option value="__dem_max__">需要（最大ピーク）</option>`
      : `<option value="${c}">${c}</option>`
  ).join('');
  $('cmp-col').innerHTML = colOpts;
  $('yr-col').innerHTML = colOpts;

  const refArea = STATE.meta.areas[$('st-area').value];
  const latestDate = refArea.last;
  const defaultFrom = addDays(latestDate, -30);

  $('st-from').value = defaultFrom;
  $('st-to').value = latestDate;
  $('cmp-from').value = addDays(latestDate, -60);
  $('cmp-to').value = latestDate;

  // 海外グリッドの地域プルダウン（グループ別）
  const ovRegions = STATE.meta.overseas?.regions || {};
  const byGroup = new Map();
  for (const [k, v] of Object.entries(ovRegions)) {
    if (!byGroup.has(v.group)) byGroup.set(v.group, []);
    byGroup.get(v.group).push([k, v]);
  }
  $('ov-region').innerHTML = Array.from(byGroup.entries()).map(([grp, items]) =>
    `<optgroup label="${grp}">` +
    items.map(([k, v]) => `<option value="${k}">${v.name}</option>`).join('') +
    '</optgroup>'
  ).join('');
  if (ovRegions.caiso) $('ov-region').value = 'caiso';

  // タブ切り替え
  let ovInitialized = false;
  let jsInitialized = false;
  document.querySelectorAll('.tab-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      const target = btn.dataset.tab;
      ['stack','compare','yearly','overseas','jpstats','status'].forEach(t => {
        $(`tab-${t}`).classList.toggle('hidden', t !== target);
      });
      if (target === 'compare') renderCompare();
      if (target === 'yearly') renderYearly();
      if (target === 'overseas') {
        if (!ovInitialized) { ovInitialized = true; onOverseasRegionChange(); }
        else renderOverseas();
      }
      if (target === 'jpstats') {
        if (!jsInitialized) { jsInitialized = true; renderJpStats(); }
        else renderJpStats();
      }
      if (target === 'status') renderStatus();
    });
  });

  $('js-view').addEventListener('change', renderJpStats);
  $('js-span').addEventListener('change', renderJpStats);
  $('js-run').addEventListener('click', renderJpStats);
  $('js-csv').addEventListener('click', downloadJpStatsCsv);

  // 海外プリセットボタン
  document.querySelectorAll('[data-ov-preset]').forEach(btn => {
    btn.addEventListener('click', () => {
      const rkey = $('ov-region').value;
      const info = STATE.meta.overseas?.regions?.[rkey];
      if (!info) return;
      const p = btn.dataset.ovPreset;
      const isCoarse = info.resolution === 'monthly' || info.resolution === 'yearly';
      $('ov-to').value = info.last;
      if (p === 'all' || isCoarse) {
        $('ov-from').value = p === 'all' ? info.first : (addDays(info.last, -Number(p)) < info.first ? info.first : addDays(info.last, -Number(p)));
        if (!isCoarse && $('ov-grain').value === 'fine') $('ov-grain').value = 'D';
      } else {
        const d = Number(p);
        const f = addDays(info.last, -d);
        $('ov-from').value = f < info.first ? info.first : f;
        if (d <= 7) $('ov-grain').value = 'fine';
        else if (d > 90 && $('ov-grain').value === 'fine') $('ov-grain').value = 'D';
      }
      renderOverseas();
    });
  });

  $('ov-region').addEventListener('change', onOverseasRegionChange);
  $('ov-run').addEventListener('click', renderOverseas);
  $('ov-grain').addEventListener('change', renderOverseas);
  $('ov-order').addEventListener('change', renderOverseas);
  $('ov-mode').addEventListener('change', renderOverseas);
  $('ov-price').addEventListener('change', renderOverseas);
  $('ov-csv').addEventListener('click', downloadOverseasCsv);

  // プリセットボタン
  document.querySelectorAll('[data-preset]').forEach(btn => {
    btn.addEventListener('click', () => {
      const p = btn.dataset.preset;
      const info = STATE.meta.areas[$('st-area').value];
      $('st-to').value = info.last;
      if (p === 'all') {
        $('st-from').value = info.first;
        if ($('st-grain').value === '30min') $('st-grain').value = 'D';
      } else {
        const d = Number(p);
        $('st-from').value = addDays(info.last, -d);
        if (d <= 7) $('st-grain').value = '30min';
        else if (d > 90 && $('st-grain').value === '30min') $('st-grain').value = 'D';
      }
      renderStack();
    });
  });

  $('st-run').addEventListener('click', renderStack);
  $('st-area').addEventListener('change', renderStack);
  $('st-grain').addEventListener('change', renderStack);
  $('st-order').addEventListener('change', renderStack);
  $('st-mode').addEventListener('change', renderStack);
  $('st-jepx').addEventListener('change', renderStack);
  $('st-jepx-type').addEventListener('change', renderStack);
  $('st-csv').addEventListener('click', downloadStackCsv);

  $('cmp-run').addEventListener('click', renderCompare);
  $('yr-run').addEventListener('click', renderYearly);
  $('yr-area').addEventListener('change', renderYearly);
  $('yr-col').addEventListener('change', renderYearly);
  $('yr-smooth').addEventListener('change', renderYearly);

  renderStatus();
  await renderStack();
}

window.addEventListener('DOMContentLoaded', () => {
  init().catch(e => {
    $('hdr-updated').textContent = '初期化エラー: ' + e.message;
  });
});
</script>
</body>
</html>
"""


def build_site(out_dir: Path, min_30min_ym: str | None = None) -> dict:
    out_dir = Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir = out_dir / 'data'
    data_dir.mkdir(parents=True, exist_ok=True)

    # 検索エンジン除けファイル
    (out_dir / 'robots.txt').write_text('User-agent: *\nDisallow: /\n', encoding='utf-8')
    (out_dir / '.nojekyll').write_text('', encoding='utf-8')
    (out_dir / 'index.html').write_text(INDEX_HTML, encoding='utf-8')

    print('JEPXデータ読み込み中...', flush=True)
    jepx_df = core.load_jepx()

    areas_meta = {}
    nat_frames = {}

    for key, name in core.AREA_NAMES.items():
        print(f'集計・JSON書き出し中: {name} ({key}) ...', flush=True)
        df = core.get_data(key, use_parquet=True)
        if df is None or df.empty:
            print(f'  ⚠ データなし: {key}', flush=True)
            continue
        info = _export_area_datasets(key, df, jepx_df, data_dir, min_30min_ym=min_30min_ym)
        info['name'] = name
        areas_meta[key] = info
        if key != 'okinawa':
            nat_frames[key] = df

    # 全国合計（沖縄除く）
    nat_df = core.national_total(nat_frames)
    if nat_df is None:
        print('  ⚠ 9エリアが揃わないため全国合計は出力しません', flush=True)
    else:
        print('集計・JSON書き出し中: 全国合計（沖縄除く） ...', flush=True)
        nat_info = _export_area_datasets('national', nat_df, jepx_df, data_dir, min_30min_ym=min_30min_ym, full_days_only=True)
        nat_info['name'] = '全国合計（沖縄除く）'
        lasts = {k: d['需要'].last_valid_index() for k, d in nat_frames.items()}
        behind = [core.AREA_NAMES[k] for k, t in lasts.items() if t < max(lasts.values()) - pd.Timedelta(days=1)]
        if behind:
            nat_info['note'] = (
                f"全国合計は9エリアのデータが揃う {nat_info['last_ts']} まで表示しています"
                f"（{'・'.join(behind)}のデータ待ち）。日次以上の粒度は1日分が揃った日までです。"
            )
        # 全国合計を先頭に配置
        ordered_areas = {'national': nat_info}
        ordered_areas.update(areas_meta)
        areas_meta = ordered_areas

    jepx_meta = None
    if jepx_df is not None and not jepx_df.empty:
        jepx_meta = {
            'first': jepx_df.index.min().strftime('%Y-%m-%d'),
            'last': jepx_df.index.max().strftime('%Y-%m-%d'),
            'last_ts': jepx_df.index.max().strftime('%Y-%m-%d %H:%M'),
            'rows': int(len(jepx_df)),
        }

    fetch_status = None
    status_file = core.SAVE_DIR / 'fetch_status.json'
    if status_file.exists():
        try:
            fetch_status = json.loads(status_file.read_text(encoding='utf-8'))
        except Exception:
            fetch_status = None

    print('海外グリッドデータ書き出し中...', flush=True)
    overseas_meta = _export_overseas_datasets(data_dir)

    print('日本公式統計・設備容量データ書き出し中...', flush=True)
    jp_stats_meta = _export_jp_stats_datasets(data_dir)

    meta = {
        'built_at_jst': core.now_jst().strftime('%Y-%m-%d %H:%M JST'),
        'areas': areas_meta,
        'cols_order': core.COLS_ORDER,
        'stack_colors': core.STACK_COLORS,
        'neg_real_cols': core.NEG_REAL_COLS,
        'neg_ctrl_cols': core.NEG_CTRL_COLS,
        'jepx': jepx_meta,
        'fetch_status': fetch_status,
        'overseas': overseas_meta,
        'jp_stats': jp_stats_meta,
    }
    _write_json(data_dir / 'meta.json', meta)

    total_files = sum(1 for _ in out_dir.rglob('*') if _.is_file())
    total_bytes = sum(p.stat().st_size for p in out_dir.rglob('*') if p.is_file())
    print(f'✅ 静的サイト生成完了: {out_dir.resolve()} ({total_files}ファイル / {total_bytes / (1024 * 1024):.2f} MB)', flush=True)
    return {'files': total_files, 'size_mb': round(total_bytes / (1024 * 1024), 2)}


def main():
    ap = argparse.ArgumentParser(description='GitHub Pages向け 静的検索ダッシュボード生成')
    ap.add_argument('--out', default='site', help='出力ディレクトリ（既定: site）')
    ap.add_argument('--min-30min-ym', default=None, help='30分値JSONを出力する開始年月 例: 2024-04（省略時は全期間）')
    args = ap.parse_args()
    build_site(Path(args.out), min_30min_ym=args.min_30min_ym)


if __name__ == '__main__':
    main()
