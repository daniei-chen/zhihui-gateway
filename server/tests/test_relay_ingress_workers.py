"""Check nginx worker generations with synthetic host.workers() snapshots."""
import unittest

from deploy.relay_ingress_proof import ProofError, eligible_workers


def worker(pid, starttime=300, *, retiring=False):
    return {'pid': pid, 'starttime': starttime, 'shutting_down': retiring}


def snapshot(*rows, master_pid=40, master_start=100):
    return {'pid': master_pid, 'starttime': master_start}, list(rows)


def capture(*rows):
    master, workers = snapshot(*rows)
    return {'nginx_master': master, 'old_workers': workers}


class RelayIngressWorkersTest(unittest.TestCase):
    def setUp(self):
        self.old = worker(41, 200)
        self.capture = capture(self.old)
        self.live = snapshot(worker(51))

    def test_initial_probe_ignores_order_and_departing_retiree(self):
        before = snapshot(worker(49, 250, retiring=True), worker(51), worker(52))
        after = snapshot(worker(52), worker(51))
        result = eligible_workers(None, before, after)
        self.assertIsInstance(result, set)
        self.assertEqual(result, {51, 52})

    def test_reload_excludes_retiring_workers_and_allows_them_to_exit(self):
        unrelated = worker(42, 150, retiring=True)
        journal = capture(self.old, unrelated)
        before = snapshot(worker(41, 200, retiring=True), unrelated, worker(51))
        after = snapshot(worker(51), worker(41, 200, retiring=True))
        self.assertEqual(eligible_workers(journal, before, after), {51})
        self.assertEqual(eligible_workers(journal, self.live, self.live), {51})

    def test_requires_at_least_one_active_worker(self):
        for journal in (None, self.capture):
            for sample in (snapshot(), snapshot(worker(41, 200, retiring=True))):
                with self.subTest(journal=journal, sample=sample), self.assertRaises(ProofError):
                    eligible_workers(journal, sample, sample)

    def test_active_old_generation_invalidates_even_a_mixed_pool(self):
        retired = worker(42, 150, retiring=True)
        journal = capture(self.old, retired)
        for sample in (snapshot(self.old), snapshot(self.old, worker(51)),
                       snapshot(worker(42, 150), worker(51))):
            with self.subTest(sample=sample), self.assertRaises(ProofError):
                eligible_workers(journal, sample, sample)

    def test_active_pool_must_be_stable_across_both_samples(self):
        pair = snapshot(worker(51), worker(52))
        for changed in (self.live, snapshot(worker(51), worker(53)),
                        snapshot(worker(51), worker(52, retiring=True)),
                        snapshot(worker(51), worker(52, 301))):
            for journal in (None, self.capture):
                for before, after in ((pair, changed), (changed, pair)):
                    with self.subTest(journal=journal, before=before, after=after), self.assertRaises(ProofError):
                            eligible_workers(journal, before, after)

    def test_captured_pid_reused_by_another_process_is_ambiguous(self):
        reused = snapshot(worker(41, 400), worker(51))
        with self.assertRaises(ProofError):
            eligible_workers(self.capture, reused, reused)

    def test_master_must_match_between_samples_and_with_capture(self):
        for changed in (snapshot(worker(51), master_pid=45), snapshot(worker(51), master_start=101)):
            with self.subTest(changed=changed, stage='initial'), self.assertRaises(ProofError):
                eligible_workers(None, self.live, changed)
            with self.subTest(changed=changed, stage='reload'), self.assertRaises(ProofError):
                eligible_workers(self.capture, changed, changed)

    def test_duplicate_pid_rejected_before_filtering_retirees(self):
        for duplicate in (worker(51), worker(51, 301), worker(51, retiring=True)):
            bad = snapshot(worker(51), duplicate)
            with self.subTest(duplicate=duplicate, stage='before'), self.assertRaises(ProofError):
                eligible_workers(None, bad, self.live)
            with self.subTest(duplicate=duplicate, stage='after'), self.assertRaises(ProofError):
                eligible_workers(None, self.live, bad)
        with self.assertRaises(ProofError):
            eligible_workers(capture(self.old, self.old.copy()), self.live, self.live)

    def test_invalid_identities_and_shutdown_flag_are_rejected(self):
        invalid = [worker(pid) for pid in (0, -1, True, '52', 52.0, None)]
        invalid.extend([worker(52, -1), worker(52, '300'), worker(52, retiring=0)])
        for row in invalid:
            sample = snapshot(worker(51), row)
            with self.subTest(row=row, stage='initial'), self.assertRaises(ProofError):
                eligible_workers(None, sample, sample)
            with self.subTest(row=row, stage='capture'), self.assertRaises(ProofError):
                eligible_workers(capture(self.old, row), self.live, self.live)


if __name__ == '__main__':
    unittest.main()
