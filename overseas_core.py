"""
海外電力需給データ 共通取得・パースモジュール（Dash非依存）
==========================================================
以下の海外グリッドデータを統一スキーマ（日本版と共通の電源種別名・MW単位）で
データ消失保護マージ付きで power_data/overseas/ へ自動蓄積する。

対応データ源:
  1. CAISO Today's Outlook（APIキー不要・5分→30分値・大型蓄電池含む）
  2. ENTSO-E via Fraunhofer ISE Energy-Charts API（APIキー不要・15分〜1h値＋EUR/MWhスポット価格）
     - EU全体(eu), ドイツ(de), フランス(fr), スペイン(es)
  3. Ember Monthly Global CSV（APIキー不要・2016〜最新月の月次平均MW）
     - アフリカ主要6か国: 南アフリカ, ケニア, エジプト, モロッコ, ナイジェリア, チュニジア
     - 米国全体（月次フォールバック: EIAキー未設定でも全米の長期推移を表示可能）
  4. 米国 EIA API v2（環境変数 EIA_API_KEY 設定時に自動有効化・1時間値）
     - 全米(US48), PJM, ERCOT
  5. インド Grid-India 日報の15分値（APIキー不要・15分→30分値・2024-11〜）
     - 公式サイトは海外からの接続を拒否するため、日報を毎日収集・公開している
       Grid-Sentinel データセット（CC BY-SA 4.0）を利用する
  6. 韓国 KPX（韓国電力取引所）発電源別5分値（APIキー不要・5分→30分値）
  7. 英国 Elexon Insights（グレートブリテン・APIキー不要・30分値）
  ※ 中国・台湾・フィリピン・タイ・マレーシアは Ember 月次、インドネシアは Ember 年次
"""

from __future__ import annotations

import calendar
import html
import io
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

import power_core as core

OVERSEAS_DIR = core.SAVE_DIR / 'overseas'

# 統一CSV列（日本版の COLS_ORDER に対応＋海外スポット価格）
OVERSEAS_COLS = [
    '需要', '火力', '原子力', '水力', '太陽光', '風力', 'バイオマス', '地熱',
    '揚水発電', '揚水動力', '蓄電池放電', '蓄電池充電', '連系線移入', '連系線移出',
    'その他', '価格',
]

# 地域メタ定義
OVERSEAS_REGIONS = {
    # ── 米国 ──
    'caiso': {
        'name': '🇺🇸 CAISO（カリフォルニア）',
        'group': '米国',
        'source': 'caiso',
        'resolution': '30min',
        'tz_label': 'PT（米国太平洋時間）',
        'price_unit': None,
        'note': '5分値を30分平均化（大型蓄電池の充放電を含む）',
    },
    'us48': {
        'name': '🇺🇸 全米 US48（EIA・1時間値）',
        'group': '米国',
        'source': 'eia',
        'respondent': 'US48',
        'resolution': '1h',
        'tz_label': 'UTC',
        'price_unit': None,
        'note': 'EIA API v2（要無料 EIA_API_KEY）',
    },
    'pjm': {
        'name': '🇺🇸 PJM（米国東部・1時間値）',
        'group': '米国',
        'source': 'eia',
        'respondent': 'PJM',
        'resolution': '1h',
        'tz_label': 'UTC',
        'price_unit': None,
        'note': 'EIA API v2（要無料 EIA_API_KEY）',
    },
    'ercot': {
        'name': '🇺🇸 ERCOT（テキサス・1時間値）',
        'group': '米国',
        'source': 'eia',
        'respondent': 'ERCO',
        'resolution': '1h',
        'tz_label': 'UTC',
        'price_unit': None,
        'note': 'EIA API v2（要無料 EIA_API_KEY）',
    },
    'us_monthly': {
        'name': '🇺🇸 米国全体（月次・Ember）',
        'group': '米国',
        'source': 'ember',
        'ember_area': 'United States',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'Ember月次発電量(TWh)を月次平均MWに換算',
    },
    # ── 欧州 (ENTSO-E / Energy-Charts) ──
    'eu': {
        'name': '🇪🇺 EU全体（ENTSO-E）',
        'group': '欧州 ENTSO-E',
        'source': 'energy_charts',
        'country': 'eu',
        'bzn': None,
        'resolution': '1h',
        'tz_label': 'UTC',
        'price_unit': None,
        'note': 'Energy-Charts API（ENTSO-E集計）',
    },
    'de': {
        'name': '🇩🇪 ドイツ（ENTSO-E）',
        'group': '欧州 ENTSO-E',
        'source': 'energy_charts',
        'country': 'de',
        'bzn': 'DE-LU',
        'resolution': '30min',
        'tz_label': 'UTC',
        'price_unit': 'EUR/MWh',
        'note': '15分値を30分平均化＋前日スポット価格(DE-LU)',
    },
    'fr': {
        'name': '🇫🇷 フランス（ENTSO-E）',
        'group': '欧州 ENTSO-E',
        'source': 'energy_charts',
        'country': 'fr',
        'bzn': 'FR',
        'resolution': '30min',
        'tz_label': 'UTC',
        'price_unit': 'EUR/MWh',
        'note': '15分値を30分平均化＋前日スポット価格(FR)',
    },
    'es': {
        'name': '🇪🇸 スペイン（ENTSO-E）',
        'group': '欧州 ENTSO-E',
        'source': 'energy_charts',
        'country': 'es',
        'bzn': 'ES',
        'resolution': '30min',
        'tz_label': 'UTC',
        'price_unit': 'EUR/MWh',
        'note': '15分値を30分平均化＋前日スポット価格(ES)',
    },
    'uk': {
        'name': '🇬🇧 イギリス（グレートブリテン・Elexon）',
        'group': '欧州 ENTSO-E',
        'source': 'elexon',
        'resolution': '30min',
        'tz_label': 'UTC',
        'price_unit': None,
        'note': 'Contains BMRS data © Elexon Limited copyright and database right 2026。北アイルランドを除く。需要は系統需要に太陽光の推計を加えた値。配電網側の小規模な風力などは含まない',
    },
    'ua_cbpf': {
        'name': '🇺🇦 ウクライナ（ライブ越境潮流・ENTSO-E）',
        'group': '欧州 ENTSO-E',
        'source': 'cbpf_only',
        'country': 'ua',
        'resolution': '30min',
        'tz_label': 'UTC',
        'price_unit': None,
        'note': '戦時保安上の理由で国内電源別は非公開のため、隣接国（波・洪・羅・スロバキア・モルドバ）とのライブ物理潮流(MW)を表示',
    },
    'ua_monthly': {
        'name': '🇺🇦 ウクライナ（電源構成 2014〜2022・Ember月次）',
        'group': '欧州 ENTSO-E',
        'source': 'ember',
        'ember_area': 'Ukraine',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': '戦前〜2022年9月までの月次電源構成（原子力約55%＋火力＋水力＋再エネ）',
    },
    # ── アジア ──
    'in': {
        'name': '🇮🇳 インド（全国・30分値）',
        'group': 'アジア',
        'source': 'india_scada',
        'curtail': 'in',
        'resolution': '30min',
        'tz_label': 'IST（インド標準時 UTC+5:30）',
        'price_unit': None,
        'note': 'Grid-India日報の15分値を30分平均化。揚水は蓄電池を含む（2026-05〜）。計測が欠落した時間帯の発電は空欄。出典: NLDC/Grid-India、Grid-Sentinel（CC BY-SA 4.0、加工あり）',
    },
    'in_monthly': {
        'name': '🇮🇳 インド（月次・Ember）',
        'group': 'アジア',
        'source': 'ember',
        'ember_area': 'India',
        'other_renewables_col': 'その他',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'Ember月次発電量(TWh)を月次平均MWに換算（2019年〜）',
    },
    'kr': {
        'name': '🇰🇷 韓国（全国・30分値）',
        'group': 'アジア',
        'source': 'kpx',
        'resolution': '30min',
        'tz_label': 'KST（韓国標準時 UTC+9）',
        'price_unit': None,
        'note': '韓国電力取引所(KPX)の5分値を30分平均化。需要は公表値ではなく、発電合計から揚水・蓄電池の充電を引いた推計。太陽光は市場外（PPA・自家消費）のKPX推定値を含む。その他は燃料電池・バイオ等',
    },
    'kr_monthly': {
        'name': '🇰🇷 韓国（月次・Ember）',
        'group': 'アジア',
        'source': 'ember',
        'ember_area': 'South Korea',
        'other_renewables_col': 'その他',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'Ember月次発電量(TWh)を月次平均MWに換算（2019年〜）',
    },
    'cn_monthly': {
        'name': '🇨🇳 中国（月次・Ember）',
        'group': 'アジア',
        'source': 'ember',
        'ember_area': 'China',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'Ember月次発電量(TWh)を月次平均MWに換算（2016年〜）',
    },
    'tw_monthly': {
        'name': '🇹🇼 台湾（月次・Ember）',
        'group': 'アジア',
        'source': 'ember',
        'ember_area': 'Taiwan (China)',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'Ember月次発電量(TWh)を月次平均MWに換算（2000年〜）',
    },
    'ph_monthly': {
        'name': '🇵🇭 フィリピン（月次・Ember）',
        'group': 'アジア',
        'source': 'ember',
        'ember_area': 'The Philippines',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'Ember月次発電量(TWh)を月次平均MWに換算（2017年〜・地熱を含む）',
    },
    'th_monthly': {
        'name': '🇹🇭 タイ（月次・Ember）',
        'group': 'アジア',
        'source': 'ember',
        'ember_area': 'Thailand',
        'other_renewables_col': 'その他',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'Ember月次発電量(TWh)を月次平均MWに換算（2019年〜・隣国からの輸入が多い）',
    },
    'my_monthly': {
        'name': '🇲🇾 マレーシア（月次・Ember）',
        'group': 'アジア',
        'source': 'ember',
        'ember_area': 'Malaysia',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'Ember月次発電量(TWh)を月次平均MWに換算（2018年〜）',
    },
    'id_yearly': {
        'name': '🇮🇩 インドネシア（年次・Ember）',
        'group': 'アジア',
        'source': 'ember_yearly',
        'ember_area': 'Indonesia',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': 'Emberに月次データがないため年次のみ（2000年〜・地熱を含む）',
    },
    # ── アフリカ (Ember 月次: 主要6か国) ──
    'af_za': {
        'name': '🇿🇦 南アフリカ（月次・Ember）',
        'group': 'アフリカ',
        'source': 'ember',
        'ember_area': 'South Africa',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'アフリカ最大系統（243 TWh・石炭中心＋太陽光・風力拡大）',
    },
    'af_eg': {
        'name': '🇪🇬 エジプト（月次・Ember）',
        'group': 'アフリカ',
        'source': 'ember',
        'ember_area': 'Egypt',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'アフリカ2位・急増（242 TWh・5年+21%・ガス主体＋水力/再エネ）',
    },
    'af_ma': {
        'name': '🇲🇦 モロッコ（月次・Ember）',
        'group': 'アフリカ',
        'source': 'ember',
        'ember_area': 'Morocco',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': '石炭＋大型風力・太陽光の導入が急速進展（46 TWh・再エネ27%）',
    },
    'af_ng': {
        'name': '🇳🇬 ナイジェリア（月次・Ember）',
        'group': 'アフリカ',
        'source': 'ember',
        'ember_area': 'Nigeria',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': 'アフリカ最大人口・GDP主要国（46 TWh・ガス火力＋水力）',
    },
    'af_ke': {
        'name': '🇰🇪 ケニア（月次・Ember）',
        'group': 'アフリカ',
        'source': 'ember',
        'ember_area': 'Kenya',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': '世界有数の地熱・再エネ大国（15 TWh・再エネ91%・5年+27%）',
    },
    'af_tn': {
        'name': '🇹🇳 チュニジア（月次・Ember）',
        'group': 'アフリカ',
        'source': 'ember',
        'ember_area': 'Tunisia',
        'resolution': 'monthly',
        'tz_label': '月次平均',
        'price_unit': None,
        'note': '天然ガス中心＋再エネ導入期（23 TWh）',
    },
    # ── アフリカ (Ember 年次: GDP/需要大国・急成長・高再エネ比率 12か国) ──
    'af_dz': {
        'name': '🇩🇿 アルジェリア（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Algeria',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': 'アフリカ3位の電力・GDP大国（96 TWh・5年+18%・天然ガス99%）',
    },
    'af_ly': {
        'name': '🇱🇾 リビア（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Libya',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': '北アフリカ主要需要国（36 TWh・化石燃料中心）',
    },
    'af_et': {
        'name': '🇪🇹 エチオピア（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Ethiopia',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': 'アフリカ最速級の電力急成長＋再エネ100%（33 TWh・5年+114%・GERD水力＋風力）',
    },
    'af_gh': {
        'name': '🇬🇭 ガーナ（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Ghana',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': '西アフリカ急成長・GDP主要国（25 TWh・5年+42%・ガス＋水力37%）',
    },
    'af_mz': {
        'name': '🇲🇿 モザンビーク（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Mozambique',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': '南部アフリカの水力電力輸出拠点（20 TWh・再エネ84%）',
    },
    'af_zm': {
        'name': '🇿🇲 ザンビア（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Zambia',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': '高再エネ比率＋急成長（20 TWh・5年+34%・再エネ88%水力主体）',
    },
    'af_ao': {
        'name': '🇦🇴 アンゴラ（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Angola',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': '産油・GDP主要国だが水力中心で再エネ74%（16 TWh）',
    },
    'af_cd': {
        'name': '🇨🇩 コンゴ民主共和国（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Congo (DRC)',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': 'インガ水力発電所により再エネ比率ほぼ100%（14 TWh）',
    },
    'af_ci': {
        'name': '🇨🇮 コートジボワール（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': "Cote d'Ivoire",
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': '西アフリカ経済圏の電力ハブ（11 TWh・ガス＋水力30%）',
    },
    'af_tz': {
        'name': '🇹🇿 タンザニア（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Tanzania (the United Republic of)',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': '東アフリカ急成長国（9 TWh・5年+20%・ガス＋水力37%）',
    },
    'af_sn': {
        'name': '🇸🇳 セネガル（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Senegal',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': '西アフリカ最速成長・風力/太陽光急拡大（8 TWh・5年+41%・再エネ25%）',
    },
    'af_ug': {
        'name': '🇺🇬 ウガンダ（年次・Ember）',
        'group': 'アフリカ',
        'source': 'ember_yearly',
        'ember_area': 'Uganda',
        'resolution': 'yearly',
        'tz_label': '年次平均',
        'price_unit': None,
        'note': '急成長＋超高再エネ比率（6 TWh・5年+32%・再エネ97%）',
    },
}

