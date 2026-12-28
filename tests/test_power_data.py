"""データ欠落・マージ破壊・障害時継続の回帰テスト

使い方:
    python -m unittest discover -s tests -v
"""

import json
import re
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
import requests

import jp_stats_core as jcore
import overseas_core as ocore
import power_core as core

FIRST = pd.Timestamp('2016-04-01')


class CoverageTest(unittest.TestCase):
    """保存済みデータに欠けた月・読み込めないファイルが無いこと"""

    @classmethod
    def setUpClass(cls):
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            cls.data = {k: core.load_area(k) for k in core.AREA_NAMES}
        cls.errors = {k: list(core.load_errors[k]) for k in core.AREA_NAMES}

    def test_all_files_are_readable(self):
        self.assertEqual({k: v for k, v in self.errors.items() if v}, {})

    def test_no_missing_days(self):
        # 1日48コマのうち1コマの欠け（1時間値→30分値の切り替わり）だけ許容する
        for key, df in self.data.items():
            with self.subTest(area=key):
                demand = df['需要'].dropna()
                self.assertEqual(demand.index.min(), FIRST)
                last_full_day = demand.index.max().normalize() - pd.Timedelta(days=1)
                per_day = demand.resample('D').count().loc[:last_full_day]
                short = per_day[per_day < 47]
                self.assertTrue(short.empty, f'{key} 欠けた日: {len(short)}日 {list(short.index[:5])}')

    def test_hokkaido_blackout_is_real_data(self):
        # 2018-09-06 北海道胆振東部地震のブラックアウト。補間された値では需要が0にならない
        day = self.data['hepco'].loc['2018-09-06', '需要']
        self.assertEqual(day.min(), 0)

    def test_chugoku_no_curtailment_is_zero(self):
        # 元CSVの「−」（出力制御なし）が空欄や補間値にならず、制御量の合計が元CSVと一致すること
        total = 0.0
        text = (core.SAVE_DIR / 'old_format' / 'chugoku_FY2022.csv').read_text(encoding='utf-8-sig')
        for line in text.splitlines():
            cells = line.split(',')
            if re.match(r'\d{4}/', line) and cells[9] != '−':
                total += float(cells[9])
        s = self.data['chugoku'].loc['2022-04-01':'2023-03-31', '太陽光制御']
        self.assertFalse(s.isna().any())
        self.assertAlmostEqual(-s.sum() * 0.5, total, delta=total * 0.001)

    def test_new_format_wins_when_formats_overlap(self):
        new = core.load_file(core.SAVE_DIR / '2024-01' / 'tepco_202401.csv')
        merged = self.data['tepco'].loc[new.index, '需要']
        pd.testing.assert_series_equal(merged, new['需要'], check_names=False, check_freq=False, check_dtype=False)


class InterpolationTest(unittest.TestCase):
    def test_only_half_hours_are_filled(self):
        idx = pd.date_range('2020-01-01', periods=12, freq='h').append(
            pd.date_range('2020-02-01', periods=3, freq='h'))
        out = core.to_30min(pd.DataFrame({'需要': [float(i * 10) for i in range(15)]}, index=idx))
        self.assertEqual(out.loc['2020-01-01 00:30', '需要'], 5)
        self.assertEqual(len(out.loc['2020-01-01 11:30':'2020-01-31 23:30']), 0)
        self.assertEqual(len(out), 15 + 11 + 2)


