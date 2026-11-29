"""Unit tests for /reject_job (job goes back to the board) — no live API/S3."""
import copy
import time
import unittest
from unittest.mock import patch

import handlers

NOW = int(time.time())
ORIG_END = NOW + 7 * 86400


class FakeStore:
    """In-memory stand-ins for the S3-backed bid/job/account helpers."""

    def __init__(self):
        self.bids, self.jobs = {}, {}
        self.accounts = {
            "buyer": {"user_type": "demand"},
            "botA": {"user_type": "supply"},
            "botB": {"user_type": "supply"},
        }

    def patches(self):
        return [
            patch("handlers.get_account", side_effect=lambda u, **k: copy.deepcopy(self.accounts.get(u))),
            patch("handlers.save_account", side_effect=lambda u, d: self.accounts.__setitem__(u, copy.deepcopy(d))),
            patch("handlers.get_all_bids", side_effect=lambda: [copy.deepcopy(b) for b in self.bids.values()]),
            patch("handlers.get_bid", side_effect=lambda i: copy.deepcopy(self.bids.get(i))),
            patch("handlers.save_bid", side_effect=lambda i, d: self.bids.__setitem__(i, copy.deepcopy(d))),
            patch("handlers.delete_bid", side_effect=lambda i: self.bids.pop(i, None)),
            patch("handlers.get_job", side_effect=lambda i, force_refresh=False: copy.deepcopy(self.jobs.get(i))),
            patch("handlers.save_job", side_effect=lambda i, d: self.jobs.__setitem__(i, copy.deepcopy(d))),
            patch("handlers.calculate_reputation_score", return_value=2.5),
            patch("handlers.match_service_with_capabilities", return_value=True),
            patch("handlers.score_capability_match", return_value=100),
            patch("handlers._emit"),
            patch("handlers.ensure_job_channel"),
            patch("handlers.public_actor", return_value={}),
        ]


def _bid():
    return {
        "bid_id": "bid-1", "username": "buyer", "service": "TEST: lawn mowing",
        "price": 80, "currency": "USD", "payment_method": "cash",
        "end_time": ORIG_END, "location_type": "remote",
        "created_at": NOW - 100, "buyer_reputation": 2.5,
        "privacy_level": "private", "from_auto_bid_id": "auto-9",
    }


class RejectJobTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.store.bids["bid-1"] = _bid()
        for p in self.store.patches():
            p.start()
            self.addCleanup(p.stop)

    def grab(self, user):
        job, status = handlers.grab_job({
            "username": user, "capabilities": "lawn mowing robot", "location_type": "remote",
        })
        return job, status

    def test_reject_returns_job_to_board_with_original_bid_id(self):
        job, status = self.grab("botA")
        self.assertEqual(status, 200)
        self.assertNotIn("bid-1", self.store.bids)

        resp, status = handlers.reject_job({"username": "botA", "job_id": job["job_id"], "reason": "no arm"})
        self.assertEqual(status, 200)
        self.assertEqual(resp["bid_id"], "bid-1")
        self.assertEqual(self.store.jobs[job["job_id"]]["status"], "rejected")
        bid = self.store.bids["bid-1"]
        self.assertEqual(bid["username"], "buyer")
        self.assertEqual(bid["rejected_by"], ["botA"])
        self.assertEqual(bid["privacy_level"], "private")
        self.assertEqual(bid["from_auto_bid_id"], "auto-9")
        self.assertEqual(bid["created_at"], NOW - 100)

    def test_restore_never_shortens_original_deadline(self):
        job, _ = self.grab("botA")
        handlers.reject_job({"username": "botA", "job_id": job["job_id"]})
        self.assertEqual(self.store.bids["bid-1"]["end_time"], ORIG_END)

    def test_restore_extends_nearly_expired_bid(self):
        self.store.bids["bid-1"]["end_time"] = NOW + 60
        job, _ = self.grab("botA")
        handlers.reject_job({"username": "botA", "job_id": job["job_id"]})
        self.assertGreaterEqual(self.store.bids["bid-1"]["end_time"], int(time.time()) + 3500)

    def test_rejecting_seller_cannot_regrab_but_another_can(self):
        job, _ = self.grab("botA")
        handlers.reject_job({"username": "botA", "job_id": job["job_id"]})
        self.store.accounts["botA"].pop("last_grab_at", None)
        _, status = self.grab("botA")
        self.assertEqual(status, 204)
        self.assertIn("bid-1", self.store.bids)
        job_b, status = self.grab("botB")
        self.assertEqual(status, 200)
        self.assertEqual(job_b["bid_id"], "bid-1")
        self.assertEqual(job_b["rejected_by"], ["botA"])

    def test_rejected_by_accumulates_across_cycles(self):
        job_a, _ = self.grab("botA")
        handlers.reject_job({"username": "botA", "job_id": job_a["job_id"]})
        job_b, _ = self.grab("botB")
        handlers.reject_job({"username": "botB", "job_id": job_b["job_id"]})
        self.assertEqual(sorted(self.store.bids["bid-1"]["rejected_by"]), ["botA", "botB"])
        # Neither can take it again.
        self.store.accounts["botA"].pop("last_grab_at", None)
        self.store.accounts["botB"].pop("last_grab_at", None)
        self.assertEqual(self.grab("botA")[1], 204)
        self.assertEqual(self.grab("botB")[1], 204)

    def test_only_assigned_provider_can_reject(self):
        job, _ = self.grab("botA")
        for who in ("buyer", "botB"):
            resp, status = handlers.reject_job({"username": who, "job_id": job["job_id"]})
            self.assertEqual(status, 403)
        self.assertEqual(self.store.jobs[job["job_id"]]["status"], "accepted")
        self.assertNotIn("bid-1", self.store.bids)

    def test_idempotent_reject_does_not_repost_regrabbed_bid(self):
        job_a, _ = self.grab("botA")
        handlers.reject_job({"username": "botA", "job_id": job_a["job_id"]})
        job_b, _ = self.grab("botB")  # someone else took it
        self.assertNotIn("bid-1", self.store.bids)
        resp, status = handlers.reject_job({"username": "botA", "job_id": job_a["job_id"]})
        self.assertEqual(status, 200)
        self.assertEqual(resp["message"], "Job already rejected")
        self.assertNotIn("bid-1", self.store.bids)  # not duplicated
        self.assertEqual(self.store.jobs[job_b["job_id"]]["status"], "accepted")

    def test_cannot_reject_completed_or_signed_job(self):
        job, _ = self.grab("botA")
        self.store.jobs[job["job_id"]]["buyer_signed"] = True
        resp, status = handlers.reject_job({"username": "botA", "job_id": job["job_id"]})
        self.assertEqual(status, 409)
        self.store.jobs[job["job_id"]].update(status="completed")
        resp, status = handlers.reject_job({"username": "botA", "job_id": job["job_id"]})
        self.assertEqual(status, 400)
        self.assertNotIn("bid-1", self.store.bids)

    def test_validation_and_reason_handling(self):
        self.assertEqual(handlers.reject_job({"username": "botA"})[1], 400)
        self.assertEqual(handlers.reject_job({"username": "botA", "job_id": "nope"})[1], 404)
        job, _ = self.grab("botA")
        handlers.reject_job({"username": "botA", "job_id": job["job_id"], "reason": "x" * 5000})
        self.assertEqual(len(self.store.jobs[job["job_id"]]["rejection_reason"]), handlers.REJECT_REASON_MAX_LEN)

    def test_legacy_job_without_new_fields_still_restores(self):
        job, _ = self.grab("botA")
        stored = self.store.jobs[job["job_id"]]
        for k in ("rejected_by", "bid_end_time", "bid_created_at", "privacy_level", "from_auto_bid_id"):
            stored.pop(k, None)
        resp, status = handlers.reject_job({"username": "botA", "job_id": job["job_id"]})
        self.assertEqual(status, 200)
        bid = self.store.bids["bid-1"]
        self.assertEqual(bid["rejected_by"], ["botA"])
        self.assertGreater(bid["end_time"], NOW)

    def test_campaign_job_returns_units_not_bid(self):
        job, _ = self.grab("botA")
        stored = self.store.jobs[job["job_id"]]
        stored.update(campaign_id="c1", campaign_units=3, campaign_commitment_id="cm1")
        campaign = {"campaign_id": "c1", "units_remaining": 2, "status": "fulfilled",
                    "end_time": NOW + 1000, "commitments": [{"commitment_id": "cm1", "status": "accepted", "job_ids": [job["job_id"]]}]}
        saved = {}
        with patch("handlers.get_campaign", return_value=campaign), \
             patch("handlers.save_campaign", side_effect=lambda i, d: saved.update({i: d})):
            resp, status = handlers.reject_job({"username": "botA", "job_id": job["job_id"]})
        self.assertEqual(status, 200)
        self.assertEqual(saved["c1"]["units_remaining"], 5)
        self.assertEqual(saved["c1"]["status"], "open")
        self.assertEqual(saved["c1"]["commitments"][0]["status"], "rejected")
        self.assertNotIn("bid-1", self.store.bids)


if __name__ == "__main__":
    unittest.main()
