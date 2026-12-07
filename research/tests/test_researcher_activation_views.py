from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.http import Http404
from django.test import SimpleTestCase, override_settings
from django.urls import Resolver404, resolve, reverse
from rest_framework.test import APIRequestFactory, force_authenticate

from research.models import Researcher
from research.views.researcher_views import ResearcherActivate


@override_settings(ROOT_URLCONF='research.urls')
class ResearcherActivationTests(SimpleTestCase):
    def setUp(self):
        self.researcher = Researcher(pk=7337, status='new')
        self.researcher.save = Mock()
        lookup_patch = patch(
            'research.views.researcher_views.get_object_or_404',
            return_value=self.researcher,
        )
        self.lookup = lookup_patch.start()
        self.addCleanup(lookup_patch.stop)
        mail_patch = patch(
            'research.views.researcher_views.EmailWithTemplate',
        )
        self.mail = mail_patch.start()
        self.addCleanup(mail_patch.stop)

    def put(self, action):
        request = APIRequestFactory().put(f'/researcher/{action}/7337/')
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
        return ResearcherActivate.as_view()(request, action=action, pk=7337)

    def test_valid_transitions_and_repeated_requests(self):
        for action, initial, target in (
            ('activate', 'new', 'approved'),
            ('suspend', 'approved', 'suspended'),
            ('reactivate', 'suspended', 'approved'),
        ):
            with self.subTest(action=action):
                self.researcher.status = initial
                self.researcher.save.reset_mock()
                self.mail.reset_mock()

                first = self.put(action)
                repeated = self.put(action)

                self.assertEqual(first.status_code, 200)
                self.assertEqual(repeated.status_code, 200)
                self.assertEqual(self.researcher.status, target)
                self.researcher.save.assert_called_once_with()
                if action == 'activate':
                    self.mail.assert_called_once_with(
                        researcher=self.researcher,
                        context={'researcher': self.researcher},
                    )
                    self.mail.return_value.send_new_user_approved_user.assert_called_once_with()
                else:
                    self.mail.assert_not_called()

    def test_already_at_target_status_succeeds_without_side_effects(self):
        for action, current in (
            ('activate', 'approved'),
            ('suspend', 'suspended'),
            ('reactivate', 'approved'),
        ):
            with self.subTest(action=action):
                self.researcher.status = current
                response = self.put(action)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.researcher.status, current)
                self.researcher.save.assert_not_called()
                self.mail.assert_not_called()

    def test_invalid_transitions_return_conflict_without_side_effects(self):
        cases = [
            ('activate', 'suspended'),
            ('suspend', 'new'),
            ('reactivate', 'new'),
        ]
        cases.extend(
            (action, current)
            for action in ('activate', 'suspend', 'reactivate')
            for current in (None, '', 'invalid')
        )
        for action, current in cases:
            with self.subTest(action=action, current=current):
                self.researcher.status = current
                response = self.put(action)
                self.assertEqual(response.status_code, 409)
                self.assertIn('detail', response.data)
                self.assertEqual(self.researcher.status, current)
                self.researcher.save.assert_not_called()
                self.mail.assert_not_called()

    def test_unknown_action_returns_bad_request(self):
        response = self.put('invalid')
        self.assertEqual(response.status_code, 400)
        self.assertIn('detail', response.data)
        self.researcher.save.assert_not_called()
        self.mail.assert_not_called()

    def test_missing_researcher_returns_not_found(self):
        self.lookup.side_effect = Http404
        response = self.put('activate')
        self.assertEqual(response.status_code, 404)
        self.researcher.save.assert_not_called()
        self.mail.assert_not_called()

    def test_url_matches_only_supported_actions(self):
        for action in ('activate', 'suspend', 'reactivate'):
            with self.subTest(action=action):
                url = reverse('researcher-activate', kwargs={'action': action, 'pk': 7337})
                self.assertEqual(url, f'/researcher/{action}/7337/')
                self.assertEqual(resolve(url).kwargs['action'], action)

        for action in ('a', 'activateactivate', 'activate|suspend', 'invalid'):
            with self.subTest(action=action):
                with self.assertRaises(Resolver404):
                    resolve(f'/researcher/{action}/7337/')
