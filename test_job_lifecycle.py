"""Unit tests for the job lifecycle (docs/job_lifecycle_plan.md). No S3, no network."""
import time
import unittest

import handlers
from lifecycle_testkit import FakeStore, NOW, grab, make_bid

H = 3600


class Base(unittest.TestCase):
    def setUp(self):
        self.s = FakeStore()
        self.s.bids["bid-1"] = make_bid()
        self.s.start(self)
        job, status = grab("botA")
        self.assertEqual(status, 200)
        self.jid = job["job_id"]

    @property
    def job(self):
        return self.s.jobs[self.jid]

    def act(self, fn, user, **kw):
        return fn(dict(kw, username=user, job_id=self.jid))

    def age(self, **fields):
        """Move timers into the past (simulate time passing)."""
        self.job.update(fields)

    def events(self, name):
        return [n for n in self.s.notices if n[0] == self.jid and n[1] == name]


# 1. Reject reason codes + reject rate ------------------------------------------------
class RejectRateTests(Base):
    def test_invalid_reason_code(self):
        r, st = self.act(handlers.reject_job, "botA", reason_code="lazy")
        self.assertEqual(st, 400)

    def test_reason_code_recorded(self):
        r, st = self.act(handlers.reject_job, "botA", reason_code="unsafe", reason="live wires")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["rejection_reason_code"], "unsafe")
        self.assertFalse(r["reputation_penalised"])
        self.assertEqual(self.s.accounts["botA"]["job_outcomes"][-1]["o"], "reject")

    def test_penalty_above_threshold(self):
        self.s.accounts["botA"]["job_outcomes"] = [{"o": "reject"}] * 3 + [{"o": "complete"}] * 2
        r, st = self.act(handlers.reject_job, "botA", reason_code="cant_do")
        self.assertTrue(r["reputation_penalised"])
        acct = self.s.accounts["botA"]
        self.assertAlmostEqual(acct["reputation_penalty"], 0.1)
        self.assertEqual(acct["reputation_events"][-1]["type"], "reject_rate")

    def test_no_penalty_below_min_sample(self):
        self.s.accounts["botA"]["job_outcomes"] = [{"o": "reject"}] * 2
        r, _ = self.act(handlers.reject_job, "botA")
        self.assertFalse(r["reputation_penalised"])

    def test_high_reject_rate_gets_longer_grab_cooldown(self):
        self.s.bids.clear()
        self.s.bids["bid-2"] = make_bid("bid-2", service="Lawn mowing, quarter acre")
        acct = self.s.accounts["botB"]
        acct["last_grab_at"] = time.time() - 1000   # past 900 s, inside 3600 s
        acct["job_outcomes"] = [{"o": "reject"}] * 4 + [{"o": "complete"}]
        _, st = grab("botB")
        self.assertEqual(st, 429)
        acct["job_outcomes"] = [{"o": "complete"}] * 5
        _, st = grab("botB")
        self.assertEqual(st, 200)

    def test_reject_rate_helper_ignores_exempt(self):
        rate, n = handlers.reject_rate({"job_outcomes": [{"o": "reject_exempt"}, {"o": "buyer_cancelled"},
                                                         {"o": "complete"}, {"o": "no_show"}]})
        self.assertEqual((rate, n), (0.5, 2))


