import unittest
from unittest import mock

from apscheduler.schedulers.background import BackgroundScheduler
import database as db


class PinBackgroundTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with (mock.patch.object(db, 'init_db'),
              mock.patch.object(db, 'app_user_count', return_value=1),
              mock.patch.object(BackgroundScheduler, 'start')):
            import app
        cls.module = app

    def test_async_pin_returns_state_and_analysis_warning(self):
        article = {'id': 7, 'is_pinned': False, 'url': 'https://example.com',
                   'title': 'Test', 'priority': 1, 'content_snippet': ''}
        with (mock.patch.object(self.module, 'current_user', return_value={'role': 'editor'}),
              mock.patch.object(db, 'get_article', return_value=article),
              mock.patch.object(db, 'get_pinned_duplicate_article', return_value=None),
              mock.patch.object(self.module.text_fetcher, 'fetch_full_text', return_value='text'),
              mock.patch.object(self.module.ai, 'is_configured', return_value=True),
              mock.patch.object(self.module.ai, 'analyse_article_for_pin', side_effect=ValueError('failed')),
              mock.patch.object(db, 'toggle_pin') as pin):
            response = self.module.app.test_client().post('/artikel/7/pin', headers={'X-Requested-With': 'XMLHttpRequest'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json['pinned'])
        self.assertIn('failed', response.json['message'])
        pin.assert_called_once_with(7)

    def test_async_duplicate_does_not_pin(self):
        article = {'id': 7, 'is_pinned': False}
        with (mock.patch.object(self.module, 'current_user', return_value={'role': 'editor'}),
              mock.patch.object(db, 'get_article', return_value=article),
              mock.patch.object(db, 'get_pinned_duplicate_article', return_value={'title': 'Original'}),
              mock.patch.object(db, 'toggle_pin') as pin):
            response = self.module.app.test_client().post('/artikel/7/pin', headers={'X-Requested-With': 'XMLHttpRequest'})
        self.assertEqual(response.status_code, 409)
        self.assertIn('Original', response.json['message'])
        pin.assert_not_called()
