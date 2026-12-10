from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from office365.sharepoint.sharing.operation_status_code import SharingOperationStatusCode
from office365.sharepoint.sharing.result import SharingResult
from rest_framework.test import APIRequestFactory, force_authenticate

from research.models import Researcher, Request, RequestItem, RequestedMaterialsSharePointJob
from research.services.sharepoint_requested_materials import RequestedMaterialsSharePointService
from research.views.requests_views import RequestRequestedMaterialsSharePointShare


@override_settings(
    SHAREPOINT_REQUESTED_MATERIALS='https://example.com/sites/requested-materials/',
    SHAREPOINT_REQUESTED_MATERIALS_DOCUMENT_LIBRARY='confidential',
    RESEARCH_ROOM_STAFF_EMAIL=['staff@example.com'],
)
class SharePointSharingTests(TestCase):
    def setUp(self):
        researcher = Researcher.objects.create(
            first_name='Ada', last_name='Lovelace', email='ada@example.com',
        )
        self.request = Request.objects.create(researcher=researcher, request_date=timezone.now())
        request_item = RequestItem.objects.create(request=self.request, item_origin='FA')
        RequestedMaterialsSharePointJob.objects.create(
            request_item=request_item, status='completed',
            result={'available_files': ['test.pdf']},
        )
        self.folder = Mock(properties={
            'ServerRelativeUrl': '/sites/requested-materials/confidential/Lovelace, Ada',
        })
        context_patch = patch.object(RequestedMaterialsSharePointService, '_get_client_context')
        folder_patch = patch.object(
            RequestedMaterialsSharePointService, '_ensure_folder', return_value=(self.folder, False),
        )
        mailer_patch = patch('research.services.sharepoint_requested_materials.EmailWithTemplate')
        for patcher in (context_patch, folder_patch, mailer_patch):
            self.addCleanup(patcher.stop)
        context_patch.start()
        folder_patch.start()
        self.mailer = mailer_patch.start()

    def share(self, status_code, error_message=None):
        result = SharingResult(None)
        result.set_property('StatusCode', status_code, False)
        result.set_property('ErrorMessage', error_message, False)
        self.folder.list_item_all_fields.share.return_value.execute_query.return_value = result
        http_request = APIRequestFactory().post('/share/')
        force_authenticate(http_request, user=User(username='staff'))
        return RequestRequestedMaterialsSharePointShare.as_view()(
            http_request, request_id=self.request.pk,
        )

    def test_success_sends_notifications_and_records_shared_date(self):
        response = self.share(SharingOperationStatusCode.CompletedSuccessfully)

        self.assertEqual(response.status_code, 200)
        self.request.refresh_from_db()
        self.assertIsNotNone(self.request.requested_materials_shared_date)
        self.mailer.return_value.send_requested_materials_shared_user.assert_called_once()
        self.mailer.return_value.send_requested_materials_shared_admin.assert_called_once()

    def test_unsuccessful_status_returns_sharepoint_error_without_email_or_shared_date(self):
        for status_code in range(-13, 2):
            if status_code == SharingOperationStatusCode.CompletedSuccessfully:
                continue
            with self.subTest(status_code=status_code):
                response = self.share(status_code, 'The external user could not be resolved.')

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data['detail'], (
                    'sharing_directory: The external user could not be resolved. '
                    '(SharePoint StatusCode: {0})'.format(status_code)
                ))
                self.request.refresh_from_db()
                self.assertIsNone(self.request.requested_materials_shared_date)
                self.mailer.assert_not_called()

    def test_missing_or_unknown_status_without_message_is_not_treated_as_success(self):
        for status_code in (None, -99):
            with self.subTest(status_code=status_code):
                response = self.share(status_code)

                self.assertEqual(response.status_code, 400)
                self.assertIn('SharePoint did not confirm', response.data['detail'])
                self.assertIn('SharePoint StatusCode: {0}'.format(status_code), response.data['detail'])
                self.request.refresh_from_db()
                self.assertIsNone(self.request.requested_materials_shared_date)
                self.mailer.assert_not_called()

    def test_failed_sharing_can_be_retried_successfully(self):
        response = self.share(SharingOperationStatusCode.NoResolvedUsers, 'No resolved users.')
        self.assertEqual(response.status_code, 400)
        self.mailer.assert_not_called()

        response = self.share(SharingOperationStatusCode.CompletedSuccessfully)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['already_shared'])
        self.request.refresh_from_db()
        self.assertIsNotNone(self.request.requested_materials_shared_date)
        self.mailer.return_value.send_requested_materials_shared_user.assert_called_once()
        self.mailer.return_value.send_requested_materials_shared_admin.assert_called_once()
