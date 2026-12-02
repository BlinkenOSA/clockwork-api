import datetime
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase, override_settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.reverse import reverse

from archival_unit.models import ArchivalUnit
from clockwork_api.tests.test_views_base_class import TestViewsBaseClass
from container.models import Container
from controlled_list.models import AccessRight, CarrierType, PrimaryType
from digitization.models import DigitalVersion
from finding_aids.models import FindingAidsEntity
from office365.runtime.client_request_exception import ClientRequestException
from research.models import Researcher, Request, RequestItem, RequestItemPart, RequestedMaterialsSharePointJob
from research.services.sharepoint_requested_materials import (
    RequestedMaterialsSharePointError,
    RequestedMaterialsSharePointService,
)
from research.tasks import deliver_requested_materials_sharepoint_job
from research.views.requests_views import RequestLibraryMLR


@override_settings(
    SHAREPOINT_TENANT='example.onmicrosoft.com',
    SHAREPOINT_CLIENT_ID='test-client-id',
    SHAREPOINT_THUMBPRINT='test-thumbprint',
)
@patch('research.services.sharepoint_requested_materials.AuthenticationContext')
@patch.object(RequestedMaterialsSharePointService, '_graph_request')
class RequestedMaterialsInvitationTests(SimpleTestCase):
    folder_url = 'https://example.com/confidential/Lovelace,%20Ada'
    redemption_url = 'https://login.microsoftonline.com/redeem?rd=example&test=1'

    def test_new_and_pending_researchers_receive_redemption_link(self, graph_request, auth):
        for users in ([], [{'externalUserState': 'PendingAcceptance'}]):
            with self.subTest(users=users):
                graph_request.side_effect = [
                    {'value': users},
                    {'status': 'PendingAcceptance', 'inviteRedeemUrl': self.redemption_url},
                ]
                redemption_url = RequestedMaterialsSharePointService()._get_invitation_redemption_url(
                    'ada@example.com', self.folder_url,
                )
                self.assertEqual(redemption_url, self.redemption_url)
                self.assertEqual(graph_request.call_args.args[:2], ('POST', 'invitations'))
                self.assertEqual(graph_request.call_args.kwargs['json'], {
                    'invitedUserEmailAddress': 'ada@example.com',
                    'inviteRedirectUrl': self.folder_url,
                    'sendInvitationMessage': False,
                })
                body = render_to_string('research/emails/requested_materials_shared_user.html', {
                    'folder_url': self.folder_url,
                    'redemption_url': redemption_url,
                })
                self.assertIn(f'href="{redemption_url.replace("&", "&amp;")}"', body)
                self.assertNotIn(self.folder_url, body)

    def test_existing_researchers_use_folder_link(self, graph_request, auth):
        for state in (None, 'Accepted'):
            with self.subTest(state=state):
                graph_request.reset_mock(return_value=True)
                graph_request.return_value = {'value': [{'externalUserState': state}]}
                redemption_url = RequestedMaterialsSharePointService()._get_invitation_redemption_url(
                    'ada@example.com', self.folder_url,
                )
                self.assertIsNone(redemption_url)
                self.assertEqual(graph_request.call_count, 1)
                body = render_to_string('research/emails/requested_materials_shared_user.html', {
                    'folder_url': self.folder_url,
                    'redemption_url': redemption_url,
                })
                self.assertIn(f'href="{self.folder_url}"', body)

    def test_missing_redemption_link_fails_sharing(self, graph_request, auth):
        graph_request.side_effect = [{'value': []}, {'status': 'PendingAcceptance'}]
        with self.assertRaises(RequestedMaterialsSharePointError):
            RequestedMaterialsSharePointService()._get_invitation_redemption_url(
                'ada@example.com', self.folder_url,
            )