# 2. Abandonment: due_by, ping, no-show sweeper --------------------------------------
class AbandonmentTests(Base):
    def test_grab_sets_due_by(self):
        self.assertAlmostEqual(self.job["due_by"], NOW + 24 * H, delta=60)
        self.assertAlmostEqual(self.job["due_by_cap"], NOW + 7 * 24 * H, delta=60)
        self.assertTrue(self.job["ratings_deferred"])

    def test_ping_extends_within_cap(self):
        self.age(due_by=NOW + 60)
        r, st = self.act(handlers.job_ping, "botA")
        self.assertEqual(st, 200)
        self.assertAlmostEqual(self.job["due_by"], NOW + 4 * H, delta=60)
        self.age(due_by=NOW + 60, due_by_cap=NOW + H)
        r, _ = self.act(handlers.job_ping, "botA")
        self.assertEqual(self.job["due_by"], NOW + H)
        self.assertTrue(r["at_cap"])

    def test_ping_never_shortens(self):
        self.age(due_by=NOW + 20 * H)
        self.act(handlers.job_ping, "botA")
        self.assertEqual(self.job["due_by"], NOW + 20 * H)

    def test_ping_auth_and_state(self):
        self.assertEqual(self.act(handlers.job_ping, "buyer")[1], 403)
        self.act(handlers.deliver_job, "botA")
        self.assertEqual(self.act(handlers.job_ping, "botA")[1], 409)

    def test_sweeper_reclaims_overdue_job(self):
        self.age(due_by=NOW - 1)
        summary = handlers.sweep_lifecycle()
        self.assertEqual(summary["actions"].get("no_show_reposted"), 1)
        self.assertEqual(self.job["status"], "rejected")
        self.assertEqual(self.job["rejection_reason_code"], "no_show")
        bid = self.s.bids["bid-1"]
        self.assertIn("botA", bid["rejected_by"])
        self.assertEqual(bid["claim_gen"], 1)
        acct = self.s.accounts["botA"]
        self.assertEqual(acct["no_shows"], 1)
        self.assertAlmostEqual(acct["reputation_penalty"], 0.5)
        self.assertTrue(self.events("job.no_show"))
        # Another provider can take it (new claim generation).
        _, st = grab("botB")
        self.assertEqual(st, 200)

    def test_legacy_job_without_due_by_is_backfilled_not_reclaimed(self):
        for k in ("due_by", "due_by_cap", "ratings_deferred", "ratings_applied"):
            self.job.pop(k)
        handlers.sweep_lifecycle()
        self.assertEqual(self.job["status"], "accepted")
        self.assertGreater(self.job["due_by"], NOW)

    def test_legacy_backfilled_job_reclaimed_without_penalty_or_repost(self):
        for k in ("due_by", "due_by_cap", "bid_end_time"):
            self.job.pop(k)
        handlers.sweep_lifecycle()
        self.age(due_by=NOW - 1)
        summary = handlers.sweep_lifecycle()
        self.assertEqual(summary["actions"].get("no_show_closed"), 1)
        self.assertEqual(self.job["status"], "rejected")
        self.assertNotIn("bid-1", self.s.bids)
        acct = self.s.accounts["botA"]
        self.assertNotIn("reputation_penalty", acct)
        self.assertEqual(acct["reputation_events"][-1]["type"], "no_show_legacy")

    def test_legacy_signed_job_auto_completes_without_buyer_penalty(self):
        for k in ("ratings_deferred", "ratings_applied"):
            self.job.pop(k)
        self.job.update(provider_signed=True, provider_rating=5)
        handlers.sweep_lifecycle()
        self.age(sign_deadline=NOW - 1)
        handlers.sweep_lifecycle()
        self.assertEqual(self.job["status"], "completed")
        self.assertNotIn("reputation_penalty", self.s.accounts["buyer"])
        self.assertNotIn("stars", self.s.accounts["buyer"])  # old code already applied it

    def test_sweeper_skips_busy_job(self):
        self.age(due_by=NOW - 1)
        self.s.busy_jobs.add(self.jid)
        summary = handlers.sweep_lifecycle()
        self.assertEqual(summary["busy"], 1)
        self.assertEqual(self.job["status"], "accepted")