# ENTSO-E 隣接国別クロスボーダー物理潮流(/cbpf)を取得する対象国
CBPF_COUNTRIES = ['de', 'fr', 'es', 'ua']


# ══════════════════════════════════════════════════════════
# 統一CSV 保護マージ保存・読み込み
# ══════════════════════════════════════════════════════════

def _safe_merge_df_to_csv(path: Path, new_df: pd.DataFrame, allowed_cols: list[str] | None = OVERSEAS_COLS) -> tuple[str, dict]:
    """統一スキーマ(DatetimeIndex)のDataFrameを既存CSVへ保護マージ保存する。
    既存の日時行が新データに無くても決して削除せず、有効値のある新行で追記・更新する。
    """
    if new_df is None or new_df.empty:
        return 'protected_empty', {'added': 0, 'updated': 0}

    new_df = new_df.copy()
    new_df = new_df[new_df.index.notna()]
    new_df = new_df.dropna(how='all')
    if new_df.empty:
        return 'protected_empty', {'added': 0, 'updated': 0}

    if allowed_cols is not None:
        use_cols = [c for c in allowed_cols if c in new_df.columns]
        new_df = new_df[use_cols]
    new_df = new_df.sort_index()
    new_df = new_df[~new_df.index.duplicated(keep='last')]

    if path.exists() and path.stat().st_size > 20:
        try:
            old_df = pd.read_csv(path, index_col=0, parse_dates=True, encoding='utf-8-sig')
            old_df = old_df[old_df.index.notna()].sort_index()
            old_df = old_df[~old_df.index.duplicated(keep='last')]
        except Exception:
            old_df = pd.DataFrame()
    else:
        old_df = pd.DataFrame()

    if old_df.empty:
        out_df = new_df.round(2)
        out_df.index.name = 'DATETIME'
        buf = io.StringIO()
        out_df.to_csv(buf, lineterminator='\n')
        core._atomic_write_text(path, buf.getvalue(), encoding='utf-8-sig')
        return 'new', {'added': int(len(out_df)), 'updated': 0}

    if allowed_cols is not None:
        all_cols = [c for c in allowed_cols if c in set(old_df.columns) | set(new_df.columns)]
    else:
        all_cols = list(dict.fromkeys(list(old_df.columns) + list(new_df.columns)))
    old_aligned = old_df.reindex(columns=all_cols)
    new_aligned = new_df.reindex(columns=all_cols)

    # new_aligned の非NaN値で old_aligned を上書きしつつ、oldのみにある行は必ず保持する
    merged = new_aligned.combine_first(old_aligned).sort_index()
    merged = merged[~merged.index.duplicated(keep='last')].round(2)
    merged.index.name = 'DATETIME'

    old_cmp = old_aligned.reindex(index=merged.index).round(2)
    added = int(len(merged.index.difference(old_df.index)))
    # 値の変化有無をチェック
    changed_mask = (merged.fillna(-999999.123) != old_cmp.fillna(-999999.123)).any(axis=1)
    total_changed = int(changed_mask.sum())
    if total_changed == 0 and len(merged) == len(old_df):
        return 'unchanged', {'added': 0, 'updated': 0}

    buf = io.StringIO()
    merged.to_csv(buf, lineterminator='\n')
    core._atomic_write_text(path, buf.getvalue(), encoding='utf-8-sig')
    return 'updated', {'added': added, 'updated': max(0, total_changed - added)}


def _save_monthly_partitioned(region: str, df: pd.DataFrame, subdir: Path | None = None, allowed_cols=OVERSEAS_COLS) -> dict:
    """高解像度DataFrameを月別保護マージ保存。"""
    if df is None or df.empty:
        return {'new': 0, 'updated': 0, 'unchanged': 0}
    rdir = subdir if subdir is not None else (OVERSEAS_DIR / region)
    rdir.mkdir(parents=True, exist_ok=True)
    res = {'new': 0, 'updated': 0, 'unchanged': 0}
    for ym, grp in df.groupby(df.index.strftime('%Y-%m')):
        st, _ = _safe_merge_df_to_csv(rdir / f'{ym}.csv', grp, allowed_cols=allowed_cols)
        if st == 'new':
            res['new'] += 1
        elif st == 'updated':
            res['updated'] += 1
        else:
            res['unchanged'] += 1
    return res


def load_overseas_cbpf(country: str) -> pd.DataFrame | None:
    """保存済みのENTSO-E隣接国別クロスボーダー物理潮流(MW)を読み込む。"""
    rdir = OVERSEAS_DIR / 'cbpf' / country
    if not rdir.exists():
        return None
    files = sorted(rdir.glob('*.csv'))
    if not files:
        return None
    dfs = []
    for p in files:
        try:
            d = pd.read_csv(p, index_col=0, parse_dates=True, encoding='utf-8-sig')
            if not d.empty:
                dfs.append(d)
        except Exception:
            continue
    if not dfs:
        return None
    df_all = pd.concat(dfs).sort_index()
    df_all = df_all[~df_all.index.duplicated(keep='last')]
    return df_all[df_all.index.notna()].dropna(how='all')


