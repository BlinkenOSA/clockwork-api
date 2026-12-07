from django.contrib.auth.models import User
from django.test import TestCase
from unittest.mock import patch
from rest_framework.reverse import reverse

from archival_unit.tests.helpers import make_fonds, make_subfonds, make_series
from audit_log.models import AuditLog
from audit_log.serializers import AuditLogReadSerializer
from clockwork_api.tests.no_index_signals_mixin import NoIndexSignalsMixin
from clockwork_api.tests.test_views_base_class import TestViewsBaseClass
from container.tests.helpers import make_container
from controlled_list.tests.helpers import make_carrier_types, make_access_rights, make_primary_types
from finding_aids.tests.helpers import make_finding_aids
from isad.models import Isad


class AuditLogModelTests(TestCase):
    def test_str_representation(self):
        user = User.objects.create_user(username='alice', password='secret')
        log = AuditLog.objects.create(
            user=user,
            action='UPDATE',
            model_name='archival_unit.ArchivalUnit',
            object_id=42
        )
        self.assertEqual(str(log), 'alice UPDATE archival_unit.ArchivalUnit (ID: 42)')


class AuditLogSerializerTests(TestCase):
    def test_user_serialized_as_username(self):
        user = User.objects.create_user(username='bob', password='secret')
        log = AuditLog.objects.create(
            user=user,
            action='CREATE',
            model_name='accession.Accession',
            object_id=1
        )
        data = AuditLogReadSerializer(log).data
        self.assertEqual(data['user'], 'bob')


class AuditLogViewTests(TestViewsBaseClass):
    def setUp(self):
        super().setUp()
        self.log1 = AuditLog.objects.create(
            user=self.user,
            action='CREATE',
            model_name='archival_unit.ArchivalUnit',
            object_id=1
        )
        self.log2 = AuditLog.objects.create(
            user=self.user,
            action='UPDATE',
            model_name='archival_unit.ArchivalUnit',
            object_id=2
        )
        self.log3 = AuditLog.objects.create(
            user=self.user,
            action='UPDATE',
            model_name='accession.Accession',
            object_id=2
        )

    def test_list_filters_by_action(self):
        response = self.client.get(
            reverse('audit-log-v1:audit-log-list'),
            {'action': 'UPDATE'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)

    def test_list_filters_by_model_name_and_object_id(self):
        response = self.client.get(
            reverse('audit-log-v1:audit-log-list'),
            {'model_name': 'archival_unit.ArchivalUnit', 'object_id': 2}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['object_id'], 2)


class PublicationAuditLogTests(NoIndexSignalsMixin, TestViewsBaseClass):
    def setUp(self):
        super().setUp()
        fonds = make_fonds()
        subfonds = make_subfonds(fonds)
        self.series = make_series(subfonds)
        carrier_type = make_carrier_types()
        primary_type = make_primary_types()
        access_rights = make_access_rights()
        self.container = make_container(self.series, carrier_type)
        second_container = make_container(self.series, carrier_type, container_no=2)
        other_series = make_series(subfonds, series=2)
        other_container = make_container(other_series, carrier_type)
        self.entities = [
            make_finding_aids(self.container, primary_type, access_rights),
            make_finding_aids(
                self.container, primary_type, access_rights,
                description_level='L2', level='I', sequence_no=1,
            ),
            make_finding_aids(second_container, primary_type, access_rights),
        ]
        self.unrelated_entity = make_finding_aids(other_container, primary_type, access_rights)
        self.isad = Isad.objects.create(archival_unit=self.series, year_from=1991)

    @patch('finding_aids.models.ensure_ark')
    def test_individual_and_bulk_actions_log_every_affected_record_and_request(self, mock_ensure_ark):
        scopes = [
            ('finding_aids-v1:finding_aids-publish', {'pk': self.entities[0].pk}, self.entities[:1]),
            ('finding_aids-v1:finding_aids-publish', {'pk': self.entities[1].pk}, self.entities[1:2]),
            ('container-v1:container-publish', {'pk': self.container.pk}, self.entities[:2]),
            ('container-v1:container-publish-all', {'series': self.series.pk}, self.entities),
        ]
        for endpoint, kwargs, entities in scopes:
            for action in ('publish', 'unpublish'):
                with self.subTest(endpoint=endpoint, kwargs=kwargs, action=action):
                    AuditLog.objects.all().delete()
                    # Check that repeated requests are logged even if the state is already set.
                    for request_number in range(1, 3):
                        response = self.client.put(reverse(endpoint, kwargs={**kwargs, 'action': action}))
                        self.assertEqual(response.status_code, 200)
                        logs = AuditLog.objects.order_by('object_id')
                        self.assertEqual(logs.count(), len(entities) * request_number)
                        self.assertEqual(
                            list(logs.values_list('object_id', flat=True)),
                            sorted([entity.pk for entity in entities] * request_number),
                        )
                        for log in logs:
                            self.assertEqual(log.action, action.upper())
                            self.assertEqual(log.user, self.user)
                            self.assertEqual(log.model_name, 'FindingAidsEntity')
                            self.assertIsNotNone(log.timestamp)
                        for entity in entities:
                            entity.refresh_from_db()
                            self.assertEqual(entity.published, action == 'publish')
                    response = self.client.get(
                        reverse('audit-log-v1:audit-log-list'), {'action': action.upper()}
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(len(response.data), len(entities) * 2)
        self.unrelated_entity.refresh_from_db()
        self.assertFalse(self.unrelated_entity.published)

    @patch('isad.models.ensure_ark')
    def test_isad_actions_log_each_request(self, mock_ensure_ark):
        for action in ('publish', 'unpublish'):
            for request_number in range(1, 3):
                response = self.client.put(reverse(
                    'isad-v1:isad-publish', kwargs={'action': action, 'pk': self.isad.pk}
                ))
                self.assertEqual(response.status_code, 200)
                logs = AuditLog.objects.filter(action=action.upper())
                self.assertEqual(logs.count(), request_number)
                for log in logs:
                    self.assertEqual(log.user, self.user)
                    self.assertEqual(log.model_name, 'Isad')
                    self.assertEqual(log.object_id, self.isad.pk)
                    self.assertIsNotNone(log.timestamp)

    def test_unpublish_without_user_logs_system_action(self):
        for entity in (self.entities[0], self.isad):
            entity.unpublish()
            log = AuditLog.objects.get(model_name=entity.__class__.__name__, object_id=entity.pk)
            self.assertEqual(log.action, 'UNPUBLISH')
            self.assertIsNone(log.user)

    def test_audit_failure_rolls_back_publication_state(self):
        for entity in (self.entities[0], self.isad):
            for action in ('publish', 'unpublish'):
                with self.subTest(model=entity.__class__.__name__, action=action):
                    entity.published = action == 'unpublish'
                    entity.save()
                    with patch('audit_log.models.AuditLog.objects.create', side_effect=RuntimeError('audit failed')):
                        with self.assertRaisesMessage(RuntimeError, 'audit failed'):
                            getattr(entity, action)(self.user)
                    entity.refresh_from_db()
                    self.assertEqual(entity.published, action == 'unpublish')
        self.assertFalse(AuditLog.objects.exists())