# 3 + 4. Deliver, signing window, deferred ratings ----------------------------------
class DeliverAndSignTests(Base):
    def test_deliver_opens_window(self):
        r, st = self.act(handlers.deliver_job, "botA", note="photos: https://x")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "delivered")
        self.assertAlmostEqual(self.job["sign_deadline"], NOW + 72 * H, delta=60)
        self.assertEqual(self.act(handlers.deliver_job, "buyer")[1], 403)
        self.assertEqual(self.act(handlers.deliver_job, "botA")[1], 200)  # idempotent

    def test_buyer_silent_auto_completes_with_penalty(self):
        self.act(handlers.deliver_job, "botA")
        self.act(handlers.sign_job, "botA", rating=4)
        self.age(sign_deadline=NOW - 1)
        handlers.sweep_lifecycle()
        self.assertEqual(self.job["status"], "completed")
        self.assertEqual(self.job["completion_via"], "sign_window")
        buyer = self.s.accounts["buyer"]
        self.assertAlmostEqual(buyer["reputation_penalty"], 0.25)
        self.assertEqual(buyer["stars"], 4)              # provider's rating applied at close
        self.assertNotIn("stars", self.s.accounts["botA"])  # buyer never rated
        self.assertEqual(self.s.accounts["botA"]["completed_jobs"], 1)

    def test_buyer_can_dispute_inside_window(self):
        self.act(handlers.deliver_job, "botA")
        r, st = self.act(handlers.file_dispute, "buyer", reason="lawn half mowed")
        self.assertEqual(st, 201)
        self.assertEqual(self.job["status"], "disputed")
        self.age(sign_deadline=NOW - 1)
        handlers.sweep_lifecycle()
        self.assertEqual(self.job["status"], "disputed")   # no auto-complete

    def test_first_signature_defers_rating_and_starts_clock(self):
        r, st = self.act(handlers.sign_job, "buyer", rating=5)
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "delivered")
        self.assertEqual(self.job["delivered_via"], "signature")
        self.assertAlmostEqual(self.job["sign_deadline"], NOW + 72 * H, delta=60)
        self.assertNotIn("stars", self.s.accounts["botA"])
        self.act(handlers.sign_job, "botA", rating=3)
        self.assertEqual(self.job["status"], "completed")
        self.assertEqual(self.s.accounts["botA"]["stars"], 5)
        self.assertEqual(self.s.accounts["buyer"]["stars"], 3)
        self.assertEqual(self.s.accounts["botA"]["completed_jobs"], 1)
        self.assertEqual(self.s.accounts["buyer"]["completed_jobs"], 1)

    def test_one_signature_auto_completes_without_buyer_penalty(self):
        self.act(handlers.sign_job, "buyer", rating=5)
        self.age(sign_deadline=NOW - 1)
        handlers.sweep_lifecycle()
        self.assertEqual(self.job["status"], "completed")
        self.assertEqual(self.s.accounts["botA"]["stars"], 5)
        self.assertNotIn("reputation_penalty", self.s.accounts["buyer"])

    def test_sign_validation(self):
        self.assertEqual(self.act(handlers.sign_job, "buyer", rating=True)[1], 400)
        self.assertEqual(self.act(handlers.sign_job, "buyer", rating=6)[1], 400)
        self.assertEqual(self.act(handlers.sign_job, "botB", rating=5)[1], 403)
        self.act(handlers.sign_job, "buyer", rating=5)
        self.assertEqual(self.act(handlers.sign_job, "buyer", rating=5)[1], 400)

    def test_sign_busy_returns_409(self):
        self.s.busy_jobs.add(self.jid)
        self.assertEqual(self.act(handlers.sign_job, "buyer", rating=5)[1], 409)

    def test_legacy_half_signed_job_not_double_counted(self):
        # Old code: buyer signed and their rating was already added to botA.
        for k in ("ratings_deferred", "ratings_applied"):
            self.job.pop(k)
        self.job.update(buyer_signed=True, buyer_rating=5)
        self.s.accounts["botA"].update(stars=5, total_ratings=1)
        self.act(handlers.sign_job, "botA", rating=4)
        self.assertEqual(self.job["status"], "completed")
        self.assertEqual(self.s.accounts["botA"]["stars"], 5)
        self.assertEqual(self.s.accounts["botA"]["total_ratings"], 1)
        self.assertEqual(self.s.accounts["buyer"]["stars"], 4)

    def test_legacy_half_signed_accepted_job_moves_to_delivered(self):
        for k in ("ratings_deferred", "ratings_applied"):
            self.job.pop(k)
        self.job.update(buyer_signed=True, buyer_rating=5)
        handlers.sweep_lifecycle()
        self.assertEqual(self.job["status"], "delivered")
        self.assertEqual(self.job["delivered_via"], "legacy_signature")


# 5. Cancel -----------------------------------------------------------------------
class CancelTests(Base):
    def test_cancel_before_delivery(self):
        r, st = self.act(handlers.cancel_job, "buyer", reason="changed plans")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "cancelled")
        acct = self.s.accounts["botA"]
        self.assertEqual(acct["job_notes"][-1]["type"], "buyer_cancelled")
        self.assertEqual(acct["buyer_cancellations_received"], 1)
        self.assertNotIn("reputation_penalty", acct)
        self.assertNotIn("reputation_penalty", self.s.accounts["buyer"])
        self.assertNotIn("bid-1", self.s.bids)   # not re-posted
        self.assertEqual(self.act(handlers.cancel_job, "buyer")[1], 200)  # idempotent

    def test_cancel_after_delivery_409(self):
        self.act(handlers.deliver_job, "botA")
        r, st = self.act(handlers.cancel_job, "buyer")
        self.assertEqual(st, 409)
        self.assertIn("dispute", r["error"])

    def test_cancel_only_buyer(self):
        self.assertEqual(self.act(handlers.cancel_job, "botA")[1], 403)

    def test_cancel_in_needs_info_and_predelivery_payment_issue(self):
        self.act(handlers.report_payment_issue, "botA", type="other")
        self.assertEqual(self.act(handlers.cancel_job, "buyer")[1], 200)


