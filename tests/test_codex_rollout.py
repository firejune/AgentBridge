import json
import os
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

import bridge  # Sets up the scripts import path, as in the archive tests.
import codex_rollout as rollout


SID = '00000000-0000-4000-8000-000000000001'
OTHER = '00000000-0000-4000-8000-000000000002'
FIXTURE = Path(__file__).parent / 'fixtures' / 'session-usage'


class ArchiveProofTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        env = patch.dict(os.environ, {'CODEX_HOME': str(home), 'CODEX_SQLITE_HOME': str(home)})
        env.start()
        self.addCleanup(env.stop)
        self.archive = home / 'archived_sessions'
        self.archive.mkdir()
        self.plain = self.canonical()
        self.compressed = self.plain.with_suffix('.jsonl.zst')
        self.known = (FIXTURE / 'codex.jsonl').read_bytes()
        self.wrong = (FIXTURE / 'wrong-id.jsonl').read_bytes()

    def canonical(self, sid=SID):
        return self.archive / f'rollout-2026-01-01T00-00-00-{sid}.jsonl'

    def assert_failure(self, reason, fmt=None, path=None):
        expected = {'verified': False, 'reason': reason}
        if fmt is not None:
            expected['rollout_format'] = fmt
        self.assertEqual(rollout.archive_proof(path or self.plain, SID), expected)

    def test_plain_content_proof_takes_priority_over_compressed_sibling(self):
        # Plain JSONL continues to bind by session_meta, not by its file name.
        other_plain = self.canonical(OTHER)
        other_plain.write_bytes(self.known)
        self.assertEqual(rollout.archive_proof(other_plain, SID),
                         {'verified': True, 'rollout_format': 'jsonl', 'identity': 'session_meta'})
        with rollout.open_archived_rollout(other_plain, SID) as (source, path):
            self.assertEqual((source.read(), path), (self.known, other_plain))
        self.compressed.write_bytes(rollout.ZSTD_MAGIC)
        self.plain.write_bytes(self.wrong)
        with patch.object(rollout, 'zstd', None):
            self.assert_failure('rollout_identity_differs', 'jsonl')
            self.assertFalse(rollout.verify_archived(self.plain, SID))
            self.plain.write_bytes(b'')
            self.assert_failure('rollout_record_invalid', 'jsonl')

    def test_neither_file_wrong_location_and_unrelated_neighbor(self):
        self.canonical(OTHER).with_suffix('.jsonl.zst').write_bytes(rollout.ZSTD_MAGIC)
        self.assert_failure('rollout_missing')
        self.assert_failure('rollout_location_differs', path=self.archive.parent / self.plain.name)
        self.compressed.write_bytes(rollout.ZSTD_MAGIC)
        self.assert_failure('rollout_location_differs', path=self.compressed)

    def test_decoder_unavailable_allows_only_exact_filename_and_magic(self):
        with patch.object(rollout, 'zstd', None):
            self.compressed.write_bytes(rollout.ZSTD_MAGIC)
            self.assertEqual(rollout.archive_proof(self.plain, SID),
                             {'verified': True, 'rollout_format': 'zstd', 'identity': 'filename'})
            with self.assertRaisesRegex(ValueError, '^rollout_zstd_decoder_unavailable$'):
                with rollout.open_archived_rollout(self.plain, SID):
                    self.fail('Filename proof cannot authorize reading')
            for path in (self.canonical(OTHER),
                         self.plain.with_name(f'not-rollout-date-{SID}.jsonl'),
                         self.plain.with_name(f'rollout-date-x{SID}.jsonl'),
                         self.plain.with_name(f'rollout-date-{SID}-extra.jsonl')):
                with self.subTest(path=path.name):
                    path.with_suffix('.jsonl.zst').write_bytes(rollout.ZSTD_MAGIC)
                    self.assert_failure('rollout_identity_differs', 'zstd', path)
            self.compressed.write_bytes(b'not zstd')
            self.assert_failure('rollout_zstd_bad_magic', 'zstd')

    def test_protected_entries_and_existing_invalid_plain_never_fall_back(self):
        target = self.archive / 'target'
        target.write_bytes(rollout.ZSTD_MAGIC)
        with patch.object(rollout, 'zstd', None):
            self.compressed.symlink_to(target)
            self.assert_failure('rollout_unprotected', 'zstd')
            self.compressed.unlink()
            self.compressed.mkdir()
            self.assert_failure('rollout_unprotected', 'zstd')
            self.compressed.rmdir()
            os.mkfifo(self.compressed)
            self.assert_failure('rollout_unprotected', 'zstd')
            self.compressed.unlink()
            self.compressed.write_bytes(rollout.ZSTD_MAGIC)
            self.compressed.chmod(0o620)
            self.assert_failure('rollout_unprotected', 'zstd')
            self.compressed.chmod(0o600)
            with patch.object(rollout.os, 'getuid', return_value=self.compressed.stat().st_uid + 1):
                self.assert_failure('rollout_unprotected', 'zstd')
            self.plain.symlink_to(self.archive / 'missing')
            self.assert_failure('rollout_unprotected', 'jsonl')
            self.plain.unlink()
            self.plain.write_bytes(self.known)
            self.plain.chmod(0o622)
            self.assert_failure('rollout_unprotected', 'jsonl')

    def test_symlinked_archive_directory_is_not_a_fallback_location(self):
        real = self.archive.rename(self.archive.with_name('other'))
        self.archive.symlink_to(real, target_is_directory=True)
        self.compressed.write_bytes(rollout.ZSTD_MAGIC)
        with patch.object(rollout, 'zstd', None):
            self.assert_failure('rollout_location_differs')

    @unittest.skipUnless(rollout.zstd is not None, 'stdlib compression.zstd requires Python 3.14+')
    def test_native_zstd_first_record_and_stream(self):
        zstd = rollout.zstd
        self.compressed.write_bytes(zstd.compress(self.known))
        self.assertEqual(rollout.archive_proof(self.plain, SID),
                         {'verified': True, 'rollout_format': 'zstd', 'identity': 'session_meta'})
        with rollout.open_archived_rollout(self.plain, SID) as (source, path):
            self.assertEqual((source.read(), path), (self.known, self.compressed))
        # The proof uses the already-open descriptor; replacing the path
        # cannot swap in a different stream and is caught by the stamp.
        decode = rollout.zstd_first_record

        def replace(source):
            self.compressed.rename(self.archive / 'previous.zst')
            self.compressed.write_bytes(zstd.compress(self.wrong))
            line = decode(source)
            self.assertEqual(json.loads(line)['payload']['id'], SID)
            return line

        with patch.object(rollout, 'zstd_first_record', side_effect=replace):
            self.assert_failure('rollout_changed', 'zstd')

    @unittest.skipUnless(rollout.zstd is not None, 'stdlib compression.zstd requires Python 3.14+')
    def test_native_wrong_id_corruption_and_first_record_bound_refuse(self):
        zstd = rollout.zstd
        self.compressed.write_bytes(zstd.compress(self.wrong))
        self.assert_failure('rollout_identity_differs', 'zstd')
        valid = zstd.compress(self.known, options={zstd.CompressionParameter.checksum_flag: 1})
        # A read exactly filling the input chunk is not evidence of more bytes.
        exact_chunk = zstd.compress(self.known + random.Random(308).randbytes(rollout.ZSTD_READ_CHUNK + 64))
        truncated_chunk = exact_chunk[:len(rollout.ZSTD_MAGIC) + rollout.ZSTD_READ_CHUNK]
        self.assertLess(len(truncated_chunk), len(exact_chunk))
        for invalid in (rollout.ZSTD_MAGIC + b'bad data',
                        valid[:-1], valid[:-1] + bytes([valid[-1] ^ 1]), truncated_chunk):
            with self.subTest(size=len(invalid)):
                self.compressed.write_bytes(invalid)
                self.assert_failure('rollout_zstd_invalid', 'zstd')
        self.compressed.write_bytes(zstd.compress(b'x' * rollout.ZSTD_PREFIX_LIMIT + b'\n'))
        self.assert_failure('rollout_record_too_large', 'zstd')

    @unittest.skipUnless(rollout.zstd is not None, 'stdlib compression.zstd requires Python 3.14+')
    def test_native_proof_does_not_decode_the_entire_transcript(self):
        zstd = rollout.zstd
        data = self.known.splitlines(keepends=True)[0] + b'x' * (4 * rollout.ZSTD_PREFIX_LIMIT)
        self.compressed.write_bytes(zstd.compress(data))
        self.assertEqual(rollout.archive_proof(self.plain, SID),
                         {'verified': True, 'rollout_format': 'zstd', 'identity': 'session_meta'})