def load_overseas_region(region: str) -> pd.DataFrame | None:
    """保存済みの海外地域CSVをすべて読み込んで統一DataFrameとして返す。"""
    info = OVERSEAS_REGIONS.get(region)
    if not info:
        return None
    if info['source'] == 'cbpf_only':
        return load_overseas_cbpf(info['country'])
    if info['source'] in ('ember', 'ember_yearly'):
        folder = 'ember' if info['source'] == 'ember' else 'ember_yearly'
        p = OVERSEAS_DIR / folder / f'{region}.csv'
        if not p.exists():
            return None
        try:
            df = pd.read_csv(p, index_col=0, parse_dates=True, encoding='utf-8-sig')
            return df[df.index.notna()].dropna(how='all').sort_index()
        except Exception:
            return None

    rdir = OVERSEAS_DIR / region
    if not rdir.exists():
        return None
    files = sorted(rdir.glob('*.csv'))
    if not files:
        return None
    dfs = []
    for p in files:
        try:
            d = pd.read_csv(p, index_col=0, parse_dates=True, encoding='utf-8-sig')
            if not d.empty:
                dfs.append(d)
        except Exception:
            continue
    if not dfs:
        return None
    df_all = pd.concat(dfs).sort_index()
    df_all = df_all[~df_all.index.duplicated(keep='last')]
    return df_all[df_all.index.notna()].dropna(how='all')


# ══════════════════════════════════════════════════════════
# 1. CAISO Today's Outlook（APIキー不要・5分→30分値）
# ══════════════════════════════════════════════════════════

def _fetch_caiso_day(target_date: date, is_today: bool, sess: requests.Session) -> pd.DataFrame | None:
    if is_today:
        u_fuel = f'https://www.caiso.com/outlook/current/fuelsource.csv?_={int(time.time())}'
        u_dem = f'https://www.caiso.com/outlook/current/demand.csv?_={int(time.time())}'
    else:
        ymd = target_date.strftime('%Y%m%d')
        u_fuel = f'https://www.caiso.com/outlook/history/{ymd}/fuelsource.csv'
        u_dem = f'https://www.caiso.com/outlook/history/{ymd}/demand.csv'

    r_f = core._request_with_retry('GET', u_fuel, headers=core.DL_HEADERS, timeout=30, max_retries=2, session=sess)
    if not core._is_valid_csv(r_f.text):
        return None
    df_f = pd.read_csv(io.StringIO(r_f.text))
    if 'Time' not in df_f.columns:
        return None

    # 24:00 や 00:00 の重複末尾行を安全に処理
    df_f = df_f[df_f['Time'].astype(str).str.match(r'^\d{1,2}:\d{2}$', na=False)].copy()
    if df_f.empty:
        return None
    # 末尾に翌日00:00が重複している場合は除外
    if len(df_f) > 1 and str(df_f.iloc[-1]['Time']).strip() == '00:00':
        df_f = df_f.iloc[:-1]
    base_str = target_date.strftime('%Y-%m-%d')
    df_f['_dt'] = pd.to_datetime(base_str + ' ' + df_f['Time'].astype(str).str.strip(), errors='coerce')
    df_f = df_f[df_f['_dt'].notna()].set_index('_dt').drop(columns=['Time'], errors='ignore')
    for c in df_f.columns:
        df_f[c] = pd.to_numeric(df_f[c], errors='coerce')

    # 需要CSVも取得（取れなくても電源合計で代替せずNaNのまま許容）
    dem_s = None
    try:
        r_d = core._request_with_retry('GET', u_dem, headers=core.DL_HEADERS, timeout=30, max_retries=2, session=sess)
        if core._is_valid_csv(r_d.text):
            df_d = pd.read_csv(io.StringIO(r_d.text))
            if 'Time' in df_d.columns and 'Current demand' in df_d.columns:
                df_d = df_d[df_d['Time'].astype(str).str.match(r'^\d{1,2}:\d{2}$', na=False)].copy()
                if len(df_d) > 1 and str(df_d.iloc[-1]['Time']).strip() == '00:00':
                    df_d = df_d.iloc[:-1]
                df_d['_dt'] = pd.to_datetime(base_str + ' ' + df_d['Time'].astype(str).str.strip(), errors='coerce')
                df_d = df_d[df_d['_dt'].notna()].set_index('_dt')
                dem_s = pd.to_numeric(df_d['Current demand'], errors='coerce')
    except Exception:
        pass

    out = pd.DataFrame(index=df_f.index)
    if dem_s is not None:
        out['需要'] = dem_s.reindex(df_f.index)
    out['火力'] = df_f[[c for c in ('Natural Gas', 'Coal') if c in df_f.columns]].sum(axis=1, min_count=1)
    if 'Nuclear' in df_f.columns:
        out['原子力'] = df_f['Nuclear']
    hydro_cols = [c for c in ('Large Hydro', 'Small hydro') if c in df_f.columns]
    if hydro_cols:
        out['水力'] = df_f[hydro_cols].sum(axis=1, min_count=1)
    if 'Solar' in df_f.columns:
        out['太陽光'] = df_f['Solar'].clip(lower=0)
    if 'Wind' in df_f.columns:
        out['風力'] = df_f['Wind'].clip(lower=0)
    bio_cols = [c for c in ('Biomass', 'Biogas') if c in df_f.columns]
    if bio_cols:
        out['バイオマス'] = df_f[bio_cols].sum(axis=1, min_count=1)
    if 'Geothermal' in df_f.columns:
        out['地熱'] = df_f['Geothermal']
    if 'Batteries' in df_f.columns:
        out['蓄電池放電'] = df_f['Batteries'].clip(lower=0)
        out['蓄電池充電'] = df_f['Batteries'].clip(upper=0)
    if 'Imports' in df_f.columns:
        out['連系線移入'] = df_f['Imports'].clip(lower=0)
        out['連系線移出'] = df_f['Imports'].clip(upper=0)
    if 'Other' in df_f.columns:
        out['その他'] = df_f['Other']

    # 5分値 → 30分平均に揃える
    out_30 = out.resample('30min').mean().dropna(how='all')
    # 需要が欠損している行があれば供給合計で補完せずそのまま（通常はCurrent demandが入る）
    return out_30