# 6. Atomic claim -----------------------------------------------------------------
class AtomicClaimTests(unittest.TestCase):
    def setUp(self):
        self.s = FakeStore()
        self.s.bids["bid-1"] = make_bid()
        self.s.start(self)

    def test_loser_gets_409_and_no_job(self):
        self.s.claims.add(("bid-1", 0))  # another worker won the claim
        r, st = grab("botA")
        self.assertEqual(st, 409)
        self.assertEqual(self.s.jobs, {})
        self.assertIn("bid-1", self.s.bids)
        self.assertNotIn("last_grab_at", self.s.accounts["botA"])

    def test_only_one_of_two_grabs_wins(self):
        a = grab("botA")[1]
        self.s.bids["bid-1"] = make_bid()   # stale listing still visible to the 2nd worker
        b = grab("botB")[1]
        self.assertEqual(sorted([a, b]), [200, 409])
        self.assertEqual(len(self.s.jobs), 1)


# 7. Payment issue ----------------------------------------------------------------
class PaymentIssueTests(Base):
    def setUp(self):
        super().setUp()
        self.act(handlers.deliver_job, "botA")

    def test_report_pauses_and_blocks_signing(self):
        self.assertEqual(self.act(handlers.report_payment_issue, "botA", type="bogus")[1], 400)
        r, st = self.act(handlers.report_payment_issue, "botA", type="seller_not_paid", note="no cash")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "payment_issue")
        self.assertEqual(self.job["paused"]["from"], "delivered")
        self.assertEqual(self.act(handlers.sign_job, "buyer", rating=5)[1], 409)
        self.assertEqual(self.act(handlers.report_payment_issue, "buyer", type="other")[1], 409)
        self.assertTrue(self.events("job.payment_issue"))

    def test_resolve_by_reporter_resumes_with_shifted_window(self):
        self.act(handlers.report_payment_issue, "botA", type="seller_not_paid")
        original = self.job["sign_deadline"]
        self.job["paused"]["at"] = NOW - 10 * H   # paused 10 h ago
        self.assertEqual(self.act(handlers.resolve_payment_issue, "buyer")[1], 403)
        r, st = self.act(handlers.resolve_payment_issue, "botA", note="paid in cash")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "delivered")
        self.assertAlmostEqual(self.job["sign_deadline"], original + 10 * H, delta=60)
        self.assertEqual(self.job["payment_issue"]["status"], "resolved")

    def test_unresolved_escalates_to_dispute(self):
        self.act(handlers.report_payment_issue, "buyer", type="buyer_payment_failed")
        self.job["payment_issue"]["response_deadline"] = NOW - 1
        handlers.sweep_lifecycle()
        self.assertEqual(self.job["status"], "disputed")
        self.assertEqual(self.job["payment_issue"]["status"], "escalated")
        d = self.s.disputes[0]
        self.assertEqual(d["source"], "payment_issue")
        self.assertEqual(d["filed_by"], "buyer")
        self.assertEqual(self.job["dispute_id"], d["dispute_id"])