class LegacyMergeTest(unittest.TestCase):
    """旧形式CSVの1値だけが改訂されても、他の行が失われないこと"""

    def test_one_revision_keeps_all_rows(self):
        old_dir = core.SAVE_DIR / 'old_format'
        for name in ('hepco_FY2020_Q1', 'tepco_CAL2020', 'chubu_FY2020', 'chugoku_FY2020',
                     'okinawa_FY2020', 'tohoku_FY2020_Q1', 'kepco_FY2020', 'kyushu_FY2020_Q1'):
            with self.subTest(file=name), tempfile.TemporaryDirectory() as tmp:
                src = old_dir / f'{name}.csv'
                before = core.load_file(src)
                text = src.read_text(encoding='utf-8-sig')
                lines = text.splitlines()
                i = next(i for i, l in enumerate(lines) if re.match(r'\d{4}/', l))
                cells = lines[i].split(',')
                cells[-2 if cells[-1] == '' else -1] = '99999'
                lines[i] = ','.join(cells)
                merged, _, _ = core.merge_power_csv(text, '\n'.join(lines) + '\n')
                out = Path(tmp) / src.name
                out.write_text(merged, encoding='utf-8-sig')
                after = core.load_file(out)
                before = before[before.index.notna()]
                after = after[after.index.notna()]
                self.assertEqual(list(after.columns), list(before.columns))
                pd.testing.assert_series_equal(after['需要'], before['需要'])


class NationalTotalTest(unittest.TestCase):
    def test_only_complete_slots_are_summed(self):
        idx = pd.date_range('2026-01-01', periods=4, freq='30min')
        frames = {k: pd.DataFrame({'需要': [100.0] * 4}, index=idx) for k in core.AREA_NAMES}
        frames['tohoku'] = frames['tohoku'].iloc[:2]
        out = core.national_total(frames)
        self.assertEqual(out['需要'].tolist(), [900.0, 900.0])
        self.assertIsNone(core.national_total({k: v for k, v in frames.items() if k != 'tepco'}))


class HepcoDailyTest(unittest.TestCase):
    def test_confirmed_rows_win_over_daily_report(self):
        def row(time, ctrl):
            return ','.join(['2026/11/13', time, '3285'] + ['1'] * 5 + [ctrl] + ['1'] * 13)
        text = '\n'.join(core._HEPCO_22COL_HEADER + [row('00:00', '-50'), row('00:30', '')]) + '\n'
        daily = [row(t, '') for t in ('00:00', '00:30', '01:00')]
        self.assertEqual(core._drop_confirmed_hepco_rows(text, daily), daily[1:])


class RetryCountTest(unittest.TestCase):
    def run_with(self, side_effect):
        now = core.datetime(2024, 6, 15, tzinfo=core.JST)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(core, 'month_range', return_value=[(2024, 6)]), \
                mock.patch.object(core, 'now_jst', return_value=now), \
                mock.patch.object(core.time, 'sleep'), \
                mock.patch.object(core, '_request_with_retry', side_effect=side_effect):
            return core.run_download(tmp, ['tepco'], retry_failed_pass=True)

    def test_failed_retry_is_counted_once(self):
        stats = self.run_with(requests.ConnectionError('down'))
        self.assertEqual(stats['error'], 1)
        self.assertEqual(len(stats['events']['tepco']), 1)

    def test_recovered_retry_is_not_an_error(self):
        csv_text = (core.SAVE_DIR / '2024-06' / 'tepco_202406.csv').read_text(encoding='utf-8-sig')
        ok = mock.Mock(content=csv_text.encode('utf-8'))
        stats = self.run_with([requests.ConnectionError('down'), ok])
        self.assertEqual(stats['error'], 0)
        self.assertEqual([e['status'] for e in stats['events']['tepco']], ['new'])


