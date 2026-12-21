"""
電力需給ダッシュボード
使い方:
    pip install -r requirements-local.txt
    python power_dashboard.py
    → http://127.0.0.1:8050 をブラウザで開く
"""

# ── 依存ライブラリ ─────────────────────────────────────────
from datetime import date

import pandas as pd
import plotly.graph_objects as go
import plotly.express as px
from plotly.subplots import make_subplots

import power_core as _core

def run_download(save_dir, target_areas, force=False, log_cb=None, done_cb=None):
    """
    バックグラウンドスレッドで実行するダウンロード関数（power_coreへ委譲）
    データ消失保護（行単位マージ・縮小ガード・リトライ・自動バックフィル）を有効化。
    """
    return _core.run_download(
        save_dir=save_dir,
        target_areas=target_areas,
        force=force,
        log_cb=log_cb,
        done_cb=done_cb,
    )


from dash import Dash, dcc, html, Input, Output, State, callback_context, no_update
import dash_bootstrap_components as dbc

# ── 設定・計算式（power_core と共通）─────────────────────
SAVE_DIR = _core.SAVE_DIR
AREA_NAMES = _core.AREA_NAMES
AREA_COORDS = _core.AREA_COORDS
COLS_ORDER = _core.COLS_ORDER
STACK_COLORS = _core.STACK_COLORS
NEG_REAL_COLS = _core.NEG_REAL_COLS
NEG_CTRL_COLS = _core.NEG_CTRL_COLS
JEPX_AREA_COLS = _core.JEPX_AREA_COLS
JEPX_SYSTEM_COL = _core.JEPX_SYSTEM_COL
order_for_stacking = _core.order_for_stacking
compute_share_columns = _core.compute_share_columns

def _slice_by_grain(df, grain, from_ym, to_ym):
    """リサンプル後のデータを表示期間で絞り込む。
    月次('ME')・週次('W')は区間のラベルが期間の終端（月末・日曜）に付く。
    そのまま「ラベル <= 終了日」で絞ると、終了日が月末(日曜)より前の範囲
    （例: 直近7日）で、その月(週)の点が落ちて0点になる。
    → 終了日を、それを含む区間の終端まで広げて、範囲にかかる区間を残す。"""
    if from_ym:
        df = df[df.index >= from_ym]
    if to_ym:
        t = pd.Timestamp(to_ym)
        if grain == 'ME':
            t = pd.offsets.MonthEnd().rollforward(t.normalize())
        elif grain == 'W':
            t = pd.offsets.Week(weekday=6).rollforward(t.normalize())
        df = df[df.index <= t]
    return df

_GRAIN_SPAN = {'30min': pd.Timedelta(minutes=30), 'h': pd.Timedelta(hours=1),
               'D': pd.Timedelta(days=1), 'W': pd.Timedelta(days=7),
               'ME': pd.Timedelta(days=30)}

def _fix_sparse_axis(fig, idx, grain):
    """データ点が1つしか無いとき、時間軸がミリ秒目盛りになり棒も極細になるのを防ぐ。
    Plotlyは点が1つだと軸の範囲も棒の幅も決められないため、粒度に応じて明示する。"""
    if idx is None or len(idx) != 1:
        return fig
    span = _GRAIN_SPAN.get(grain, pd.Timedelta(days=1))
    c = pd.Timestamp(idx[0])
    fig.update_xaxes(range=[c - span * 0.75, c + span * 0.75])
    fig.update_traces(width=span.total_seconds() * 1000 * 0.8, selector=dict(type='bar'))
    return fig

def _national_by_grain(combined, grain):
    """全国合計を粒度別に平均する。日次以上では、途中までしか揃っていない日を除く。"""
    if grain in ('D', 'W', 'ME'):
        slots = combined['需要'].groupby(combined.index.normalize()).transform('count')
        combined = combined[slots >= 47]
    return combined.resample(grain).mean()

AREA_COLORS = px.colors.qualitative.Safe

def month_end(ym_str):
    """'YYYY-MM' → その月の末日 23:30 の文字列"""
    if not ym_str: return ''
    try:
        t = pd.Timestamp(ym_str)
        # 翌月1日 - 30分
        if t.month == 12:
            end = pd.Timestamp(f'{t.year+1}-01-01') - pd.Timedelta('30min')
        else:
            end = pd.Timestamp(f'{t.year}-{t.month+1:02d}-01') - pd.Timedelta('30min')
        return str(end)
    except:
        return ym_str

# ── データ読み込み（power_core と共通）────────────────────
get_data = _core.get_data
load_jepx = _core.load_jepx

# ── データキャッシュ ──────────────────────────────────────
_cache = _core._cache   # get_data() のメモリキャッシュ（power_core と共有）
_resample_cache = {}   # {(key, grain): DataFrame}

_jepx_cache = _core._jepx_cache

def download_jepx(log_cb=None):
    """JEPXデータを年度別にダウンロード（power_coreへ委譲・データ消失保護マージ付き）。"""
    stats = _core.download_jepx(log_cb=log_cb)
    _jepx_cache.clear()
    return stats


# Parquetキャッシュディレクトリ
_PCACHE_DIR = SAVE_DIR / '.cache'


# ── 気象データ（Open-Meteo） ─────────────────────────────────
_weather_cache = {}  # {(key, from_ym, to_ym): DataFrame}

def fetch_weather(key, from_ym, to_ym):
    """Open-Meteoから気温・日射量を取得。
    過去データ(5日以上前)はHistorical API、直近はForecast APIを使用。
    期間が跨ぐ場合は両方を取得してconcatする。
    """
    cache_k = (key, from_ym, to_ym)
    if cache_k in _weather_cache:
        return _weather_cache[cache_k]

    coords = AREA_COORDS.get(key)
    if not coords:
        return None
    lat, lon, _ = coords

    try:
        start = pd.Timestamp(from_ym) if from_ym else pd.Timestamp.now() - pd.Timedelta(days=7)
        end   = pd.Timestamp(to_ym)   if to_ym   else pd.Timestamp.now()
    except Exception:
        return None

    import urllib.request, json

    # Historical APIの利用可能上限（今日から5日前まで）
    cutoff = pd.Timestamp.now().normalize() - pd.Timedelta(days=5)

    PARAMS = 'hourly=temperature_2m,shortwave_radiation&timezone=Asia%2FTokyo'

    def _fetch(api_base, s, e):
        url = (f'{api_base}?latitude={lat}&longitude={lon}&{PARAMS}'
               f'&start_date={s}&end_date={e}')
        with urllib.request.urlopen(url, timeout=15) as r:
            d = json.loads(r.read())
        times = pd.to_datetime(d['hourly']['time'])
        return pd.DataFrame({
            '気温':   d['hourly']['temperature_2m'],
            '日射量': d['hourly']['shortwave_radiation'],
        }, index=times)

    parts = []
    try:
        if start <= cutoff:
            # 過去部分: Historical API
            hist_end = min(end, cutoff)
            df_hist = _fetch('https://archive-api.open-meteo.com/v1/archive',
                             start.strftime('%Y-%m-%d'), hist_end.strftime('%Y-%m-%d'))
            parts.append(df_hist)
        if end > cutoff:
            # 直近・未来部分: Forecast API（過去92日まで遡れる）
            fore_start = max(start, cutoff + pd.Timedelta(days=1))
            df_fore = _fetch('https://api.open-meteo.com/v1/forecast',
                             fore_start.strftime('%Y-%m-%d'), end.strftime('%Y-%m-%d'))
            parts.append(df_fore)
    except Exception:
        return None

    if not parts:
        return None

    df_w = pd.concat(parts).sort_index()
    df_w = df_w[~df_w.index.duplicated(keep='last')]
    df_w.index.name = None
    # 1時間→30分補間
    df_w = df_w.resample('30min').interpolate('linear')
    _weather_cache[cache_k] = df_w
    return df_w