def fetch_caiso(days_back: int = 10, initial_days: int = 35, log_cb=None) -> dict:
    """CAISO Today's Outlookから直近N日分を取得し30分値で月別保存する。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    # 米国太平洋時間(UTC-8)基準の今日
    pt_today = (datetime.now(timezone.utc) - timedelta(hours=8)).date()
    saved = load_overseas_region('caiso')
    if saved is None or saved.empty:
        lookback = initial_days
    else:
        # 取得できない日が続いた後は、保存済みの最終日までさかのぼる
        last_pt = (saved.index.max() - timedelta(hours=8)).date()
        lookback = max(days_back, (pt_today - last_pt).days + 1)
    sess = requests.Session()
    parts = []
    errors = 0
    try:
        for delta in range(lookback - 1, -1, -1):
            td = pt_today - timedelta(days=delta)
            is_today = (delta == 0)
            try:
                d = _fetch_caiso_day(td, is_today=is_today, sess=sess)
                if d is not None and not d.empty:
                    parts.append(d)
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else 0
                if code != 404:
                    errors += 1
                    log(f'[CAISO] {td} ❌ HTTP {code}')
            except Exception as e:
                errors += 1
                log(f'[CAISO] {td} ❌ {str(e)[:80]}')
            time.sleep(0.25)
    finally:
        sess.close()

    if not parts:
        log('[CAISO] ⚠ 取得データなし')
        return {'status': 'error', 'errors': errors}

    df_all = pd.concat(parts).sort_index()
    df_all = df_all[~df_all.index.duplicated(keep='last')]
    res = _save_monthly_partitioned('caiso', df_all)
    log(f'[CAISO] ✅ 保存完了 (新規{res["new"]}月 更新{res["updated"]}月 変更なし{res["unchanged"]}月 / {len(df_all)}行)')
    return {'status': 'ok', **res, 'rows': int(len(df_all)), 'errors': errors}


# ══════════════════════════════════════════════════════════
# 2. ENTSO-E via Energy-Charts API（APIキー不要・15分〜1h値＋価格）
# ══════════════════════════════════════════════════════════

def _fetch_energy_charts_region(
    region: str,
    country: str,
    bzn: str | None,
    resolution: str,
    start_d: date,
    end_d: date,
    sess: requests.Session,
) -> pd.DataFrame | None:
    u = f'https://api.energy-charts.info/public_power?country={country}&start={start_d:%Y-%m-%d}&end={end_d:%Y-%m-%d}'
    r = core._request_with_retry('GET', u, headers=core.DL_HEADERS, timeout=45, max_retries=3, session=sess)
    j = r.json()
    ts_list = j.get('unix_seconds') or []
    ptypes = j.get('production_types') or []
    if not ts_list or not ptypes:
        return None

    idx = pd.to_datetime(ts_list, unit='s', utc=True).tz_localize(None)
    raw = pd.DataFrame(index=idx)
    for item in ptypes:
        name = item.get('name', '')
        vals = item.get('data') or []
        if len(vals) == len(idx):
            raw[name] = pd.to_numeric(vals, errors='coerce')

    def _sum_cols(names: list[str]) -> pd.Series | None:
        hit = [c for c in names if c in raw.columns]
        if not hit:
            return None
        return raw[hit].sum(axis=1, min_count=1)

    out = pd.DataFrame(index=idx)
    if 'Load' in raw.columns:
        out['需要'] = raw['Load']
    fossil = _sum_cols([
        'Fossil brown coal / lignite', 'Fossil hard coal', 'Fossil oil',
        'Fossil gas', 'Fossil coal-derived gas', 'Fossil peat', 'Fossil oil shale',
    ])
    if fossil is not None:
        out['火力'] = fossil
    if 'Nuclear' in raw.columns:
        out['原子力'] = raw['Nuclear']
    hydro = _sum_cols(['Hydro Run-of-River', 'Hydro water reservoir'])
    if hydro is not None:
        out['水力'] = hydro
    if 'Solar' in raw.columns:
        out['太陽光'] = raw['Solar'].clip(lower=0)
    wind = _sum_cols(['Wind onshore', 'Wind offshore'])
    if wind is not None:
        out['風力'] = wind.clip(lower=0)
    if 'Biomass' in raw.columns:
        out['バイオマス'] = raw['Biomass']
    if 'Geothermal' in raw.columns:
        out['地熱'] = raw['Geothermal']
    if 'Hydro pumped storage' in raw.columns:
        out['揚水発電'] = raw['Hydro pumped storage'].clip(lower=0)
    if 'Hydro pumped storage consumption' in raw.columns:
        out['揚水動力'] = -raw['Hydro pumped storage consumption'].abs()
    if 'Battery' in raw.columns:
        out['蓄電池放電'] = raw['Battery'].clip(lower=0)
    if 'Battery Consumption' in raw.columns:
        out['蓄電池充電'] = -raw['Battery Consumption'].abs()
    if 'Cross border electricity trading' in raw.columns:
        cb = raw['Cross border electricity trading']
        out['連系線移入'] = cb.clip(lower=0)
        out['連系線移出'] = cb.clip(upper=0)
    other = _sum_cols(['Others', 'Waste', 'Other renewables'])
    if other is not None:
        out['その他'] = other

    # スポット価格（EUR/MWh）も取得
    if bzn:
        time.sleep(1.0)
        try:
            up = f'https://api.energy-charts.info/price?bzn={bzn}&start={start_d:%Y-%m-%d}&end={end_d:%Y-%m-%d}'
            rp = core._request_with_retry('GET', up, headers=core.DL_HEADERS, timeout=45, max_retries=2, session=sess)
            jp = rp.json()
            pts_p = jp.get('unix_seconds') or []
            pvals = jp.get('price') or []
            if pts_p and len(pts_p) == len(pvals):
                p_idx = pd.to_datetime(pts_p, unit='s', utc=True).tz_localize(None)
                p_s = pd.Series(pd.to_numeric(pvals, errors='coerce'), index=p_idx)
                p_s = p_s[~p_s.index.duplicated(keep='last')]
                # 15分・30分・1時間差を吸収するためリサンプル後に結合
                freq = '30min' if resolution == '30min' else '1h'
                out = out.resample(freq).mean()
                out['価格'] = p_s.resample(freq).mean().reindex(out.index)
                return out.dropna(how='all')
        except Exception:
            pass

    freq = '30min' if resolution == '30min' else '1h'
    return out.resample(freq).mean().dropna(how='all')


# Energy-Chartsが応答しないとき、残りの国でもタイムアウトを待ち続けて全体が止まるのを防ぐ
_energy_charts_down = False


def _mark_energy_charts_down(e: Exception) -> None:
    global _energy_charts_down
    if isinstance(e, (requests.ConnectionError, requests.Timeout)):
        _energy_charts_down = True


CATCHUP_CHUNK_DAYS = 30
# 価格や需要の列だけが途絶えた場合にさかのぼる上限（配信終了時に毎回全期間を取り直さないため）
CATCHUP_COLUMN_LOOKBACK_DAYS = 60


def _catchup_ranges(saved: pd.DataFrame | None, today: date, days_back: int, initial_days: int,
                    watch_col: str = '価格') -> list[tuple[date, date]]:
    """取得する期間を古い順に返す。取得元が長く止まっていた場合は、保存済みの最終日までさかのぼる。"""
    if saved is None or saved.empty:
        start = today - timedelta(days=initial_days)
    else:
        start = min(today - timedelta(days=days_back), saved.index.max().date())
        col_last = saved[watch_col].last_valid_index() if watch_col in saved.columns else None
        if col_last is not None:
            start = min(start, max(col_last.date(), today - timedelta(days=CATCHUP_COLUMN_LOOKBACK_DAYS)))
    ranges = []
    while start <= today:
        end = min(start + timedelta(days=CATCHUP_CHUNK_DAYS - 1), today)
        ranges.append((start, end))
        start = end + timedelta(days=1)
    return ranges


def fetch_energy_charts(days_back: int = 10, initial_days: int = 60, log_cb=None) -> dict:
    """ENTSO-E主要国（EU/DE/FR/ES）をEnergy-Charts APIから取得して月別保存。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    utc_today = datetime.now(timezone.utc).date()
    sess = requests.Session()
    results = {}
    try:
        for region, cfg in OVERSEAS_REGIONS.items():
            if cfg['source'] != 'energy_charts':
                continue
            if _energy_charts_down:
                log(f'[ENTSO-E:{region.upper()}] ⏭ 取得元が応答しないため省略')
                results[region] = {'status': 'error', 'detail': '取得元が応答しないため省略'}
                continue
            ranges = _catchup_ranges(load_overseas_region(region), utc_today, days_back, initial_days)
            log(f'[ENTSO-E:{region.upper()}] 取得中 ({ranges[0][0]} 〜 {ranges[-1][1]}) ...')
            totals = {'new': 0, 'updated': 0, 'unchanged': 0}
            rows = 0
            try:
                # 古い順に保存し、途中で失敗したら止める（次回は保存できた所から続きを取る）
                for k, (start_d, end_d) in enumerate(ranges):
                    if k:
                        time.sleep(2.0)
                    df = _fetch_energy_charts_region(
                        region, cfg['country'], cfg.get('bzn'), cfg['resolution'],
                        start_d, end_d, sess,
                    )
                    if df is None or df.empty:
                        continue
                    res = _save_monthly_partitioned(region, df)
                    for t in totals:
                        totals[t] += res[t]
                    rows += len(df)
                if rows:
                    log(f'[ENTSO-E:{region.upper()}] ✅ 保存 (新規{totals["new"]}月 更新{totals["updated"]}月 変更なし{totals["unchanged"]}月)')
                    results[region] = {'status': 'ok', **totals, 'rows': rows}
                else:
                    log(f'[ENTSO-E:{region.upper()}] ⚠ データなし')
                    results[region] = {'status': 'empty'}
            except Exception as e:
                log(f'[ENTSO-E:{region.upper()}] ❌ {str(e)[:100]}')
                results[region] = {'status': 'error', 'detail': str(e)[:100]}
                _mark_energy_charts_down(e)
            # Energy-Chartsのレート制限に配慮して適度に待機
            time.sleep(2.0)
    finally:
        sess.close()
    return results


def fetch_energy_charts_cbpf(days_back: int = 10, initial_days: int = 35, log_cb=None) -> dict:
    """ENTSO-E 隣接国別クロスボーダー物理潮流(/cbpf)を取得し MW 単位の30分値で保存。
    正の値=輸入(他国→自国)、負の値=輸出(自国→他国)。
    """
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    utc_today = datetime.now(timezone.utc).date()
    sess = requests.Session()
    results = {}
    try:
        for cc in CBPF_COUNTRIES:
            if _energy_charts_down:
                log(f'[ENTSO-E潮流:{cc.upper()}] ⏭ 取得元が応答しないため省略')
                results[cc] = {'status': 'error', 'detail': '取得元が応答しないため省略'}
                continue
            rdir = OVERSEAS_DIR / 'cbpf' / cc
            ranges = _catchup_ranges(load_overseas_cbpf(cc), utc_today, days_back, initial_days)
            log(f'[ENTSO-E潮流:{cc.upper()}] 取得中 ({ranges[0][0]} 〜 {ranges[-1][1]}) ...')
            totals = {'new': 0, 'updated': 0, 'unchanged': 0}
            rows = 0
            try:
                for k, (start_d, end_d) in enumerate(ranges):
                    if k:
                        time.sleep(1.5)
                    u = f'https://api.energy-charts.info/cbpf?country={cc}&start={start_d:%Y-%m-%d}&end={end_d:%Y-%m-%d}'
                    r = core._request_with_retry('GET', u, headers=core.DL_HEADERS, timeout=45, max_retries=3, session=sess)
                    j = r.json()
                    ts_list = j.get('unix_seconds') or []
                    countries = j.get('countries') or []
                    if not ts_list or not countries:
                        continue
                    unit = str(j.get('unit') or 'GW').lower()
                    scale = 1000.0 if 'gw' in unit else 1.0
                    idx = pd.to_datetime(ts_list, unit='s', utc=True).tz_localize(None)
                    df = pd.DataFrame(index=idx)
                    for item in countries:
                        cname = str(item.get('name', '')).strip()
                        vals = item.get('data') or []
                        if cname and len(vals) == len(idx):
                            df[cname] = pd.to_numeric(vals, errors='coerce') * scale
                    df_30 = df.resample('30min').mean().dropna(how='all')
                    res = _save_monthly_partitioned(cc, df_30, subdir=rdir, allowed_cols=None)
                    for t in totals:
                        totals[t] += res[t]
                    rows += len(df_30)
                if rows:
                    log(f'[ENTSO-E潮流:{cc.upper()}] ✅ 保存 (新規{totals["new"]}月 更新{totals["updated"]}月 変更なし{totals["unchanged"]}月 / {rows}行)')
                    results[cc] = {'status': 'ok', **totals, 'rows': rows}
                else:
                    results[cc] = {'status': 'empty'}
            except Exception as e:
                log(f'[ENTSO-E潮流:{cc.upper()}] ❌ {str(e)[:100]}')
                results[cc] = {'status': 'error', 'detail': str(e)[:100]}
                _mark_energy_charts_down(e)
            time.sleep(1.5)
    finally:
        sess.close()
    return results


