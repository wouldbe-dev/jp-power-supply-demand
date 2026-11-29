"""
月次・エリア別・電源種別の供給電力量をCSVに書き出す

使い方（power_dashboard.py と同じフォルダで）:
    python monthly_summary.py                  # 全エリア・全期間
    python monthly_summary.py --from 2024-04   # 開始月を指定
    python monthly_summary.py --areas kyushu shikoku
    python monthly_summary.py --unit GWh       # 単位を変更（既定はMWh）

出力: power_data/monthly_summary_YYYYMMDD.csv（Excelで開ける UTF-8 BOM付き）

仕組み:
  ダッシュボードの get_data() をそのまま使うので、連系線の符号処理・
  出力制御量のマイナス化・Parquetキャッシュは画面と同じ結果になる。
  各値は30分平均MW → ×0.5h で電力量(MWh)にして月合計する。
"""
import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

# power_dashboard.py は SAVE_DIR を相対パス('power_data')で持つので、
# このスクリプトの置き場所に移動してから読み込む
os.chdir(Path(__file__).resolve().parent)
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd
import power_dashboard as pdb

UNIT_DIV = {'MWh': 1.0, 'GWh': 1000.0}


def monthly_for_area(key, from_ym=None):
    """1エリア分の月次電力量(MWh)を返す。列=電源種別、index=月初日。"""
    df = pdb.get_data(key)
    if df is None or df.empty:
        return None

    # 30分値に揃っていなければスキップ（get_dataは30分に統一済みの想定）
    interval = pdb.interval_min(df)
    hours_per_step = interval / 60.0

    if from_ym:
        df = df[df.index >= pd.Timestamp(from_ym)]
    if df.empty:
        return None

    num = df.select_dtypes('number')
    energy = num.resample('MS').sum(min_count=1) * hours_per_step   # MWh

    # データ充足率: 実際の行数 ÷ その月の本来の行数
    steps_per_day = 24 * 60 / interval
    got = num['需要'].resample('MS').count() if '需要' in num.columns \
        else num.iloc[:, 0].resample('MS').count()
    days = energy.index.days_in_month
    expected = days * steps_per_day
    energy['データ充足率(%)'] = (got / expected * 100).round(1)
    energy = energy[got > 0]          # データが1件も無い月は出力しない
    return energy


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--areas', nargs='*', default=list(pdb.AREA_NAMES.keys()),
                    help='対象エリアキー（例: tepco kyushu）')
    ap.add_argument('--from', dest='from_ym', default=None, help='開始月 例: 2024-04')
    ap.add_argument('--unit', choices=list(UNIT_DIV), default='MWh')
    ap.add_argument('--out', default=None, help='出力ファイル名')
    args = ap.parse_args()

    frames = []
    for key in args.areas:
        if key not in pdb.AREA_NAMES:
            print(f'⚠ 不明なエリア: {key}')
            continue
        print(f'集計中: {pdb.AREA_NAMES[key]} ...', end=' ', flush=True)
        m = monthly_for_area(key, args.from_ym)
        if m is None:
            print('データなし')
            continue
        m.insert(0, '年月', m.index.strftime('%Y-%m'))
        m.insert(0, 'エリア', pdb.AREA_NAMES[key])
        frames.append(m.reset_index(drop=True))
        print(f'{len(m)}か月')

    if not frames:
        print('出力できるデータがありません')
        return

    out = pd.concat(frames, ignore_index=True)

    # 列順: エリア・年月 → 需要 → 電源（ダッシュボードの並び）→ その他の列 → 充足率
    head = ['エリア', '年月']
    order = [c for c in pdb.COLS_ORDER if c in out.columns]
    rest = [c for c in out.columns if c not in head + order + ['データ充足率(%)']]
    out = out[head + order + rest + ['データ充足率(%)']]

    # 単位換算（充足率は除く）
    value_cols = [c for c in out.columns if c not in head + ['データ充足率(%)']]
    out[value_cols] = (out[value_cols] / UNIT_DIV[args.unit]).round(3)
    out = out.rename(columns={c: f'{c}[{args.unit}]' for c in value_cols})

    fname = args.out or f'monthly_summary_{datetime.now():%Y%m%d}.csv'
    path = pdb.SAVE_DIR / fname
    path.parent.mkdir(exist_ok=True)
    out.to_csv(path, index=False, encoding='utf-8-sig')
    print(f'\n✅ 出力: {path}  ({len(out)}行 × {len(out.columns)}列)')


if __name__ == '__main__':
    main()
