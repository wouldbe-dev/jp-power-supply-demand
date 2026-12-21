"""
日次データ自動取得スクリプト（GitHub Actions / ローカル手動実行 兼用）
===================================================================
各社電力需給CSV および JEPXスポット価格CSVをデータ消失保護付きで取得し、
取得状況レポート（power_data/fetch_status.json および GitHub Step Summary）を出力する。

使い方:
    python update_data.py                         # 全エリア + JEPX（直近4ヶ月 + 欠損月補完）
    python update_data.py --retry-pass            # エラーが出た対象のみ待機後に自動再試行
    python update_data.py --recent-months 6       # 直近チェック対象月数を変更
    python update_data.py --no-jepx               # JEPX取得をスキップ
    python update_data.py --areas tepco kyushu    # 指定エリアのみ
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Windowsのcp932環境でも絵文字・日本語ログで落ちないようUTF-8に固定
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

BASE_DIR = Path(__file__).resolve().parent
os.chdir(BASE_DIR)
sys.path.insert(0, str(BASE_DIR))

import power_core as core


def _inspect_latest_dates(areas: list[str]) -> dict:
    """ローカル保存済みの各エリア・JEPXの最新データ日付を調査する。"""
    info = {}
    for key in areas:
        try:
            df = core.get_data(key, use_parquet=True)
            if df is not None:
                df = df.dropna(how='all')
            if df is not None and not df.empty:
                info[key] = {
                    'name': core.AREA_NAMES.get(key, key),
                    'first_date': df.index.min().strftime('%Y-%m-%d'),
                    'last_date': df.index.max().strftime('%Y-%m-%d %H:%M'),
                    'rows': int(len(df)),
                }
            else:
                info[key] = {'name': core.AREA_NAMES.get(key, key), 'first_date': None, 'last_date': None, 'rows': 0}
        except Exception as e:
            info[key] = {'name': core.AREA_NAMES.get(key, key), 'error': str(e)[:120]}
        if core.load_errors.get(key):
            info[key]['load_errors'] = core.load_errors[key]

    try:
        df_j = core.load_jepx()
        if df_j is not None and not df_j.empty:
            info['jepx'] = {
                'name': 'JEPXスポット価格',
                'first_date': df_j.index.min().strftime('%Y-%m-%d'),
                'last_date': df_j.index.max().strftime('%Y-%m-%d %H:%M'),
                'rows': int(len(df_j)),
            }
        else:
            info['jepx'] = {'name': 'JEPXスポット価格', 'first_date': None, 'last_date': None, 'rows': 0}
    except Exception as e:
        info['jepx'] = {'name': 'JEPXスポット価格', 'error': str(e)[:120]}

    return info


def _write_step_summary(status_doc: dict) -> None:
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not summary_path:
        return
    p_stats = status_doc.get('power_stats', {})
    j_stats = status_doc.get('jepx_stats', {})
    lines = [
        f"## ⚡ 電力需給データ 日次自動取得結果 ({status_doc['updated_at_jst']})",
        '',
        f"- **各社需給CSV**: 新規 `{p_stats.get('new', 0)}` / 更新 `{p_stats.get('update', 0)}` / "
        f"🛡保護発動 `{p_stats.get('protected', 0)}` / スキップ `{p_stats.get('skip', 0)}` / "
        f"未公開 `{p_stats.get('nodata', 0)}` / エラー `{p_stats.get('error', 0)}`",
    ]
    if j_stats:
        lines.append(
            f"- **JEPX価格CSV**: 新規 `{j_stats.get('new', 0)}` / 更新 `{j_stats.get('update', 0)}` / "
            f"🛡保護発動 `{j_stats.get('protected', 0)}` / スキップ `{j_stats.get('skip', 0)}` / "
            f"エラー `{j_stats.get('error', 0)}`"
        )
    lines.extend([
        '',
        '| エリア | 最新データ日時 | イベント概要 |',
        '|---|---|---|',
    ])
    events_map = status_doc.get('area_events', {})
    for key, meta in status_doc.get('latest', {}).items():
        evs = events_map.get(key, [])
        if key == 'jepx':
            evs = j_stats.get('events', []) if j_stats else []
        ev_str = ', '.join(
            f"{e.get('month') or ('FY' + str(e.get('fy')))}:{e.get('status')}"
            for e in evs[:5]
        ) or '変更なし'
        if meta.get('load_errors'):
            ev_str += f" / ⚠ 読み込み失敗 {len(meta['load_errors'])}件: {', '.join(meta['load_errors'][:3])}"
        lines.append(f"| {meta.get('name', key)} | `{meta.get('last_date') or 'N/A'}` | {ev_str} |")

    with open(summary_path, 'a', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def main() -> int:
    ap = argparse.ArgumentParser(description='各社電力需給CSV & JEPXスポット価格 日次自動取得')
    ap.add_argument('--areas', nargs='*', default=list(core.AREA_NAMES.keys()))
    ap.add_argument('--exclude-areas', nargs='*', default=[], help='自動取得から除外するエリア 例: okinawa')
    ap.add_argument('--recent-months', type=int, default=4, help='毎回再チェックする直近月数（既定4）')
    ap.add_argument('--force', action='store_true', help='全期間のファイルを強制再チェック')
    ap.add_argument('--no-jepx', action='store_true', help='JEPX取得をスキップ')
    ap.add_argument('--retry-pass', action='store_true', help='エラー対象を待機後に再試行する')
    ap.add_argument('--status-only', action='store_true', help='ダウンロードを行わずstatus.jsonのみ再生成')
    args = ap.parse_args()

    exclude_set = set(args.exclude_areas or [])
    fetch_areas = [k for k in args.areas if k not in exclude_set]

    started_at = core.now_jst()
    print(f'=== 電力需給データ自動取得開始: {started_at:%Y-%m-%d %H:%M:%S %Z} ===', flush=True)
    if exclude_set:
        print(f'除外エリア（ローカル更新対象）: {", ".join(sorted(exclude_set))}', flush=True)

    power_stats = {'new': 0, 'update': 0, 'protected': 0, 'skip': 0, 'nodata': 0, 'error': 0}
    area_events = {}
    jepx_stats = None

    if not args.status_only:
        if fetch_areas:
            power_stats = core.run_download(
                core.SAVE_DIR,
                fetch_areas,
                force=args.force,
                log_cb=lambda s: print(s, flush=True),
                recent_months=args.recent_months,
                retry_failed_pass=args.retry_pass,
            )
            area_events = power_stats.pop('events', {})
        for ex in sorted(exclude_set):
            if ex in core.AREA_NAMES:
                area_events[ex] = [{'month': '', 'status': 'local_only'}]

        if not args.no_jepx:
            print('\n─── JEPXスポット価格データ取得 ───', flush=True)
            jepx_stats = core.download_jepx(log_cb=lambda s: print(s, flush=True))

    print('\n─── 最新データ状況を集計中 ───', flush=True)
    # ステータスJSONは常に全10エリア分を保持する
    latest = _inspect_latest_dates(list(core.AREA_NAMES.keys()))

    finished_at = core.now_jst()
    status_doc = {
        'updated_at_jst': finished_at.strftime('%Y-%m-%d %H:%M:%S JST'),
        'elapsed_sec': round((finished_at - started_at).total_seconds(), 1),
        'power_stats': power_stats,
        'jepx_stats': jepx_stats,
        'area_events': area_events,
        'latest': latest,
    }

    status_path = core.SAVE_DIR / 'fetch_status.json'
    core._atomic_write_text(
        status_path,
        json.dumps(status_doc, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
    )
    print(f'✅ ステータス保存: {status_path}', flush=True)
    _write_step_summary(status_doc)

    # 再試行しても取得できなかった対象や読めないファイルがあれば、終了コード1で知らせる
    # （404の未公開は正常。取得できた分の保存とステータス出力は済んでいる）
    n_err = power_stats.get('error', 0) + (jepx_stats or {}).get('error', 0)
    n_load = sum(len(m.get('load_errors', [])) for m in latest.values())
    if n_err or n_load:
        print(f'❌ 取得エラー {n_err}件 / 読み込み失敗 {n_load}件', flush=True)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