class OutageTest(unittest.TestCase):
    def test_estat_outage_does_not_stop_update(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(jcore, 'JP_STATS_DIR', Path(tmp)), \
                mock.patch.object(jcore, 'LOCAL_EP002_DIR', Path(tmp) / 'none'), \
                mock.patch.object(core, '_request_with_retry', side_effect=requests.ConnectionError('down')):
            res = jcore.update_all_jp_stats()
            self.assertTrue((Path(tmp) / 'fetch_status.json').exists())
        self.assertEqual(res['stte']['status'], 'error')
        self.assertEqual(res['hosoku']['status'], 'error')


class EnergyChartsOutageTest(unittest.TestCase):
    def test_dead_source_is_tried_once(self):
        with mock.patch.object(ocore, '_energy_charts_down', False), \
                mock.patch.object(ocore.time, 'sleep'), \
                mock.patch.object(core, '_request_with_retry', side_effect=requests.ConnectionError('down')) as req:
            power = ocore.fetch_energy_charts()
            flows = ocore.fetch_energy_charts_cbpf()
        self.assertEqual(req.call_count, 1)
        self.assertEqual({r['status'] for r in [*power.values(), *flows.values()]}, {'error'})


class EnergyChartsRangeTest(unittest.TestCase):
    TODAY = pd.Timestamp('2027-03-10').date()

    def ranges(self, last, price_last=None):
        idx = pd.date_range(pd.Timestamp(last) - pd.Timedelta(days=5), last, freq='D')
        df = pd.DataFrame({'需要': 1.0}, index=idx)
        if price_last:
            df['価格'] = pd.Series(1.0, index=idx[idx <= price_last])
        return [(str(a), str(b)) for a, b in ocore._catchup_ranges(df, self.TODAY, 10, 35)]

    def test_normal_day_uses_recent_days(self):
        self.assertEqual(self.ranges('2027-03-09'), [('2027-02-28', '2027-03-10')])

    def test_long_outage_is_filled_without_gaps(self):
        got = self.ranges('2026-12-23')
        self.assertEqual((got[0][0], got[-1][1]), ('2026-12-23', '2027-03-10'))
        for (_, end), (start, _) in zip(got, got[1:]):
            self.assertEqual(pd.Timestamp(start) - pd.Timestamp(end), pd.Timedelta(days=1))

    def test_price_only_gap_is_refetched(self):
        self.assertEqual(self.ranges('2027-03-09', '2027-03-05')[0][0], '2027-02-28')
        idx = pd.date_range('2027-01-01', '2027-03-09', freq='D')
        df = pd.DataFrame({'需要': 1.0, '価格': pd.Series(1.0, index=idx[:40])}, index=idx)
        self.assertEqual(str(ocore._catchup_ranges(df, self.TODAY, 10, 35)[0][0]), '2027-02-09')

    def test_failure_midway_stops_so_next_run_resumes(self):
        saved = pd.DataFrame({'需要': 1.0}, index=pd.date_range('2026-01-01', '2026-01-05', freq='D'))
        part = pd.DataFrame({'需要': [2.0]}, index=pd.to_datetime(['2026-01-10']))
        only_de = {'de': ocore.OVERSEAS_REGIONS['de']}
        with mock.patch.object(ocore, '_energy_charts_down', False), \
                mock.patch.object(ocore, 'OVERSEAS_REGIONS', only_de), \
                mock.patch.object(ocore.time, 'sleep'), \
                mock.patch.object(ocore, 'load_overseas_region', return_value=saved), \
                mock.patch.object(ocore, '_save_monthly_partitioned', return_value={'new': 0, 'updated': 1, 'unchanged': 0}) as save, \
                mock.patch.object(ocore, '_fetch_energy_charts_region', side_effect=[part, requests.Timeout('x')]) as get:
            res = ocore.fetch_energy_charts()
        self.assertEqual((get.call_count, save.call_count, res['de']['status']), (2, 1, 'error'))


class EiaTest(unittest.TestCase):
    def run_eia(self, saved, **fetch):
        us = {k: ocore.OVERSEAS_REGIONS[k] for k in ('us48', 'pjm', 'ercot')}
        with mock.patch.object(ocore, 'OVERSEAS_REGIONS', us), mock.patch.object(ocore.time, 'sleep'), \
                mock.patch.object(ocore, 'load_overseas_region', return_value=saved), \
                mock.patch.object(ocore, '_save_monthly_partitioned', return_value={'new': 0, 'updated': 1, 'unchanged': 0}), \
                mock.patch.object(ocore, '_fetch_eia_respondent', **fetch) as get:
            return ocore.fetch_eia(api_key='SECRETKEY'), get

    def test_long_outage_is_filled_from_last_saved_day(self):
        today = pd.Timestamp.now(tz='UTC').tz_localize(None).normalize()
        last = today - pd.Timedelta(days=75)
        saved = pd.DataFrame({'需要': 1.0}, index=pd.date_range(last - pd.Timedelta(days=3), last, freq='h'))
        res, get = self.run_eia(saved, return_value=pd.DataFrame({'需要': [1.0]}, index=[today]))
        us48 = [(c.args[2], c.args[3]) for c in get.call_args_list if c.args[0] == 'US48']
        self.assertEqual(us48[0][0].date(), last.date())
        self.assertGreaterEqual(us48[-1][1].date(), today.date())
        for (_, end), (start, _) in zip(us48, us48[1:]):
            self.assertEqual(start, end)
        self.assertEqual({r['status'] for r in res.values()}, {'ok'})

    def test_rejected_key_stops_at_once_without_leaking_it(self):
        resp = mock.Mock(status_code=403)
        resp.json.return_value = {'error': {'code': 'API_KEY_INVALID', 'message': 'SECRETKEY'}}
        sess = mock.Mock()
        sess.get.return_value = resp
        with mock.patch.object(ocore.requests, 'Session', return_value=sess), \
                mock.patch.object(ocore, 'load_overseas_region', return_value=None), mock.patch.object(ocore.time, 'sleep'):
            res = ocore.fetch_eia(api_key='SECRETKEY')
        self.assertEqual(sess.get.call_count, 1)
        self.assertEqual([r['status'] for r in res.values()], ['error'] * 3)
        self.assertIn('API_KEY_INVALID', res['us48']['detail'])
        self.assertNotIn('SECRETKEY', str(res))

    def test_unexplained_403_is_diagnosed_without_key(self):
        def reply(code=None, text=''):
            r = mock.Mock(status_code=403, text=text)
            r.json.side_effect = None if code else ValueError('not json')
            r.json.return_value = {'error': {'code': code}}
            return r
        denied = '<style>a{}</style><h1>Access Denied</h1> key&#61;SECRETKEY'
        for probe, expected in ((reply('API_KEY_MISSING'), '受け付けられました'), (reply(text='x'), '同じく拒否'),
                                (requests.Timeout('x'), '確認できませんでした')):
            sess = mock.Mock()
            sess.get.side_effect = [reply(text=denied), probe]
            with mock.patch.object(ocore.requests, 'Session', return_value=sess), \
                    mock.patch.object(ocore, 'load_overseas_region', return_value=None), mock.patch.object(ocore.time, 'sleep'):
                res = ocore.fetch_eia(api_key='SECRETKEY')
            self.assertEqual(sess.get.call_count, 2)
            first, second = sess.get.call_args_list
            self.assertNotIn('params', second.kwargs)
            self.assertEqual(first.kwargs['headers'], second.kwargs['headers'])
            self.assertIn('入口で', res['us48']['detail'])
            self.assertIn(expected, res['ercot']['detail'])
            self.assertIn('Access Denied key=***', res['us48']['detail'])
            self.assertNotIn('SECRETKEY', str(res))

    def fetch_one(self, respondent):
        def get(url, params, headers, timeout):
            q = json.loads(headers['X-Params'])
            self.assertEqual(params, {'api_key': 'SECRETKEY'})
            self.assertEqual(q['facets'], {'respondent': ['PJM']})
            code = {'fueltype': 'SUN'} if 'fuel-type' in url else {'type': 'D'}
            r = mock.Mock(status_code=200)
            r.json.return_value = {'response': {'data': [{'period': q['start'], 'respondent': respondent, 'value': '5', **code}]}}
            return r
        sess = mock.Mock()
        sess.get.side_effect = get
        t = pd.Timestamp('2026-12-17', tz='UTC').to_pydatetime()
        with mock.patch.object(ocore.time, 'sleep'):
            return ocore._fetch_eia_respondent('PJM', 'SECRETKEY', t, t + pd.Timedelta(days=1), sess)

    def test_conditions_are_sent_in_header(self):
        df = self.fetch_one('PJM')
        self.assertEqual((df['太陽光'].iloc[0], df['需要'].iloc[0]), (5, 5))

    def test_unfiltered_response_is_not_saved(self):
        with self.assertRaises(RuntimeError):
            self.fetch_one('MISO')

    def test_error_detail_hides_key(self):
        res, _ = self.run_eia(None, side_effect=requests.ConnectionError('url: ?api_key=SECRETKEY'))
        self.assertNotIn('SECRETKEY', str(res))


class CaisoCatchupTest(unittest.TestCase):
    def test_long_outage_goes_back_to_last_saved_day(self):
        today = (pd.Timestamp.now(tz='UTC').tz_localize(None) - pd.Timedelta(hours=8)).normalize()
        saved = pd.DataFrame({'需要': [1.0]}, index=[today - pd.Timedelta(days=20) + pd.Timedelta(hours=20)])
        with mock.patch.object(ocore, 'load_overseas_region', return_value=saved), mock.patch.object(ocore.time, 'sleep'), \
                mock.patch.object(ocore, '_fetch_caiso_day', return_value=None) as get:
            ocore.fetch_caiso()
        self.assertEqual(get.call_args_list[0].args[0], (today - pd.Timedelta(days=20)).date())
        self.assertEqual(get.call_args_list[-1].args[0], today.date())


class IndiaScadaTest(unittest.TestCase):
    def make_day(self, date):
        t = pd.date_range(date, periods=96, freq='15min')
        return pd.DataFrame({
            'date': t.strftime('%Y-%m-%d'), 'time': t.strftime('%H:%M'),
            'demand_met_mw': 200000, 'nuclear_mw': 6000, 'wind_mw': 10000, 'solar_mw': 20000,
            'hydro_mw': 15000, 'gas_mw': 2000, 'thermal_mw': 146700, 'others_mw': 2000,
            'net_trans_exchange_mw': -1000, 'storage_demand_mw': 500, 'storage_gen_mw': 2000,
        })

    def test_units_signs_and_columns(self):
        out = ocore.parse_india_scada(self.make_day('2026-12-01'))
        self.assertEqual(len(out), 48)
        row = out.iloc[0]
        self.assertEqual(row['火力'], 148700)
        self.assertEqual((row['揚水発電'], row['揚水動力']), (2000, -500))
        self.assertEqual((row['連系線移入'], row['連系線移出']), (0, -1000))

    def test_telemetry_dropout_is_blank(self):
        raw = self.make_day('2026-12-01')
        raw.loc[40:41, 'thermal_mw'] = 80000  # 10:00〜10:15 の欠落
        raw.loc[50, 'thermal_mw'] = 80000     # 12:30 だけの欠落は 12:45 の値を使う
        out = ocore.parse_india_scada(raw)
        self.assertTrue(pd.isna(out.loc['2026-12-01 10:00', '火力']))
        self.assertEqual(out.loc['2026-12-01 10:00', '需要'], 200000)
        self.assertEqual(out.loc['2026-12-01 12:30', '火力'], 148700)

    def test_mostly_broken_day_has_no_generation(self):
        raw = self.make_day('2026-12-01')
        raw.loc[30:, 'hydro_mw'] = 0
        out = ocore.parse_india_scada(raw)
        self.assertTrue(out['太陽光'].isna().all())
        self.assertTrue(out['需要'].notna().all())


class IndiaCurtailTest(unittest.TestCase):
    def test_elj_uses_state_rows_only(self):
        raw = pd.DataFrame({
            'date': ['2026-12-01'] * 4, 'entity_kind': ['re_state', 're_state', 're_state', 'ists_station'],
            'wind_curtailed_gwh': [1, 2, 0, 3], 'solar_curtailed_gwh': [4, 5, 700, 9],
        })
        out = ocore.parse_curtail_elj(raw)
        self.assertEqual((out['通常_風力'].iloc[0], out['通常_太陽光'].iloc[0]), (3, 9))


class KpxTest(unittest.TestCase):
    def test_columns_and_estimated_demand(self):
        row = {
            'coal': '25000', 'localCoal': '300', 'gas': '20000', 'oil': '200', 'nuclearPower': '20000',
            'waterPower': '100', 'windPower': '500', 'sunlight': '4000', 'ppa': '7000', 'btm': '2000',
            'raisingWater': '-2000', 'essMw': '-700', 'newRenewable': '3300',
        }
        rows = [{**row, 'regDate': f'2026-12-22 12:{m:02d}'} for m in range(0, 30, 5)]
        rows.append({**row, 'regDate': '2026-12-22 12:30', 'nuclearPower': '0'})  # 計測の欠落
        out = ocore.parse_kpx('var ictArr = ' + json.dumps(rows) + ';')
        self.assertEqual(len(out), 1)
        got = out.iloc[0]
        self.assertEqual((got['火力'], got['太陽光'], got['その他']), (45500, 13000, 4000))
        self.assertEqual((got['揚水動力'], got['蓄電池充電'], got['揚水発電']), (-2000, -700, 0))
        self.assertEqual(got['需要'], 45500 + 20000 + 100 + 13000 + 500 + 4000 - 2700)


class ElexonTest(unittest.TestCase):
    T1, T2 = '2026-06-15T12:00:00Z', '2026-06-15T12:30:00Z'

    def _fuel(self, t):
        vals = {'CCGT': 5000, 'OCGT': 10, 'COAL': 0, 'OIL': 0, 'NUCLEAR': 3000, 'NPSHYD': 400, 'WIND': 2200,
                'BIOMASS': 1700, 'OTHER': 300, 'PS': -600, 'INTFR': 2000, 'INTNED': 500, 'INTIRL': -450}
        return [{'startTime': t, 'fuelType': k, 'generation': v} for k, v in vals.items()]

    def test_mapping_and_demand_includes_solar(self):
        out = ocore.parse_elexon(
            self._fuel(self.T1) + self._fuel(self.T2),
            [{'startTime': t, 'initialDemandOutturn': 13000} for t in (self.T1, self.T2)],
            [{'startTime': self.T1, 'data': [{'psrType': 'Solar', 'quantity': 11000.0}, {'psrType': 'Nuclear', 'quantity': 1}]}],
        )
        got = out.loc['2026-06-15 12:00']
        self.assertEqual((got['火力'], got['太陽光'], got['需要']), (5010, 11000, 24000))
        self.assertEqual((got['連系線移入'], got['連系線移出']), (2500, -450))
        self.assertEqual((got['揚水発電'], got['揚水動力']), (0, -600))
        # 太陽光が未公表の時刻は、需要を小さく見せず空欄にする
        self.assertTrue(pd.isna(out.loc['2026-06-15 12:30', '需要']))
        self.assertEqual(out.loc['2026-06-15 12:30', '火力'], 5010)

    def test_dropped_metering_is_blank(self):
        fuel = [{**r, 'generation': 0} if not r['fuelType'].startswith('INT') else r for r in self._fuel(self.T1)]
        out = ocore.parse_elexon(
            fuel, [{'startTime': self.T1, 'initialDemandOutturn': 14000}],
            [{'startTime': self.T1, 'data': [{'psrType': 'Solar', 'quantity': 3000.0}]}],
        ).iloc[0]
        self.assertEqual((out['需要'], out['太陽光']), (17000, 3000))
        self.assertTrue(out.drop(['需要', '太陽光']).isna().all())

    def test_failure_keeps_saved_chunks(self):
        ok = mock.Mock()
        ok.json.side_effect = [{'data': self._fuel(self.T1)}, {'data': []}, {'data': []}]
        with tempfile.TemporaryDirectory() as td, mock.patch.object(ocore, 'OVERSEAS_DIR', Path(td)), \
                mock.patch.object(ocore.time, 'sleep'), \
                mock.patch.object(core, '_request_with_retry', side_effect=[ok, ok, ok, requests.Timeout('x')]):
            res = ocore.fetch_elexon()
            self.assertEqual((res['status'], res['rows']), ('error', 1))
            self.assertTrue((Path(td) / 'uk' / '2026-06.csv').exists())


if __name__ == '__main__':
    unittest.main()
