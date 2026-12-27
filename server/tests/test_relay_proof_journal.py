"""Exercise ingress verification with a temporary nginx journal and no network."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy import relay_ingress_proof as proof

ROUTES = (
    ('GET', '/v1/models'),
    ('POST', '/v1/chat/completions'),
    ('POST', '/v2/chat/completions'),
    ('POST', '/v1/responses'),
    ('POST', '/responses'),
    ('POST', '/v1/messages'),
    ('POST', '/v1/messages/count_tokens'),
)
PROBES = [(method, prefix + uri) for method, uri in ROUTES for prefix in ('', '/wb')]


def snapshot(starttime=2):
    return {'pid': 21, 'starttime': 1}, [
        {'pid': 22, 'starttime': starttime, 'shutting_down': False},
    ]


def receipt(method, uri, token, port=7867):
    record = {
        'probe': token, 'pid': '22', 'host': 'zhihui.kaogong.art',
        'method': method, 'uri': uri.removeprefix('/wb'), 'status': '401',
        'upstream': f'127.0.0.1:{port}', 'upstream_status': '401',
    }
    return json.dumps(record, separators=(',', ':')).encode('utf-8') + b'\n'


class RelayProofJournalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'proof.log'
        self.path.touch()
        self.path.chmod(0o640)
        self.host = mock.Mock(spec=['workers'])
        self.host.workers.side_effect = [snapshot(), snapshot()]
        self.calls = []

    def append(self, chunk):
        with self.path.open('ab') as log:
            log.write(chunk)

    def verify(self, make_line=receipt, *, on_wait=None):
        def probe(method, uri, token):
            self.assertEqual(self.host.workers.call_count, 1)
            self.assertNotIn((method, uri), [(m, u) for m, u, _ in self.calls])
            self.calls.append((method, uri, token))
            # verify_ingress wraps OSError in ProofError. A failed fixture
            # write must not satisfy a test expecting the verifier to reject.
            try:
                self.append(make_line(method, uri, token))
            except OSError as exc:
                self.fail(f'could not write simulated receipt: {exc}')
            return 401

        with mock.patch.object(proof, 'probe', probe), mock.patch.object(proof, 'time') as clock:
            if on_wait is None:
                # Expire the polling deadline immediately when a receipt is missing.
                clock.monotonic.side_effect = [0, 2]
            else:
                clock.monotonic.return_value = 0
                clock.sleep.side_effect = on_wait
            proof.verify_ingress(self.host, None, 7867, log_path=self.path)

    def verify_delayed(self, *steps):
        # Hold the final receipt until polling. Each sleep advances the writer
        # by one step. An unexpected retry must never look like a timeout.
        def delay_last(method, uri, token):
            return b'' if len(self.calls) == len(PROBES) else receipt(method, uri, token)

        pending = list(steps)

        def on_wait(_):
            self.assertTrue(pending, 'unexpected additional poll')
            pending[0](receipt(*self.calls[-1]))
            pending.pop(0)

        try:
            self.verify(delay_last, on_wait=on_wait)
        finally:
            self.assertFalse(pending, 'verification ended before the scheduled journal change')
            self.assertCountEqual([(m, u) for m, u, _ in self.calls], PROBES)

    def swap_first_two(self):
        # Both rows remain valid and the file size and inode stay unchanged.
        with self.path.open('r+b') as log:
            first, second = log.readline(), log.readline()
            self.assertTrue(second)
            log.seek(0)
            log.write(second + first)

    def test_all_root_and_rewritten_alias_receipts_pass(self):
        self.path.write_bytes(receipt('GET', '/v1/models', 'f' * 32, 7866))
        self.verify()
        self.assertCountEqual([(method, uri) for method, uri, _ in self.calls], PROBES)
        tokens = {token for _, _, token in self.calls}
        self.assertEqual(len(tokens), 14)
        for token in tokens:
            self.assertRegex(token, r'^[0-9a-f]{32}$')
        self.assertEqual(self.host.workers.call_count, 2)

    def test_receipts_can_arrive_out_of_order_in_batches_during_probes(self):
        def in_pairs(method, uri, token):
            if len(self.calls) % 2:
                return b''
            return receipt(method, uri, token) + receipt(*self.calls[-2])

        self.verify(in_pairs)
        self.assertCountEqual([(m, u) for m, u, _ in self.calls], PROBES)

    def test_delayed_receipt_appended_in_chunks_passes_without_reprobing(self):
        self.verify_delayed(lambda last: self.append(last[:-1]), lambda last: self.append(last[-1:]))
        self.assertEqual(self.host.workers.call_count, 2)

    def test_completing_partial_receipt_cannot_change_its_observed_port(self):
        def write_partial(last):
            self.append(last[:-1].replace(b':7867', b':7866'))

        def overwrite_and_finish(last):
            with self.path.open('r+b') as log:
                log.seek(-len(last[:-1]), os.SEEK_END)
                log.write(last)

        with self.assertRaises(proof.ProofError):
            self.verify_delayed(write_partial, overwrite_and_finish)

    def test_equal_length_rewrite_while_waiting_for_last_receipt_fails(self):
        with self.assertRaises(proof.ProofError):
            self.verify_delayed(lambda _: self.swap_first_two())

    def test_refill_with_all_receipts_while_waiting_fails(self):
        def refill(last):
            rows = self.path.read_bytes().splitlines(keepends=True)
            self.path.write_bytes(b''.join(reversed(rows)) + last)

        with self.assertRaises(proof.ProofError):
            self.verify_delayed(refill)

    def test_shrinking_observed_prefix_while_waiting_fails_immediately(self):
        def truncate(_):
            with self.path.open('r+b') as log:
                log.truncate(len(log.readline()))

        with self.assertRaises(proof.ProofError):
            self.verify_delayed(truncate)

    def test_later_probe_cannot_rewrite_previous_receipts(self):
        def rewrite_during_probe(method, uri, token):
            if len(self.calls) == 4:
                self.swap_first_two()
            return receipt(method, uri, token)

        with self.assertRaises(proof.ProofError):
            self.verify(rewrite_during_probe)
        self.assertGreaterEqual(len(self.calls), 4)

    def test_old_receipt_cannot_fill_a_gap_even_with_the_same_probe_id(self):
        # Keep one old receipt and replay its probe ID without writing a fresh line.
        self.verify()
        old = self.calls[0]
        self.path.write_bytes(receipt(*old))
        self.host.reset_mock()
        self.host.workers.side_effect = [snapshot(), snapshot()]
        tokens = [token for _, _, token in self.calls]
        self.calls.clear()

        def omit_old(method, uri, token):
            return b'' if token == old[2] else receipt(method, uri, token)

        replay = mock.patch.object(proof.secrets, 'token_hex', side_effect=tokens)
        with replay, self.assertRaises(proof.ProofError):
            self.verify(omit_old)
        self.assertIn(old, self.calls)
        self.assertEqual(len(self.path.read_bytes().splitlines()), 14)

    def test_one_alias_hitting_the_wrong_port_fails_despite_401(self):
        def wrong_port(method, uri, token):
            return receipt(method, uri, token, 7866 if uri == '/wb/responses' else 7867)

        with self.assertRaises(proof.ProofError):
            self.verify(wrong_port)

    def test_missing_alias_receipt_is_not_covered_by_root(self):
        def missing(method, uri, token):
            return b'' if uri == '/wb/v1/models' else receipt(method, uri, token)

        with self.assertRaises(proof.ProofError):
            self.verify(missing)

    def test_rotation_fails_when_workers_keep_writing_the_old_file(self):
        # Windows can prevent renaming an open file. Model the path switching
        # to another real file while the original descriptor receives all rows.
        rotated = self.path.with_suffix('.new')
        rotated.touch()
        rotated.chmod(0o640)
        original_lstat = Path.lstat

        def current_log(path):
            if path == self.path and self.calls:
                return original_lstat(rotated)
            return original_lstat(path)

        with mock.patch.object(Path, 'lstat', current_log), self.assertRaises(proof.ProofError):
            self.verify()

    def test_truncated_journal_fails_even_with_all_fresh_receipts(self):
        self.path.write_bytes(receipt('GET', '/v1/models', 'f' * 32) * 32)

        def truncate_once(method, uri, token):
            if len(self.calls) == 1:
                self.path.write_bytes(b'')
            return receipt(method, uri, token)

        with self.assertRaises(proof.ProofError):
            self.verify(truncate_once)

    def test_rewritten_boundary_fails_after_log_regrows_past_original_size(self):
        self.path.write_bytes(receipt('GET', '/v1/models', 'f' * 32, 7867))

        def rewrite_once(method, uri, token):
            if len(self.calls) == 1:
                # Replace the prefix with a different record of exactly the same length.
                self.path.write_bytes(receipt('GET', '/v1/models', 'f' * 32, 7866))
            return receipt(method, uri, token)

        with self.assertRaises(proof.ProofError):
            self.verify(rewrite_once)

    def test_worker_pid_reused_during_probes_fails(self):
        self.host.workers.side_effect = [snapshot(), snapshot(starttime=3)]
        with self.assertRaises(proof.ProofError):
            self.verify()
        self.assertEqual(self.host.workers.call_count, 2)

    def test_equal_length_rewrite_during_worker_sampling_rejects_cached_receipts(self):
        def sample():
            if self.calls:
                raw = self.path.read_bytes()
                self.assertIn(b':7867', raw)
                self.path.write_bytes(raw.replace(b':7867', b':7866'))
            return snapshot()

        self.host.workers.side_effect = sample
        with self.assertRaises(proof.ProofError):
            self.verify()

    def test_truncation_and_refill_of_just_the_previous_nonce_is_detected(self):
        self.path.write_bytes(receipt('GET', '/v1/models', 'f' * 32))

        def change_boundary(method, uri, token):
            if len(self.calls) == 1:
                self.path.write_bytes(receipt('GET', '/v1/models', 'e' * 32))
            return receipt(method, uri, token)

        with self.assertRaises(proof.ProofError):
            self.verify(change_boundary)