# ── Dashアプリ ────────────────────────────────────────────
app = Dash(__name__, external_stylesheets=[dbc.themes.CYBORG],
           title='電力需給ダッシュボード')

TODAY    = date.today()
WEEK_AGO = TODAY - __import__("datetime").timedelta(days=7)
YR_OPTS = [{'label': str(y), 'value': str(y)} for y in range(2016, TODAY.year+1)]
MO_OPTS  = [{'label': f'{m:02d}', 'value': f'{m:02d}'} for m in range(1,13)]
DAY_OPTS = [{'label': '  -', 'value': ''}] +            [{'label': f'{d:02d}', 'value': f'{d:02d}'} for d in range(1,32)]
AREA_OPTS = [{'label': v, 'value': k} for k,v in AREA_NAMES.items()]
COL_OPTS  = [{'label': c, 'value': c} for c in COLS_ORDER]

# ── レイアウト ─────────────────────────────────────────────
CTRL_STYLE = {'background':'#1a1a2e','padding':'12px','borderRadius':'8px','marginBottom':'8px'}

sidebar = html.Div([
    html.H5('⚡ 電力需給', style={'color':'#00d4ff','fontWeight':'700','marginBottom':'16px'}),

    # タブ切り替え
    dbc.RadioItems(
        id='tab', value='stack',
        options=[
            {'label':'📊 積み上げ（電源構成）', 'value':'stack'},
            {'label':'📈 比較（複数エリア）', 'value':'compare'},
            {'label':'🇯🇵 全国合計（沖縄除く）', 'value':'national'},
        ],
        className='mb-3', inputStyle={'marginRight':'6px'}
    ),

    html.Hr(style={'borderColor':'#333'}),

    # エリア選択
    html.Label('エリア', style={'color':'#aaa','fontSize':'12px'}),
    dcc.Dropdown(id='area', options=AREA_OPTS, value='tepco',
                 style={'marginBottom':'8px'},
                 className='dash-dropdown'),

    # 比較タブ用：複数エリア
    html.Div(id='multi-area-box', children=[
        html.Label('比較エリア（複数可）', style={'color':'#aaa','fontSize':'12px'}),
        dcc.Dropdown(id='areas-multi',
                     options=AREA_OPTS,
                     value=['tepco','kepco','kyushu'],
                     multi=True,
                     style={'marginBottom':'8px'}),
    ], style={'display':'none'}),

    # 期間
    html.Label('開始', style={'color':'#aaa','fontSize':'11px'}),
    dbc.Row([
        dbc.Col(dcc.Dropdown(id='fr-y', options=YR_OPTS, value=str(WEEK_AGO.year),
                             placeholder='年', clearable=False), width=12),
    ], className='mb-1 gx-1'),
    dbc.Row([
        dbc.Col(dcc.Dropdown(id='fr-m', options=MO_OPTS, value=f'{WEEK_AGO.month:02d}',
                             placeholder='月', clearable=False), width=6),
        dbc.Col(dcc.Dropdown(id='fr-d', options=DAY_OPTS, value=f'{WEEK_AGO.day:02d}',
                             placeholder='日', clearable=True), width=6),
    ], className='mb-1 gx-1'),
    html.Label('終了', style={'color':'#aaa','fontSize':'11px'}),
    dbc.Row([
        dbc.Col(dcc.Dropdown(id='to-y', options=YR_OPTS, value=str(TODAY.year),
                             placeholder='年', clearable=True), width=12),
    ], className='mb-1 gx-1'),
    dbc.Row([
        dbc.Col(dcc.Dropdown(id='to-m', options=MO_OPTS, value=f'{TODAY.month:02d}',
                             placeholder='月', clearable=True), width=6),
        dbc.Col(dcc.Dropdown(id='to-d', options=DAY_OPTS, value=f'{TODAY.day:02d}',
                             placeholder='日', clearable=True), width=6),
    ], className='mb-2 gx-1'),


    # 表示粒度
    html.Label('集計粒度', style={'color':'#aaa','fontSize':'12px'}),
    dbc.Checklist(id='grain-auto', value=['on'],
                  options=[{'label':'期間に応じて自動調整','value':'on'}],
                  switch=True, className='mb-1',
                  inputStyle={'marginRight':'4px'}),
    dbc.RadioItems(id='grain', value='30min',
                   options=[
                       {'label':'30分', 'value':'30min'},
                       {'label':'1時間', 'value':'h'},
                       {'label':'日次', 'value':'D'},
                       {'label':'週次', 'value':'W'},
                       {'label':'月次', 'value':'ME'},
                   ], inline=True, className='mb-2',
                   inputStyle={'marginRight':'4px'}),

    # 項目選択（比較タブ用）
    html.Div(id='col-select-box', children=[
        html.Label('表示項目', style={'color':'#aaa','fontSize':'12px'}),
        dcc.Dropdown(id='col-select', options=COL_OPTS, value='需要',
                     style={'marginBottom':'8px'}),
    ], style={'display':'none'}),

    # 電源選択（積み上げタブ用）
    html.Div(id='stack-col-box', children=[
        html.Label('積み上げ電源', style={'color':'#aaa','fontSize':'12px'}),
        dcc.Checklist(id='stack-cols',
                      options=[{'label': f' {c}', 'value': c}
                                for c in COLS_ORDER if c != '需要'],
                      value=['火力','火力出力制御量','原子力','水力','太陽光','太陽光制御','風力','風力制御','バイオマス','バイオマス出力制御量','地熱','揚水発電','揚水動力','蓄電池放電','蓄電池充電','連系線移入','連系線移出','その他'],
                      labelStyle={'display':'block','color':'#ccc','fontSize':'13px'},
                      inputStyle={'marginRight':'6px'},
                      className='mb-2'),
    ]),

    html.Hr(style={'borderColor':'#333'}),
    dbc.Checklist(id='show-jepx',
                  options=[{'label':' JEPXスポット価格を重ねる', 'value':'on'}],
                  value=[], inline=True,
                  style={'color':'#f39c12','fontSize':'12px','marginBottom':'6px'}),
    dbc.RadioItems(id='jepx-price-type', value='system',
                   options=[
                       {'label':'システムP', 'value':'system'},
                       {'label':'エリアP',   'value':'area'},
                   ], inline=True, className='mb-2',
                   inputStyle={'marginRight':'4px'},
                   style={'color':'#ccc','fontSize':'11px'}),
    html.Hr(style={'borderColor':'#333','margin':'6px 0'}),
    dcc.Checklist(id='show-weather',
                  options=[
                      {'label': html.Span(' 🌡 気温を重ねる',
                           style={'color':'#ff6b6b','fontSize':'12px'}), 'value':'temp'},
                      {'label': html.Span(' ☀ 日射量を重ねる',
                           style={'color':'#f7dc6f','fontSize':'12px'}), 'value':'solar'},
                  ],
                  value=[], inline=False,
                  style={'marginBottom':'4px'},
                  inputStyle={'marginRight':'6px'}),
    dbc.Button('🔄 グラフ更新', id='btn-update', color='primary', size='sm',
               style={'width':'100%','fontWeight':'700'}),
    dcc.Loading(html.Div(id='status', style={'color':'#888','fontSize':'11px','marginTop':'8px'}),
                type='dot', color='#00d4ff'),

    html.Hr(style={'borderColor':'#333'}),
    html.Label('📥 データ更新', style={'color':'#00d4ff','fontSize':'13px','fontWeight':'700'}),
    html.Div([
        html.Label('対象エリア', style={'color':'#aaa','fontSize':'11px'}),
        dcc.Checklist(
            id='dl-areas',
            options=[{'label': f' {v}', 'value': k} for k,v in AREA_NAMES.items()],
            value=list(AREA_NAMES.keys()),
            labelStyle={'display':'block','color':'#ccc','fontSize':'12px'},
            inputStyle={'marginRight':'5px'},
        ),
        dbc.Checkbox(id='dl-force', label='強制再取得（全期間）',
                     value=False, className='mt-2',
                     style={'color':'#f39c12','fontSize':'12px'}),
        dbc.Checkbox(id='dl-jepx', label='JEPXデータも取得',
                     value=True, className='mt-1',
                     style={'color':'#aaa','fontSize':'12px'}),
        dbc.Button('▶ ダウンロード開始', id='btn-dl', color='warning', size='sm',
                   style={'width':'100%','marginTop':'8px','fontWeight':'700'}),
        dbc.Button('■ 停止', id='btn-dl-stop', color='danger', size='sm',
                   style={'width':'100%','marginTop':'4px'}),
        html.Hr(style={'borderColor':'#333','margin':'8px 0'}),
        html.Label('🗑 キャッシュ管理', style={'color':'#aaa','fontSize':'11px'}),
        dbc.Button('キャッシュをクリア', id='btn-clear-cache', color='secondary', size='sm',
                   style={'width':'100%','marginTop':'4px','fontSize':'11px'}),
        html.Div(id='cache-clear-msg', style={'color':'#2ecc71','fontSize':'11px','marginTop':'4px'}),
    ], style={'background':'#111','padding':'8px','borderRadius':'6px','marginTop':'6px'}),
    html.Div(id='dl-status',
             style={'color':'#aaa','fontSize':'10px','marginTop':'6px',
                    'maxHeight':'150px','overflowY':'auto',
                    'background':'#050510','padding':'4px','borderRadius':'4px',
                    'fontFamily':'monospace','whiteSpace':'pre-wrap'}),
    dcc.Interval(id='dl-interval', interval=500, n_intervals=0, disabled=True),
    dcc.Store(id='dl-log-store', data=[]),
    dcc.Store(id='dl-running', data=False),

], style={'width':'240px','minWidth':'240px','padding':'16px',
          'background':'#0d0d1a','height':'100vh','overflowY':'auto',
          'borderRight':'1px solid #222'})

