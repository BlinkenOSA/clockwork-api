from unittest.mock import patch

from django.contrib.auth.models import Group
from django.test import override_settings
from rest_framework import status
from rest_framework.reverse import reverse

from archival_unit.models import ArchivalUnit
from clockwork_api.tests.no_index_signals_mixin import NoIndexSignalsMixin
from clockwork_api.tests.test_views_base_class import TestViewsBaseClass
from container.models import Container
from controlled_list.models import CarrierType
from digitization.models import DigitalVersion
from finding_aids.models import FindingAidsEntity
from isad.models import Isad


@override_settings(CATALOG_URL='https://catalog.example')
class DigitalObjectUpsertViewTests(NoIndexSignalsMixin, TestViewsBaseClass):
    fixtures = ['carrier_types', 'primary_types', 'access_rights']

    def setUp(self):
        super().setUp()
        api_group = Group.objects.create(name='Api')
        self.user.groups.add(api_group)

        self.fonds = ArchivalUnit.objects.create(fonds=306, level='F', title='Fonds')
        self.subfonds = ArchivalUnit.objects.create(
            fonds=306,
            subfonds=1,
            level='SF',
            title='Subfonds',
            parent=self.fonds,
        )
        self.series = ArchivalUnit.objects.create(
            fonds=306,
            subfonds=1,
            series=1,
            level='S',
            title='Series',
            parent=self.subfonds,
        )
        Isad.objects.create(
            archival_unit=self.series,
            title=self.series.title,
            reference_code=self.series.reference_code,
            description_level='S',
            year_from=1900,
        )
        self.container = Container.objects.create(
            archival_unit=self.series,
            carrier_type=CarrierType.objects.first(),
            barcode='HU_OSA_306_1_1_0001',
            digital_version_exists=False,
        )

    @patch('workflow.views.digital_object_upsert_views.index_catalog_finding_aids_entity.delay')
    def test_access_rc_upsert_sets_default_research_cloud_path(self, mocked_delay):
        response = self.client.post(
            reverse(
                'workflow-v1:digital_object_access_copy_upsert_rc',
                kwargs={'file_name': 'HU_OSA_306_1_1_0001.pdf'}
            ),
            data={},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        digital_version = DigitalVersion.objects.get(pk=response.data['digital_version_id'])
        self.assertEqual(
            digital_version.research_cloud_path,
            'HU OSA 306/HU OSA 306-1/HU OSA 306-1-1/HU_OSA_306_1_1_0001.pdf'
        )
        mocked_delay.assert_not_called()

    def _create_webarchive_entity(self, **kwargs):
        return FindingAidsEntity.objects.create(
            archival_unit=self.series,
            container=self.container,
            folder_no=1,
            title='Webarchive',
            **kwargs,
        )

    def _webarchive_url(self, reference_code):
        return reverse(
            'workflow-v1:digital_object_webarchive_upsert',
            kwargs={'archival_reference_code': reference_code},
        )

    @patch('workflow.views.digital_object_upsert_views.index_catalog_finding_aids_entity.delay')
    def test_webarchive_upsert_registers_folder_and_item_access_copies(self, mocked_delay):
        for description_level, sequence_no, identifier in (
            ('L1', 0, 'HU_OSA_306_1_1_0001_0001'),
            ('L2', 2, 'HU_OSA_306_1_1_0001_0001_0002'),
        ):
            with self.subTest(description_level=description_level):
                entity = self._create_webarchive_entity(
                    description_level=description_level, sequence_no=sequence_no,
                )
                url = 'https://web.archive.org/web/20260101000000/https://example.org/?a=1&b=2'
                response = self.client.post(
                    self._webarchive_url(entity.archival_reference_code),
                    data={'url': url}, format='json',
                )

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                digital_version = DigitalVersion.objects.get(pk=response.data['digital_version_id'])
                self.assertEqual(response.data, {
                    'digital_version_id': digital_version.id,
                    'action': 'created',
                    'identifier': identifier,
                    'filename': url,
                })
                self.assertEqual(digital_version.finding_aids_entity_id, entity.id)
                self.assertIsNone(digital_version.container_id)
                self.assertEqual(digital_version.level, 'A')
                self.assertTrue(digital_version.available_online)
                self.assertFalse(digital_version.available_research_cloud)
                mocked_delay.assert_called_with(entity.id)

    def test_webarchive_upsert_repeated_request_updates_same_record(self):
        entity = self._create_webarchive_entity()
        endpoint = self._webarchive_url(entity.archival_reference_code)
        data = {'url': 'https://web.archive.org/web/20260101000000/https://example.org/'}
        first = self.client.post(endpoint, data=data, format='json')
        second = self.client.post(endpoint, data=data, format='json')

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data['action'], 'updated')
        self.assertEqual(first.data['digital_version_id'], second.data['digital_version_id'])
        self.assertEqual(DigitalVersion.objects.count(), 1)

    def test_webarchive_upsert_keeps_other_digital_versions(self):
        entity = self._create_webarchive_entity()
        existing = DigitalVersion.objects.create(
            finding_aids_entity=entity, level='M', filename='master.warc',
        )
        endpoint = self._webarchive_url(entity.archival_reference_code)
        for timestamp in ('20260101000000', '20260201000000'):
            response = self.client.post(endpoint, data={
                'url': f'https://web.archive.org/web/{timestamp}/https://example.org/',
            }, format='json')
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.data['action'], 'created')

        self.assertEqual(DigitalVersion.objects.count(), 3)
        existing.refresh_from_db()
        self.assertEqual(existing.filename, 'master.warc')
        self.assertEqual(existing.level, 'M')

    @patch('workflow.views.digital_object_upsert_views.index_catalog_finding_aids_entity.delay')
    def test_webarchive_upsert_rejects_invalid_urls(self, mocked_delay):
        entity = self._create_webarchive_entity()
        for data in ({}, {'url': ''}, {'url': None}, {'url': 'not-a-url'},
                     {'url': 'ftp://example.org/archive'},
                     {'url': 'https://example.org/' + 'a' * 200}):
            with self.subTest(data=data):
                response = self.client.post(
                    self._webarchive_url(entity.archival_reference_code),
                    data=data, format='json',
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('url', response.data)
        self.assertFalse(DigitalVersion.objects.exists())
        mocked_delay.assert_not_called()

    @patch('workflow.views.digital_object_upsert_views.index_catalog_finding_aids_entity.delay')
    def test_webarchive_upsert_rejects_unknown_and_template_references(self, mocked_delay):
        template = self._create_webarchive_entity(is_template=True)
        entity_ids = set(FindingAidsEntity.objects.values_list('id', flat=True))
        for reference_code in ('HU OSA 306-1-1:1/99', template.archival_reference_code):
            with self.subTest(reference_code=reference_code):
                response = self.client.post(
                    self._webarchive_url(reference_code),
                    data={'url': 'https://example.org/archive'}, format='json',
                )
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(
                    set(FindingAidsEntity.objects.values_list('id', flat=True)), entity_ids,
                )
        self.assertFalse(DigitalVersion.objects.exists())
        mocked_delay.assert_not_called()

    def test_webarchive_upsert_requires_api_group(self):
        entity = self._create_webarchive_entity()
        self.user.groups.clear()
        response = self.client.post(
            self._webarchive_url(entity.archival_reference_code),
            data={'url': 'https://example.org/archive'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(DigitalVersion.objects.exists())

    def test_webarchive_upsert_requires_authentication(self):
        self.client.force_authenticate(user=None)
        response = self.client.post(
            self._webarchive_url('HU OSA 306-1-1:1/1'),
            data={'url': 'https://example.org/archive'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(DigitalVersion.objects.exists())

    @patch('workflow.views.digital_object_upsert_views.index_catalog_finding_aids_entity.delay')
    def test_access_rc_upsert_inserts_optional_subdirectory_into_research_cloud_path(self, mocked_delay):
        response = self.client.post(
            reverse(
                'workflow-v1:digital_object_access_copy_upsert_rc',
                kwargs={'file_name': 'HU_OSA_306_1_1_0001.pdf'}
            ),
            data={'subdirectory': 'access-copies'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        digital_version = DigitalVersion.objects.get(pk=response.data['digital_version_id'])
        self.assertEqual(
            digital_version.research_cloud_path,
            'HU OSA 306/HU OSA 306-1/HU OSA 306-1-1/access-copies/HU_OSA_306_1_1_0001.pdf'
        )
        mocked_delay.assert_not_called()
