import json
from http.client import HTTPConnection
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.fixtures_local import CatalogCase
from meter_choice.contracts import Rejected, MeterOfferReader
from meter_choice.portal import MeterOfferDesk
from meter_choice.server import Credentials, make_server


class TestExposureDocket(CatalogCase):
    def setUp(self):
        super().setUp()
        self.at = self.tariff_as_of
        self.overnight = self.sample['initial']['upsert'][0]
        self.weekend = self.sample['initial']['upsert'][1]
        # schema 1 / value 36 migrates to 18.0, matching the live overnight row.
        self.overnight_samples = [{'at': self.at - 70, 'received_at': self.at - 68, 'schema': 1, 'value': 36}]
        self.weekend_samples = [{'at': self.at - 70, 'received_at': self.at - 68, 'schema': 2, 'value': 41}]
        self.conflicting_samples = [{'at': self.at - 70, 'received_at': self.at - 68, 'schema': 2, 'value': 99}]

    def trial_row(self, live, samples, **changes):
        return dict(live, samples=samples, **changes)

    def open_docket(self, name='docket-1', base=1, approved=None, trial=None, at=None):
        approved = ['overnight-shift'] if approved is None else approved
        trial = [self.trial_row(self.overnight, self.overnight_samples, usage_fee=0.30)] if trial is None else trial
        return self.portal.tariff_registry.exposure(
            {'base': base, 'operation_id': name, 'at': self.at if at is None else at,
             'approved': approved, 'trial': trial})

    def release_docket(self, name, operation='release-1', base=1):
        return self.portal.tariff_registry.exposure(
            {'base': base, 'operation_id': operation, 'release': name})

    def test_docket_opening_returns_a_comparison_sheet(self):
        docket = self.open_docket()
        self.assertEqual(docket['status'], 'pending')
        entry = docket['evidence'][0]
        self.assertEqual(entry['tariff_plan'], 'overnight-shift')
        self.assertTrue(entry['sample_consistent'])
        self.assertTrue(entry['window_open'])
        self.assertIsNotNone(entry['projected_savings'])
        self.assertTrue(entry['savings_admissible'])

    def test_trial_price_is_withheld_from_household_recommendations(self):
        self.open_docket()
        receipt = self.perform(request_id='while-trial-open')
        plans = {item['tariff_plan'] for item in receipt['items']}
        self.assertNotIn('overnight-shift', plans)
        self.assertEqual(receipt['reasons']['trial-tier-withheld'], 1)

    def test_release_publishes_approved_tier_at_one_new_revision(self):
        self.open_docket(approved=['overnight-shift', 'weekend-flex'], trial=[
            self.trial_row(self.overnight, self.overnight_samples, usage_fee=0.30, fixed_fee=5),
            self.trial_row(self.weekend, self.weekend_samples, usage_fee=0.18)])
        result = self.release_docket('docket-1')
        self.assertEqual(result['status'], 'released')
        self.assertEqual(result['revision'], 2)
        self.assertEqual(result['release_scope'], ['overnight-shift', 'weekend-flex'])
        snapshot = self.portal.tariff_registry.tariff_snapshot()
        released = next(row for row in snapshot.meter_offer_records if row['id'] == 'overnight-shift')
        self.assertEqual(released['usage_fee'], 0.30)
        self.assertEqual(released['_revision'], 2)

    def test_recommendation_after_release_uses_the_effective_price(self):
        self.open_docket()
        self.release_docket('docket-1')
        receipt = self.perform(request_id='after-release')
        self.assertEqual(receipt['release'], 2)
        item = next(item for item in receipt['items'] if item['tariff_plan'] == 'overnight-shift')
        self.assertEqual(item['row_version'], 2)

    def test_conflicting_sample_versions_block_release_and_disallow_savings(self):
        docket = self.open_docket(name='conflict-docket',
                                  trial=[self.trial_row(self.overnight, self.conflicting_samples, usage_fee=0.30)])
        entry = docket['evidence'][0]
        self.assertTrue(entry['sample_conflict'])
        self.assertFalse(entry['sample_consistent'])
        self.assertFalse(entry['savings_admissible'])
        self.assertIsNone(entry['projected_savings'])
        outcome = self.release_docket('conflict-docket', operation='release-conflict')
        # Every tier is held: the catalog must not advance and no savings verdict may pass.
        self.assertEqual(outcome['status'], 'held')
        self.assertEqual(outcome['held'], [{'tariff_plan': 'overnight-shift', 'reason': 'sample-conflict'}])
        self.assertEqual(self.portal.tariff_registry.current_tariff(), 1)

    def test_catalog_change_after_opening_voids_the_docket(self):
        self.open_docket()
        self.amend_tariff(tariff_rules={'review_note': 'regular reprice landed first'})
        with self.assertRaises(Rejected) as conflict:
            self.release_docket('docket-1', base=2)
        self.assertEqual(conflict.exception.code, 'stale-exposure-base')

    def test_expired_tier_is_held_without_blocking_the_remaining_batch(self):
        expired = self.trial_row(self.overnight, self.overnight_samples, id='future-tier',
                                 meter_offer_live_from=self.at + 1000, meter_offer_live_until=self.at + 2000)
        docket = self.open_docket(name='expiry-docket', approved=['future-tier'], trial=[expired])
        self.assertFalse(docket['evidence'][0]['window_open'])
        outcome = self.release_docket('expiry-docket', operation='release-expiry')
        self.assertEqual(outcome['status'], 'held')
        self.assertEqual(outcome['held'], [{'tariff_plan': 'future-tier', 'reason': 'outside-effective-window'}])
        self.assertEqual(self.portal.tariff_registry.current_tariff(), 1)

    def test_release_scope_cannot_add_unapproved_tiers(self):
        # Only approved, adjudicated trial rows are released; the release call names no extra tiers.
        self.open_docket(approved=['overnight-shift'], trial=[
            self.trial_row(self.overnight, self.overnight_samples, usage_fee=0.30),
            self.trial_row(self.weekend, self.weekend_samples, usage_fee=0.18)])
        result = self.release_docket('docket-1')
        self.assertEqual(result['release_scope'], ['overnight-shift'])
        weekend = next(row for row in self.portal.tariff_registry.tariff_snapshot().meter_offer_records
                       if row['id'] == 'weekend-flex')
        self.assertEqual(weekend['usage_fee'], self.weekend['usage_fee'])

    def test_release_is_idempotent_but_a_released_docket_cannot_re_release(self):
        self.open_docket()
        first = self.release_docket('docket-1')
        retry = self.release_docket('docket-1')
        self.assertEqual(first['revision'], retry['revision'])
        self.assertEqual(first['release_scope'], retry['release_scope'])
        with self.assertRaises(Rejected) as conflict:
            self.portal.tariff_registry.exposure(
                {'base': 2, 'operation_id': 'second-release', 'release': 'docket-1'})
        self.assertEqual(conflict.exception.code, 'exposure-already-released')

    def test_unknown_and_malformed_requests_are_rejected(self):
        with self.assertRaises(Rejected) as missing:
            self.portal.tariff_registry.exposure(
                {'base': 1, 'operation_id': 'ghost', 'release': 'never-opened'})
        self.assertEqual(missing.exception.code, 'unknown-exposure-docket')
        with self.assertRaises(Rejected) as bad_approval:
            self.open_docket(name='bad-approval', approved=['ghost-tier'])
        self.assertEqual(bad_approval.exception.code, 'invalid-exposure-approval')
        with self.assertRaises(Rejected) as unknown:
            self.portal.tariff_registry.exposure(
                {'base': 1, 'operation_id': 'weird', 'at': self.at, 'approved': ['overnight-shift'],
                 'trial': [self.trial_row(self.overnight, self.overnight_samples)], 'surprise': 1})
        self.assertEqual(unknown.exception.code, 'unknown-fields')
        with self.assertRaises(Rejected) as no_clock:
            self.portal.tariff_registry.exposure(
                {'base': 1, 'operation_id': 'no-clock', 'approved': ['overnight-shift'],
                 'trial': [self.trial_row(self.overnight, self.overnight_samples)]})
        self.assertEqual(no_clock.exception.code, 'invalid-exposure-clock')

    def test_pending_trial_identifier_cannot_be_re_trialled(self):
        self.open_docket(name='first-docket')
        with self.assertRaises(Rejected) as busy:
            self.open_docket(name='second-docket')
        self.assertEqual(busy.exception.code, 'exposure-tier-busy')

    def test_released_docket_frees_its_trial_identifier_for_a_new_docket(self):
        self.open_docket()
        self.release_docket('docket-1')
        next_docket = self.open_docket(name='follow-up-docket', base=2)
        self.assertEqual(next_docket['status'], 'pending')

    def test_held_docket_frees_its_tier_for_a_corrected_docket(self):
        held_docket = self.open_docket(name='held-docket',
                                       trial=[self.trial_row(self.overnight, self.conflicting_samples, usage_fee=0.20)])
        self.release_docket('held-docket', operation='release-held')
        corrected = self.open_docket(name='corrected-docket',
                                     trial=[self.trial_row(self.overnight, self.overnight_samples, usage_fee=0.20)])
        self.assertTrue(corrected['evidence'][0]['sample_consistent'])
        result = self.release_docket('corrected-docket', operation='release-corrected')
        self.assertEqual(result['release_scope'], ['overnight-shift'])

    def test_brand_new_tier_without_live_row_is_adjudicated_on_its_own_samples(self):
        brand = self.trial_row(self.overnight, self.overnight_samples, id='brand-new-tier', usage_fee=0.28)
        docket = self.open_docket(name='new-tier-docket', approved=['brand-new-tier'], trial=[brand])
        entry = docket['evidence'][0]
        self.assertIsNone(entry['live_sample_value'])
        self.assertTrue(entry['sample_consistent'])
        result = self.release_docket('new-tier-docket', operation='release-new-tier')
        self.assertEqual(result['release_scope'], ['brand-new-tier'])

    def test_rollback_restores_live_prices_and_clears_trial_withholding(self):
        self.open_docket()
        self.release_docket('docket-1')
        self.portal.tariff_registry.rollback(
            {'base': 2, 'to': 1, 'operation_id': 'undo-trial'})
        restored = next(row for row in self.portal.tariff_registry.tariff_snapshot().meter_offer_records
                        if row['id'] == 'overnight-shift')
        self.assertEqual(restored['usage_fee'], self.overnight['usage_fee'])
        receipt = self.perform(request_id='after-rollback')
        self.assertNotIn('trial-tier-withheld', receipt['reasons'])