class ResearchRequestsViewsTests(TestViewsBaseClass):
    fixtures = ['carrier_types', 'primary_types', 'access_rights']

    def setUp(self):
        super().setUp()
        self.researcher = Researcher.objects.create(
            first_name='Ada',
            last_name='Lovelace',
            email='ada@example.com',
            status='approved',
        )
        self.request = Request.objects.create(researcher=self.researcher, request_date=datetime.datetime.now())

        fonds = ArchivalUnit.objects.create(fonds=1201, level='F', title='Fonds')
        subfonds = ArchivalUnit.objects.create(
            fonds=1201,
            subfonds=1,
            level='SF',
            title='Subfonds',
            parent=fonds,
        )
        self.series = ArchivalUnit.objects.create(
            fonds=1201,
            subfonds=1,
            series=1,
            level='S',
            title='Series',
            parent=subfonds,
        )
        self.container = Container.objects.create(
            archival_unit=self.series,
            carrier_type=CarrierType.objects.first(),
            digital_version_exists=True,
            barcode='HU_OSA_REQ',
        )

    def test_request_item_status_step_next_with_digital_version(self):
        item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
            status='2',
        )

        with patch('research.views.requests_views.EmailWithTemplate.send_request_delivered_user') as send_mail:
            response = self.client.put(
                reverse('research-v1:request-item-status-change', kwargs={'action': 'next', 'request_item_id': item.id})
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertEqual(item.status, '9')
        self.assertIsNotNone(item.served_date)
        send_mail.assert_called_once()

    def test_request_item_status_step_previous(self):
        item = RequestItem.objects.create(
            request=self.request,
            item_origin='L',
            status='4',
        )

        response = self.client.put(
            reverse('research-v1:request-item-status-change', kwargs={'action': 'previous', 'request_item_id': item.id})
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertEqual(item.status, '3')

    def test_requests_list_for_print_only_pending(self):
        RequestItem.objects.create(request=self.request, item_origin='L', status='2')
        RequestItem.objects.create(request=self.request, item_origin='L', status='5')

        response = self.client.get(reverse('research-v1:requests-list-for-print'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['status'], '2')

    def test_digital_requests_list_only_returns_items_with_digital_containers(self):
        digital_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
        )
        plain_container = Container.objects.create(
            archival_unit=self.series,
            carrier_type=CarrierType.objects.first(),
            barcode='HU_OSA_REQ_NO_DIGITAL',
        )
        RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=plain_container,
        )
        RequestItem.objects.create(
            request=self.request,
            item_origin='L',
            status='2',
        )

        response = self.client.get(reverse('research-v1:requests-digital-list'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], digital_item.id)
        self.assertEqual(response.data['results'][0]['researcher_id'], self.researcher.id)

    def test_digital_requests_list_uses_bounded_query_count(self):
        finding_aids_entity = FindingAidsEntity.objects.create(
            archival_unit=self.series,
            container=self.container,
            folder_no=1,
            title='Requested folder',
            date_from='2020-01-01',
            primary_type=PrimaryType.objects.first(),
        )
        for _ in range(5):
            request_item = RequestItem.objects.create(
                request=self.request,
                item_origin='FA',
                container=self.container,
            )
            RequestItemPart.objects.create(
                request_item=request_item,
                finding_aids_entity=finding_aids_entity,
            )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse('research-v1:requests-digital-list'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 5)
        self.assertTrue(all(item['research_allowed'] for item in response.data['results']))
        self.assertLessEqual(len(queries), 12)

    def test_digital_requests_list_preserves_restriction_approval_state(self):
        restricted_entity = FindingAidsEntity.objects.create(
            archival_unit=self.series,
            container=self.container,
            folder_no=1,
            title='Restricted folder',
            date_from='2020-01-01',
            primary_type=PrimaryType.objects.first(),
            access_rights=AccessRight.objects.get(statement='Restricted'),
        )
        waiting_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
        )
        approved_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
        )
        RequestItemPart.objects.create(
            request_item=waiting_item,
            finding_aids_entity=restricted_entity,
            status='new',
        )
        RequestItemPart.objects.create(
            request_item=approved_item,
            finding_aids_entity=restricted_entity,
            status='approved',
        )

        response = self.client.get(reverse('research-v1:requests-digital-list'))

        results = {item['id']: item for item in response.data['results']}
        self.assertFalse(results[waiting_item.id]['research_allowed'])
        self.assertTrue(results[approved_item.id]['research_allowed'])

    def test_digital_requests_list_includes_part_level_digital_version(self):
        part_only_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
        )
        finding_aids_entity = FindingAidsEntity.objects.create(
            archival_unit=self.series,
            container=self.container,
            folder_no=1,
            title='Requested digitized folder',
            date_from='2020-01-01',
            primary_type=PrimaryType.objects.first(),
        )
        RequestItemPart.objects.create(
            request_item=part_only_item,
            finding_aids_entity=finding_aids_entity,
        )
        DigitalVersion.objects.create(
            finding_aids_entity=finding_aids_entity,
            level='A',
            available_research_cloud=True,
            research_cloud_path='HU OSA 394/part-only.mp4',
        )

        response = self.client.get(reverse('research-v1:requests-digital-list'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result = next(result for result in response.data['results'] if result['id'] == part_only_item.id)
        self.assertTrue(result['has_digital_version'])
        self.assertEqual(result['digital_version_barcode'], finding_aids_entity.archival_reference_code)

    def test_requests_list_only_returns_items_for_approved_researchers(self):
        approved_item = RequestItem.objects.create(request=self.request, item_origin='L')
        excluded_items = []

        for researcher_status in ('new', 'suspended'):
            researcher = Researcher.objects.create(
                first_name=researcher_status.title(),
                last_name='Researcher',
                email=f'{researcher_status}@example.com',
                status=researcher_status,
            )
            request = Request.objects.create(researcher=researcher, request_date=datetime.datetime.now())
            excluded_items.append(RequestItem.objects.create(request=request, item_origin='L'))

        response = self.client.get(reverse('research-v1:requests-list'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result_ids = {result['id'] for result in response.data['results']}
        self.assertIn(approved_item.id, result_ids)
        for excluded_item in excluded_items:
            self.assertNotIn(excluded_item.id, result_ids)

    def test_restricted_requests_list_includes_researcher_filter_fields(self):
        restricted_entity = FindingAidsEntity.objects.create(
            archival_unit=self.series,
            container=self.container,
            folder_no=1,
            title='Restricted folder',
            date_from='2020-01-01',
            primary_type=PrimaryType.objects.first(),
            access_rights=AccessRight.objects.get(statement='Restricted'),
        )
        request_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
        )
        request_item_part = RequestItemPart.objects.create(
            request_item=request_item,
            finding_aids_entity=restricted_entity,
        )

        response = self.client.get(
            reverse('research-v1:restricted-requests-list'),
            {'researcher': self.researcher.id},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['id'], request_item_part.id)
        self.assertEqual(response.data['results'][0]['researcher_id'], self.researcher.id)
        self.assertEqual(response.data['results'][0]['researcher_email'], self.researcher.email)

    def test_digital_requests_list_only_returns_items_for_approved_researchers(self):
        approved_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
        )
        excluded_items = []

        for researcher_status in ('new', 'suspended'):
            researcher = Researcher.objects.create(
                first_name=researcher_status.title(),
                last_name='Researcher',
                email=f'digital-{researcher_status}@example.com',
                status=researcher_status,
            )
            request = Request.objects.create(researcher=researcher, request_date=datetime.datetime.now())
            excluded_items.append(RequestItem.objects.create(
                request=request,
                item_origin='FA',
                container=self.container,
            ))

        response = self.client.get(reverse('research-v1:requests-digital-list'))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result_ids = {result['id'] for result in response.data['results']}
        self.assertIn(approved_item.id, result_ids)
        for excluded_item in excluded_items:
            self.assertNotIn(excluded_item.id, result_ids)

    @patch('research.views.requests_views.deliver_requested_materials_sharepoint_job.delay')
    def test_request_requested_materials_sharepoint_creates_job(self, mocked_delay):
        mocked_delay.return_value = SimpleNamespace(id='celery-123')
        request_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
        )
        response = self.client.post(
            reverse(
                'research-v1:request-item-requested-materials-sharepoint',
                kwargs={'request_item_id': request_item.id}
            )
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mocked_delay.assert_called_once()
        job = RequestedMaterialsSharePointJob.objects.get(pk=response.data['id'])
        self.assertEqual(job.request_item, request_item)
        self.assertEqual(job.status, 'pending')
        self.assertEqual(job.current_step, 'queued')
        self.assertEqual(job.celery_task_id, 'celery-123')
        self.assertEqual(response.data['request_item_id'], request_item.id)
        self.assertEqual(response.data['request_id'], self.request.id)

    def test_requested_materials_sharepoint_job_detail_returns_status(self):
        request_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
        )
        job = RequestedMaterialsSharePointJob.objects.create(
            request_item=request_item,
            status='running',
            current_step='copying_files',
            message='Copying files... (1/2)',
            progress_current=3,
            progress_total=5,
            celery_task_id='celery-123',
        )

        response = self.client.get(
            reverse(
                'research-v1:requested-materials-sharepoint-job-detail',
                kwargs={'pk': job.id}
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['status'], 'running')
        self.assertEqual(response.data['current_step'], 'copying_files')
        self.assertEqual(response.data['message'], 'Copying files... (1/2)')
        self.assertEqual(response.data['request_item_id'], request_item.id)
        self.assertEqual(response.data['progress_percent'], 60)

    @patch('research.views.requests_views.RequestedMaterialsSharePointService.share_requested_materials_for_request')
    def test_share_requested_materials_marks_request_as_shared(self, mocked_share):
        request_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
            status='9',
        )
        RequestedMaterialsSharePointJob.objects.create(
            request_item=request_item,
            status='completed',
            current_step='completed',
        )
        mocked_share.return_value = {'folder_url': 'https://example.com/shared'}

        response = self.client.post(
            reverse(
                'research-v1:request-requested-materials-sharepoint-share',
                kwargs={'request_id': request_item.request_id},
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.request.refresh_from_db()
        self.assertIsNotNone(self.request.requested_materials_shared_date)
        self.assertEqual(
            response.data['requested_materials_shared_date'],
            self.request.requested_materials_shared_date,
        )
        mocked_share.assert_called_once()


class RequestLibraryMLRHelperTests(TestViewsBaseClass):
    def setUp(self):
        super().setUp()
        self.view = RequestLibraryMLR()

    def test_get_locations_defaults_to_general_collection(self):
        items = [{'952': {'subfields': [{'a': 'x'}]}}]
        locations = self.view._get_locations(items)
        self.assertEqual(locations, {'General collection'})

    def test_get_collections_extracts_subfield_a(self):
        fields = [{'580': {'subfields': [{'a': 'Collection A'}, {'b': 'ignored'}]}}]
        collections = self.view._get_collections(fields)
        self.assertEqual(collections, {'Collection A'})


@override_settings(
    SHAREPOINT_SITE='https://example.com/sites/researchcloud/',
    SHAREPOINT_DOCUMENT_LIBRARY='Shared Documents',
    SHAREPOINT_REQUESTED_MATERIALS='https://example.com/sites/requested-materials/',
    SHAREPOINT_REQUESTED_MATERIALS_DOCUMENT_LIBRARY='confidential',
    SHAREPOINT_FILM_LIBRARY='https://example.com/sites/film-library/',
    SHAREPOINT_FILM_LIBRARY_DOCUMENT_LIBRARY='Film Documents',
    RESEARCH_ROOM_STAFF_EMAIL=['staff@example.com'],
)
class RequestedMaterialsSharePointServiceTests(TestViewsBaseClass):
    fixtures = ['carrier_types', 'primary_types', 'access_rights']

    def setUp(self):
        super().setUp()
        self.researcher = Researcher.objects.create(
            first_name='Ada',
            last_name='Lovelace',
            email='ada.service@example.com',
            status='approved',
        )
        self.request = Request.objects.create(researcher=self.researcher, request_date=datetime.datetime.now())

        fonds = ArchivalUnit.objects.create(fonds=1202, level='F', title='Fonds Service')
        subfonds = ArchivalUnit.objects.create(
            fonds=1202,
            subfonds=1,
            level='SF',
            title='Subfonds Service',
            parent=fonds,
        )
        self.series = ArchivalUnit.objects.create(
            fonds=1202,
            subfonds=1,
            series=1,
            level='S',
            title='Series Service',
            parent=subfonds,
        )
        self.container = Container.objects.create(
            archival_unit=self.series,
            carrier_type=CarrierType.objects.first(),
            barcode='HU_OSA_SERVICE_REQ',
        )
        self.request_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=self.container,
        )
        self.service = RequestedMaterialsSharePointService()

    def test_get_eligible_digital_versions_filters_for_access_research_cloud_items(self):
        matching = DigitalVersion.objects.create(
            container=self.container,
            level='A',
            available_research_cloud=True,
            research_cloud_path='HU OSA 394/test-file.mp4',
        )
        DigitalVersion.objects.create(
            container=self.container,
            level='M',
            available_research_cloud=True,
            research_cloud_path='HU OSA 394/master-file.mov',
        )
        DigitalVersion.objects.create(
            container=self.container,
            level='A',
            available_research_cloud=False,
            research_cloud_path='HU OSA 394/not-available.mp4',
        )
        DigitalVersion.objects.create(
            container=self.container,
            level='A',
            available_research_cloud=True,
            research_cloud_path='',
        )

        digital_versions = list(self.service.get_eligible_digital_versions(self.request_item))

        self.assertEqual(digital_versions, [matching])

    def test_get_eligible_digital_versions_includes_requested_part_entity(self):
        part_only_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
        )
        finding_aids_entity = FindingAidsEntity.objects.create(
            archival_unit=self.series,
            container=self.container,
            folder_no=1,
            title='Requested digitized folder',
            date_from='2020-01-01',
            primary_type=PrimaryType.objects.first(),
        )
        RequestItemPart.objects.create(
            request_item=part_only_item,
            finding_aids_entity=finding_aids_entity,
        )
        matching = DigitalVersion.objects.create(
            finding_aids_entity=finding_aids_entity,
            level='A',
            available_research_cloud=True,
            research_cloud_path='HU OSA 394/part-only.mp4',
        )

        digital_versions = list(self.service.get_eligible_digital_versions(part_only_item))

        self.assertEqual(digital_versions, [matching])

    @patch.object(RequestedMaterialsSharePointService, '_get_client_context')
    @patch.object(RequestedMaterialsSharePointService, '_get_sharepoint_file_info')
    def test_get_available_source_files_uses_film_library_for_film_library_item(
            self, mocked_get_file_info, mocked_get_context
    ):
        film_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FL',
            identifier='HU_OSA_0001',
        )
        film_ctx = SimpleNamespace()
        mocked_get_context.return_value = film_ctx
        mocked_get_file_info.return_value = {
            'name': 'HU_OSA_0001.mp4',
            'server_relative_url': '/sites/film-library/Film Documents/HU_OSA_0001.mp4',
            'source_site_url': 'https://example.com/sites/film-library/',
        }

        source_ctx, files = self.service._get_available_source_files(film_item)

        self.assertEqual(source_ctx, film_ctx)
        self.assertEqual(files, [mocked_get_file_info.return_value])
        mocked_get_context.assert_called_once_with('https://example.com/sites/film-library/')
        mocked_get_file_info.assert_called_once_with(
            film_ctx,
            'Film Documents',
            'HU_OSA_0001.mp4',
            'https://example.com/sites/film-library/',
        )

    @patch.object(RequestedMaterialsSharePointService, '_copy_file_to_requested_materials', return_value=True)
    @patch.object(RequestedMaterialsSharePointService, '_ensure_folder')
    @patch.object(RequestedMaterialsSharePointService, '_get_client_context')
    @patch.object(RequestedMaterialsSharePointService, '_get_sharepoint_file_info')
    def test_prepare_requested_materials_copies_without_sharing_or_notifying(
            self,
            mocked_get_file_info,
            mocked_get_context,
            mocked_ensure_folder,
            mocked_copy_file,
    ):
        matching = DigitalVersion.objects.create(
            container=self.container,
            level='A',
            available_research_cloud=True,
            research_cloud_path='HU OSA 394/test-file.mp4',
        )
        mocked_get_file_info.return_value = {
            'name': 'test-file.mp4',
            'server_relative_url': '/sites/osa-researchcloud/Shared Documents/HU OSA 394/test-file.mp4',
        }
        mocked_folder = type('FolderStub', (), {'properties': {'ServerRelativeUrl': '/sites/osa-researchcloud-requests/confidential/Lovelace, Ada'}})()
        mocked_ensure_folder.return_value = (mocked_folder, True)

        result = self.service.prepare_requested_materials_for_request_item(self.request_item)

        self.assertEqual(list(self.service.get_eligible_digital_versions(self.request_item)), [matching])
        self.assertEqual(mocked_get_context.call_count, 2)
        mocked_copy_file.assert_called_once()
        self.assertEqual(result['copied_files'], ['test-file.mp4'])
        self.assertIsNone(result['shared_with'])
        self.assertEqual(result['notification_emails'], {})

    @patch.object(RequestedMaterialsSharePointService, '_copy_file_to_requested_materials', return_value=True)
    @patch.object(RequestedMaterialsSharePointService, '_ensure_folder')
    @patch.object(RequestedMaterialsSharePointService, '_get_client_context')
    @patch.object(RequestedMaterialsSharePointService, '_get_sharepoint_file_info')
    def test_deliver_requested_materials_for_film_library_item_copies_identifier_mp4(
            self,
            mocked_get_file_info,
            mocked_get_context,
            mocked_ensure_folder,
            mocked_copy_file,
    ):
        film_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FL',
            identifier='HU_OSA_FILM_001',
        )
        film_ctx = SimpleNamespace(name='film')
        requested_materials_ctx = SimpleNamespace(name='requested')
        mocked_get_context.side_effect = [film_ctx, requested_materials_ctx]
        mocked_get_file_info.return_value = {
            'name': 'HU_OSA_FILM_001.mp4',
            'server_relative_url': '/sites/film-library/Film Documents/HU_OSA_FILM_001.mp4',
            'source_site_url': 'https://example.com/sites/film-library/',
        }
        mocked_folder = type('FolderStub', (), {'properties': {'ServerRelativeUrl': '/sites/requested-materials/confidential/Lovelace, Ada'}})()
        mocked_ensure_folder.return_value = (mocked_folder, False)

        result = self.service.prepare_requested_materials_for_request_item(film_item)

        self.assertEqual(result['copied_files'], ['HU_OSA_FILM_001.mp4'])
        self.assertEqual(mocked_get_context.call_count, 2)
        mocked_get_context.assert_any_call('https://example.com/sites/film-library/')
        mocked_get_context.assert_any_call('https://example.com/sites/requested-materials/')
        mocked_get_file_info.assert_called_once_with(
            film_ctx,
            'Film Documents',
            'HU_OSA_FILM_001.mp4',
            'https://example.com/sites/film-library/',
        )
        mocked_copy_file.assert_called_once_with(
            film_ctx,
            requested_materials_ctx,
            mocked_folder,
            mocked_get_file_info.return_value,
            progress_callback=None,
        )

    @patch.object(RequestedMaterialsSharePointService, '_get_client_context')
    @patch.object(RequestedMaterialsSharePointService, '_get_sharepoint_file_info', return_value=None)
    def test_deliver_requested_materials_for_request_returns_empty_result_when_no_file_exists(
            self, mocked_get_file_info, mocked_get_context
    ):
        DigitalVersion.objects.create(
            container=self.container,
            level='A',
            available_research_cloud=True,
            research_cloud_path='HU OSA 394/test-file.mp4',
        )

        result = self.service.prepare_requested_materials_for_request_item(self.request_item)

        mocked_get_file_info.assert_called_once()
        self.assertEqual(result['copied_files_count'], 0)
        self.assertEqual(result['available_files_count'], 0)
        self.assertEqual(mocked_get_context.call_count, 1)

    @patch('research.services.sharepoint_requested_materials.EmailWithTemplate')
    @patch.object(RequestedMaterialsSharePointService, '_get_invitation_redemption_url')
    @patch.object(RequestedMaterialsSharePointService, '_share_folder_with_researcher')
    @patch.object(RequestedMaterialsSharePointService, '_ensure_folder')
    @patch.object(RequestedMaterialsSharePointService, '_get_client_context')
    def test_share_requested_materials_shares_directory_and_sends_emails(
            self, mocked_get_context, mocked_ensure_folder, mocked_share_folder, mocked_invitation, mocked_mailer
    ):
        folder = type('FolderStub', (), {
            'properties': {'ServerRelativeUrl': '/sites/requested-materials/confidential/Lovelace, Ada'}
        })()
        mocked_ensure_folder.return_value = (folder, False)
        mocked_invitation.return_value = 'https://login.microsoftonline.com/redeem?rd=example'
        RequestedMaterialsSharePointJob.objects.create(
            request_item=self.request_item,
            status='completed',
            current_step='completed',
            result={'available_files': ['test-file.mp4']},
        )

        result = self.service.share_requested_materials_for_request(self.request)

        mocked_share_folder.assert_called_once_with(folder, self.researcher.email)
        mocked_invitation.assert_called_once_with(self.researcher.email, result['folder_url'])
        context = mocked_mailer.call_args.kwargs['context']
        self.assertEqual(context['folder_url'], result['folder_url'])
        self.assertEqual(context['redemption_url'], mocked_invitation.return_value)
        self.assertNotIn('redemption_url', result)
        mail = mocked_mailer.return_value
        mail.send_requested_materials_shared_user.assert_called_once()
        mail.send_requested_materials_shared_admin.assert_called_once()
        self.assertEqual(result['files'], ['test-file.mp4'])
        self.assertEqual(result['shared_with'], self.researcher.email)

    @patch.object(RequestedMaterialsSharePointService, '_copy_file_via_sharepoint_job')
    @patch.object(RequestedMaterialsSharePointService, '_destination_file_exists', return_value=False)
    def test_copy_file_to_requested_materials_uses_sharepoint_copy_job(
            self, mocked_destination_exists, mocked_copy_job
    ):
        source_ctx = SimpleNamespace()
        destination_ctx = SimpleNamespace()
        folder = SimpleNamespace(properties={'ServerRelativeUrl': '/sites/osa-researchcloud-requests/confidential/Lovelace, Ada'})
        file_info = {
            'name': 'large-file.mp4',
            'server_relative_url': '/sites/osa-researchcloud/Shared Documents/HU OSA 394/large-file.mp4',
        }

        copied = self.service._copy_file_to_requested_materials(source_ctx, destination_ctx, folder, file_info)

        self.assertTrue(copied)
        mocked_destination_exists.assert_called_once()
        mocked_copy_job.assert_called_once_with(
            source_ctx,
            destination_ctx,
            folder,
            file_info,
            '/sites/osa-researchcloud-requests/confidential/Lovelace, Ada/large-file.mp4',
            progress_callback=None,
        )

    def test_build_copy_job_progress_info_keeps_only_progress_fields(self):
        copy_job_info = SimpleNamespace(
            JobId='job-123',
            JobQueueUri='https://queue.example.com/job-123',
            EncryptionKey='secret-key',
            SourceListItemUniqueIds=[],
        )

        progress_info = self.service._build_copy_job_progress_info(copy_job_info)

        self.assertEqual(progress_info.JobId, 'job-123')
        self.assertEqual(progress_info.JobQueueUri, 'https://queue.example.com/job-123')
        self.assertEqual(progress_info.EncryptionKey, 'secret-key')
        self.assertFalse(hasattr(progress_info, 'SourceListItemUniqueIds'))