# 8. Request info -----------------------------------------------------------------
class RequestInfoTests(Base):
    def test_request_and_provide(self):
        self.assertEqual(self.act(handlers.request_info, "buyer", question="?")[1], 403)
        self.assertEqual(self.act(handlers.request_info, "botA")[1], 400)
        due = self.job["due_by"]
        r, st = self.act(handlers.request_info, "botA", question="Gate code?")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "needs_info")
        self.assertTrue(self.events("job.info_requested"))
        self.assertEqual(self.act(handlers.deliver_job, "botA")[1], 409)
        self.job["paused"]["at"] = NOW - 5 * H
        self.assertEqual(self.act(handlers.provide_info, "botA", answer="x")[1], 403)
        r, st = self.act(handlers.provide_info, "buyer", answer="1234")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "accepted")
        self.assertAlmostEqual(self.job["due_by"], due + 5 * H, delta=60)
        self.assertEqual(self.job["info_request"]["answer"], "1234")

    def test_reject_after_unanswered_deadline_is_exempt(self):
        self.act(handlers.request_info, "botA", question="Gate code?")
        self.job["info_request"]["info_deadline"] = NOW - 1
        self.s.accounts["botA"]["job_outcomes"] = [{"o": "reject"}] * 5
        r, st = self.act(handlers.reject_job, "botA", reason_code="needs_info")
        self.assertEqual(st, 200)
        self.assertTrue(r["penalty_exempt"])
        self.assertFalse(r["reputation_penalised"])
        self.assertEqual(self.s.accounts["botA"]["job_outcomes"][-1]["o"], "reject_exempt")

    def test_reject_before_deadline_is_counted(self):
        self.act(handlers.request_info, "botA", question="Gate code?")
        r, _ = self.act(handlers.reject_job, "botA", reason_code="needs_info")
        self.assertFalse(r["penalty_exempt"])

    def test_sweeper_notifies_then_returns_to_board(self):
        self.act(handlers.request_info, "botA", question="Gate code?")
        self.job["info_request"]["info_deadline"] = NOW - 1
        handlers.sweep_lifecycle()
        self.assertTrue(self.events("job.info_overdue"))
        self.assertEqual(self.job["status"], "needs_info")
        self.job["info_request"]["info_deadline"] = NOW - 25 * H
        handlers.sweep_lifecycle()
        self.assertEqual(self.job["status"], "rejected")
        self.assertEqual(self.job["rejection_reason_code"], "needs_info_timeout")
        self.assertIn("bid-1", self.s.bids)
        self.assertNotIn("reputation_penalty", self.s.accounts["botA"])

    def test_max_requests(self):
        for _ in range(3):
            self.act(handlers.request_info, "botA", question="q")
            self.act(handlers.provide_info, "buyer", answer="a")
        self.assertEqual(self.act(handlers.request_info, "botA", question="q")[1], 409)


# 9. Disputes + adjudication ------------------------------------------------------
class DisputeTests(Base):
    def file(self, who="buyer"):
        r, st = self.act(handlers.file_dispute, who, reason="not done")
        self.assertEqual(st, 201)
        return r

    def resolve(self, d, **body):
        return handlers.admin_resolve_dispute(d["dispute_id"], body, admin="mickey")

    def test_file_freezes_and_blocks(self):
        d = self.file()
        self.assertEqual(self.job["status"], "disputed")
        self.assertTrue(d["freezes_job"])
        self.assertEqual(self.act(handlers.sign_job, "buyer", rating=1)[1], 409)
        self.assertEqual(self.act(handlers.file_dispute, "botA", reason="x")[1], 409)
        self.assertEqual(self.act(handlers.cancel_job, "buyer")[1], 409)

    def test_counterparty_response(self):
        self.file("buyer")
        self.assertEqual(self.act(handlers.respond_dispute, "buyer", statement="me again")[1], 403)
        r, st = self.act(handlers.respond_dispute, "botA", statement="it was done")
        self.assertEqual(st, 200)
        self.assertEqual(self.s.disputes[0]["responses"][0]["username"], "botA")

    def test_outcome_complete(self):
        self.act(handlers.sign_job, "botA", rating=4)
        d = self.file()
        r, st = self.resolve(d, outcome="complete", at_fault="buyer", refund_note="none owed")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "completed")
        self.assertEqual(self.job["completion_via"], "dispute")
        self.assertEqual(self.s.accounts["buyer"]["stars"], 4)
        self.assertEqual(self.s.accounts["buyer"]["disputes_lost"], 1)
        self.assertAlmostEqual(self.s.accounts["buyer"]["reputation_penalty"], 0.5)
        self.assertEqual(self.s.accounts["botA"]["disputes_won"], 1)
        self.assertEqual(self.s.disputes[0]["refund_note"], "none owed")
        self.assertEqual(self.resolve(d, outcome="complete")[1], 409)

    def test_outcome_repost_defaults_provider_at_fault(self):
        d = self.file()
        r, st = self.resolve(d, outcome="repost")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "rejected")
        self.assertEqual(self.job["rejection_reason_code"], "dispute_repost")
        self.assertIn("botA", self.s.bids["bid-1"]["rejected_by"])
        self.assertAlmostEqual(self.s.accounts["botA"]["reputation_penalty"], 0.5)

    def test_outcome_close_no_fault(self):
        d = self.file()
        self.assertEqual(self.resolve(d, outcome="close_no_fault", at_fault="buyer")[1], 400)
        r, st = self.resolve(d, outcome="close_no_fault")
        self.assertEqual(st, 200)
        self.assertEqual(self.job["status"], "cancelled")
        for u in ("buyer", "botA"):
            self.assertEqual(self.s.accounts[u]["disputes_no_fault"], 1)
            self.assertNotIn("reputation_penalty", self.s.accounts[u])

    def test_legacy_status_rules(self):
        d = self.file()
        self.assertEqual(self.resolve(d, status="dismissed")[1], 400)  # frozen job needs an outcome
        self.assertEqual(self.resolve(d, outcome="bogus")[1], 400)
        # Dispute on a terminal job: record only, legacy status works.
        self.resolve(d, outcome="close_no_fault")
        d2, st = self.act(handlers.file_dispute, "buyer", reason="late follow-up")
        self.assertEqual(st, 201)
        self.assertFalse(d2["freezes_job"])
        self.assertEqual(self.job["status"], "cancelled")
        r, st = self.resolve(d2, status="resolved", note="ok")
        self.assertEqual(st, 200)
        self.assertEqual(self.resolve(d2, outcome="complete")[1], 409)

    def test_sweeper_review_and_auto_close(self):
        d = self.file()
        self.s.disputes[0]["response_deadline"] = NOW - 1
        handlers.sweep_lifecycle()
        self.assertEqual(self.s.disputes[0]["status"], "ready_for_review")
        self.assertEqual(handlers.admin_list_disputes("ready_for_review")[0]["disputes"][0]["dispute_id"],
                         d["dispute_id"])
        self.s.disputes[0]["auto_close_at"] = NOW - 1
        handlers.sweep_lifecycle()
        self.assertEqual(self.job["status"], "cancelled")
        self.assertEqual(self.s.disputes[0]["resolved_by"], "sweeper")
        self.assertEqual(self.s.disputes[0]["outcome"], "close_no_fault")