main_area = html.Div([
    dcc.Graph(id='main-graph', style={'height':'55vh'},
              config={'displayModeBar':True,'scrollZoom':True,'responsive':True}),
    html.Div([
        dbc.Button('◀ 前の期間へ', id='btn-slide-prev',
                   color='secondary', size='sm', outline=True, className='mt-1 mb-2 me-1'),
        dbc.Button('次の期間へ ▶', id='btn-slide-next',
                   color='secondary', size='sm', outline=True, className='mt-1 mb-2 me-2'),
        dbc.Button('今日まで', id='btn-slide-today',
                   color='secondary', size='sm', outline=True, className='mt-1 mb-2 me-2'),
        dbc.Button('📥 表示中データをCSV保存', id='btn-download-csv',
                   color='info', size='sm', outline=True, className='mt-1 mb-2'),
        dcc.Download(id='download-csv'),
        html.Span(id='slide-status', style={'color':'#888','fontSize':'11px','marginLeft':'10px'}),
    ]),
    dbc.Row([
        dbc.Col(dcc.Graph(id='sub-graph1', style={'height':'42vh'},
                          config={'displayModeBar':True,'scrollZoom':True,'responsive':True}), width=12),
    ], className='mt-1'),
    dbc.Row([
        dbc.Col([
            dcc.Graph(id='sub-graph2', style={'height':'42vh'},
                      config={'displayModeBar':True,'scrollZoom':True,'responsive':True}),
            html.P(
                '※ 再エネ比率=(太陽光+風力+水力+バイオマス+地熱の実発電)÷エリア需要　'
                '再エネ+出力制御シェア=(実発電+制御量)÷エリア需要（制御が無ければ供給できた潜在量。100%超は制御の必要性を示す）　'
                '出力制御率=制御量÷(制御量+発電量) 対象:太陽光・風力　'
                '原発比率=原子力÷エリア需要',
                style={'fontSize':'10px','color':'#666','marginTop':'2px',
                       'lineHeight':'1.4','padding':'0 4px'},
            ),
        ], width=12),
    ], className='mt-2'),
], style={'flex':'1','padding':'12px','overflowY':'auto'})

# ── ダウンロードスレッド管理 ─────────────────────────────
import threading
_dl_thread = None
_dl_logs   = []       # スレッドから書き込む共有ログリスト
_dl_stop   = False    # 停止フラグ（将来拡張用）

app.layout = html.Div([sidebar, main_area, dcc.Store(id='_resize-trigger')],
    style={'display':'flex','background':'#0a0a14','minHeight':'100vh',
           'fontFamily':'system-ui,sans-serif'})

# 初回ロード直後、Plotlyがグラフコンテナの実サイズを取得しそこねて
# グラフが空欄のまま表示されることがあるため、ページロード後に一度だけ
# windowのresizeイベントを強制発火し、Plotlyに再レイアウトさせる。
app.clientside_callback(
    """
    function() {
        setTimeout(function() { window.dispatchEvent(new Event('resize')); }, 300);
        return '';
    }
    """,
    Output('_resize-trigger', 'data'),
    Input('_resize-trigger', 'id'),
)

# 「グラフ更新」ボタン: クリックした瞬間に無効化し、二重クリック（多重リクエスト）を防ぐ。
# サーバー側のupdate_graphsがstatusを返した時点（＝処理完了時点）で再度有効化する。
app.clientside_callback(
    """
    function(n_clicks) {
        return true;
    }
    """,
    Output('btn-update', 'disabled', allow_duplicate=True),
    Input('btn-update', 'n_clicks'),
    prevent_initial_call=True,
)
app.clientside_callback(
    """
    function(status) {
        return false;
    }
    """,
    Output('btn-update', 'disabled', allow_duplicate=True),
    Input('status', 'children'),
    prevent_initial_call=True,
)

# ── コールバック ──────────────────────────────────────────

@app.callback(
    Output('multi-area-box','style'),
    Output('col-select-box','style'),
    Output('stack-col-box','style'),
    Output('area','style'),
    Input('tab','value'),
)
def toggle_tab(tab):
    show = {'display':'block'}
    hide = {'display':'none'}
    if tab == 'stack':
        return hide, hide, show, {'marginBottom':'8px'}
    elif tab == 'national':
        return hide, hide, show, {'display':'none'}
    else:
        return show, show, hide, {'display':'none'}


def _auto_grain(span_days):
    """期間日数から自動で集計粒度を決める（重い組み合わせを避けるため）。"""
    if span_days <= 7:    return '30min'
    if span_days <= 30:   return 'h'
    if span_days <= 180:  return 'D'
    if span_days <= 730:  return 'W'
    return 'ME'


@app.callback(
    Output('grain','value'),
    Output('grain','options'),
    Input('grain-auto','value'),
    Input('fr-y','value'), Input('fr-m','value'), Input('fr-d','value'),
    Input('to-y','value'), Input('to-m','value'), Input('to-d','value'),
    State('grain','value'),
    prevent_initial_call=False,
)
def auto_set_grain(auto_on, fr_y, fr_m, fr_d, to_y, to_m, to_d, current_grain):
    base_options = [
        {'label':'30分', 'value':'30min'},
        {'label':'1時間', 'value':'h'},
        {'label':'日次', 'value':'D'},
        {'label':'週次', 'value':'W'},
        {'label':'月次', 'value':'ME'},
    ]
    if not auto_on or 'on' not in auto_on:
        # 手動モード：選択肢は有効なまま、値には触れない
        return no_update, base_options

    try:
        if fr_y and fr_m and fr_d:
            from_dt = f'{fr_y}-{fr_m}-{fr_d}'
        elif fr_y and fr_m:
            from_dt = f'{fr_y}-{fr_m}-01'
        elif fr_y:
            from_dt = f'{fr_y}-01-01'
        else:
            from_dt = '2016-01-01'

        if to_y and to_m and to_d:
            to_dt = f'{to_y}-{to_m}-{to_d}'
        elif to_y and to_m:
            to_dt = month_end(f'{to_y}-{to_m}')
        elif to_y:
            to_dt = f'{to_y}-12-31'
        else:
            to_dt = 'today'

        span_days = (pd.Timestamp(to_dt) - pd.Timestamp(from_dt)).days
    except Exception:
        span_days = 9999

    grain = _auto_grain(span_days)
    # 自動モード中は選択肢自体をdisabledにして、手動クリックできないことを視覚化
    disabled_options = [{**o, 'disabled': True} for o in base_options]
    return grain, disabled_options


