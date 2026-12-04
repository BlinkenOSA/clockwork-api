from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connections
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.reverse import reverse

from archival_unit.tests.helpers import make_fonds, make_subfonds, make_series
from clockwork_api.tests.no_index_signals_mixin import NoIndexSignalsMixin
from clockwork_api.tests.test_views_base_class import TestViewsBaseClass
from container.barcodes import MAX_BARCODE_NUMBER, reserve_barcode
from container.models import BARCODE_RESERVATION_TTL, BarcodeReservation, BarcodeSequence, Container
from container.tests.helpers import make_container
from controlled_list.tests.helpers import make_carrier_types


class BarcodeViewsTest(NoIndexSignalsMixin, TestViewsBaseClass):
    def setUp(self):
        super().setUp()
        self.series = make_series(make_subfonds(make_fonds()))
        self.carrier_type = make_carrier_types()
        self.container = make_container(self.series, self.carrier_type)
        self.url = reverse('container-v1:container-barcode-reserve')
        self.detail_url = reverse('container-v1:container-detail', kwargs={'pk': self.container.pk})

    def reserve(self, token=None):
        data = {} if token is None else {'barcode_reservation_token': token}
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        return response.data

    def expire(self, data):
        BarcodeReservation.objects.filter(barcode=data['barcode']).update(
            date_created=timezone.now() - BARCODE_RESERVATION_TTL,
        )

    def test_repeat_click_reuses_reservation_without_extending_expiry(self):
        first = self.reserve()
        reservation = BarcodeReservation.objects.get(barcode=first['barcode'])
        with patch('container.barcodes.timezone.now', return_value=reservation.date_created + BARCODE_RESERVATION_TTL / 2):
            repeated = self.reserve(first['barcode_reservation_token'])
        self.assertEqual(repeated, first)
        self.assertEqual(BarcodeReservation.objects.count(), 1)
        expires_at = parse_datetime(first['barcode_reservation_expires_at'])
        self.assertIsNotNone(expires_at.utcoffset())
        if timezone.is_naive(reservation.expires_at):
            self.assertEqual(expires_at, timezone.make_aware(reservation.expires_at))
        else:
            self.assertEqual(expires_at, reservation.expires_at)

    def test_expired_values_are_recycled_and_tokens_are_rotated(self):
        first = self.reserve()
        second = self.reserve()
        self.expire(first)
        recycled = self.reserve()
        self.assertEqual(recycled['barcode'], first['barcode'])
        self.assertNotEqual(recycled['barcode_reservation_token'], first['barcode_reservation_token'])
        self.assertEqual(self.reserve()['barcode'], 'HU_OSA_00000003')
        self.assertEqual(self.reserve(second['barcode_reservation_token']), second)

    def test_click_after_expiry_gets_fresh_reservation(self):
        first = self.reserve()
        self.expire(first)
        regenerated = self.reserve(first['barcode_reservation_token'])
        self.assertEqual(regenerated['barcode'], first['barcode'])
        self.assertNotEqual(regenerated['barcode_reservation_token'], first['barcode_reservation_token'])

    def test_expired_reservation_cannot_be_saved(self):
        data = self.reserve()
        self.expire(data)
        response = self.client.patch(self.detail_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('expired', str(response.data['barcode']))
        self.container.refresh_from_db()
        self.assertIsNone(self.container.barcode)

    def test_stale_token_cannot_claim_reassigned_barcode(self):
        data = self.reserve()
        self.expire(data)
        other_user = get_user_model().objects.create_user(username='other')
        self.client.force_authenticate(user=other_user)
        self.assertEqual(self.reserve()['barcode'], data['barcode'])
        self.client.force_authenticate(user=self.user)
        response = self.client.patch(self.detail_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_saved_barcode_does_not_expire(self):
        data = self.reserve()
        response = self.client.patch(self.detail_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.expire(data)
        self.assertEqual(self.reserve()['barcode'], 'HU_OSA_00000002')
        self.container.refresh_from_db()
        self.assertEqual(self.container.barcode, data['barcode'])

    def test_manual_assignment_can_use_expired_value(self):
        data = self.reserve()
        self.expire(data)
        response = self.client.patch(self.detail_url, {'barcode': data['barcode']}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.reserve()['barcode'], 'HU_OSA_00000002')

    def test_other_user_cannot_reuse_live_reservation_token(self):
        first = self.reserve()
        other_user = get_user_model().objects.create_user(username='other')
        self.client.force_authenticate(user=other_user)
        self.assertEqual(self.reserve(first['barcode_reservation_token'])['barcode'], 'HU_OSA_00000002')

    def test_rejects_malformed_reservation_token(self):
        response = self.client.post(self.url, {'barcode_reservation_token': 'invalid'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(BarcodeReservation.objects.count(), 0)

    def test_fills_first_gap_without_jumping_to_high_imported_barcode(self):
        Container.objects.bulk_create([
            Container(archival_unit=self.series, carrier_type=self.carrier_type,
                      container_no=number + 1, barcode=f'HU_OSA_{number:08d}')
            for number in range(1, 1346)
        ])
        make_container(self.series, self.carrier_type, barcode='HU_OSA_10001212')
        make_container(self.series, self.carrier_type, barcode='HU_OSA_00001347')
        make_container(self.series, self.carrier_type, barcode='HU_OSA_00001346_extra')
        self.assertEqual(self.reserve()['barcode'], 'HU_OSA_00001346')
        self.assertEqual(self.reserve()['barcode'], 'HU_OSA_00001348')

    def test_issued_values_stay_reserved_without_saving_a_container(self):
        first = self.reserve()
        second = self.reserve()
        self.assertEqual(first['barcode'], 'HU_OSA_00000001')
        self.assertEqual(second['barcode'], 'HU_OSA_00000002')
        self.assertNotEqual(first['barcode_reservation_token'], second['barcode_reservation_token'])
        self.assertEqual(BarcodeReservation.objects.count(), 2)
        self.container.refresh_from_db()
        self.assertIsNone(self.container.barcode)

    def test_claim_reservation_when_updating_container(self):
        data = self.reserve()
        response = self.client.patch(self.detail_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn('barcode_reservation_token', response.data)
        self.container.refresh_from_db()
        self.assertEqual(self.container.barcode, data['barcode'])
        self.assertIsNotNone(BarcodeReservation.objects.get(barcode=data['barcode']).date_claimed)
        # An ordinary edit of the already assigned barcode needs no token.
        response = self.client.patch(self.detail_url, {'barcode': data['barcode']}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_claim_reservation_when_creating_container(self):
        data = self.reserve()
        response = self.client.post(reverse('container-v1:container-create'), {
            **data, 'archival_unit': self.series.pk, 'carrier_type': self.carrier_type.pk,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['barcode'], data['barcode'])

    def test_manual_assignment_cannot_take_reserved_value(self):
        data = self.reserve()
        response = self.client.patch(self.detail_url, {'barcode': data['barcode']}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('barcode', response.data)

    def test_other_user_cannot_claim_reservation_even_with_token(self):
        data = self.reserve()
        other_user = get_user_model().objects.create_user(username='other')
        self.client.force_authenticate(user=other_user)
        response = self.client.patch(self.detail_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_wrong_token_cannot_claim_reservation(self):
        data = self.reserve()
        data['barcode_reservation_token'] = self.reserve()['barcode_reservation_token']
        response = self.client.patch(self.detail_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_manual_barcodes_still_work_and_are_skipped_by_generator(self):
        response = self.client.patch(self.detail_url, {'barcode': 'HU_OSA_00000001'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.reserve()['barcode'], 'HU_OSA_00000002')

    def test_claimed_value_cannot_be_reused_after_container_barcode_changes(self):
        data = self.reserve()
        self.client.patch(self.detail_url, data, format='json')
        self.client.patch(self.detail_url, {'barcode': 'MANUAL'}, format='json')
        response = self.client.patch(self.detail_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.reserve()['barcode'], 'HU_OSA_00000002')

    def test_failed_save_does_not_consume_reservation(self):
        data = self.reserve()
        with patch.object(Container, 'save', side_effect=RuntimeError('save failed')):
            with self.assertRaises(RuntimeError):
                self.client.patch(self.detail_url, data, format='json')
        self.assertIsNone(BarcodeReservation.objects.get(barcode=data['barcode']).date_claimed)
        response = self.client.patch(self.detail_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_exhaustion_returns_error_without_reserving_an_invalid_number(self):
        BarcodeSequence.objects.update_or_create(pk=1, defaults={'next_number': MAX_BARCODE_NUMBER})
        self.assertEqual(self.reserve()['barcode'], 'HU_OSA_99999999')
        response = self.client.post(self.url, format='json')
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(BarcodeReservation.objects.count(), 1)

    def test_endpoint_requires_authentication_and_post(self):
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(BarcodeReservation.objects.count(), 0)
        self.client.force_authenticate(user=None)
        self.assertIn(self.client.post(self.url).status_code, (401, 403))
        self.assertEqual(BarcodeReservation.objects.count(), 0)


class BarcodeConcurrencyTest(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='parallel')
        BarcodeSequence.objects.get_or_create(pk=1)

    @skipUnlessDBFeature('has_select_for_update')
    def test_parallel_requests_receive_distinct_reservations(self):
        self.assert_parallel_allocations()

    @skipUnlessDBFeature('has_select_for_update')
    def test_parallel_requests_recycle_expired_value_only_once(self):
        reservation = reserve_barcode(self.user)
        BarcodeReservation.objects.filter(pk=reservation.pk).update(
            date_created=timezone.now() - BARCODE_RESERVATION_TTL,
        )
        self.assert_parallel_allocations()

    def assert_parallel_allocations(self):
        barrier = Barrier(2)

        def reserve():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return reserve_barcode(self.user).barcode
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            values = list(executor.map(lambda _: reserve(), range(2)))
        self.assertEqual(set(values), {'HU_OSA_00000001', 'HU_OSA_00000002'})
        self.assertEqual(BarcodeReservation.objects.count(), 2)
