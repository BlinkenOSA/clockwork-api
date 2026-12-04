from datetime import timedelta
from collections import Counter

from django.utils import timezone
from rest_framework import status
from rest_framework.reverse import reverse

from clockwork_api.tests.test_views_base_class import TestViewsBaseClass
from authority.models import Country
from controlled_list.models import CarrierType
from research.models import Researcher, ResearcherVisit, Request, RequestItem
from archival_unit.models import ArchivalUnit
from container.models import Container


class ResearchStatisticsAffiliationFilterTests(TestViewsBaseClass):
    endpoints = [
        ('researcher-registration-statistics', 'total', 'by_occupation'),
        ('researcher-country-statistics', 'total', 'by_country'),
        ('researcher-visit-statistics', 'total_visits', 'by_month'),
        ('requested-materials-by-origin-statistics', 'total', 'by_item_origin'),
        ('requested-materials-by-carrier-type-statistics', 'total', 'by_carrier_type'),
        ('most-requested-archival-units-statistics', 'total', 'archival_units'),
    ]

    def setUp(self):
        super().setUp()
        archival_unit = ArchivalUnit.objects.create(fonds=1301, level='F', title='Filter Fonds')
        carrier_type = CarrierType.objects.create(type='Archival Box', width=10)
        container = Container.objects.create(archival_unit=archival_unit, carrier_type=carrier_type)
        self.occupations = ['ceu', 'ceu_faculty', 'ceu_student', 'other', '']
        self.researchers = []
        for index, occupation in enumerate(self.occupations):
            registered_on = timezone.datetime(2026, 11, 10 + index, 12)
            country = Country.objects.create(country=f'Country {index}', alpha3=f'C{index:02}')
            researcher = Researcher.objects.create(
                first_name=f'Researcher {index}', last_name='Filter',
                occupation=occupation, country=country,
            )
            Researcher.objects.filter(pk=researcher.pk).update(date_created=registered_on)
            self.researchers.append(researcher)
            visit = ResearcherVisit.objects.create(researcher=researcher)
            ResearcherVisit.objects.filter(pk=visit.pk).update(
                check_in=registered_on, check_out=registered_on + timedelta(hours=index + 1),
            )
            request = Request.objects.create(researcher=researcher)
            Request.objects.filter(pk=request.pk).update(created_date=registered_on)
            RequestItem.objects.create(request=request, item_origin='FA', container=container)

    def assert_statistics_totals(self, params, expected_total):
        for endpoint, total_key, breakdown_key in self.endpoints:
            with self.subTest(endpoint=endpoint, params=params):
                response = self.client.get(reverse(f'research-v1:{endpoint}'), params)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data[total_key], expected_total)
                self.assertEqual(sum(row['total'] for row in response.data[breakdown_key]), expected_total)

    def test_filters_all_statistics_by_affiliation(self):
        for params, expected_total in [
            ({}, 5),
            ({'affiliation': 'all'}, 5),
            ({'affiliation': 'ceu'}, 3),
            ({'affiliation': 'non_ceu'}, 1),
        ]:
            self.assert_statistics_totals(params, expected_total)

    def test_ceu_includes_general_faculty_and_student_and_non_ceu_only_other(self):
        for affiliation, occupations in [('ceu', self.occupations[:3]), ('non_ceu', ['other'])]:
            response = self.client.get(
                reverse('research-v1:researcher-registration-statistics'), {'affiliation': affiliation},
            )
            self.assertEqual(response.data['by_occupation'], [
                {'occupation': occupation, 'total': 1} for occupation in occupations
            ])

    def test_country_and_visit_breakdowns_use_the_selected_researchers(self):
        for affiliation, indices, hours in [('ceu', range(3), 6), ('non_ceu', [3], 4)]:
            params = {'affiliation': affiliation}
            countries = self.client.get(reverse('research-v1:researcher-country-statistics'), params)
            self.assertEqual(countries.data['by_country'], [
                {'country': f'Country {index}', 'total': 1} for index in indices
            ])
            visits = self.client.get(reverse('research-v1:researcher-visit-statistics'), params)
            self.assertEqual(visits.data['total_hours'], hours)
            self.assertEqual(visits.data['by_month'], [{'month': '2026-11', 'total': len(indices)}])

    def test_affiliation_combines_with_inclusive_date_filters(self):
        for affiliation, expected_total in [('all', 3), ('ceu', 2), ('non_ceu', 1)]:
            self.assert_statistics_totals({
                'affiliation': affiliation, 'date_from': '2026-11-11', 'date_to': '2026-11-13',
            }, expected_total)

    def test_returns_empty_statistics_when_no_selected_researchers_match(self):
        self.assert_statistics_totals({
            'affiliation': 'non_ceu', 'date_to': '2026-11-12',
        }, 0)

    def test_rejects_invalid_affiliation_on_every_endpoint(self):
        for endpoint, _, _ in self.endpoints:
            with self.subTest(endpoint=endpoint):
                response = self.client.get(
                    reverse(f'research-v1:{endpoint}'), {'affiliation': 'invalid'},
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data['detail'], 'Invalid affiliation. Use all, ceu, or non_ceu.')