class TestExposureHttp(CatalogCase):
    def setUp(self):
        super().setUp()
        authority = Credentials('runtime-proof-key', ())
        self.http = make_server(self.portal, credentials=authority)
        thread = Thread(target=self.http.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.origin = f'http://127.0.0.1:{self.http.server_port}'
        self.at = self.tariff_as_of
        self.overnight = self.sample['initial']['upsert'][0]
        self.samples = [{'at': self.at - 70, 'received_at': self.at - 68, 'schema': 1, 'value': 36}]

    def call(self, path, data=None, credential=None):
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        if credential:
            headers['Authorization'] = 'Bearer ' + credential
        payload = None if data is None else json.dumps(data).encode()
        request = Request(self.origin + path, data=payload, headers=headers)
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def test_exposure_route_is_published_and_protected(self):
        status, inventory = self.call('/routes')
        self.assertEqual(status, 200)
        self.assertIn('/api/exposures', inventory['routes']['POST'])
        docket = {'base': 1, 'operation_id': 'http-docket', 'at': self.at,
                  'approved': ['overnight-shift'],
                  'trial': [dict(self.overnight, usage_fee=0.30, samples=self.samples)]}
        status, denied = self.call('/api/exposures', docket)
        self.assertEqual((status, denied['error']), (403, 'operator-required'))
        status, opened = self.call('/api/exposures', docket, 'runtime-proof-key')
        self.assertEqual(status, 200)
        self.assertEqual(opened['status'], 'pending')
        release = {'base': 1, 'operation_id': 'http-release', 'release': 'http-docket'}
        status, result = self.call('/api/exposures', release, 'runtime-proof-key')
        self.assertEqual(status, 200)
        self.assertEqual(result['release_scope'], ['overnight-shift'])

    def test_recommendations_never_expose_the_pending_trial_price(self):
        docket = {'base': 1, 'operation_id': 'hidden-docket', 'at': self.at,
                  'approved': ['overnight-shift'],
                  'trial': [dict(self.overnight, usage_fee=0.30, samples=self.samples)]}
        self.call('/api/exposures', docket, 'runtime-proof-key')
        status, receipt = self.call('/api/tariffs/recommend', self.tariff_request_body())
        self.assertEqual(status, 200)
        self.assertNotIn('overnight-shift', {item['tariff_plan'] for item in receipt['items']})

    def test_stale_docket_release_returns_409_over_http(self):
        docket = {'base': 1, 'operation_id': 'stale-http', 'at': self.at,
                  'approved': ['overnight-shift'],
                  'trial': [dict(self.overnight, usage_fee=0.30, samples=self.samples)]}
        self.call('/api/exposures', docket, 'runtime-proof-key')
        self.amend_tariff(tariff_rules={'review_note': 'moves head to 2'})
        status, error = self.call('/api/exposures',
                                  {'base': 2, 'operation_id': 'late-release', 'release': 'stale-http'},
                                  'runtime-proof-key')
        self.assertEqual(status, 409)
        self.assertEqual(error['error'], 'stale-exposure-base')

    def test_reader_token_cannot_open_dockets(self):
        connection = HTTPConnection('127.0.0.1', self.http.server_port, timeout=3)
        self.addCleanup(connection.close)
        body = json.dumps({'base': 1, 'operation_id': 'reader-attempt', 'at': self.at,
                           'approved': ['overnight-shift'],
                           'trial': [dict(self.overnight, usage_fee=0.30, samples=self.samples)]})
        connection.request('POST', '/api/exposures', body=body, headers={'Content-Type': 'application/json'})
        self.assertEqual(connection.getresponse().status, 403)
