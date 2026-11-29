"""
電源種別 年別推移ツール
========================
power_dashboard.py で取得済みのデータを使い、
「特定エリア × 電源種別」の日別値を年ごとに重ねた折れ線グラフで見るツール。
横軸: 1/1〜12/31（月日）
系列: 年ごとに1本の折れ線（色分け）

使い方:
    python yearly_trend_dashboard.py
    → http://127.0.0.1:8060 をブラウザで開く

前提:
    power_dashboard.py と同じディレクトリに置くこと（power_data/ を共有するため）。
    先に power_dashboard.py 側でデータダウンロードを一度実行しておくこと。
"""

from pathlib import Path
import pandas as pd
import plotly.graph_objects as go
import plotly.express as px

from dash import Dash, dcc, html, Input, Output, State
import dash_bootstrap_components as dbc

# power_dashboard.py の関数・定数を再利用（データ取得・パース・キャッシュを共有）
from power_dashboard import (
    get_data, AREA_NAMES, COLS_ORDER,
)

# ── 設定 ──────────────────────────────────────────────────
AREA_OPTS = [{'label': v, 'value': k} for k, v in AREA_NAMES.items()]
COL_OPTS  = [{'label': c, 'value': c} for c in COLS_ORDER]

YEAR_COLORS = px.colors.sequential.Turbo  # 年数が多くても識別しやすいグラデーション系

dark_layout = dict(
    template='plotly_dark',
    paper_bgcolor='#0a0a14', plot_bgcolor='#111122',
    font=dict(color='#ddd'),
    legend=dict(bgcolor='rgba(0,0,0,0)'),
    margin=dict(l=50, r=20, t=50, b=40),
)