@app.callback(
    Output('fr-y','value', allow_duplicate=True),
    Output('fr-m','value', allow_duplicate=True),
    Output('fr-d','value', allow_duplicate=True),
    Output('to-y','value', allow_duplicate=True),
    Output('to-m','value', allow_duplicate=True),
    Output('to-d','value', allow_duplicate=True),
    Output('slide-status','children'),
    Output('btn-update','n_clicks'),
    Input('btn-slide-prev','n_clicks'),
    Input('btn-slide-next','n_clicks'),
    Input('btn-slide-today','n_clicks'),
    State('fr-y','value'), State('fr-m','value'), State('fr-d','value'),
    State('to-y','value'), State('to-m','value'), State('to-d','value'),
    State('btn-update','n_clicks'),
    prevent_initial_call=True,
)
def slide_period(n_prev, n_next, n_today, fr_y, fr_m, fr_d, to_y, to_m, to_d, n_update):
    """現在選択中の期間の「幅」を保ったまま、前後にスライドする。
    幅 = 終了日 - 開始日 + 1日。前へ/次へはその幅ぶんだけ丸ごと移動する。"""
    ctx = callback_context
    if not ctx.triggered:
        return (no_update,)*6 + (no_update, no_update)
    btn = ctx.triggered[0]['prop_id'].split('.')[0]

    try:
        if fr_y and fr_m and fr_d:
            t0 = pd.Timestamp(f'{fr_y}-{fr_m}-{fr_d}')
        elif fr_y and fr_m:
            t0 = pd.Timestamp(f'{fr_y}-{fr_m}-01')
        elif fr_y:
            t0 = pd.Timestamp(f'{fr_y}-01-01')
        else:
            t0 = pd.Timestamp(WEEK_AGO)

        if to_y and to_m and to_d:
            t1 = pd.Timestamp(f'{to_y}-{to_m}-{to_d}')
        elif to_y and to_m:
            t1 = pd.Timestamp(month_end(f'{to_y}-{to_m}'))
        elif to_y:
            t1 = pd.Timestamp(f'{to_y}-12-31')
        else:
            t1 = pd.Timestamp(TODAY)
    except Exception:
        return (no_update,)*6 + ('⚠ 現在の期間を解析できませんでした', no_update)

    width = (t1 - t0) + pd.Timedelta(days=1)  # 選択幅（日数、終了日を含む）

    if btn == 'btn-slide-today':
        new_t1 = pd.Timestamp(TODAY)
        new_t0 = new_t1 - width + pd.Timedelta(days=1)
    elif btn == 'btn-slide-prev':
        new_t0 = t0 - width
        new_t1 = t1 - width
    elif btn == 'btn-slide-next':
        new_t0 = t0 + width
        new_t1 = t1 + width
    else:
        return (no_update,)*6 + (no_update, no_update)

    fr_y2, fr_m2, fr_d2 = f'{new_t0.year}', f'{new_t0.month:02d}', f'{new_t0.day:02d}'
    to_y2, to_m2, to_d2 = f'{new_t1.year}', f'{new_t1.month:02d}', f'{new_t1.day:02d}'
    status = f'✅ {fr_y2}-{fr_m2}-{fr_d2} 〜 {to_y2}-{to_m2}-{to_d2}（幅{width.days}日を維持）'
    return fr_y2, fr_m2, fr_d2, to_y2, to_m2, to_d2, status, (n_update or 0) + 1


