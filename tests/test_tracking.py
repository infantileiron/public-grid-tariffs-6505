from concurrent.futures import ThreadPoolExecutor
from time import perf_counter

from app.access import Actor
from app.domain.contracts import Q, RECORDS
from app.domain.eligibility import apply_shift, bill, shifted_loads
from app.errors import BusinessError, Conflict
from tests.support import CatalogCase, PUBLISHER, VIEWER

COLD = {'text':'取暖季','zone':'north','meter':'smart','usage':'home','day':'2026-12-09',
        'kwh':[3125,0,0],'shift_kwh':2}
STABLE = next(row for row in RECORDS if row['id'] == 'RATE-STABLE')


class QuoteTests(CatalogCase):
    def test_stable_card_quotes_both_shifts_at_the_same_cent(self):
        self.assertEqual(bill(STABLE, (3125, 0, 0)), 218756)
        self.assertEqual(bill(STABLE, apply_shift((3125, 0, 0), 2)), 218756)

    def test_single_rounding_keeps_exact_half_cent(self):
        # 3125 * 0.7000176 yuan = 2187.555 yuan = 218755.5 cents. Half-up once.
        self.assertEqual(bill(STABLE, (3125, 0, 0)), 218756)

    def test_shift_field_reads_scalar_and_pair(self):
        self.assertEqual(shifted_loads(2), 2)
        self.assertEqual(shifted_loads([2, 2]), 2)
        self.assertEqual(shifted_loads({'移班电量': 2}), 2)
        for bad in (True, -1, [2, 3], {'移班电量': '2'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                shifted_loads(bad)

    def test_shift_cannot_exceed_peak(self):
        with self.assertRaisesRegex(ValueError, '峰段'):
            apply_shift((1, 0, 0), 2)


class RecommendationTests(CatalogCase):
    def test_search_quotes_each_applicable_card_in_cents(self):
        self.seed()
        result = self.catalog.search(VIEWER, COLD)
        rows = {row['id']: row for row in result['items']}
        self.assertEqual((rows['RATE-STABLE']['regular_cents'], rows['RATE-STABLE']['shift_cents']),
                         (218756, 218756))
        self.assertEqual((rows['RATE-TOU']['regular_cents'], rows['RATE-TOU']['shift_cents']),
                         (218750, 218758))
        self.assertEqual(result['shift_kwh'], 2)

    def test_worst_case_bill_puts_the_shared_slot_card_first(self):
        self.seed()
        result = self.catalog.search(VIEWER, COLD)
        # The time-of-use card wins a regular shift but loses a moved one. With
        # one shared slot the stable card's 218756 worst case is recommended.
        self.assertEqual(result['items'][0]['id'], 'RATE-STABLE')
        self.assertEqual(result['recommended'], 'RATE-STABLE')


class FollowTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.generation = self.seed()
        quoted = self.catalog.search(VIEWER, COLD)
        self.card = quoted['items'][0]
        self.payload = {'watch': 'SUB-900', 'rate': self.card['id'], 'revision': self.card['revision'],
                        'eligibility': COLD, 'regular_cents': self.card['regular_cents'],
                        'shift_cents': self.card['shift_cents']}

    def follow(self, key, payload=None, expected=None, actor=VIEWER):
        body = {'command': 'follow_rate', 'expected_generation': self.generation
                if expected is None else expected, 'payload': payload or self.payload}
        return self.catalog.edit(actor, 'operate', body, key)

    def test_follow_registers_the_recommended_card_with_both_trials(self):
        result = self.follow('first')
        self.assertGreater(result['generation'], self.generation)
        self.assertEqual(result['response']['rate'], 'RATE-STABLE')
        self.assertEqual(result['response']['regular_cents'], 218756)
        self.assertEqual(result['response']['shift_cents'], 218756)

    def test_watch_number_may_not_be_reused_for_another_card(self):
        other = dict(self.payload, watch='SUB-01', rate='RATE-W2', revision=2,
                     regular_cents=1, shift_cents=1)
        with self.assertRaisesRegex(BusinessError, '跟踪号冲突'):
            self.follow('clash', other)

    def test_lost_receipt_retry_does_not_take_a_second_slot(self):
        first = self.follow('first')
        replay = self.follow('second', expected=first['generation'])
        self.assertEqual(replay['generation'], first['generation'])
        self.assertTrue(replay['response']['duplicate'])
        watching = [row['id'] for row in self.catalog.search(VIEWER, COLD)['items'] if row['watching']]
        self.assertEqual(watching.count(self.card['id']), 1)
        self.assertEqual(len(watching), 1 + (self.card['id'] != 'RATE-W1'))

    def test_wrong_trial_quote_is_rejected_before_registration(self):
        with self.assertRaisesRegex(BusinessError, '常班试算'):
            self.follow('wrong', {**self.payload, 'regular_cents': 1})
        self.assertEqual(self.catalog.status()['generation'], self.generation)

    def test_unrelated_zone_change_keeps_the_original_generation_usable(self):
        elsewhere = dict(STABLE, id='RATE-FAR', zone='south', notice='南片 77-N')
        self._publish([{'id':'RATE-FAR','sequence':1,'record':elsewhere}])
        result = self.follow('still-valid')
        self.assertEqual(result['response']['rate'], 'RATE-STABLE')
        self.assertGreater(result['generation'], self.generation)

    def test_corrected_flat_price_rejects_the_old_quote_and_leaves_the_slot_empty(self):
        original = self.generation
        corrected = dict(STABLE, id='RATE-STABLE', revision=1,
                         yuan_per_kwh=['0.7000176', '0.7400176', '0.7000176'])
        self._publish([{'id':'RATE-STABLE','sequence':2,'record':corrected}])
        with self.assertRaisesRegex(Conflict, 'Quotation changed'):
            self.follow('stale', expected=original)
        self.assertEqual([row['id'] for row in self.catalog.search(VIEWER, COLD)['items'] if row['watching']],
                         ['RATE-W1'])

    def test_stale_regular_only_quote_is_also_rejected(self):
        original = self.generation
        corrected = dict(STABLE, id='RATE-STABLE', revision=1,
                         yuan_per_kwh=['0.7100176', '0.7000176', '0.7000176'])
        self._publish([{'id':'RATE-STABLE','sequence':2,'record':corrected}])
        payload = {key: value for key, value in self.payload.items() if key != 'shift_cents'}
        with self.assertRaises(Conflict):
            self.follow('stale-regular', payload, expected=original)

    def _publish(self, events):
        self.catalog.edit(PUBLISHER, 'ingest', {'events': events}, 'ingest-' + events[0]['id'])
        self.catalog.edit(PUBLISHER, 'publish',
                          {'revision': 1, 'expected_generation': self.generation}, 'publish-' + events[0]['id'])
        self.generation = self.catalog.status()['generation']


class LatencyTests(CatalogCase):
    def test_four_clerks_eight_homes_meet_the_p95_target(self):
        generation = self.seed()
        filler = [{'id': f'FILL-{n:03d}', 'sequence': 1,
                   'record': {'id': f'FILL-{n:03d}', 'kind': 'rate', 'title': f'北片补充电价 {n}',
                              'zone': 'north', 'meter': ['smart'], 'usage': ['home'], 'season': 'winter',
                              'months': [[10, 3]], 'start': '2026-10-01', 'end': '2027-04-01', 'revision': 1,
                              'status': 'open', 'charge': 0, 'yuan_per_kwh': ['0.72', '0.75', '0.71'],
                              'notice': f'补充 {n}'}} for n in range(256 - len(RECORDS))]
        self.catalog.edit(PUBLISHER, 'ingest', {'events': filler}, 'fill')
        self.catalog.edit(PUBLISHER, 'publish', {'revision': 1, 'expected_generation': generation}, 'publish-fill')

        clerk = Actor('clerk', 'viewer')
        samples = []

        def shift(_):
            for _ in range(8):
                start = perf_counter()
                self.catalog.search(clerk, COLD)
                samples.append(perf_counter() - start)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(shift, range(4)))
        samples.sort()
        self.assertEqual(len(samples), 32)
        self.assertLess(samples[int(len(samples) * 0.95)], 0.180)