def year_color(i, n):
    """年のインデックス(i)に応じてTurboカラースケールから色を割り当てる"""
    if n <= 1:
        return YEAR_COLORS[len(YEAR_COLORS) // 2]
    pos = i / (n - 1)
    idx = int(round(pos * (len(YEAR_COLORS) - 1)))
    return YEAR_COLORS[idx]


def build_daily_frame(area_key, col, agg):
    """指定エリア・電源種別の日別値を、年/月日つきの整形済みDataFrameとして返す。
    グラフ表示・CSV出力の両方から共通で使う。
    戻り値: (frame, unit) frameがNoneの場合はデータなし。
    """
    df = get_data(area_key)
    if df is None or df.empty or col not in df.columns:
        return None, None

    if agg == 'sum':
        # MW値の単純合計ではエネルギー量にならないため、各行ごとの実際のサンプリング間隔
        # （時間）を掛けてから日次合計する。データ全体が常に一定間隔とは限らない
        # （旧形式=1時間値/新形式=30分値が混在し、期間の途中で切り替わることがある）ため、
        # 単一の中央値を全体に掛けるのではなく、行ごとの間隔を個別に計算する。
        idx = df.index.to_series()
        # 各点の代表区間長は「次の点までの間隔」。末尾行は直前の間隔で近似する。
        fwd_gap = idx.diff().shift(-1)
        step_h = (fwd_gap.dt.total_seconds() / 3600)
        if len(step_h) > 1:
            step_h.iloc[-1] = step_h.iloc[-2]  # 最終行は直前と同じ間隔とみなす
        # 通常の間隔(30分/1時間)を大きく超えるギャップ(=欠測)はエネルギー量を
        # 水増ししてしまうため、その区間はカウントしない(NaN)。しきい値は
        # 全体の中央値間隔の3倍とし、多少の間隔ゆらぎは許容しつつ長期欠測のみ除外する。
        typical = step_h.median()
        gap_limit = max(typical * 3, 1.5)  # 最低でも1.5時間は許容
        step_h = step_h.where(step_h <= gap_limit)
        energy = df[col] * step_h  # 各時点の電力(MW)×継続時間(h) = その区間のMWh
        s = energy.resample('D').sum(min_count=1)
    else:
        s = df[col].resample('D').agg(agg)
    s = s.dropna(how='all')
    if s.empty:
        return None, None

    frame = s.to_frame('value')
    frame['year'] = frame.index.year
    # うるう年2/29を軸に含めつつ揃えるため、月日文字列(MM-DD)をx軸ラベルに使う
    frame['month_day'] = frame.index.strftime('%m-%d')
    # ダミー年(2020=うるう年)で日付順に並ぶようにx軸のソート用日付を作る
    frame['x_sort'] = pd.to_datetime('2020-' + frame['month_day'], errors='coerce')
    frame = frame.dropna(subset=['x_sort']).sort_values('x_sort')

    unit = 'MWh' if agg == 'sum' else 'MW'
    return frame, unit


def build_figure(area_key, col, agg):
    """指定エリア・電源種別の日別値を、年別の折れ線として重ねたFigureを作る"""
    frame, unit = build_daily_frame(area_key, col, agg)
    if frame is None:
        fig = go.Figure()
        fig.update_layout(**dark_layout, title='データがありません')
        return fig, 'データなし（先に power_dashboard.py でダウンロードしてください）'

    years = sorted(frame['year'].unique())
    fig = go.Figure()
    for i, yr in enumerate(years):
        sub = frame[frame['year'] == yr].sort_values('x_sort')
        fig.add_trace(go.Scatter(
            x=sub['x_sort'], y=sub['value'],
            name=str(yr),
            mode='lines',
            line=dict(color=year_color(i, len(years)), width=1.4),
            hovertemplate=f'{yr}年 ' + '%{x|%m/%d}<br>%{y:.0f} ' + unit + '<extra></extra>',
        ))

    agg_label = {'mean': '平均', 'max': '最大', 'min': '最小', 'sum': '合計'}.get(agg, agg)
    fig.update_layout(
        **dark_layout,
        title=f'{AREA_NAMES.get(area_key, area_key)}: {col}（日別{agg_label}・年別重ね合わせ）',
        yaxis_title=unit,
        xaxis=dict(
            tickformat='%m/%d',
            title='月日',
        ),
        hovermode='x unified',
    )
    status = f'✅ {AREA_NAMES.get(area_key, area_key)} / {col} / {len(years)}年分（{years[0]}〜{years[-1]}）'
    return fig, status


def build_csv_dataframe(area_key, col, agg):
    """CSV出力用に、月日を行・年を列としたワイド形式のDataFrameを作る"""
    frame, unit = build_daily_frame(area_key, col, agg)
    if frame is None:
        return None
    wide = frame.pivot_table(index='month_day', columns='year', values='value', aggfunc='first')
    wide = wide.sort_index()  # 'MM-DD'文字列なので月日順に自然にソートされる
    wide.index.name = '月日'
    wide.columns = [f'{y}年_{col}({unit})' for y in wide.columns]
    return wide.reset_index()


# ── Dashアプリ ────────────────────────────────────────────
app = Dash(__name__, external_stylesheets=[dbc.themes.CYBORG],
           title='電源種別 年別推移')

sidebar = html.Div([
    html.H5('📈 電源種別 年別推移', style={'color': '#00d4ff', 'fontWeight': '700', 'marginBottom': '16px'}),

    html.Label('エリア', style={'color': '#aaa', 'fontSize': '12px'}),
    dcc.Dropdown(id='yt-area', options=AREA_OPTS, value='tepco',
                 clearable=False, style={'marginBottom': '12px'}),

    html.Label('電源種別', style={'color': '#aaa', 'fontSize': '12px'}),
    dcc.Dropdown(id='yt-col', options=COL_OPTS, value='原子力',
                 clearable=False, style={'marginBottom': '12px'}),

    html.Label('日別の集計方法', style={'color': '#aaa', 'fontSize': '12px'}),
    dbc.RadioItems(id='yt-agg', value='mean',
                   options=[
                       {'label': '平均', 'value': 'mean'},
                       {'label': '最大', 'value': 'max'},
                       {'label': '最小', 'value': 'min'},
                       {'label': '合計(MWh)', 'value': 'sum'},
                   ], inline=True, className='mb-3',
                   inputStyle={'marginRight': '4px'}),

    dbc.Button('🔄 グラフ更新', id='yt-btn', color='primary', size='sm',
               style={'width': '100%', 'fontWeight': '700'}),
    html.Div(id='yt-status', style={'color': '#888', 'fontSize': '11px', 'marginTop': '8px'}),

    dbc.Button('⬇ CSVダウンロード', id='yt-btn-csv', color='secondary', size='sm',
               style={'width': '100%', 'fontWeight': '700', 'marginTop': '8px'}),
    dcc.Download(id='yt-download'),
    html.Div(id='yt-csv-msg', style={'color': '#888', 'fontSize': '11px', 'marginTop': '4px'}),

    html.Hr(style={'borderColor': '#333'}),
    html.P(
        'エリアごとに取得済みの日別データを、年ごとに色分けした折れ線として重ねて表示します。'
        '横軸は月日（1/1〜12/31）で揃えているので、季節パターンの年比較がしやすくなっています。',
        style={'fontSize': '11px', 'color': '#666', 'lineHeight': '1.5'},
    ),
], style={'width': '260px', 'minWidth': '260px', 'padding': '16px',
          'background': '#0d0d1a', 'height': '100vh', 'overflowY': 'auto',
          'borderRight': '1px solid #222'})

main_area = html.Div([
    dcc.Graph(id='yt-graph', style={'height': '85vh'},
              config={'displayModeBar': True, 'scrollZoom': True}),
], style={'flex': '1', 'padding': '12px', 'overflowY': 'auto'})

app.layout = html.Div([sidebar, main_area],
                       style={'display': 'flex', 'background': '#0a0a14', 'minHeight': '100vh',
                              'fontFamily': 'system-ui,sans-serif'})


@app.callback(
    Output('yt-graph', 'figure'),
    Output('yt-status', 'children'),
    Input('yt-btn', 'n_clicks'),
    State('yt-area', 'value'),
    State('yt-col', 'value'),
    State('yt-agg', 'value'),
    prevent_initial_call=False,
)
def update_yearly_graph(n, area, col, agg):
    return build_figure(area, col, agg)


@app.callback(
    Output('yt-download', 'data'),
    Output('yt-csv-msg', 'children'),
    Input('yt-btn-csv', 'n_clicks'),
    State('yt-area', 'value'),
    State('yt-col', 'value'),
    State('yt-agg', 'value'),
    prevent_initial_call=True,
)
def download_csv(n, area, col, agg):
    wide = build_csv_dataframe(area, col, agg)
    if wide is None:
        return None, '❌ データがありません'
    area_label = AREA_NAMES.get(area, area)
    fname = f'{area_label}_{col}_{agg}_年別推移.csv'
    return dcc.send_data_frame(wide.to_csv, fname, index=False, encoding='utf-8-sig'), f'✅ {fname} を出力しました'


if __name__ == '__main__':
    print('=' * 55)
    print('  電源種別 年別推移ツール')
    print('  http://127.0.0.1:8060 をブラウザで開いてください')
    print('=' * 55)
    app.run(debug=False, port=8060)