@app.callback(
    Output('main-graph','figure'),
    Output('sub-graph1','figure'),
    Output('sub-graph2','figure'),
    Output('status','children'),
    Input('btn-update','n_clicks'),
    State('tab','value'),
    State('area','value'),
    State('areas-multi','value'),
    State('fr-y','value'), State('fr-m','value'), State('fr-d','value'),
    State('to-y','value'), State('to-m','value'), State('to-d','value'),
    State('grain','value'),
    State('col-select','value'),
    State('stack-cols','value'),
    State('show-jepx','value'),
    State('jepx-price-type','value'),
    State('show-weather','value'),
    prevent_initial_call=False,
)
def update_graphs(n, tab, area, areas_multi, fr_y, fr_m, fr_d, to_y, to_m, to_d,
                  grain, col_select, stack_cols, show_jepx, jepx_price_type, show_weather):
    # 開始日時の組み立て
    if fr_y and fr_m and fr_d:
        from_dt = f'{fr_y}-{fr_m}-{fr_d} 00:00'
    elif fr_y and fr_m:
        from_dt = f'{fr_y}-{fr_m}-01 00:00'
    elif fr_y:
        from_dt = f'{fr_y}-01-01 00:00'
    else:
        from_dt = ''

    # 終了日時の組み立て
    if to_y and to_m and to_d:
        to_dt = f'{to_y}-{to_m}-{to_d} 23:30'
    elif to_y and to_m:
        to_dt = month_end(f'{to_y}-{to_m}')
    elif to_y:
        to_dt = f'{to_y}-12-31 23:30'
    else:
        to_dt = ''

    from_ym = from_dt
    to_ym   = to_dt

    # 期間日数を計算（use_bar判定用）
    try:
        _span_days = (pd.Timestamp(to_dt or 'today') - pd.Timestamp(from_dt or '2016-01-01')).days
    except:
        _span_days = 9999

    dark_layout = dict(
        paper_bgcolor='#0a0a14', plot_bgcolor='#0d0d1a',
        font_color='#ccc', font_size=11,
        xaxis=dict(gridcolor='#1e1e2e', zerolinecolor='#333'),
        yaxis=dict(gridcolor='#1e1e2e', zerolinecolor='#333'),
        margin=dict(l=50,r=20,t=40,b=40),
        legend=dict(bgcolor='rgba(0,0,0,0)', font_size=10),
        hovermode='x unified',
    )
    # メイングラフ専用: 下部にレンジスライダー(ミニ全体図)を表示。
    # これで30分/1時間粒度でも、再検索せずドラッグ/ズームだけで表示期間を調整できる。
    main_layout = {
        **dark_layout,
        'xaxis': dict(
            gridcolor='#1e1e2e', zerolinecolor='#333',
            type='date',
        ),
        'margin': dict(l=50,r=20,t=40,b=40),
    }

    empty = go.Figure(layout={**dark_layout,'title':'データなし'})

    # ── 積み上げタブ ─────────────────────────────────────
    if tab == 'stack':
        if not area: return empty, empty, empty, '⚠ エリアを選択'
        df = get_data(area)
        if df is None: return empty, empty, empty, f'⚠ {AREA_NAMES.get(area,area)}: データなし'

        if df.empty: return empty, empty, empty, '⚠ データなし'

        # resampleキャッシュ（期間フィルタ前の全データに対して実行→再利用）
        _rkey = (area, grain)
        if _rkey not in _resample_cache:
            _resample_cache[_rkey] = df.resample(grain).mean()
        daily = _resample_cache[_rkey]
        daily = _slice_by_grain(daily, grain, from_ym, to_ym)
        daily = daily.copy()
        # 常に積み上げ棒グラフで表示（長期間・高解像度でも折れ線に切り替えない）。
        # 表示期間の絞り込みはメイングラフ下部のレンジスライダーで行う想定。
        use_bar = True

        # 積み上げグラフ
        fig_main = go.Figure()
        use_cols = [c for c in (stack_cols or []) if c in daily.columns]
        if use_bar:
            for col in order_for_stacking(use_cols):
                color = STACK_COLORS.get(col, '#888')
                # 分割済み列はそのまま渡す（負値はbarmode=relativeで下向き表示）
                fig_main.add_trace(go.Bar(
                    x=daily.index, y=daily[col],
                    name=col, marker_color=color, opacity=0.85,
                ))
            if '需要' in daily.columns:
                fig_main.add_trace(go.Scatter(
                    x=daily.index, y=daily['需要'],
                    name='需要', line=dict(color='#00d4ff', width=1.8),
                    mode='lines',
                ))
            fig_main.update_layout(**main_layout,
                barmode='relative',
                title=f'{AREA_NAMES.get(area,area)} 電源構成',
                yaxis_title='MW',
            )
            fig_main.update_yaxes(zeroline=True, zerolinecolor='#888', zerolinewidth=1.2)
            if show_jepx and 'on' in (show_jepx or []):
                has_jepx = add_jepx_overlay(fig_main, from_ym, to_ym,
                                             area, jepx_price_type or 'system')
                if has_jepx:
                    fig_main.update_layout(
                        yaxis2=dict(title='円/kWh', overlaying='y', side='right',
                                    showgrid=False, color='#00f5ff',
                                    tickfont=dict(color='#00f5ff')),
                    )
        else:
            # 30分・1時間: 折れ線グラフ（SIGNED列はそのまま正負表示）
            for col in use_cols:
                color = STACK_COLORS.get(col, '#888')
                fig_main.add_trace(go.Scatter(
                    x=daily.index, y=daily[col],
                    name=col, line=dict(color=color, width=1),
                    mode='lines',
                ))
            if '需要' in daily.columns:
                fig_main.add_trace(go.Scatter(
                    x=daily.index, y=daily['需要'],
                    name='需要', line=dict(color='#00d4ff', width=1.8),
                    mode='lines',
                ))
            fig_main.update_layout(**main_layout,
                title=f'{AREA_NAMES.get(area,area)} 電源構成（{grain}）',
                yaxis_title='MW',
            )
            fig_main.update_yaxes(zeroline=True, zerolinecolor='#888', zerolinewidth=1.2)

        # サブ1: 再エネ発電量 + 出力抑制量（積み上げ or 折れ線）
        fig_sub1 = go.Figure()
        RE_PAIRS = [
            ('太陽光', '太陽光制御', '#f1c40f', '#d4ac0d'),
            ('風力',   '風力制御',   '#1abc9c', '#148f77'),
        ]
        for gen_col, ctrl_col, c_gen, c_ctrl in RE_PAIRS:
            if gen_col in daily.columns:
                fig_sub1.add_trace(go.Bar(
                    x=daily.index, y=daily[gen_col].clip(lower=0),
                    name=gen_col, marker_color=c_gen, opacity=0.85,
                ) if use_bar else go.Scatter(
                    x=daily.index, y=daily[gen_col],
                    name=gen_col, line=dict(color=c_gen, width=1.2), mode='lines',
                ))
            if ctrl_col in daily.columns:
                # 抑制量はマイナス値→絶対値で積み上げ下向き（棒）or そのまま（折れ線）
                ctrl_abs = daily[ctrl_col].abs()
                fig_sub1.add_trace(go.Bar(
                    x=daily.index, y=-ctrl_abs,
                    name=ctrl_col+'(抑制)', marker_color=c_ctrl, opacity=0.7,
                ) if use_bar else go.Scatter(
                    x=daily.index, y=daily[ctrl_col],
                    name=ctrl_col, line=dict(color=c_ctrl, width=1, dash='dot'), mode='lines',
                ))
        fig_sub1.update_layout(**dark_layout,
            barmode='relative',
            title='再エネ発電量・出力抑制', yaxis_title='MW',
        )
        fig_sub1.update_yaxes(zeroline=True, zerolinecolor='#555')

        # サブ2: 再エネ比率・再エネ+出力制御シェア・出力制御率・原発比率
        fig_sub2 = make_subplots(specs=[[{'secondary_y': True}]])
        shares = compute_share_columns(daily)
        if shares['再エネ比率(%)'] is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['再エネ比率(%)'],
                fill='tozeroy', line=dict(color='#2ecc71', width=1),
                name='再エネ比率(%)', opacity=0.7,
            ), secondary_y=False)
        if shares['再エネ+出力制御シェア(%)'] is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['再エネ+出力制御シェア(%)'],
                line=dict(color='#9b59b6', width=1.2, dash='dot'),
                name='再エネ+出力制御シェア(%)',
            ), secondary_y=False)
        if shares['原発比率(%)'] is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['原発比率(%)'],
                line=dict(color='#ffd43b', width=1.2),
                name='原発比率(%)',
            ), secondary_y=False)
        if shares['出力制御率(%)'] is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['出力制御率(%)'],
                line=dict(color='#ff8c24', width=1.4),
                name='VRE制御率(太陽+風力)(%)',
            ), secondary_y=True)
        if shares.get('再エネ全体制御率(%)') is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['再エネ全体制御率(%)'],
                line=dict(color='#f472b6', width=1.2, dash='dash'),
                name='再エネ全体制御率(太陽+風力+バイオ)(%)',
            ), secondary_y=True)

        # dark_layoutのyaxisを上書きするためupdate_layoutを2回に分割
        fig_sub2.update_layout(**{k:v for k,v in dark_layout.items() if k != 'legend'},
            title='再エネ比率 / 出力制御率 / 原発比率',
            legend=dict(bgcolor='rgba(0,0,0,0.5)', font_size=10,
                        x=0.01, y=0.99, xanchor='left', yanchor='top'),
        )
        fig_sub2.update_yaxes(title_text='シェア(%)', gridcolor='#1e1e2e',
                              range=[0,120], secondary_y=False)
        fig_sub2.update_yaxes(title_text='', overlaying='y', side='right',
                              range=[0,120], showgrid=False,
                              color='#e74c3c', secondary_y=True)

        # ── 気象オーバーレイ ──
        if show_weather and area:
            df_w = fetch_weather(area, from_ym, to_ym)
            if df_w is not None:
                daily_w = df_w.resample(grain).mean() if grain != '30min' else df_w
                daily_w = _slice_by_grain(daily_w, grain, from_ym, to_ym)

                # 左軸(y1)のrangeを明示指定して右軸の0を正確に揃える
                use_cols_w = [c for c in (stack_cols or []) if c in daily.columns]
                pos_vals = daily[use_cols_w].clip(lower=0).sum(axis=1)
                neg_vals = daily[use_cols_w].clip(upper=0).sum(axis=1)
                y1_data_max = float(pos_vals.max()) if not pos_vals.empty else 1
                y1_data_min = float(neg_vals.min()) if not neg_vals.empty else 0
                # Plotlyの自動余白(約5%)を再現して左軸rangeを明示指定
                y1_span_raw = y1_data_max - y1_data_min if y1_data_max != y1_data_min else 1
                pad = y1_span_raw * 0.05
                y1_max = y1_data_max + pad
                y1_min = y1_data_min - pad
                y1_span = y1_max - y1_min
                # 左軸rangeを明示指定（これにより0の位置が確定）
                fig_main.update_layout(yaxis=dict(range=[y1_min, y1_max]))

                def _right_range(series):
                    """右軸の値域を左軸の0位置に合わせて計算。
                    左軸の0が全体の zero_ratio の位置にあるとき、
                    右軸も同じ比率の位置に0が来るよう range を決定する。"""
                    s_min = float(series.min())
                    s_max = float(series.max())
                    # 左軸の0の位置比率（下端からの割合）
                    zero_ratio = (-y1_min) / y1_span if y1_span else 0
                    zero_ratio = max(0.0, min(1.0, zero_ratio))
                    # 右軸のスパン: データが収まる最小スパンを両側から計算
                    # zero_ratio=0（左軸にマイナスなし）→ 右軸も0が下端
                    if zero_ratio <= 0:
                        return [0, s_max * 1.05]
                    # zero_ratio=1（左軸全域マイナス）→ 右軸も0が上端
                    if zero_ratio >= 1:
                        return [s_min * 1.05, max(s_max, 0)]
                    need_above = s_max / (1 - zero_ratio)
                    need_below = (-s_min) / zero_ratio
                    S = max(need_above, need_below) * 1.05  # 5%余白
                    r_bottom = -S * zero_ratio
                    r_top    =  S * (1 - zero_ratio)
                    return [r_bottom, r_top]

                axis_n = 3
                loc = AREA_COORDS.get(area, ('','',''))[2]
                if 'temp' in (show_weather or []) and '気温' in daily_w.columns:
                    t = daily_w['気温'].dropna()
                    t_range = _right_range(t)
                    fig_main.add_trace(go.Scatter(
                        x=daily_w.index, y=daily_w['気温'],
                        name='気温(℃)', yaxis=f'y{axis_n}',
                        line=dict(color='#ff6b6b', width=1.5, dash='dot'),
                        mode='lines',
                    ))
                    fig_main.update_layout(**{
                        f'yaxis{axis_n}': dict(
                            title=f'気温℃ ({loc})',
                            overlaying='y', side='right',
                            range=t_range,
                            showgrid=False, zeroline=True,
                            zerolinecolor='#ff6b6b', zerolinewidth=0.5,
                            title_font=dict(color='#ff6b6b'),
                            tickfont=dict(color='#ff6b6b'),
                            position=0.97,
                        )
                    })
                    axis_n += 1
                if 'solar' in (show_weather or []) and '日射量' in daily_w.columns:
                    sol = daily_w['日射量'].dropna()
                    sol_range = _right_range(sol)
                    fig_main.add_trace(go.Scatter(
                        x=daily_w.index, y=daily_w['日射量'],
                        name='日射量(W/m²)', yaxis=f'y{axis_n}',
                        line=dict(color='#f7dc6f', width=1.2, dash='dash'),
                        mode='lines',
                    ))
                    fig_main.update_layout(**{
                        f'yaxis{axis_n}': dict(
                            title='日射量 W/m²',
                            overlaying='y', side='right',
                            range=sol_range,
                            showgrid=False, zeroline=True,
                            zerolinecolor='#f7dc6f', zerolinewidth=0.5,
                            title_font=dict(color='#f7dc6f'),
                            tickfont=dict(color='#f7dc6f'),
                            position=1.0,
                        )
                    })
        for _f in (fig_main, fig_sub1, fig_sub2):
            _fix_sparse_axis(_f, daily.index, grain)
        status = f'✅ {AREA_NAMES.get(area,area)} / {len(daily)}点'
        return fig_main, fig_sub1, fig_sub2, status

    # ── 全国合計タブ（沖縄除く9エリア）─────────────────────
    elif tab == 'national':
        _nat_areas = [k for k in AREA_NAMES if k != 'okinawa']

        _nkey = tuple(_nat_areas)
        if _nkey not in _resample_cache:
            # 9エリアが揃う時刻だけを合計する（公開が遅れているエリアの分だけ低く見えるのを防ぐ）
            combined = _core.national_total({k: get_data(k) for k in _nat_areas})
            if combined is None:
                return empty, empty, empty, '⚠ データなし（9エリアが揃っていません）'
            _resample_cache[_nkey] = combined
        combined = _resample_cache[_nkey]

        _rkey_nat = (_nkey, grain)
        if _rkey_nat not in _resample_cache:
            _resample_cache[_rkey_nat] = _national_by_grain(combined, grain)
        daily = _resample_cache[_rkey_nat]
        daily = _slice_by_grain(daily, grain, from_ym, to_ym)
        daily = daily.copy()

        # 検算: 連系線移入合計と移出合計はエリア間でほぼ相殺されるはず。
        # 乖離が大きい場合、送電ロス以外に符号取り違え等の可能性を示唆する。
        imp_col = '連系線移入' if '連系線移入' in daily.columns else None
        exp_col = '連系線移出' if '連系線移出' in daily.columns else None
        recon_msg = ''
        if imp_col and exp_col:
            imp_sum = daily[imp_col].sum()
            exp_sum = daily[exp_col].sum()
            denom = max(abs(imp_sum), abs(exp_sum), 1)
            gap_pct = abs(imp_sum - abs(exp_sum)) / denom * 100
            recon_msg = f' ／ 連系線相殺チェック: 移入合計{imp_sum:,.0f} vs 移出合計{abs(exp_sum):,.0f}（乖離{gap_pct:.1f}%）'

        # 検算2: 発電合計 vs 真の需要（エリア需要＋揚水動力＋蓄電池充電）。
        # 揚水動力・蓄電池充電は需要側の消費（マイナス値で記録）なので、絶対値を需要に加算して比較する。
        # これを含めないと「日中の余剰太陽光で揚水する」ような正常な動きが見かけ上の乖離に見えてしまう。
        if '需要' in daily.columns:
            gen_check_cols = [c for c in ['火力','原子力','水力','太陽光','風力','バイオマス','地熱',
                                           '揚水発電','蓄電池放電'] if c in daily.columns]
            gen_sum = daily[gen_check_cols].sum(axis=1).sum()
            pump_load = -daily['揚水動力'].clip(upper=0).sum() if '揚水動力' in daily.columns else 0
            batt_charge = -daily['蓄電池充電'].clip(upper=0).sum() if '蓄電池充電' in daily.columns else 0
            true_demand = daily['需要'].sum() + pump_load + batt_charge
            gap_pct2 = abs(gen_sum - true_demand) / max(abs(true_demand), 1) * 100
            recon_msg += f' ／ 需給バランス: 発電合計 vs 需要+揚水動力+蓄電池充電（乖離{gap_pct2:.1f}%）'

        # 発電源＋需要側消費（揚水動力・蓄電池充電）も積み上げる。
        # 連系線移入・移出だけは全国合計では意味が薄い（相殺確認は別途recon_msgで行う）ため除外。
        #
        # マイナス側の積み上げ順: 需要に近い側（ゼロに近い内側）に実需（揚水動力・蓄電池充電）、
        # その外側に出力制御分（太陽光制御など、仮想的な抑制量）を積む。
        # Plotlyのbarmode='relative'は「先に追加したトレースほど内側（ゼロ側）」になるため、
        # 実需カラムを先に、制御カラムを後に add_trace する必要がある。
        pos_cols = [c for c in ['火力','原子力','水力','太陽光','風力','バイオマス','地熱',
                                 '揚水発電','蓄電池放電','その他'] if c in daily.columns]
        gen_cols = pos_cols + [c for c in NEG_REAL_COLS if c in daily.columns]
        ctrl_cols_nat = [c for c in NEG_CTRL_COLS if c in daily.columns]
        all_cols = gen_cols + ctrl_cols_nat
        use_cols = [c for c in all_cols if c in (stack_cols or all_cols)]
        if not use_cols:
            use_cols = all_cols
        draw_order = order_for_stacking(use_cols)

        fig_main = go.Figure()
        for col in draw_order:
            color = STACK_COLORS.get(col, '#888')
            fig_main.add_trace(go.Bar(
                x=daily.index, y=daily[col],
                name=col, marker_color=color, opacity=0.85,
            ))
        # 需要合計を線で重ねて、発電合計とのバランスを目視確認できるようにする
        if '需要' in daily.columns:
            fig_main.add_trace(go.Scatter(
                x=daily.index, y=daily['需要'], mode='lines',
                name='需要合計', line=dict(color='#00d4ff', width=1.5),
            ))
        fig_main.update_layout(**main_layout,
            barmode='relative',
            title='全国合計 電源構成（沖縄電力を除く9エリア）',
            yaxis_title='MW',
        )
        fig_main.update_yaxes(zeroline=True, zerolinecolor='#888', zerolinewidth=1.2)

        # サブ1: 再エネ発電量 + 出力抑制量（単独タブと同じ構成）
        fig_sub1 = go.Figure()
        RE_PAIRS = [
            ('太陽光', '太陽光制御', '#f1c40f', '#d4ac0d'),
            ('風力',   '風力制御',   '#1abc9c', '#148f77'),
        ]
        for gen_col, ctrl_col, c_gen, c_ctrl in RE_PAIRS:
            if gen_col in daily.columns:
                fig_sub1.add_trace(go.Bar(
                    x=daily.index, y=daily[gen_col].clip(lower=0),
                    name=gen_col, marker_color=c_gen, opacity=0.85,
                ))
            if ctrl_col in daily.columns:
                ctrl_abs = daily[ctrl_col].abs()
                fig_sub1.add_trace(go.Bar(
                    x=daily.index, y=-ctrl_abs,
                    name=ctrl_col+'(抑制)', marker_color=c_ctrl, opacity=0.7,
                ))
        fig_sub1.update_layout(**dark_layout,
            barmode='relative',
            title='再エネ発電量・出力抑制（全国合計）', yaxis_title='MW',
        )
        fig_sub1.update_yaxes(zeroline=True, zerolinecolor='#555')

        # サブ2: 再エネ比率・再エネ+出力制御シェア・出力制御率・原発比率（全国合計）
        fig_sub2 = make_subplots(specs=[[{'secondary_y': True}]])
        shares = compute_share_columns(daily)
        if shares['再エネ比率(%)'] is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['再エネ比率(%)'],
                fill='tozeroy', line=dict(color='#2ecc71', width=1),
                name='再エネ比率(%)', opacity=0.7,
            ), secondary_y=False)
        if shares['再エネ+出力制御シェア(%)'] is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['再エネ+出力制御シェア(%)'],
                line=dict(color='#9b59b6', width=1.2, dash='dot'),
                name='再エネ+出力制御シェア(%)',
            ), secondary_y=False)
        if shares['原発比率(%)'] is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['原発比率(%)'],
                line=dict(color='#ffd43b', width=1.2),
                name='原発比率(%)',
            ), secondary_y=False)
        if shares['出力制御率(%)'] is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['出力制御率(%)'],
                line=dict(color='#ff8c24', width=1.4),
                name='VRE制御率(太陽+風力)(%)',
            ), secondary_y=True)
        if shares.get('再エネ全体制御率(%)') is not None:
            fig_sub2.add_trace(go.Scatter(
                x=daily.index, y=shares['再エネ全体制御率(%)'],
                line=dict(color='#f472b6', width=1.2, dash='dash'),
                name='再エネ全体制御率(太陽+風力+バイオ)(%)',
            ), secondary_y=True)

        fig_sub2.update_layout(**{k:v for k,v in dark_layout.items() if k != 'legend'},
            title='再エネ比率 / 出力制御率 / 原発比率（全国合計）',
            legend=dict(bgcolor='rgba(0,0,0,0.5)', font_size=10,
                        x=0.01, y=0.99, xanchor='left', yanchor='top'),
        )
        fig_sub2.update_yaxes(title_text='シェア(%)', gridcolor='#1e1e2e',
                              range=[0,120], secondary_y=False)
        fig_sub2.update_yaxes(title_text='', overlaying='y', side='right',
                              range=[0,120], showgrid=False,
                              color='#e74c3c', secondary_y=True)

        for _f in (fig_main, fig_sub1, fig_sub2):
            _fix_sparse_axis(_f, daily.index, grain)
        status = f'✅ 全国合計（9エリア） / {len(daily)}点{recon_msg}'
        return fig_main, fig_sub1, fig_sub2, status

    # ── 比較タブ ─────────────────────────────────────────
    else:
        if not areas_multi: return empty, empty, empty, '⚠ エリアを選択'
        col = col_select or '需要'

        fig_main  = go.Figure()
        fig_sub1  = go.Figure()   # 月次平均棒グラフ
        fig_sub2  = go.Figure()   # 年別比較

        loaded = []
        for i, key in enumerate(areas_multi):
            df = get_data(key)
            if df is None or col not in df.columns: continue
            if from_ym: df = df[df.index >= from_ym]
            if to_ym:   df = df[df.index <= to_ym]
            if df.empty: continue

            _rkey_c = (key, grain)
            if _rkey_c not in _resample_cache:
                _resample_cache[_rkey_c] = get_data(key).resample(grain).mean() if get_data(key) is not None else df[[col]].resample(grain).mean()
            daily = _resample_cache[_rkey_c][[col]].copy() if col in _resample_cache[_rkey_c].columns else df[[col]].resample(grain).mean()
            daily = _slice_by_grain(daily, grain, from_ym, to_ym)
            use_bar_cmp = grain not in ('30min', 'h') or _span_days <= 7
            color = AREA_COLORS[i % len(AREA_COLORS)]
            name  = AREA_NAMES.get(key, key)

            fig_main.add_trace(go.Scatter(
                x=daily.index, y=daily[col],
                name=name,
                line=dict(color=color, width=0.8 if not use_bar_cmp else 1.2),
                mode='lines',
            ))

            # サブ1用: 月次平均
            monthly = df[[col]].resample('ME').mean()
            fig_sub1.add_trace(go.Bar(
                x=monthly.index, y=monthly[col],
                name=name, marker_color=color, opacity=0.8,
            ))

            # サブ2用: 年別平均
            yearly = df[[col]].resample('YE').mean()
            fig_sub2.add_trace(go.Bar(
                x=[str(y.year) for y in yearly.index], y=yearly[col],
                name=name, marker_color=color, opacity=0.8,
            ))
            loaded.append(name)

        fig_main.update_layout(**main_layout, title=f'エリア比較: {col}', yaxis_title='MW')
        if show_jepx and 'on' in (show_jepx or []) and loaded:
            first_key = areas_multi[0] if areas_multi else None
            has_jepx = add_jepx_overlay(fig_main, from_ym, to_ym,
                                         first_key, jepx_price_type or 'system')
            if has_jepx:
                fig_main.update_layout(
                    yaxis2=dict(title='円/kWh', overlaying='y', side='right',
                                showgrid=False, color='#00f5ff',
                                tickfont=dict(color='#00f5ff')),
                )
        fig_sub1.update_layout(**dark_layout, barmode='group', title=f'月次平均: {col}', yaxis_title='MW')
        fig_sub2.update_layout(**dark_layout, barmode='group', title=f'年別平均: {col}', yaxis_title='MW')

        status = f'✅ {", ".join(loaded)} / {col}'


        return fig_main, fig_sub1, fig_sub2, status