class ResearcherRegistrationStatisticsViewsTests(TestViewsBaseClass):
    def setUp(self):
        super().setUp()
        # Keep fixtures stable across calendar boundaries.
        now = timezone.datetime(2026, 11, 5, 12)

        self.old_researcher = Researcher.objects.create(
            first_name='Old',
            last_name='Researcher',
            email='old@example.com',
            occupation='ceu',
        )
        self.old_researcher.date_created = now - timedelta(days=10)
        self.old_researcher.save(update_fields=['date_created'])

        self.mid_researcher = Researcher.objects.create(
            first_name='Mid',
            last_name='Researcher',
            email='mid@example.com',
            occupation='other',
        )
        self.mid_researcher.date_created = now - timedelta(days=5)
        self.mid_researcher.save(update_fields=['date_created'])

        self.new_researcher = Researcher.objects.create(
            first_name='New',
            last_name='Researcher',
            email='new@example.com',
            occupation='other',
        )
        self.new_researcher.date_created = now - timedelta(days=1)
        self.new_researcher.save(update_fields=['date_created'])

    def test_returns_total_and_grouped_by_occupation(self):
        response = self.client.get(reverse('research-v1:researcher-registration-statistics'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total'], 3)
        self.assertEqual(
            response.data['by_occupation'],
            [
                {'occupation': 'ceu', 'total': 1},
                {'occupation': 'other', 'total': 2},
            ]
        )
        expected_month_totals = Counter(
            researcher.date_created.strftime('%Y-%m')
            for researcher in (
                self.old_researcher,
                self.mid_researcher,
                self.new_researcher,
            )
        )
        for month, total in expected_month_totals.items():
            self.assertIn({'month': month, 'total': total}, response.data['by_month'])

    def test_filters_by_date_interval(self):
        for date_to, expected_months in (
            ('2026-10-31', [{'month': '2026-10', 'total': 1}]),
            ('2026-11-03', [
                {'month': '2026-10', 'total': 1},
                {'month': '2026-11', 'total': 0},
            ]),
        ):
            with self.subTest(date_to=date_to):
                response = self.client.get(
                    reverse('research-v1:researcher-registration-statistics'),
                    {'date_from': '2026-10-30', 'date_to': date_to}
                )

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data['total'], 1)
                self.assertEqual(
                    response.data['by_occupation'],
                    [{'occupation': 'other', 'total': 1}]
                )
                self.assertEqual(response.data['by_month'], expected_months)

    def test_returns_monthly_totals_for_each_month_in_requested_range(self):
        self.old_researcher.date_created = timezone.datetime(2026, 1, 15)
        self.old_researcher.save(update_fields=['date_created'])

        self.mid_researcher.date_created = timezone.datetime(2026, 3, 10)
        self.mid_researcher.save(update_fields=['date_created'])

        self.new_researcher.date_created = timezone.datetime(2026, 3, 20)
        self.new_researcher.save(update_fields=['date_created'])

        response = self.client.get(
            reverse('research-v1:researcher-registration-statistics'),
            {
                'date_from': '2026-01-01',
                'date_to': '2026-03-31',
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data['by_month'],
            [
                {'month': '2026-01', 'total': 1},
                {'month': '2026-02', 'total': 0},
                {'month': '2026-03', 'total': 2},
            ]
        )

    def test_returns_bad_request_for_invalid_date_range(self):
        response = self.client.get(
            reverse('research-v1:researcher-registration-statistics'),
            {
                'date_from': '2026-04-10',
                'date_to': '2026-04-01',
            }
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['detail'], 'date_from cannot be later than date_to.')


class ResearcherCountryStatisticsViewsTests(TestViewsBaseClass):
    def setUp(self):
        super().setUp()
        hungary = Country.objects.create(country='Hungary', alpha3='HUN')
        austria = Country.objects.create(country='Austria', alpha3='AUT')
        Country.objects.create(country='Germany', alpha3='DEU')

        for index, (country, registered_on) in enumerate([
            (hungary, timezone.datetime(2026, 10, 31, 23, 59)),
            (hungary, timezone.datetime(2026, 11, 1, 0, 0)),
            (austria, timezone.datetime(2026, 11, 30, 23, 59)),
            (None, timezone.datetime(2026, 12, 1, 0, 0)),
        ]):
            researcher = Researcher.objects.create(
                first_name=f'Researcher {index}',
                last_name='Country',
                country=country,
            )
            Researcher.objects.filter(pk=researcher.pk).update(date_created=registered_on)

    def test_counts_researchers_by_country_including_unknown(self):
        response = self.client.get(reverse('research-v1:researcher-country-statistics'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total'], 4)
        self.assertEqual(response.data['by_country'][0], {'country': 'Hungary', 'total': 2})
        self.assertCountEqual(response.data['by_country'], [
            {'country': 'Hungary', 'total': 2},
            {'country': 'Austria', 'total': 1},
            {'country': 'Unknown', 'total': 1},
        ])
        self.assertEqual(sum(item['total'] for item in response.data['by_country']), 4)

    def test_filters_by_registration_date_with_inclusive_bounds(self):
        response = self.client.get(
            reverse('research-v1:researcher-country-statistics'),
            {'date_from': '2026-11-01', 'date_to': '2026-11-30'}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {
            'total': 2,
            'by_country': [
                {'country': 'Austria', 'total': 1},
                {'country': 'Hungary', 'total': 1},
            ],
        })

    def test_supports_one_sided_date_filters(self):
        for params, expected_total in [
            ({'date_from': '2026-11-01'}, 3),
            ({'date_to': '2026-11-30'}, 3),
        ]:
            with self.subTest(params=params):
                response = self.client.get(reverse('research-v1:researcher-country-statistics'), params)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data['total'], expected_total)
                self.assertEqual(sum(item['total'] for item in response.data['by_country']), expected_total)

    def test_returns_empty_country_statistics_when_no_registrations_match(self):
        response = self.client.get(
            reverse('research-v1:researcher-country-statistics'),
            {'date_from': '2027-01-01'}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {'total': 0, 'by_country': []})

    def test_rejects_invalid_dates_and_reversed_ranges(self):
        for params in [
            {'date_from': 'invalid-date'},
            {'date_to': 'invalid-date'},
            {'date_from': '2026-12-01', 'date_to': '2026-11-01'},
        ]:
            with self.subTest(params=params):
                response = self.client.get(reverse('research-v1:researcher-country-statistics'), params)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_requires_authentication(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(reverse('research-v1:researcher-country-statistics'))

        self.assertIn(response.status_code, [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN])


class ResearcherVisitStatisticsViewsTests(TestViewsBaseClass):
    def setUp(self):
        super().setUp()
        # Keep fixtures stable across calendar boundaries.
        now = timezone.datetime(2026, 11, 5, 12)

        self.researcher = Researcher.objects.create(
            first_name='Visit',
            last_name='Researcher',
            email='visit@example.com',
            occupation='ceu',
        )

        self.old_visit = ResearcherVisit.objects.create(researcher=self.researcher)
        self.old_visit.check_in = now - timedelta(days=10, hours=4)
        self.old_visit.check_out = now - timedelta(days=10, hours=1)
        self.old_visit.save(update_fields=['check_in', 'check_out'])

        self.mid_visit = ResearcherVisit.objects.create(researcher=self.researcher)
        self.mid_visit.check_in = now - timedelta(days=5, hours=5)
        self.mid_visit.check_out = now - timedelta(days=5, hours=3)
        self.mid_visit.save(update_fields=['check_in', 'check_out'])

        self.open_visit = ResearcherVisit.objects.create(researcher=self.researcher)
        self.open_visit.check_in = now - timedelta(days=1, hours=2)
        self.open_visit.check_out = None
        self.open_visit.save(update_fields=['check_in', 'check_out'])

    def test_returns_total_visits_and_total_hours(self):
        response = self.client.get(reverse('research-v1:researcher-visit-statistics'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total_visits'], 3)
        self.assertEqual(response.data['total_hours'], 5.0)
        expected_month_totals = Counter(
            visit.check_in.strftime('%Y-%m')
            for visit in (
                self.old_visit,
                self.mid_visit,
                self.open_visit,
            )
        )
        for month, total in expected_month_totals.items():
            self.assertIn({'month': month, 'total': total}, response.data['by_month'])

    def test_filters_visits_by_date_interval(self):
        for date_to, expected_months in (
            ('2026-10-31', [{'month': '2026-10', 'total': 1}]),
            ('2026-11-03', [
                {'month': '2026-10', 'total': 1},
                {'month': '2026-11', 'total': 0},
            ]),
        ):
            with self.subTest(date_to=date_to):
                response = self.client.get(
                    reverse('research-v1:researcher-visit-statistics'),
                    {'date_from': '2026-10-30', 'date_to': date_to}
                )

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data['total_visits'], 1)
                self.assertEqual(response.data['total_hours'], 2.0)
                self.assertEqual(response.data['by_month'], expected_months)

    def test_returns_monthly_visit_totals_for_each_month_in_requested_range(self):
        self.old_visit.check_in = timezone.datetime(2026, 1, 15, 9, 0)
        self.old_visit.check_out = timezone.datetime(2026, 1, 15, 12, 0)
        self.old_visit.save(update_fields=['check_in', 'check_out'])

        self.mid_visit.check_in = timezone.datetime(2026, 3, 10, 10, 0)
        self.mid_visit.check_out = timezone.datetime(2026, 3, 10, 12, 0)
        self.mid_visit.save(update_fields=['check_in', 'check_out'])

        self.open_visit.check_in = timezone.datetime(2026, 3, 20, 9, 0)
        self.open_visit.save(update_fields=['check_in'])

        response = self.client.get(
            reverse('research-v1:researcher-visit-statistics'),
            {
                'date_from': '2026-01-01',
                'date_to': '2026-03-31',
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data['by_month'],
            [
                {'month': '2026-01', 'total': 1},
                {'month': '2026-02', 'total': 0},
                {'month': '2026-03', 'total': 2},
            ]
        )

    def test_returns_bad_request_for_invalid_visit_date_from(self):
        response = self.client.get(
            reverse('research-v1:researcher-visit-statistics'),
            {'date_from': 'invalid-date'}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['detail'], 'Invalid date_from. Use YYYY-MM-DD format.')


class RequestedMaterialsStatisticsViewsTests(TestViewsBaseClass):
    def setUp(self):
        super().setUp()
        now = timezone.now()

        self.researcher = Researcher.objects.create(
            first_name='Request',
            last_name='Researcher',
            email='requester@example.com',
            occupation='ceu',
        )

        self.request_old = Request.objects.create(researcher=self.researcher)
        self.request_old.created_date = now - timedelta(days=10)
        self.request_old.save(update_fields=['created_date'])

        self.request_mid = Request.objects.create(researcher=self.researcher)
        self.request_mid.created_date = now - timedelta(days=5)
        self.request_mid.save(update_fields=['created_date'])

        self.request_new = Request.objects.create(researcher=self.researcher)
        self.request_new.created_date = now - timedelta(days=1)
        self.request_new.save(update_fields=['created_date'])

        self.archival_unit = ArchivalUnit.objects.create(fonds=1301, level='F', title='Test Fonds')
        self.second_archival_unit = ArchivalUnit.objects.create(fonds=1302, level='F', title='Second Fonds')
        self.archival_box = CarrierType.objects.create(type='Archival Box', width=10)
        self.vhs_tape = CarrierType.objects.create(type='VHS Tape', width=2)

        self.archival_box_container = Container.objects.create(
            archival_unit=self.archival_unit,
            carrier_type=self.archival_box,
        )
        self.vhs_container = Container.objects.create(
            archival_unit=self.archival_unit,
            carrier_type=self.vhs_tape,
        )
        self.second_archival_box_container = Container.objects.create(
            archival_unit=self.second_archival_unit,
            carrier_type=self.archival_box,
        )

        RequestItem.objects.create(
            request=self.request_old,
            item_origin='FA',
            container=self.archival_box_container,
        )
        RequestItem.objects.create(
            request=self.request_mid,
            item_origin='L',
        )
        RequestItem.objects.create(
            request=self.request_new,
            item_origin='FL',
            container=self.vhs_container,
        )
        RequestItem.objects.create(
            request=self.request_new,
            item_origin='FA',
            container=self.archival_box_container,
        )
        RequestItem.objects.create(
            request=self.request_new,
            item_origin='FA',
            container=self.second_archival_box_container,
        )

    def test_returns_requested_materials_grouped_by_origin_labels(self):
        response = self.client.get(reverse('research-v1:requested-materials-by-origin-statistics'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total'], 5)
        self.assertEqual(
            response.data['by_item_origin'],
            [
                {'item_origin': 'Finding Aids', 'total': 3},
                {'item_origin': 'Film Library', 'total': 1},
                {'item_origin': 'Library', 'total': 1},
            ]
        )

    def test_filters_requested_materials_by_origin_date_interval(self):
        response = self.client.get(
            reverse('research-v1:requested-materials-by-origin-statistics'),
            {
                'date_from': (timezone.now() - timedelta(days=6)).date().isoformat(),
                'date_to': timezone.now().date().isoformat(),
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total'], 4)
        self.assertEqual(
            response.data['by_item_origin'],
            [
                {'item_origin': 'Finding Aids', 'total': 2},
                {'item_origin': 'Film Library', 'total': 1},
                {'item_origin': 'Library', 'total': 1},
            ]
        )

    def test_returns_requested_materials_grouped_by_carrier_type(self):
        response = self.client.get(reverse('research-v1:requested-materials-by-carrier-type-statistics'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total'], 5)
        self.assertEqual(
            response.data['by_carrier_type'],
            [
                {'carrier_type': 'Unknown', 'total': 1},
                {'carrier_type': 'Archival Box', 'total': 3},
                {'carrier_type': 'VHS Tape', 'total': 1},
            ]
        )

    def test_filters_requested_materials_by_carrier_type_date_interval(self):
        response = self.client.get(
            reverse('research-v1:requested-materials-by-carrier-type-statistics'),
            {
                'date_from': (timezone.now() - timedelta(days=6)).date().isoformat(),
                'date_to': timezone.now().date().isoformat(),
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total'], 4)
        self.assertEqual(
            response.data['by_carrier_type'],
            [
                {'carrier_type': 'Unknown', 'total': 1},
                {'carrier_type': 'Archival Box', 'total': 2},
                {'carrier_type': 'VHS Tape', 'total': 1},
            ]
        )

    def test_returns_top_requested_archival_units(self):
        response = self.client.get(reverse('research-v1:most-requested-archival-units-statistics'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total'], 4)
        self.assertEqual(
            response.data['archival_units'],
            [
                {
                    'id': self.archival_unit.id,
                    'reference_code': self.archival_unit.reference_code,
                    'title': self.archival_unit.title_full,
                    'total': 3,
                },
                {
                    'id': self.second_archival_unit.id,
                    'reference_code': self.second_archival_unit.reference_code,
                    'title': self.second_archival_unit.title_full,
                    'total': 1,
                },
            ]
        )

    def test_filters_top_requested_archival_units_by_date_interval(self):
        response = self.client.get(
            reverse('research-v1:most-requested-archival-units-statistics'),
            {
                'date_from': (timezone.now() - timedelta(days=6)).date().isoformat(),
                'date_to': timezone.now().date().isoformat(),
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total'], 3)
        self.assertEqual(
            response.data['archival_units'],
            [
                {
                    'id': self.archival_unit.id,
                    'reference_code': self.archival_unit.reference_code,
                    'title': self.archival_unit.title_full,
                    'total': 2,
                },
                {
                    'id': self.second_archival_unit.id,
                    'reference_code': self.second_archival_unit.reference_code,
                    'title': self.second_archival_unit.title_full,
                    'total': 1,
                },
            ]
        )