# ══════════════════════════════════════════════════════════
# 3. Ember Monthly / Yearly Global CSV（アフリカ18か国＋米国・ウクライナ・APIキー不要）
# ══════════════════════════════════════════════════════════

EMBER_MONTHLY_URL = 'https://files.ember-energy.org/public-downloads/generation/outputs/release_generation_monthly_global.csv'
EMBER_YEARLY_URL = 'https://files.ember-energy.org/public-downloads/generation/outputs/release_generation_yearly_global.csv'


def fetch_ember_monthly(log_cb=None) -> dict:
    """Ember公式グローバル月次CSVからアフリカ6か国＋米国月次を抽出し、
    月次平均MW（= TWh × 10^6 ÷ (日数×24)）に変換して保護マージ保存する。
    """
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    target_map = {
        cfg['ember_area']: region
        for region, cfg in OVERSEAS_REGIONS.items()
        if cfg['source'] == 'ember'
    }
    log(f'[Ember] 月次グローバルCSV取得中 ({len(target_map)}地域対象) ...')
    try:
        r = core._request_with_retry('GET', EMBER_MONTHLY_URL, headers=core.DL_HEADERS, timeout=90, max_retries=3)
        df = pd.read_csv(
            io.BytesIO(r.content),
            usecols=['Area', 'Date', 'Electricity source', 'Generation (TWh)'],
        )
    except Exception as e:
        log(f'[Ember] ❌ ダウンロード失敗: {str(e)[:100]}')
        return {'status': 'error', 'detail': str(e)[:100]}

    df = df[df['Area'].isin(target_map.keys())].copy()
    df['Generation (TWh)'] = pd.to_numeric(df['Generation (TWh)'], errors='coerce')

    ember_dir = OVERSEAS_DIR / 'ember'
    ember_dir.mkdir(parents=True, exist_ok=True)
    results = {}

    for area_name, region in target_map.items():
        sub = df[df['Area'] == area_name]
        if sub.empty:
            results[region] = {'status': 'empty'}
            continue
        piv = sub.pivot_table(
            index='Date', columns='Electricity source', values='Generation (TWh)', aggfunc='first'
        )
        piv.index = pd.to_datetime(piv.index, errors='coerce')
        piv = piv[piv.index.notna()].sort_index()
        # TWh → 当月平均MW 換算係数: 1e6 / (days_in_month * 24)
        hours = pd.Series(
            [calendar.monthrange(ts.year, ts.month)[1] * 24.0 for ts in piv.index],
            index=piv.index,
        )
        mw = piv.mul(1e6).div(hours, axis=0)

        out = pd.DataFrame(index=mw.index)
        if 'Demand' in mw.columns:
            out['需要'] = mw['Demand']
        elif 'Total generation' in mw.columns:
            out['需要'] = mw['Total generation']

        fossil_cols = [c for c in ('Coal', 'Gas', 'Other fossil') if c in mw.columns]
        if fossil_cols:
            out['火力'] = mw[fossil_cols].sum(axis=1, min_count=1)
        if 'Nuclear' in mw.columns:
            out['原子力'] = mw['Nuclear']
        if 'Hydro' in mw.columns:
            out['水力'] = mw['Hydro']
        if 'Solar' in mw.columns:
            out['太陽光'] = mw['Solar']
        if 'Wind' in mw.columns:
            out['風力'] = mw['Wind']
        if 'Bioenergy' in mw.columns:
            out['バイオマス'] = mw['Bioenergy']
        if 'Other renewables' in mw.columns:
            # ケニア等では地熱が Other renewables に分類される
            out[OVERSEAS_REGIONS[region].get('other_renewables_col', '地熱')] = mw['Other renewables']
        if 'Net imports' in mw.columns:
            ni = mw['Net imports']
            out['連系線移入'] = ni.clip(lower=0)
            out['連系線移出'] = ni.clip(upper=0)

        st, detail = _safe_merge_df_to_csv(ember_dir / f'{region}.csv', out)
        log(f'[Ember:{region}] {area_name} → {st} ({len(out)}か月)')
        results[region] = {'status': st, 'months': int(len(out)), **detail}

    return results


def fetch_ember_yearly(log_cb=None) -> dict:
    """Ember公式グローバル年次CSVからアフリカ主要12か国を抽出し、
    年次平均MW（= TWh × 10^6 ÷ (年間日数×24)）に変換して保護マージ保存する。
    """
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    target_map = {
        cfg['ember_area']: region
        for region, cfg in OVERSEAS_REGIONS.items()
        if cfg['source'] == 'ember_yearly'
    }
    if not target_map:
        return {}
    log(f'[Ember年次] グローバル年次CSV取得中 ({len(target_map)}地域対象) ...')
    try:
        r = core._request_with_retry('GET', EMBER_YEARLY_URL, headers=core.DL_HEADERS, timeout=90, max_retries=3)
        df = pd.read_csv(
            io.BytesIO(r.content),
            usecols=['Area', 'Year', 'Electricity source', 'Generation (TWh)'],
        )
    except Exception as e:
        log(f'[Ember年次] ❌ ダウンロード失敗: {str(e)[:100]}')
        return {'status': 'error', 'detail': str(e)[:100]}

    df = df[df['Area'].isin(target_map.keys())].copy()
    df['Generation (TWh)'] = pd.to_numeric(df['Generation (TWh)'], errors='coerce')
    df['Year'] = pd.to_numeric(df['Year'], errors='coerce')
    df = df[df['Year'].notna()].copy()
    df['Year'] = df['Year'].astype(int)

    ember_y_dir = OVERSEAS_DIR / 'ember_yearly'
    ember_y_dir.mkdir(parents=True, exist_ok=True)
    results = {}

    for area_name, region in target_map.items():
        sub = df[df['Area'] == area_name]
        if sub.empty:
            results[region] = {'status': 'empty'}
            continue
        piv = sub.pivot_table(
            index='Year', columns='Electricity source', values='Generation (TWh)', aggfunc='first'
        ).sort_index()
        hours = pd.Series(
            [(366 if calendar.isleap(int(y)) else 365) * 24.0 for y in piv.index],
            index=piv.index,
        )
        mw = piv.mul(1e6).div(hours, axis=0)
        mw.index = pd.to_datetime([f'{int(y)}-01-01' for y in mw.index])

        out = pd.DataFrame(index=mw.index)
        if 'Demand' in mw.columns and mw['Demand'].notna().any():
            out['需要'] = mw['Demand']
        elif 'Total generation' in mw.columns:
            out['需要'] = mw['Total generation']

        fossil_cols = [c for c in ('Coal', 'Gas', 'Other fossil') if c in mw.columns]
        if fossil_cols:
            out['火力'] = mw[fossil_cols].sum(axis=1, min_count=1)
        if 'Nuclear' in mw.columns:
            out['原子力'] = mw['Nuclear']
        if 'Hydro' in mw.columns:
            out['水力'] = mw['Hydro']
        if 'Solar' in mw.columns:
            out['太陽光'] = mw['Solar']
        if 'Wind' in mw.columns:
            out['風力'] = mw['Wind']
        if 'Bioenergy' in mw.columns:
            out['バイオマス'] = mw['Bioenergy']
        if 'Other renewables' in mw.columns:
            out[OVERSEAS_REGIONS[region].get('other_renewables_col', '地熱')] = mw['Other renewables']
        if 'Net imports' in mw.columns:
            ni = mw['Net imports']
            out['連系線移入'] = ni.clip(lower=0)
            out['連系線移出'] = ni.clip(upper=0)

        st, detail = _safe_merge_df_to_csv(ember_y_dir / f'{region}.csv', out)
        log(f'[Ember年次:{region}] {area_name} → {st} ({len(out)}年分)')
        results[region] = {'status': st, 'years': int(len(out)), **detail}

    return results


# ══════════════════════════════════════════════════════════
# 4. 米国 EIA API v2（EIA_API_KEY 設定時に自動有効化）
# ══════════════════════════════════════════════════════════

class EiaAccessError(RuntimeError):
    """EIAに接続を拒否された（再試行しても直らない）"""


def _eia_error_code(resp) -> str:
    try:
        code = str(resp.json()['error']['code'])
    except Exception:
        return ''
    return code if re.fullmatch(r'[A-Z_]{3,40}', code) else ''


def _eia_access_error(resp, api_key: str, endpoint: str, sess: requests.Session, headers: dict) -> EiaAccessError:
    """拒否の理由を、キーの問題かEIAの入口（防御機能）での拒否かに切り分ける。キーの値は記録に残さない。"""
    code = _eia_error_code(resp)
    if code.startswith('API_KEY'):
        return EiaAccessError(f'EIAにAPIキーを拒否されました（{code}）。GitHub Secrets の EIA_API_KEY を確認してください')

    text = re.sub(r'<(style|script)\b.*?</\1>|<[^>]+>', ' ', str(resp.text or ''), flags=re.S | re.I)
    text = ' '.join(html.unescape(text).replace(api_key, '***').split())[:160]
    said = f'HTTP {resp.status_code}' + (f' / EIAの応答: {text}' if text else '')
    # 条件をそろえて比べるため、キーだけを外した同じ要求を1回送る
    try:
        probe = sess.get(endpoint, headers=headers, timeout=30)
        probe_code, probe_status = _eia_error_code(probe), probe.status_code
    except requests.RequestException:
        probe_code, probe_status = '', None
    if probe_code == 'API_KEY_MISSING':
        note = 'キーを外した同じ要求は受け付けられました'
    elif probe_status in (401, 403):
        note = 'キーを外しても同じく拒否されました'
    else:
        note = 'キーを外した場合の結果は確認できませんでした'
    where = 'EIAの入口で接続を拒否されました' if 'access denied' in text.lower() else 'EIAに拒否されました'
    return EiaAccessError(f'{where}。{note}（{said}）')


