"""Route wiring for the job lifecycle: every new endpoint exists and requires auth."""
import unittest

import api_server
import handlers

NEW_POSTS = ['/job_ping', '/deliver_job', '/deliver', '/request_info', '/provide_info',
             '/cancel_job', '/payment_issue', '/payment_issue/resolve',
             '/jobs/abc/dispute/respond']


class LifecycleRouteTests(unittest.TestCase):
    def setUp(self):
        api_server.app.config['TESTING'] = True
        self.client = api_server.app.test_client()

    def test_new_endpoints_require_token(self):
        for path in NEW_POSTS + ['/sign_job', '/reject_job', '/jobs/abc/dispute']:
            r = self.client.post(path, json={'job_id': 'x'})
            self.assertEqual(r.status_code, 401, path)

    def test_admin_resolve_requires_key(self):
        r = self.client.post('/admin/disputes/d1/resolve', json={'outcome': 'complete'})
        self.assertEqual(r.status_code, 401)

    def test_agent_scopes_cover_new_job_routes(self):
        for path in ['/job_ping', '/deliver_job', '/deliver', '/request_info', '/provide_info',
                     '/cancel_job', '/payment_issue', '/payment_issue/resolve']:
            self.assertEqual(handlers.AGENT_ROUTE_SCOPES[f'POST {path}'], {'jobs:write'})


if __name__ == '__main__':
    unittest.main()
