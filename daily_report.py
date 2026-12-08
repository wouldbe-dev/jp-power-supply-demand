"""
日次レポート: 最新データを取得し、指定日(既定=昨日)の電源構成グラフをHTMLで出力する

使い方（power_dashboard.py と同じフォルダで）:
    python daily_report.py                    # 取得 + 昨日分のグラフ
    python daily_report.py --date 2026-11-08  # 日付を指定
    python daily_report.py --no-download      # 取得を省略（保存済みデータだけで作図）
    python daily_report.py --areas kyushu shikoku

出力: reports/YYYY-MM-DD.html （全国合計(沖縄除く) + 各エリア）
"""
import argparse, os, sys

# Windowsのcp932では絵文字を出力できないため、標準出力をUTF-8に固定する
for _s in (sys.stdout, sys.stderr):
    try: _s.reconfigure(encoding='utf-8', errors='replace')
    except Exception: pass
from datetime import datetime, timedelta
from pathlib import Path

os.chdir(Path(__file__).resolve().parent)
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd
import plotly.graph_objects as go
import power_dashboard as pdb


def make_fig(df, title):
    """30分値(MW)の1日分 → 電源構成の積み上げ面 + 需要線"""
    cols = [c for c in pdb.COLS_ORDER if c in df.columns and c != '需要']
    cols = [c for c in cols if df[c].notna().any()]
    fig = go.Figure()
    for c in pdb.order_for_stacking(cols):
        neg = c in pdb.NEG_REAL_COLS or c in pdb.NEG_CTRL_COLS or c == '連系線移出'
        y_vals = df[c].clip(upper=0) if neg else df[c].clip(lower=0)
        fig.add_trace(go.Scatter(
            x=df.index, y=y_vals, name=c, mode='lines', stackgroup='neg' if neg else 'pos',
            line=dict(width=0.5), fillcolor=pdb.STACK_COLORS.get(c),
            hovertemplate='%{y:,.0f} MW'))
    if '需要' in df.columns:
        fig.add_trace(go.Scatter(x=df.index, y=df['需要'], name='需要', mode='lines',
                                 line=dict(color='#ffffff', width=2), hovertemplate='%{y:,.0f} MW'))
    fig.update_layout(template='plotly_dark', title=title, height=520, hovermode='x unified',
                      yaxis_title='MW（30分平均）', margin=dict(t=60, b=40))
    return fig


def national(frames):
    """沖縄を除く全エリアの合計（列ごとに足し合わせ）"""
    return pd.concat(frames).groupby(level=0).sum(min_count=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', default=None, help='対象日 例: 2026-11-08（既定は昨日）')
    ap.add_argument('--areas', nargs='*', default=list(pdb.AREA_NAMES.keys()))
    ap.add_argument('--no-download', action='store_true')
    args = ap.parse_args()

    if not args.no_download:
        print('データ取得中...')
        pdb.run_download(pdb.SAVE_DIR, args.areas, log_cb=lambda s: print(s) if ('❌' in s or '✅' in s or '完了' in s) else None)

    day = pd.Timestamp(args.date) if args.date else pd.Timestamp(datetime.now().date() - timedelta(days=1))
    end = day + pd.Timedelta(days=1)

    figs, nat_frames, missing = [], [], []
    for key in args.areas:
        pdb._cache.pop(key, None)
        df = pdb.get_data(key)
        d = df[(df.index >= day) & (df.index < end)] if df is not None else None
        if d is None or d.empty:
            missing.append(pdb.AREA_NAMES[key]); continue
        if key != 'okinawa':
            nat_frames.append(d.select_dtypes('number'))
        figs.append((key, make_fig(d, f'{pdb.AREA_NAMES[key]}  {day:%Y-%m-%d}')))

    if not figs:
        print(f'{day:%Y-%m-%d} のデータがまだありません（公開待ちの可能性）'); sys.exit(1)

    if nat_frames:
        figs.insert(0, ('national', make_fig(national(nat_frames),
                        f'全国合計（沖縄除く・{len(nat_frames)}エリア）  {day:%Y-%m-%d}')))

    out_dir = Path('reports'); out_dir.mkdir(exist_ok=True)
    path = out_dir / f'{day:%Y-%m-%d}.html'
    note = f'<p style="color:#f99">データ未取得: {", ".join(missing)}</p>' if missing else ''
    parts = [f'<html><head><meta charset="utf-8"><title>電力需給 {day:%Y-%m-%d}</title></head>'
             f'<body style="background:#111;color:#eee;font-family:sans-serif">'
             f'<h2>電力需給 日次レポート {day:%Y-%m-%d}</h2>{note}']
    for i, (_, f) in enumerate(figs):
        parts.append(f.to_html(full_html=False, include_plotlyjs=True if i == 0 else False))
    parts.append('</body></html>')
    path.write_text('\n'.join(parts), encoding='utf-8')
    print(f'✅ 出力: {path.resolve()}  (グラフ{len(figs)}枚' + (f' / 未取得: {", ".join(missing)}' if missing else '') + ')')


if __name__ == '__main__':
    main()
