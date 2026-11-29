"""Unit tests for create-if-absent, bid claims, and object locks (fake S3, no network)."""
import io
import json
import threading
import time
import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError

import utils


class FakeS3:
    """Thread-safe in-memory S3 with If-None-Match semantics on the conditional client."""

    def __init__(self):
        self.objects = {}
        self.mu = threading.Lock()

    def _err(self, status, code):
        return ClientError({'Error': {'Code': code}, 'ResponseMetadata': {'HTTPStatusCode': status}}, 'Op')

    def cond_put(self, Bucket, Key, Body, ContentType=None):
        with self.mu:
            if Key in self.objects:
                raise self._err(412, 'PreconditionFailed')
            self.objects[Key] = Body

    def put_object(self, Bucket, Key, Body, ContentType=None, **kw):
        with self.mu:
            self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        with self.mu:
            if Key not in self.objects:
                raise self._err(404, 'NoSuchKey')
            return {'Body': io.BytesIO(self.objects[Key].encode())}

    def delete_object(self, Bucket, Key):
        with self.mu:
            self.objects.pop(Key, None)


class CondClient:
    def __init__(self, fake):
        self.put_object = fake.cond_put


class AtomicStorageTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeS3()
        for p in (patch('utils._get_cond_client', return_value=CondClient(self.fake)),
                  patch('utils.s3_client', self.fake)):
            p.start()
            self.addCleanup(p.stop)

    def test_create_if_absent(self):
        self.assertTrue(utils.s3_create_if_absent('k', {'a': 1}))
        self.assertFalse(utils.s3_create_if_absent('k', {'a': 2}))
        self.assertEqual(utils.s3_get_nocache('k'), {'a': 1})

    def test_create_if_absent_raises_on_other_errors(self):
        def boom(**kw):
            raise ClientError({'Error': {'Code': 'InternalError'}, 'ResponseMetadata': {'HTTPStatusCode': 500}}, 'Put')
        with patch('utils._get_cond_client', return_value=type('C', (), {'put_object': staticmethod(boom)})()):
            with self.assertRaises(ClientError):
                utils.s3_create_if_absent('k2', {})

    def test_claim_bid_single_winner_under_race(self):
        results = []
        def go(i):
            results.append(utils.claim_bid('bid-1', 0, f'job-{i}', f'bot{i}'))
        threads = [threading.Thread(target=go, args=(i,)) for i in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(results.count(True), 1)

    def test_new_generation_can_be_claimed_again(self):
        self.assertTrue(utils.claim_bid('bid-1', 0, 'job-a', 'a'))
        self.assertFalse(utils.claim_bid('bid-1', 0, 'job-b', 'b'))
        self.assertTrue(utils.claim_bid('bid-1', 1, 'job-b', 'b'))

    def test_stale_claim_without_job_is_broken(self):
        key = f"{utils.CLAIMS_PREFIX}/bids/bid-1/0.json"
        self.fake.objects[key] = json.dumps({'job_id': 'ghost', 'claimed_at': time.time() - 999})
        self.assertTrue(utils.claim_bid('bid-1', 0, 'job-b', 'b'))

    def test_stale_claim_with_job_is_kept(self):
        key = f"{utils.CLAIMS_PREFIX}/bids/bid-1/0.json"
        self.fake.objects[key] = json.dumps({'job_id': 'real', 'claimed_at': time.time() - 999})
        self.fake.objects[f"{utils.JOBS_PREFIX}/real.json"] = json.dumps({'job_id': 'real'})
        self.assertFalse(utils.claim_bid('bid-1', 0, 'job-b', 'b'))

    def test_lock_is_exclusive_and_released(self):
        counter = {'in': 0, 'max': 0}
        def work():
            with utils.object_lock('jobs/j1', wait=10):
                counter['in'] += 1
                counter['max'] = max(counter['max'], counter['in'])
                time.sleep(0.01)
                counter['in'] -= 1
        threads = [threading.Thread(target=work) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(counter['max'], 1)
        self.assertNotIn(f"{utils.LOCKS_PREFIX}/jobs/j1.json", self.fake.objects)

    def test_lock_busy_times_out(self):
        with utils.object_lock('jobs/j2'):
            with self.assertRaises(utils.LockBusy):
                with utils.object_lock('jobs/j2', wait=0.2):
                    pass

    def test_expired_lock_is_broken(self):
        key = f"{utils.LOCKS_PREFIX}/jobs/j3.json"
        self.fake.objects[key] = json.dumps({'token': 'dead', 'expires_at': time.time() - 1})
        with utils.object_lock('jobs/j3', wait=0.5) as tok:
            self.assertNotEqual(tok, 'dead')

    def test_lock_released_on_exception(self):
        with self.assertRaises(RuntimeError):
            with utils.job_lock('j4'):
                raise RuntimeError('x')
        with utils.job_lock('j4'):
            pass


if __name__ == '__main__':
    unittest.main()
