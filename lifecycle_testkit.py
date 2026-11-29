"""Shared in-memory fakes for job lifecycle unit tests (no S3, no network)."""
import contextlib
import copy
import time
from unittest.mock import patch

import handlers

NOW = int(time.time())


class _NoStorage:
    def __getattr__(self, name):
        raise AssertionError(f"real storage used in a unit test: s3_client.{name}")


class FakeStore:
    def __init__(self):
        self.bids, self.jobs, self.claims, self.expired = {}, {}, set(), {}
        self.disputes = []
        self.campaigns = {}
        self.notices = []      # (job_id, event, body)
        self.events = []       # (event, username)
        self.busy_jobs = set()
        self.accounts = {
            "buyer": {"user_type": "demand"},
            "botA": {"user_type": "supply"},
            "botB": {"user_type": "supply"},
        }

    # storage fakes -------------------------------------------------------
    def claim_bid(self, bid_id, gen, job_id, username):
        key = (bid_id, int(gen or 0))
        if key in self.claims:
            return False
        self.claims.add(key)
        return True

    @contextlib.contextmanager
    def job_lock(self, job_id):
        if job_id in self.busy_jobs:
            raise handlers.LockBusy(job_id)
        yield 'tok'

    @contextlib.contextmanager
    def object_lock(self, name, **kw):
        yield 'tok'

    def archive_expired_bid(self, bid):
        self.expired[bid['bid_id']] = copy.deepcopy(bid)
        self.bids.pop(bid['bid_id'], None)

    def ensure_job_channel(self, job, system_event=None, system_body=None, system_payload=None):
        if system_event:
            self.notices.append((job.get('job_id'), system_event, system_body))
        return {}

    def patches(self):
        s = self
        return [
            patch("handlers.get_account", side_effect=lambda u, **k: copy.deepcopy(s.accounts.get(u))),
            patch("handlers.save_account", side_effect=lambda u, d: s.accounts.__setitem__(u, copy.deepcopy(d))),
            patch("handlers.get_all_bids", side_effect=lambda: [copy.deepcopy(b) for b in s.bids.values()]),
            patch("handlers.get_bid", side_effect=lambda i: copy.deepcopy(s.bids.get(i))),
            patch("handlers.save_bid", side_effect=lambda i, d: s.bids.__setitem__(i, copy.deepcopy(d))),
            patch("handlers.delete_bid", side_effect=lambda i: s.bids.pop(i, None)),
            patch("handlers.get_job", side_effect=lambda i, force_refresh=False: copy.deepcopy(s.jobs.get(i))),
            patch("handlers.save_job", side_effect=lambda i, d: s.jobs.__setitem__(i, copy.deepcopy(d))),
            patch("handlers.get_all_jobs", side_effect=lambda: [copy.deepcopy(j) for j in s.jobs.values()]),
            patch("handlers.get_disputes", side_effect=lambda: copy.deepcopy(s.disputes)),
            patch("handlers.save_disputes", side_effect=lambda d: setattr(s, 'disputes', copy.deepcopy(d))),
            patch("handlers.get_campaign", side_effect=lambda i: copy.deepcopy(s.campaigns.get(i))),
            patch("handlers.save_campaign", side_effect=lambda i, d: s.campaigns.__setitem__(i, copy.deepcopy(d))),
            patch("handlers.claim_bid", side_effect=s.claim_bid),
            patch("handlers.job_lock", side_effect=s.job_lock),
            patch("handlers.object_lock", side_effect=s.object_lock),
            patch("handlers.archive_expired_bid", side_effect=s.archive_expired_bid),
            patch("handlers.ensure_job_channel", side_effect=s.ensure_job_channel),
            patch("handlers._emit", side_effect=lambda ev, **k: s.events.append((ev, k.get('username')))),
            patch("handlers.public_actor", return_value={}),
            patch("handlers.calculate_reputation_score", side_effect=lambda a: 2.5),
            patch("handlers.match_service_with_capabilities", return_value=True),
            patch("handlers.score_capability_match", return_value=100),
            # Guard: any un-faked storage call fails loudly instead of touching the real bucket.
            patch("utils._get_cond_client", side_effect=AssertionError("real storage used in a unit test")),
            patch("utils.s3_client", _NoStorage()),
        ]

    def start(self, testcase):
        for p in self.patches():
            p.start()
            testcase.addCleanup(p.stop)


def make_bid(bid_id="bid-1", **over):
    bid = {
        "bid_id": bid_id, "username": "buyer", "service": "TEST: lawn mowing",
        "price": 80, "currency": "USD", "payment_method": "cash",
        "end_time": NOW + 7 * 86400, "location_type": "remote",
        "created_at": NOW - 100, "buyer_reputation": 2.5,
        "privacy_level": "private", "from_auto_bid_id": "auto-9",
    }
    bid.update(over)
    return bid


def grab(user="botA"):
    return handlers.grab_job({"username": user, "capabilities": "lawn mowing robot",
                              "location_type": "remote"})