def add_jepx_overlay(fig, from_dt, to_dt, area_key, price_type, secondary_y=False):
    """JEPXスポット価格を右軸にオーバーレイ追加"""
    df_j = load_jepx(from_dt, to_dt)
    if df_j is None or df_j.empty:
        return False
    if price_type == 'area' and area_key in JEPX_AREA_COLS:
        col = JEPX_AREA_COLS[area_key]
        label = f'JEPX {AREA_NAMES.get(area_key,area_key)}エリアP'
    else:
        col = JEPX_SYSTEM_COL
        label = 'JEPXシステムP'
    if col not in df_j.columns:
        return False
    s = df_j[col].dropna()
    if s.empty:
        return False
    # 面グラフの上でもはっきり見えるよう黒縁取り＋ネオンシアン実線で描画
    fig.add_trace(go.Scatter(
        x=s.index, y=s.values,
        name=label + ' (outline)',
        line=dict(color='rgba(11,13,20,0.85)', width=5.5),
        mode='lines',
        yaxis='y2',
        showlegend=False,
        hoverinfo='skip',
    ))
    fig.add_trace(go.Scatter(
        x=s.index, y=s.values,
        name=label,
        line=dict(color='#00f5ff', width=2.4),
        mode='lines', opacity=0.9,
        yaxis='y2',
    ))
    return True