@override_settings(
    SHAREPOINT_SITE='https://example.com/sites/researchcloud/',
    SHAREPOINT_DOCUMENT_LIBRARY='Shared Documents',
    SHAREPOINT_REQUESTED_MATERIALS='https://example.com/sites/requested-materials/',
    SHAREPOINT_REQUESTED_MATERIALS_DOCUMENT_LIBRARY='confidential',
    SHAREPOINT_FILM_LIBRARY='https://example.com/sites/film-library/',
    SHAREPOINT_FILM_LIBRARY_DOCUMENT_LIBRARY='Film Documents',
)
class RequestedMaterialsSharePointTaskTests(TestViewsBaseClass):
    fixtures = ['carrier_types']

    def setUp(self):
        super().setUp()
        self.researcher = Researcher.objects.create(
            first_name='Ada',
            last_name='Lovelace',
            email='ada.task@example.com',
            status='approved',
        )
        self.request = Request.objects.create(researcher=self.researcher, request_date=datetime.datetime.now())
        fonds = ArchivalUnit.objects.create(fonds=1301, level='F', title='Task Fonds')
        subfonds = ArchivalUnit.objects.create(
            fonds=1301,
            subfonds=1,
            level='SF',
            title='Task Subfonds',
            parent=fonds,
        )
        series = ArchivalUnit.objects.create(
            fonds=1301,
            subfonds=1,
            series=1,
            level='S',
            title='Task Series',
            parent=subfonds,
        )
        container = Container.objects.create(
            archival_unit=series,
            carrier_type=CarrierType.objects.first(),
            digital_version_exists=True,
            barcode='HU_OSA_TASK',
        )
        self.request_item = RequestItem.objects.create(
            request=self.request,
            item_origin='FA',
            container=container,
            status='2',
        )
        self.job = RequestedMaterialsSharePointJob.objects.create(
            request_item=self.request_item,
            status='pending',
            current_step='queued',
        )

    @patch('research.tasks.RequestedMaterialsSharePointService.prepare_requested_materials_for_request_item', return_value={})
    def test_successful_job_sets_request_item_status_to_uploaded(self, mocked_prepare):
        deliver_requested_materials_sharepoint_job(self.job.id)

        self.request_item.refresh_from_db()
        self.job.refresh_from_db()

        self.assertEqual(self.request_item.status, '9')
        self.assertIsNotNone(self.request_item.served_date)
        self.assertEqual(self.job.status, 'completed')
        mocked_prepare.assert_called_once()