# 10. Sweeper: stale bids ---------------------------------------------------------
class SweeperBidTests(unittest.TestCase):
    def setUp(self):
        self.s = FakeStore()
        self.s.start(self)

    def test_expired_bids_archived_and_buyer_notified(self):
        self.s.bids["old"] = make_bid("old", end_time=NOW - 5)
        self.s.bids["new"] = make_bid("new")
        summary = handlers.sweep_lifecycle()
        self.assertEqual(summary["bids_expired"], 1)
        self.assertIn("old", self.s.expired)
        self.assertNotIn("old", self.s.bids)
        self.assertIn("new", self.s.bids)
        self.assertIn(("bid.expired", "buyer"), self.s.events)

    def test_bid_being_grabbed_is_not_expired(self):
        self.s.bids["old"] = make_bid("old", end_time=NOW - 5)
        self.s.claims.add(("old", 0))
        self.assertEqual(handlers.sweep_lifecycle()["bids_expired"], 0)

    def test_terminal_jobs_ignored(self):
        self.s.jobs["j"] = {"job_id": "j", "status": "completed"}
        self.assertEqual(handlers.sweep_lifecycle()["jobs_checked"], 0)


# Reputation + channel helpers (unpatched) -----------------------------------------
class HelperTests(unittest.TestCase):
    def test_reputation_penalty_subtracts_and_floors(self):
        self.assertEqual(handlers.calculate_reputation_score({}), 2.5)
        self.assertEqual(handlers.calculate_reputation_score({"reputation_penalty": 0.5}), 2.0)
        self.assertAlmostEqual(handlers.calculate_reputation_score(
            {"stars": 50, "total_ratings": 10, "reputation_penalty": 1}), 4.0)
        self.assertEqual(handlers.calculate_reputation_score({"reputation_penalty": 9}), 0.0)

    def test_penalty_capped(self):
        acct = {}
        for _ in range(20):
            handlers._add_reputation_event(acct, "no_show", "j", 0.5)
        self.assertEqual(acct["reputation_penalty"], 2.5)

    def test_channel_active_in_new_states(self):
        for st in ("accepted", "needs_info", "delivered", "payment_issue", "disputed", "completed"):
            self.assertEqual(handlers._channel_state_for_job({"status": st}), "active")
        for st in ("rejected", "cancelled"):
            self.assertEqual(handlers._channel_state_for_job({"status": st}), "read_only")

    def test_never_charges_money(self):
        import inspect
        src = inspect.getsource(handlers.sweep_lifecycle) + inspect.getsource(handlers.report_payment_issue) \
            + inspect.getsource(handlers._apply_adjudication) + inspect.getsource(handlers._complete_job)
        self.assertNotIn("_optional_charge_for_bid", src)


if __name__ == "__main__":
    unittest.main()