# ── グラフ表示データのCSVダウンロード ──────────────────────
@app.callback(
    Output('download-csv', 'data'),
    Input('btn-download-csv', 'n_clicks'),
    State('tab','value'),
    State('area','value'),
    State('fr-y','value'), State('fr-m','value'), State('fr-d','value'),
    State('to-y','value'), State('to-m','value'), State('to-d','value'),
    State('grain','value'),
    prevent_initial_call=True,
)
def download_csv(n, tab, area, fr_y, fr_m, fr_d, to_y, to_m, to_d, grain):
    """現在サイドバーで選択中の条件（タブ・エリア・期間・粒度）と同じデータをCSVで書き出す。
    表示中のグラフと同じ集計結果を再現するため、update_graphsと同じ組み立てロジックを使う。"""
    if fr_y and fr_m and fr_d: from_dt = f'{fr_y}-{fr_m}-{fr_d} 00:00'
    elif fr_y and fr_m: from_dt = f'{fr_y}-{fr_m}-01 00:00'
    elif fr_y: from_dt = f'{fr_y}-01-01 00:00'
    else: from_dt = ''
    if to_y and to_m and to_d: to_dt = f'{to_y}-{to_m}-{to_d} 23:59'
    elif to_y and to_m: to_dt = f'{month_end(f"{to_y}-{to_m}")} 23:59'
    elif to_y: to_dt = f'{to_y}-12-31 23:59'
    else: to_dt = ''
    from_ym, to_ym = from_dt, to_dt

    if tab == 'national':
        nat_areas = [k for k in AREA_NAMES if k != 'okinawa']
        _nkey = tuple(nat_areas)
        if _nkey not in _resample_cache:
            combined = _core.national_total({k: get_data(k) for k in nat_areas})
            if combined is None:
                return None
            _resample_cache[_nkey] = combined
        combined = _resample_cache[_nkey]
        daily = _national_by_grain(combined, grain)
        daily = _slice_by_grain(daily, grain, from_ym, to_ym)
        fname = f'全国合計_{grain}_{fr_y or "all"}-{fr_m or ""}-{fr_d or ""}_to_{to_y or "all"}-{to_m or ""}-{to_d or ""}.csv'
    else:
        if not area:
            return None
        df = get_data(area)
        if df is None or df.empty:
            return None
        _rkey = (area, grain)
        if _rkey not in _resample_cache:
            _resample_cache[_rkey] = df.resample(grain).mean()
        daily = _resample_cache[_rkey]
        daily = _slice_by_grain(daily, grain, from_ym, to_ym)
        fname = f'{AREA_NAMES.get(area,area)}_{grain}_{fr_y or "all"}-{fr_m or ""}-{fr_d or ""}_to_{to_y or "all"}-{to_m or ""}-{to_d or ""}.csv'

    if daily is None or daily.empty:
        return None
    daily = daily.copy()
    # 再エネ比率・再エネ+出力制御シェア・出力制御率・原発比率もCSVに含める
    # （グラフ表示中の数字とダウンロードデータを一致させるため、共通関数で計算）
    shares = compute_share_columns(daily)
    for col_name, series in shares.items():
        if series is not None:
            daily[col_name] = series
    # 列順を「需要を先頭」「実発電の直後に対応する出力制御列」に揃える(COLS_ORDER準拠)。
    # COLS_ORDERに無い列（例: national集計特有の列、比率列）は末尾にそのままの順で残す。
    ordered = [c for c in COLS_ORDER if c in daily.columns]
    remaining = [c for c in daily.columns if c not in ordered]
    daily = daily[ordered + remaining]
    return dcc.send_data_frame(daily.to_csv, fname, encoding='utf-8-sig')