def _fetch_eia_respondent(
    respondent: str,
    api_key: str,
    start_dt: datetime,
    end_dt: datetime,
    sess: requests.Session,
) -> pd.DataFrame | None:
    def _paged_get_window(endpoint: str, w_start: datetime, w_end: datetime) -> list[dict]:
        rows = []
        offset = 0
        s_str = w_start.strftime('%Y-%m-%dT%H')
        e_str = w_end.strftime('%Y-%m-%dT%H')
        while True:
            # 検索条件は EIA API v2 の X-Params ヘッダーで送り、プログラムとして接続する（ブラウザーを名乗らない）
            headers = {
                'Accept': 'application/json',
                'X-Params': json.dumps({
                    'frequency': 'hourly',
                    'data': ['value'],
                    'facets': {'respondent': [respondent]},
                    'start': s_str,
                    'end': e_str,
                    'sort': [{'column': 'period', 'direction': 'asc'}],
                    'offset': offset,
                    'length': 5000,
                }),
            }
            last_err = None
            resp = None
            for attempt in range(3):
                try:
                    resp = sess.get(endpoint, params={'api_key': api_key}, headers=headers, timeout=75)
                    if resp.status_code in (401, 403):
                        raise _eia_access_error(resp, api_key, endpoint, sess, headers)
                    if resp.status_code in (429, 500, 502, 503, 504):
                        last_err = requests.HTTPError(f'HTTP {resp.status_code}', response=resp)
                        if attempt < 2:
                            time.sleep(3.0 * (2 ** attempt))
                            continue
                    resp.raise_for_status()
                    break
                except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as e:
                    last_err = e
                    if attempt < 2:
                        time.sleep(3.0 * (2 ** attempt))
                        continue
                    raise
            if resp is None:
                raise last_err or RuntimeError('EIA request failed')
            chunk = resp.json().get('response', {}).get('data', [])
            if not chunk:
                break
            # 検索条件が効かず別の地域や期間が混ざったデータは保存しない
            if any(r.get('respondent') != respondent or not s_str <= str(r.get('period')) <= e_str for r in chunk):
                raise RuntimeError('EIAの応答に指定外の地域または期間が含まれています')
            rows.extend(chunk)
            if len(chunk) < 5000:
                break
            offset += 5000
            time.sleep(0.3)
        return rows

    def _chunked_get(endpoint: str, step_days: int = 10) -> list[dict]:
        """EIA API v2は長期間の一括クエリでタイムアウトしやすいため、10日単位に分割取得する。"""
        all_rows = []
        cur = start_dt
        while cur < end_dt:
            nxt = min(cur + timedelta(days=step_days), end_dt)
            all_rows.extend(_paged_get_window(endpoint, cur, nxt))
            cur = nxt
            time.sleep(0.4)
        return all_rows

    fuel_rows = _chunked_get('https://api.eia.gov/v2/electricity/rto/fuel-type-data/data/', step_days=10)
    if not fuel_rows:
        return None
    df_f = pd.DataFrame(fuel_rows)
    df_f['value'] = pd.to_numeric(df_f['value'], errors='coerce')
    piv = df_f.pivot_table(index='period', columns='fueltype', values='value', aggfunc='first')
    piv.index = pd.to_datetime(piv.index, format='%Y-%m-%dT%H', errors='coerce')
    piv = piv[piv.index.notna()].sort_index()

    # 需要・連系線（region-data: D=Demand, TI=Total Interchange）
    reg_rows = []
    try:
        reg_rows = _chunked_get('https://api.eia.gov/v2/electricity/rto/region-data/data/', step_days=15)
    except EiaAccessError:
        raise
    except Exception:
        pass

    out = pd.DataFrame(index=piv.index)
    if reg_rows:
        df_r = pd.DataFrame(reg_rows)
        df_r['value'] = pd.to_numeric(df_r['value'], errors='coerce')
        rpiv = df_r.pivot_table(index='period', columns='type', values='value', aggfunc='first')
        rpiv.index = pd.to_datetime(rpiv.index, format='%Y-%m-%dT%H', errors='coerce')
        rpiv = rpiv[rpiv.index.notna()].sort_index()
        if 'D' in rpiv.columns:
            out['需要'] = rpiv['D'].reindex(out.index)
        if 'TI' in rpiv.columns:
            # EIAのTIは正=移出・負=移入のため符号を日本版（移入=正・移出=負）に揃える
            ti = -rpiv['TI'].reindex(out.index)
            out['連系線移入'] = ti.clip(lower=0)
            out['連系線移出'] = ti.clip(upper=0)

    def _sum_codes(codes: list[str]) -> pd.Series | None:
        hit = [c for c in codes if c in piv.columns]
        if not hit:
            return None
        return piv[hit].sum(axis=1, min_count=1)

    fossil = _sum_codes(['NG', 'COL', 'OIL'])
    if fossil is not None:
        out['火力'] = fossil
    if 'NUC' in piv.columns:
        out['原子力'] = piv['NUC']
    if 'WAT' in piv.columns:
        out['水力'] = piv['WAT']
    sun = _sum_codes(['SUN', 'SNB'])
    if sun is not None:
        out['太陽光'] = sun.clip(lower=0)
    wnd = _sum_codes(['WND', 'WNB'])
    if wnd is not None:
        out['風力'] = wnd.clip(lower=0)
    if 'GEO' in piv.columns:
        out['地熱'] = piv['GEO']
    if 'PS' in piv.columns:
        out['揚水発電'] = piv['PS'].clip(lower=0)
        out['揚水動力'] = piv['PS'].clip(upper=0)
    if 'BAT' in piv.columns:
        out['蓄電池放電'] = piv['BAT'].clip(lower=0)
        out['蓄電池充電'] = piv['BAT'].clip(upper=0)
    oth = _sum_codes(['OTH', 'UES', 'OEB'])
    if oth is not None:
        out['その他'] = oth
    return out.dropna(how='all')


