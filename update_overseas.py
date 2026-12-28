"""
海外電力需給データ 日次自動取得スクリプト
========================================
CAISO・ENTSO-E（Energy-Charts）・アフリカ/米国/アジア月次（Ember）・インド/韓国30分値・米国EIA（キー設定時）を
データ消失保護マージ付きで power_data/overseas/ へ保存し、
power_data/overseas/fetch_status.json を更新する。

使い方:
    python update_overseas.py                  # 全ソース（EIAはEIA_API_KEY設定時のみ）
    python update_overseas.py --skip-ember     # Ember月次CSVをスキップ
    python update_overseas.py --days 14        # 高解像度データの遡り日数を指定
"""

from __future__ import annotations

import argparse
import json
import os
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

import power_core as core
import overseas_core as ocore


def _inspect_overseas_latest() -> dict:
    info = {}
    for region, cfg in ocore.OVERSEAS_REGIONS.items():
        df = ocore.load_overseas_region(region)
        if df is not None and not df.empty:
            res = cfg['resolution']
            last_fmt = (
                df.index.max().strftime('%Y') if res == 'yearly'
                else (df.index.max().strftime('%Y-%m') if res == 'monthly'
                      else df.index.max().strftime('%Y-%m-%d %H:%M'))
            )
            info[region] = {
                'name': cfg['name'],
                'group': cfg['group'],
                'resolution': res,
                'first_date': df.index.min().strftime('%Y-%m-%d'),
                'last_date': last_fmt,
                'rows': int(len(df)),
            }
        else:
            info[region] = {
                'name': cfg['name'],
                'group': cfg['group'],
                'resolution': cfg['resolution'],
                'first_date': None,
                'last_date': None,
                'rows': 0,
            }
    return info


def _list_failures(results: dict) -> list[tuple[str, str]]:
    """取得結果から失敗した取得元・地域を (名前, 理由) で返す。"""
    out = []
    for source, res in results.items():
        if not isinstance(res, dict):
            continue
        if res.get('status') == 'error':
            out.append((source, str(res.get('detail') or '取得できませんでした')))
        else:
            out += [(f'{source}/{k}', str(v.get('detail') or '取得できませんでした'))
                    for k, v in res.items() if isinstance(v, dict) and v.get('status') == 'error']
    return out


def main():
    ap = argparse.ArgumentParser(description='海外電力需給データ 日次自動取得')
    ap.add_argument('--days', type=int, default=10, help='既存データがある場合の遡り日数（既定10日）')
    ap.add_argument('--initial-days', type=int, default=45, help='初回取得時の遡り日数（既定45日）')
    ap.add_argument('--skip-caiso', action='store_true')
    ap.add_argument('--skip-entsoe', action='store_true')
    ap.add_argument('--skip-ember', action='store_true')
    ap.add_argument('--skip-eia', action='store_true')
    ap.add_argument('--skip-india', action='store_true')
    ap.add_argument('--skip-kpx', action='store_true')
    ap.add_argument('--skip-elexon', action='store_true')
    args = ap.parse_args()

    started = core.now_jst()
    print(f'=== 海外電力需給データ取得開始: {started:%Y-%m-%d %H:%M:%S %Z} ===', flush=True)
    log = lambda s: print(s, flush=True)

    results = {}
    if not args.skip_caiso:
        results['caiso'] = ocore.fetch_caiso(days_back=args.days, initial_days=min(args.initial_days, 35), log_cb=log)
    if not args.skip_entsoe:
        results['energy_charts'] = ocore.fetch_energy_charts(days_back=args.days, initial_days=args.initial_days, log_cb=log)
        results['energy_charts_cbpf'] = ocore.fetch_energy_charts_cbpf(days_back=args.days, initial_days=min(args.initial_days, 35), log_cb=log)
    if not args.skip_ember:
        results['ember'] = ocore.fetch_ember_monthly(log_cb=log)
        results['ember_yearly'] = ocore.fetch_ember_yearly(log_cb=log)
    if not args.skip_india:
        results['india'] = ocore.fetch_india(log_cb=log)
        results['india_curtail'] = ocore.fetch_india_curtail(log_cb=log)
    if not args.skip_kpx:
        results['kpx'] = ocore.fetch_kpx(days_back=args.days, log_cb=log)
    if not args.skip_elexon:
        results['elexon'] = ocore.fetch_elexon(days_back=args.days, log_cb=log)
    if not args.skip_eia:
        results['eia'] = ocore.fetch_eia(days_back=args.days, initial_days=args.initial_days, log_cb=log)

    # 海外の失敗では処理全体を止めないため、GitHub の実行画面に警告として表示する
    if os.environ.get('GITHUB_ACTIONS'):
        for name, detail in _list_failures(results):
            print(f'::warning title=海外データの取得失敗::{name}: {detail}', flush=True)

    latest = _inspect_overseas_latest()
    finished = core.now_jst()
    status_doc = {
        'updated_at_jst': finished.strftime('%Y-%m-%d %H:%M:%S JST'),
        'elapsed_sec': round((finished - started).total_seconds(), 1),
        'eia_configured': bool((os.environ.get('EIA_API_KEY') or '').strip()),
        'results': results,
        'latest': latest,
    }
    ocore.OVERSEAS_DIR.mkdir(parents=True, exist_ok=True)
    status_path = ocore.OVERSEAS_DIR / 'fetch_status.json'
    core._atomic_write_text(
        status_path,
        json.dumps(status_doc, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
    )
    print(f'✅ 海外データステータス保存: {status_path}', flush=True)

    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary_path:
        lines = [
            f"\n### 🌍 海外電力需給データ取得結果 ({status_doc['updated_at_jst']})",
            '',
            '| 地域 | 粒度 | 最新データ | レコード数 |',
            '|---|---|---|---|',
        ]
        for rkey, m in latest.items():
            if m['rows'] > 0:
                lines.append(f"| {m['name']} | `{m['resolution']}` | `{m['last_date']}` | {m['rows']:,} |")
        failures = _list_failures(results)
        if failures:
            lines += ['', '#### ❌ 取得に失敗した海外データ', '', *[f'- `{name}`: {detail}' for name, detail in failures]]
        if not status_doc['eia_configured']:
            lines.append('\n> ℹ️ 全米(US48)・PJM・ERCOT（1時間値）は GitHub Secrets に無料 `EIA_API_KEY` を設定すると自動有効化されます。')
        with open(summary_path, 'a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')


if __name__ == '__main__':
    main()
