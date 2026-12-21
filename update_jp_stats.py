"""
日本公式エネルギー統計・電力調査統計 自動更新CLI
==================================================
使い方:
  python update_jp_stats.py
  python update_jp_stats.py --local-only   # ローカル配置の電力調査統計Excelのみ再パース
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import jp_stats_core as jcore


def _write_summary(results: dict) -> None:
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not summary_path:
        return
    stte = results.get('stte', {})
    hosoku = results.get('hosoku', {})
    ember = results.get('ember_jp', {})
    lines = [
        '### 📑 日本公式統計・設備容量 更新サマリー',
        f"- 更新時刻: `{results.get('updated_at_jst', '')}`",
        f"- 総合エネルギー統計（e-Stat 00551010）: `{stte.get('status', '—')}` (最新年度: `{stte.get('latest_fy', '—')}`)",
        f"- 総合エネルギー統計補足調査（e-Stat 00551011）: `{hosoku.get('status', '—')}` (最新年度: `{hosoku.get('latest_fy', '—')}`)",
        f"- Ember日本 月次: `{ember.get('monthly', {}).get('status', '—')}` ({ember.get('monthly', {}).get('first', '')}〜{ember.get('monthly', {}).get('last', '')})",
        f"- Ember日本 年次・設備容量: `{ember.get('yearly', {}).get('status', '—')}` (設備容量: `{ember.get('yearly', {}).get('cap_range', '')}`)",
        '',
    ]
    with open(summary_path, 'a', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def main() -> int:
    ap = argparse.ArgumentParser(description='日本公式エネルギー統計・電力調査統計・設備容量の更新')
    ap.add_argument('--local-only', action='store_true', help='power_data/meti_ep002/ のローカルExcelのみパース')
    ap.add_argument('--import-downloads', action='store_true', help='Downloadsフォルダ内の1-1/2-1電力調査統計Excelを自動コピーしてパース')
    args = ap.parse_args()

    def log(msg: str):
        print(msg, flush=True)

    if args.import_downloads:
        dl_dir = Path.home() / 'Downloads'
        if dl_dir.exists():
            jcore.LOCAL_EP002_DIR.mkdir(parents=True, exist_ok=True)
            copied = 0
            for pat in (
                '1-*.xlsx', '1-*.xls', '2-1-*.xlsx', '2-1-*.xls',
                '5-1-*.xlsx', '5-1-*.xls', '5-2-*.xlsx', '5-2-*.xls',
                '5-3-*.xlsx',
                'jikahatsu*.xlsx',
                'steleep002_1-1*.xls', 'steleep002_2-1*.xls',
                'steleep002_5-1*.xls', 'steleep002_5-2*.xls',
            ):
                for fp in dl_dir.glob(pat):
                    if fp.stat().st_size > 1000:
                        dest = jcore.LOCAL_EP002_DIR / fp.name
                        if not dest.exists() or dest.stat().st_mtime < fp.stat().st_mtime:
                            dest.write_bytes(fp.read_bytes())
                            copied += 1
                            log(f'📥 Downloadsから取り込み: {fp.name}')
            if copied == 0:
                log('ℹ Downloadsフォルダに新規の電力調査統計Excel（1-1-*.xlsx / 2-1-*.xlsx）は見つかりませんでした。')

    if args.local_only:
        res = jcore.parse_local_ep002(log_cb=log)
        print('完了:', res)
        return 0

    results = jcore.update_all_jp_stats(log_cb=log)
    _write_summary(results)
    return 0


if __name__ == '__main__':
    sys.exit(main())