def fetch_eia(api_key: str | None = None, days_back: int = 10, initial_days: int = 60, log_cb=None) -> dict:
    """EIA API v2から全米(US48)・PJM・ERCOTを取得（APIキー未設定時はスキップ）。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    key = (api_key or os.environ.get('EIA_API_KEY') or '').strip()
    if not key:
        log('[EIA] EIA_API_KEY が未設定のためスキップします（GitHub Secretsへ登録すると全米US48・PJM・ERCOTが自動有効化されます）')
        return {'status': 'skipped_no_key'}

    now = datetime.now(timezone.utc)
    sess = requests.Session()
    results = {}
    access_error = None
    try:
        for region, cfg in OVERSEAS_REGIONS.items():
            if cfg['source'] != 'eia':
                continue
            resp_code = cfg['respondent']
            if access_error:
                results[region] = {'status': 'error', 'detail': access_error}
                continue
            # 長く取得できなかった後も空白が残らないよう、保存済みの最終日（需要だけ欠けた場合も）から取り直す
            ranges = _catchup_ranges(load_overseas_region(region), now.date(), days_back, initial_days, watch_col='需要')
            log(f'[EIA:{resp_code}] 取得中 ({ranges[0][0]} 〜 {ranges[-1][1]}) ...')
            totals = {'new': 0, 'updated': 0, 'unchanged': 0}
            rows = 0
            try:
                # 古い順に保存し、途中で失敗したら止める（次回は保存できた所から続きを取る）
                for start_d, end_d in ranges:
                    start_dt = datetime(start_d.year, start_d.month, start_d.day, tzinfo=timezone.utc)
                    end_dt = min(datetime(end_d.year, end_d.month, end_d.day, tzinfo=timezone.utc) + timedelta(days=1), now)
                    df = _fetch_eia_respondent(resp_code, key, start_dt, end_dt, sess)
                    if df is None or df.empty:
                        continue
                    res = _save_monthly_partitioned(region, df)
                    for t in totals:
                        totals[t] += res[t]
                    rows += len(df)
                if rows:
                    log(f'[EIA:{resp_code}] ✅ 保存 (新規{totals["new"]}月 更新{totals["updated"]}月 変更なし{totals["unchanged"]}月)')
                    results[region] = {'status': 'ok', **totals, 'rows': rows}
                else:
                    log(f'[EIA:{resp_code}] ⚠ データなし')
                    results[region] = {'status': 'empty'}
            except EiaAccessError as e:
                access_error = str(e)
                log(f'[EIA:{resp_code}] ❌ {access_error}')
                results[region] = {'status': 'error', 'detail': access_error}
            except Exception as e:
                detail = str(e).replace(key, '***')[:100]
                log(f'[EIA:{resp_code}] ❌ {detail}')
                results[region] = {'status': 'error', 'detail': detail}
            time.sleep(1.0)
    finally:
        sess.close()
    return results


# ══════════════════════════════════════════════════════════
# 5. インド Grid-India 日報15分値（Grid-Sentinel 公開CSV・APIキー不要）
# ══════════════════════════════════════════════════════════

INDIA_SCADA_URL = 'https://raw.githubusercontent.com/HalcyonVector/Grid-Sentinel/main/Dataset/study2_scada.csv'
INDIA_GEN_COLS = ['nuclear_mw', 'wind_mw', 'solar_mw', 'hydro_mw', 'gas_mw', 'thermal_mw', 'others_mw']
# 発電合計＋国際連系−需要 は通常 +2,700MW 前後。ここから大きく外れる時刻は計測の欠落とみなす
INDIA_BALANCE_CENTER_MW = 2700
INDIA_BALANCE_TOLERANCE_MW = 10000
# 1日96コマのうち、これ未満しか揃わない日は日平均が偏るため空欄にする
INDIA_MIN_SLOTS_PER_DAY = 88


def parse_india_scada(raw: pd.DataFrame) -> pd.DataFrame:
    """Grid-India 15分値を、計測欠落を除いた統一スキーマの30分値（インド標準時）にする。"""
    required = ['date', 'time', 'demand_met_mw', 'net_trans_exchange_mw', *INDIA_GEN_COLS]
    missing = [c for c in required if c not in raw.columns]
    if missing:
        raise ValueError(f'インドCSVの列が見つかりません: {missing}')

    idx = pd.to_datetime(raw['date'].astype(str) + ' ' + raw['time'].astype(str), format='%Y-%m-%d %H:%M', errors='coerce')
    d = raw.drop(columns=['date', 'time']).apply(pd.to_numeric, errors='coerce')
    d.index = pd.DatetimeIndex(idx)
    d = d[d.index.notna()].sort_index()
    d = d[~d.index.duplicated(keep='last')]

    # 揚水・蓄電池の列は2026年5〜6月に追加されたもので、それ以前は空欄
    nan_col = pd.Series(np.nan, index=d.index)
    discharge = d.get('storage_gen_mw', nan_col)
    charge = d.get('storage_demand_mw', nan_col)

    out = pd.DataFrame(index=d.index)
    out['需要'] = d['demand_met_mw'].where(d['demand_met_mw'] > 0)
    out['火力'] = d['thermal_mw'] + d['gas_mw']
    out['原子力'] = d['nuclear_mw']
    out['水力'] = d['hydro_mw'].clip(lower=0)
    out['太陽光'] = d['solar_mw'].clip(lower=0)
    out['風力'] = d['wind_mw'].clip(lower=0)
    out['揚水発電'] = discharge.clip(lower=0)
    out['揚水動力'] = -charge.clip(lower=0)
    out['連系線移入'] = d['net_trans_exchange_mw'].clip(lower=0)
    out['連系線移出'] = d['net_trans_exchange_mw'].clip(upper=0)
    out['その他'] = d['others_mw'].clip(lower=0)

    supply = d[INDIA_GEN_COLS].sum(axis=1, min_count=len(INDIA_GEN_COLS)) + discharge.fillna(0)
    balance = supply + d['net_trans_exchange_mw'] - d['demand_met_mw']
    gen_ok = (balance - INDIA_BALANCE_CENTER_MW).abs() <= INDIA_BALANCE_TOLERANCE_MW
    day = d.index.normalize()
    gen_ok &= gen_ok.groupby(day).transform('sum') >= INDIA_MIN_SLOTS_PER_DAY
    dem_ok = out['需要'].notna().groupby(day).transform('sum') >= INDIA_MIN_SLOTS_PER_DAY

    out.loc[~gen_ok, [c for c in out.columns if c != '需要']] = np.nan
    out.loc[~dem_ok, '需要'] = np.nan
    return out.resample('30min').mean().dropna(how='all')


def fetch_india(log_cb=None) -> dict:
    """インド全国の15分値CSV（全期間）を取得し、30分値で月別保存する。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    try:
        r = core._request_with_retry('GET', INDIA_SCADA_URL, headers=core.DL_HEADERS, timeout=120, max_retries=3)
        df = parse_india_scada(pd.read_csv(io.BytesIO(r.content), low_memory=False))
    except Exception as e:
        log(f'[インド] ❌ 取得失敗: {str(e)[:100]}')
        return {'status': 'error', 'detail': str(e)[:100]}
    if df.empty:
        log('[インド] ⚠ 取得データなし')
        return {'status': 'error', 'detail': 'empty'}

    res = _save_monthly_partitioned('in', df)
    log(f'[インド] ✅ 保存完了 (新規{res["new"]}月 更新{res["updated"]}月 変更なし{res["unchanged"]}月 / {len(df)}行 / 最新 {df.index.max():%Y-%m-%d %H:%M})')
    return {'status': 'ok', **res, 'rows': int(len(df))}


# ══════════════════════════════════════════════════════════
# 6. 韓国 KPX 発電源別5分値（APIキー不要）
# ══════════════════════════════════════════════════════════

KPX_URL = 'https://new.kpx.or.kr/powerSource.es?mid=a10606030000&device=chart'
KPX_FIRST_DATE = date(2024, 12, 1)
KPX_CHUNK_DAYS = 7


def parse_kpx(html: str) -> pd.DataFrame:
    """KPX「発電源別実時間需給現況」ページの5分値を統一スキーマの30分値（韓国時間）にする。"""
    m = re.search(r'var ictArr = (\[\{.+?\}\]);', html)
    if not m:
        raise ValueError('KPXページに発電データが見つかりません')
    raw = pd.DataFrame(json.loads(m.group(1)))
    idx = pd.to_datetime(raw['regDate'], format='%Y-%m-%d %H:%M', errors='coerce')
    d = raw.drop(columns=['regDate']).apply(pd.to_numeric, errors='coerce')
    d.index = pd.DatetimeIndex(idx)
    d = d[d.index.notna()].sort_index()
    d = d[~d.index.duplicated(keep='last')]
    # 原子力0は計測の欠落（未到来の時刻を含む）
    d = d[(d['nuclearPower'] > 0) & (d['coal'] > 0) & (d['gas'] > 0)]

    out = pd.DataFrame(index=d.index)
    out['火力'] = d['coal'] + d['localCoal'] + d['gas'] + d['oil']
    out['原子力'] = d['nuclearPower']
    out['水力'] = d['waterPower'].clip(lower=0)
    out['太陽光'] = (d['sunlight'] + d['ppa'] + d['btm']).clip(lower=0)
    out['風力'] = d['windPower'].clip(lower=0)
    out['揚水発電'] = d['raisingWater'].clip(lower=0)
    out['揚水動力'] = d['raisingWater'].clip(upper=0)
    out['蓄電池放電'] = d['essMw'].clip(lower=0)
    out['蓄電池充電'] = d['essMw'].clip(upper=0)
    # KPXの「新再生」は 新エネ＋その他再エネ＋ESS の合計なので、ESSを除く
    out['その他'] = (d['newRenewable'] - d['essMw']).clip(lower=0)
    out.insert(0, '需要', out.sum(axis=1, min_count=len(out.columns)))
    return out.resample('30min').mean().dropna(how='all')