# ── ダウンロード コールバック ─────────────────────────────

@app.callback(
    Output('dl-interval', 'disabled'),
    Output('dl-running', 'data'),
    Input('btn-dl', 'n_clicks'),
    Input('btn-dl-stop', 'n_clicks'),
    State('dl-areas', 'value'),
    State('dl-force', 'value'),
    State('dl-jepx', 'value'),
    prevent_initial_call=True,
)
def start_stop_download(n_dl, n_stop, areas, force, dl_jepx):
    global _dl_thread, _dl_logs, _dl_stop
    ctx = callback_context
    if not ctx.triggered: return no_update, no_update
    btn = ctx.triggered[0]['prop_id'].split('.')[0]

    if btn == 'btn-dl':
        if _dl_thread and _dl_thread.is_alive():
            return no_update, no_update  # 既に実行中
        _dl_logs = ['⏳ ダウンロード開始...']
        _dl_stop = False

        def _run():
            def _log(msg):
                _dl_logs.append(msg)
                if len(_dl_logs) > 300: _dl_logs.pop(0)
            def _done(stats):
                _dl_logs.append('✅ 電力データ完了')
                _cache.clear()
                # Parquetキャッシュも削除して再生成を促す
                import shutil
                if _PCACHE_DIR.exists(): shutil.rmtree(_PCACHE_DIR)
                _resample_cache.clear()
            if areas:
                run_download(
                    save_dir=str(SAVE_DIR),
                    target_areas=areas,
                    force=bool(force),
                    log_cb=_log,
                    done_cb=_done,
                )
            else:
                _dl_logs.append('（電力データはスキップ）')
            if dl_jepx:
                _dl_logs.append('─── JEPXデータ取得開始 ───')
                download_jepx(log_cb=_log)
                _jepx_cache.clear()
            _dl_logs.append('🎉 全取得完了')
            _cache.clear()
        _dl_thread = threading.Thread(target=_run, daemon=True)
        _dl_thread.start()
        return False, True   # Interval有効化・実行中フラグ

    elif btn == 'btn-dl-stop':
        _dl_stop = True
        _dl_logs.append('⏹ 停止要求（現在のファイル完了後に停止）')
        return True, False

    return no_update, no_update


@app.callback(
    Output('dl-status', 'children'),
    Output('dl-interval', 'disabled', allow_duplicate=True),
    Output('dl-running', 'data', allow_duplicate=True),
    Input('dl-interval', 'n_intervals'),
    prevent_initial_call=True,
)
def update_dl_log(n):
    global _dl_thread, _dl_logs
    logs = _dl_logs[-80:]   # 最新80行
    text = '\n'.join(logs)
    still_running = _dl_thread is not None and _dl_thread.is_alive()
    return text, not still_running, still_running



@app.callback(
    Output('cache-clear-msg', 'children'),
    Input('btn-clear-cache', 'n_clicks'),
    prevent_initial_call=True,
)
def clear_cache(n):
    import shutil
    _cache.clear()
    _resample_cache.clear()
    cache_dir = SAVE_DIR / '.cache'
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(exist_ok=True)
    return f'✅ クリア完了 ({pd.Timestamp.now().strftime("%H:%M:%S")})'


if __name__ == '__main__':
    print('=' * 55)
    print('  電力需給ダッシュボード')
    print(f'  データ保存先: {SAVE_DIR.resolve()}')
    print('  http://127.0.0.1:8050 をブラウザで開いてください')
    print('=' * 55)
    app.run(debug=False, port=8050)