def fetch_kpx(days_back: int = 10, log_cb=None) -> dict:
    """韓国の5分値を取得して30分値で月別保存する。初回は KPX_FIRST_DATE から全期間を取得する。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    rdir = OVERSEAS_DIR / 'kr'
    # 途中で止まった場合や長く空いた場合も、保存済みの最終日から続きを取る
    saved = load_overseas_region('kr')
    yesterday = (datetime.now(timezone.utc) + timedelta(hours=9)).date() - timedelta(days=1)
    start = KPX_FIRST_DATE
    if saved is not None and not saved.empty:
        start = max(start, min(yesterday, saved.index.max().date()) - timedelta(days=days_back - 1))

    sess = requests.Session()
    sess.headers.update(core.DL_HEADERS)
    totals = {'new': 0, 'updated': 0, 'unchanged': 0}
    rows = 0
    try:
        core._request_with_retry('GET', KPX_URL, timeout=30, max_retries=2, session=sess)
        while start <= yesterday:
            end = min(start + timedelta(days=KPX_CHUNK_DAYS - 1), yesterday)
            r = core._request_with_retry(
                'POST', KPX_URL, timeout=60, max_retries=2, session=sess,
                data={
                    'mid': 'a10606030000', 'device': 'chart',
                    'view_sdate': f'{start:%Y-%m-%d}', 'view_edate': f'{end:%Y-%m-%d}',
                    '_csrf': sess.cookies.get('XSRF-TOKEN'),
                },
            )
            df = parse_kpx(r.text)
            if not df.empty:
                res = _save_monthly_partitioned('kr', df, subdir=rdir)
                for k in totals:
                    totals[k] += res[k]
                rows += len(df)
            start = end + timedelta(days=1)
            time.sleep(1.0)
    except Exception as e:
        log(f'[韓国] ❌ 取得失敗（{rows}行まで保存）: {str(e)[:100]}')
        return {'status': 'error', 'detail': str(e)[:100], **totals, 'rows': rows}
    log(f'[韓国] ✅ 保存完了 ({rows}行 / {yesterday} まで)')
    return {'status': 'ok', **totals, 'rows': rows}


# ══════════════════════════════════════════════════════════
# 6b. 英国 Elexon（グレートブリテン・30分値・APIキー不要）
# ══════════════════════════════════════════════════════════

# Energy-Charts の「uk」は一部地域の発電しか含まないため、英国は Elexon Insights から取得する
ELEXON_API = 'https://data.elexon.co.uk/bmrs/api/v1'
ELEXON_FIRST_DATE = date(2026, 1, 1)
ELEXON_CHUNK_DAYS = 7
ELEXON_FUELS = {
    '火力': ['CCGT', 'OCGT', 'COAL', 'OIL'],
    '原子力': ['NUCLEAR'],
    '水力': ['NPSHYD'],
    '風力': ['WIND'],
    'バイオマス': ['BIOMASS'],
    'その他': ['OTHER'],
}
# 発電と連系線の合計がINDOをこれ以上下回る時刻は、計測の欠落とみなす（通常は+1,000MW前後）
ELEXON_MIN_BALANCE_MW = -1500


def parse_elexon(fuel: list[dict], demand: list[dict], per_type: list[dict]) -> pd.DataFrame:
    """Elexonの燃料別発電(FUELHH)・需要(INDO)・太陽光推計を統一スキーマ（UTC・30分値）にする。

    INDO は配電網側の太陽光で減った後の需要なので、太陽光の推計を発電と需要の両方に加える。
    太陽光がまだ公表されていない時刻は、需要も空欄にする。
    燃料別発電は計測が落ちると0や一部だけの値になるため、需要と大きく合わない時刻の発電は空欄にする。
    """
    if not fuel:
        return pd.DataFrame()
    f = pd.DataFrame(fuel)
    f['generation'] = pd.to_numeric(f['generation'], errors='coerce')
    f = f.pivot_table(index='startTime', columns='fuelType', values='generation', aggfunc='last')

    out = pd.DataFrame(index=f.index)
    for col, names in ELEXON_FUELS.items():
        cols = [c for c in names if c in f.columns]
        if cols:
            out[col] = f[cols].sum(axis=1, min_count=1).clip(lower=0)
    if 'PS' in f.columns:
        out['揚水発電'] = f['PS'].clip(lower=0)
        out['揚水動力'] = f['PS'].clip(upper=0)
    links = [c for c in f.columns if c.startswith('INT')]
    if links:
        out['連系線移入'] = f[links].clip(lower=0).sum(axis=1, min_count=1)
        out['連系線移出'] = f[links].clip(upper=0).sum(axis=1, min_count=1)

    solar = pd.Series({
        r['startTime']: x.get('quantity')
        for r in per_type for x in r.get('data') or [] if x.get('psrType') == 'Solar'
    }, dtype=float).reindex(out.index)
    indo = pd.Series({r['startTime']: r.get('initialDemandOutturn') for r in demand}, dtype=float).reindex(out.index)
    supply = out.sum(axis=1)
    bad = (supply - indo < ELEXON_MIN_BALANCE_MW) | (out.get('原子力', pd.Series(1, index=out.index)) <= 0)
    out.loc[bad] = np.nan
    out['太陽光'] = solar.clip(lower=0)
    out['需要'] = indo.where(indo > 0) + out['太陽光']

    out.index = pd.to_datetime(out.index, utc=True).tz_localize(None)
    return out.sort_index().dropna(how='all')


def fetch_elexon(days_back: int = 10, log_cb=None) -> dict:
    """英国（グレートブリテン）の30分値を月別保存する。初回は ELEXON_FIRST_DATE から取得する。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    # 途中で止まった場合や長く空いた場合も、保存済みの最終日から続きを取る
    saved = load_overseas_region('uk')
    today = datetime.now(timezone.utc).date()
    start = ELEXON_FIRST_DATE
    if saved is not None and not saved.empty:
        start = max(start, min(today, saved.index.max().date()) - timedelta(days=days_back - 1))

    sess = requests.Session()

    def get(path: str) -> list[dict]:
        r = core._request_with_retry('GET', f'{ELEXON_API}/{path}&format=json', headers=core.DL_HEADERS,
                                     timeout=45, max_retries=3, session=sess)
        return r.json().get('data') or []

    totals = {'new': 0, 'updated': 0, 'unchanged': 0}
    rows = 0
    try:
        while start <= today:
            end = min(start + timedelta(days=ELEXON_CHUNK_DAYS - 1), today)
            # 決済日は英国時間なので、夏は前日23時(UTC)から始まる。前後1時間の重なりは保存時にまとまる
            days = f'settlementDateFrom={start}&settlementDateTo={end}'
            df = parse_elexon(
                get(f'datasets/FUELHH?{days}'),
                get(f'demand/outturn?{days}'),
                get(f'generation/actual/per-type?from={start - timedelta(days=1)}T23:00Z&to={end}T23:30Z'),
            )
            if not df.empty:
                res = _save_monthly_partitioned('uk', df)
                for k in totals:
                    totals[k] += res[k]
                rows += len(df)
            start = end + timedelta(days=1)
            time.sleep(0.5)
    except Exception as e:
        log(f'[英国] ❌ 取得失敗（{rows}行まで保存）: {str(e)[:100]}')
        return {'status': 'error', 'detail': str(e)[:100], **totals, 'rows': rows}
    finally:
        sess.close()
    if not rows:
        log('[英国] ⚠ 取得データなし')
        return {'status': 'error', 'detail': '取得データなし'}
    log(f'[英国] ✅ 保存完了 ({rows}行)')
    return {'status': 'ok', **totals, 'rows': rows}


# ══════════════════════════════════════════════════════════
# 7. インドの再エネ出力抑制（Grid-India 日報の集計・日次GWh）
# ══════════════════════════════════════════════════════════

# 自動取得して保存するのは ELJ（every-last-joule-dashboard・通常抑制のみ・CC BY 4.0）だけ。
# 緊急抑制(TRAS)も収録する IRPR（india-renewable-power-research）はライセンスの記載がないため
# 複製・保存せず、画面側（build_site.py の loadIrprCurtail）が閲覧時に元データを直接読み、ELJ より優先して表示する。
ELJ_CURTAIL_URL = ('https://raw.githubusercontent.com/honeybeesquad/every-last-joule-dashboard/HEAD/'
                   'data/historical/india-nldc-remc-vre-daily.csv')
CURTAIL_COLS = ['通常_太陽光', '通常_風力']
# 1つの州で1日60GWhを超える値は、MWの値がGWh欄に入った誤記とみなす（IRPRと同じ基準）
CURTAIL_MAX_ENTITY_GWH = 60


def parse_curtail_elj(raw: pd.DataFrame) -> pd.DataFrame:
    # ists_station の行には合計行が混ざり二重計上になるため、州別の行だけを合計する
    d = raw[raw['entity_kind'] == 're_state'].copy()
    if d.empty:
        raise ValueError('州別の行が見つかりません（形式変更の可能性）')
    d['date'] = pd.to_datetime(d['date'], errors='coerce')
    for c in ('solar_curtailed_gwh', 'wind_curtailed_gwh'):
        d[c] = pd.to_numeric(d[c], errors='coerce')
        d.loc[~d[c].between(0, CURTAIL_MAX_ENTITY_GWH), c] = np.nan
    g = d.dropna(subset=['date']).groupby('date')
    return pd.DataFrame({
        '通常_太陽光': g['solar_curtailed_gwh'].sum(min_count=1),
        '通常_風力': g['wind_curtailed_gwh'].sum(min_count=1),
    }).dropna(how='all')


# 出力抑制が記録されたことのある州の表示名（region_id → 日本語）
CURTAIL_STATE_NAMES = {
    'india-gujarat': 'グジャラート', 'india-rajasthan': 'ラジャスタン', 'india-maharashtra': 'マハラシュトラ',
    'india-tamil-nadu': 'タミル・ナードゥ', 'india-andhra-pradesh': 'アーンドラ・プラデーシュ',
    'india-madhya-pradesh': 'マディヤ・プラデーシュ', 'india-karnataka': 'カルナータカ', 'india-telangana': 'テランガーナ',
    'india-uttar-pradesh': 'ウッタル・プラデーシュ', 'india-punjab': 'パンジャーブ', 'india-kerala': 'ケーララ',
    'india-odisha': 'オディシャ', 'india-chhattisgarh': 'チャッティースガル', 'india-assam': 'アッサム', 'india-east': 'ビハール',
}


def parse_curtail_elj_states(raw: pd.DataFrame) -> pd.DataFrame:
    """州別の通常抑制（太陽光＋風力、GWh/日）を 日付×州 の表にする。"""
    d = raw[raw['entity_kind'] == 're_state'].copy()
    d['date'] = pd.to_datetime(d['date'], errors='coerce')
    for c in ('solar_curtailed_gwh', 'wind_curtailed_gwh'):
        d[c] = pd.to_numeric(d[c], errors='coerce')
        d.loc[~d[c].between(0, CURTAIL_MAX_ENTITY_GWH), c] = np.nan
    d['gwh'] = d[['solar_curtailed_gwh', 'wind_curtailed_gwh']].sum(axis=1, min_count=1)
    d['state'] = d['region_id'].map(CURTAIL_STATE_NAMES).fillna(d['entity_name'])
    return d.dropna(subset=['date']).pivot_table(index='date', columns='state', values='gwh', aggfunc='sum')


def load_curtail_states(country: str) -> pd.DataFrame | None:
    return load_curtail(f'{country}_states')


def load_curtail(country: str) -> pd.DataFrame | None:
    p = OVERSEAS_DIR / 'curtail' / f'{country}.csv'
    if not p.exists():
        return None
    return pd.read_csv(p, index_col=0, parse_dates=True, encoding='utf-8-sig')


def fetch_india_curtail(log_cb=None) -> dict:
    """インドの通常抑制（州別値の合計）を取得し、日次CSVへ保護マージ保存する。"""
    def log(msg: str):
        if log_cb:
            log_cb(msg)

    try:
        r = core._request_with_retry('GET', ELJ_CURTAIL_URL, headers=core.DL_HEADERS, timeout=60, max_retries=3)
        raw = pd.read_csv(io.BytesIO(r.content), low_memory=False)
        df = parse_curtail_elj(raw)
        states = parse_curtail_elj_states(raw)
    except Exception as e:
        log(f'[インド出力抑制] ❌ 取得失敗: {str(e)[:100]}')
        return {'status': 'error', 'detail': str(e)[:100]}
    path = OVERSEAS_DIR / 'curtail' / 'in.csv'
    path.parent.mkdir(parents=True, exist_ok=True)
    st, detail = _safe_merge_df_to_csv(path, df, allowed_cols=CURTAIL_COLS)
    _safe_merge_df_to_csv(path.with_name('in_states.csv'), states, allowed_cols=None)
    log(f'[インド出力抑制] ✅ {st} ({len(df)}日 / 最新 {df.index.max():%Y-%m-%d})')
    return {'status': st, 'rows': int(len(df)), **detail}
