"""Consistent, private, compressed SQLite backup; never restore into the source."""
from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
import errno
import gzip
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import zlib


class _SparseSnapshot:
    """Release zero blocks only between SQLite backup steps."""
    def __init__(self, path):
        self.fd = None
        self.offset = 0
        self.punch = None
        if sys.platform != 'linux' or os.statvfs(path).f_frsize != 4096:
            return
        try:
            self.punch = ctypes.CDLL(None, use_errno=True).fallocate
            self.punch.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_longlong, ctypes.c_longlong)
        except (AttributeError, OSError):
            return
        self.fd = os.open(path, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))

    def scan(self):
        if self.fd is None:
            return
        end = os.fstat(self.fd).st_size
        zero = bytes(4096)
        while self.offset + 4096 <= end:
            data = os.pread(self.fd, min(1024 * 1024, end - self.offset), self.offset)
            if len(data) < 4096:
                raise OSError('snapshot_sparse_short_read')
            blocks = len(data) // 4096
            start = None
            for index in range(blocks + 1):
                empty = index < blocks and data[index * 4096:(index + 1) * 4096] == zero
                if empty and start is None:
                    start = index
                if not empty and start is not None:
                    if self.punch(self.fd, 3, self.offset + start * 4096, (index - start) * 4096):
                        error = ctypes.get_errno()
                        if error in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                            self.close()
                            return
                        raise OSError(error, 'snapshot_sparse_punch_failed')
                    start = None
            self.offset += blocks * 4096

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _hash_stream(stream, deadline):
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(1024 * 1024):
        if time.monotonic() > deadline:
            raise TimeoutError("snapshot_deadline")
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


class _HashingReader:
    """Digest the actual published gzip bytes as the restore check reads them."""

    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.size = 0

    def read(self, size=-1):
        data = self.stream.read(size)
        self.digest.update(data)
        self.size += len(data)
        return data


def _unlink_owned(path, identity):
    try:
        stat = path.lstat()
        if (stat.st_dev, stat.st_ino) == identity:
            path.unlink()
    except FileNotFoundError:
        pass


def _compress_in_place(path, raw_bytes, progress):
    """Compress a disposable snapshot without overwriting unread input."""
    raw_digest = hashlib.sha256()
    compressed_digest = hashlib.sha256()
    consumed = written = 0
    compressor = zlib.compressobj(level=3, wbits=31)
    with path.open('r+b', buffering=0) as stream:
        def write(data):
            nonlocal written
            if consumed < raw_bytes and written + len(data) > consumed:
                raise OSError('snapshot_compression_overtook_input')
            compressed_digest.update(data)
            while data:
                count = os.pwrite(stream.fileno(), data, written)
                if count <= 0:
                    raise OSError('snapshot_compression_short_write')
                written += count
                data = data[count:]

        while consumed < raw_bytes:
            progress(None, None, None)
            chunk = os.pread(stream.fileno(), min(1024 * 1024, raw_bytes - consumed), consumed)
            if not chunk:
                raise OSError('snapshot_compression_short_read')
            raw_digest.update(chunk)
            consumed += len(chunk)
            write(compressor.compress(chunk))
        write(compressor.flush())
        progress(None, None, None)
        os.ftruncate(stream.fileno(), written)
        os.fsync(stream.fileno())
    return raw_digest.hexdigest(), compressed_digest.hexdigest(), written


def _device(path):
    return path.stat().st_dev


def backup_database(source, destination, *, timeout=180, reserve_bytes=4 * 1024**3,
                    capture_references=False, retention_cursor=None, capture_review_event_proof=False,
                    scratch_dir=None):
    source, destination = Path(source), Path(destination)
    if not source.is_file() or source.is_symlink() or destination.suffix != ".gz":
        raise ValueError("invalid_snapshot_paths")
    if source.resolve() == destination.resolve() or destination.exists():
        raise ValueError("snapshot_destination_exists_or_is_source")
    if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
            or type(reserve_bytes) is not int or reserve_bytes < 0):
        raise ValueError("invalid_snapshot_limits")
    if type(capture_review_event_proof) is not bool or (capture_review_event_proof and not capture_references):
        raise ValueError("invalid_event_proof_option")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if destination.parent.is_symlink():
        raise ValueError("snapshot_directory_symlink")
    # Random-read stages (integrity, reference scan) run in scratch_dir; keep it on a local disk.
    work_dir = destination.parent
    if scratch_dir is not None:
        work_dir = Path(scratch_dir)
        work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if work_dir.is_symlink() or not work_dir.is_dir():
            raise ValueError("snapshot_directory_symlink")
    separate_work = _device(work_dir) != _device(destination.parent)
    receipt = destination.with_name(destination.name + ".manifest.json")
    if receipt.exists():
        raise ValueError("snapshot_receipt_exists")
    source_bytes = source.stat().st_size
    source_stat = source.stat()
    source_identity = hashlib.sha256(
        f'{source.resolve()}:{source_stat.st_dev}:{source_stat.st_ino}'.encode()).hexdigest()
    # Compression reuses only the disposable snapshot and never touches the source.
    wal = Path(str(source) + "-wal")
    wal_bytes = wal.stat().st_size if wal.is_file() else 0
    if shutil.disk_usage(work_dir).free < source_bytes + wal_bytes + reserve_bytes:
        raise OSError("insufficient_snapshot_space")
    if separate_work and shutil.disk_usage(destination.parent).free < source_bytes + reserve_bytes:
        raise OSError("insufficient_snapshot_space")
    lock = destination.with_name(destination.name + ".lock")
    lock_fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    lock_stat = os.fstat(lock_fd)
    os.close(lock_fd)
    temporary = []
    published = []
    deadline = time.monotonic() + timeout
    started = time.time()
    try:
        def temp(suffix, where=destination.parent):
            fd, name = tempfile.mkstemp(prefix=".sqlite-snapshot-", suffix=suffix, dir=where)
            os.close(fd)
            path = Path(name)
            temporary.append(path)
            return path

        raw = temp(".sqlite", work_dir)
        def progress(_status, _remaining, _total):
            if time.monotonic() > deadline:
                raise TimeoutError("snapshot_deadline")
            if shutil.disk_usage(work_dir).free < reserve_bytes:
                raise OSError("snapshot_space_reserve_lost")

        logging.getLogger(__name__).info('snapshot_stage=copy')
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as src:
            src.execute("PRAGMA query_only=ON")
            # Pin one read snapshot: otherwise every live write restarts the step-wise copy from page 0.
            src.execute("BEGIN")
            src.execute("SELECT count(*) FROM sqlite_master").fetchall()
            with closing(sqlite3.connect(raw)) as dst:
                with closing(_SparseSnapshot(raw)) as sparse:
                    def copy_progress(status, remaining, total):
                        progress(status, remaining, total)
                        sparse.scan()
                        progress(status, remaining, total)
                    src.backup(dst, pages=256, progress=copy_progress, sleep=0.05)
                progress(None, None, None)
                logging.getLogger(__name__).info('snapshot_stage=integrity')
                dst.execute("PRAGMA journal_mode=DELETE")
                dst.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                # quick_check is one VDBE step, so the progress handler alone cannot stop it.
                watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), dst.interrupt)
                watchdog.start()
                try:
                    ok = dst.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                except sqlite3.OperationalError:
                    if time.monotonic() > deadline:
                        raise TimeoutError("snapshot_deadline")
                    raise
                finally:
                    watchdog.cancel()
                if not ok:
                    raise ValueError("snapshot_integrity_failed")
                progress(None, None, None)
                dst.commit()
        raw_bytes = raw.stat().st_size
        reference_scan = None
        event_proof_index = None
        event_proof_status = None
        if capture_references:
            # Pin the input before the optional reference readers run.
            with raw.open("rb") as stream:
                reference_hash, raw_bytes = _hash_stream(stream, deadline)
            logging.getLogger(__name__).info('snapshot_stage=reference_scan')
            if __package__:
                from .btc_offsite_archive import referenced_commits
                from .btc_review_retention import read_cursor, snapshot_index
            else:
                sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
                from utils.btc_offsite_archive import referenced_commits
                from utils.btc_review_retention import read_cursor, snapshot_index
            commits, coverage = referenced_commits(raw, deadline=deadline)
            after_slot = read_cursor(retention_cursor, source_identity) if retention_cursor is not None else -1
            with closing(sqlite3.connect(raw.resolve().as_uri() + '?mode=ro', uri=True)) as index_conn:
                retention_index = snapshot_index(index_conn, int(started), after_slot=after_slot,
                                                 guard=lambda: progress(None, None, None))
                if capture_review_event_proof:
                    # Optional indexing must leave time for compression and verification.
                    proof_deadline = min(time.monotonic() + 20, deadline - 120)
                    def proof_guard():
                        if time.monotonic() >= proof_deadline:
                            raise TimeoutError('event_proof_deadline')
                    try:
                        from utils.btc_review_event_proof import snapshot_event_index
                        proof_guard()
                        index_conn.set_progress_handler(lambda: int(time.monotonic() >= proof_deadline), 10000)
                        index_conn.execute('PRAGMA query_only=ON')
                        index_conn.execute('BEGIN')
                        event_proof_index = snapshot_event_index(index_conn, int(started), after_slot=after_slot,
                                                                 guard=proof_guard, candidate_index=retention_index)
                        event_proof_status = 'CAPTURED'
                    except Exception as exc:
                        # This optional index must not prevent the verified database backup.
                        logging.getLogger(__name__).warning('snapshot_stage=event_proof_unavailable type=%s',
                                                           type(exc).__name__)
                        event_proof_status = 'UNAVAILABLE'
                    finally:
                        try:
                            index_conn.rollback()
                        except sqlite3.Error:
                            event_proof_index = None
                            event_proof_status = 'UNAVAILABLE'
            progress(None, None, None)
            reference_scan = {'commits': commits, 'coverage': coverage}
        logging.getLogger(__name__).info('snapshot_stage=compress')
        logging.getLogger(__name__).info('snapshot_stage=hash during=compression')
        raw_hash, compressed_hash, compressed_bytes = _compress_in_place(raw, raw_bytes, progress)
        if capture_references and raw_hash != reference_hash:
            raise ValueError("snapshot_roundtrip_failed")
        compressed = raw
        if separate_work:
            logging.getLogger(__name__).info('snapshot_stage=transfer')
            compressed = temp(".gz")
            with raw.open("rb") as stream, compressed.open("wb") as out:
                while chunk := stream.read(1024 * 1024):
                    if time.monotonic() > deadline:
                        raise TimeoutError("snapshot_deadline")
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            raw.unlink()
        logging.getLogger(__name__).info('snapshot_stage=verify')
        with compressed.open("rb") as stream:
            reader = _HashingReader(stream)
            with gzip.GzipFile(fileobj=reader, mode="rb") as restored:
                restored_hash, restored_bytes = _hash_stream(restored, deadline)
        if ((raw_hash, raw_bytes) != (restored_hash, restored_bytes)
                or (compressed_hash, compressed_bytes) != (reader.digest.hexdigest(), reader.size)):
            raise ValueError("snapshot_roundtrip_failed")
        result = dict(schema_version=1, started_at=started, completed_at=time.time(),
                      sqlite_quick_check="ok", compression="gzip", source_opened_readonly=True,
                      source_basename=source.name, raw_sha256=raw_hash, raw_bytes=raw_bytes,
                      source_identity_sha256=source_identity,
                      compressed_sha256=compressed_hash, compressed_bytes=compressed_bytes,
                      decompression_verified=True, source_writes=0)
        if reference_scan is not None:
            result['code_reference_scan'] = reference_scan
            result['btc_retention_index'] = retention_index
        if capture_review_event_proof:
            result['btc_review_event_proof_status'] = event_proof_status
            if event_proof_index is not None:
                result['btc_review_event_proof_index'] = event_proof_index
        manifest = temp(".json")
        with manifest.open("w", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        # Hard-link publishing is atomic and refuses overwriting a competing file.
        logging.getLogger(__name__).info('snapshot_stage=publish')
        os.link(compressed, destination)
        stat = compressed.stat()
        published.append((destination, (stat.st_dev, stat.st_ino)))
        os.link(manifest, receipt)
        stat = manifest.stat()
        published.append((receipt, (stat.st_dev, stat.st_ino)))
        directory_fd = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return result
    except BaseException:
        for path, identity in published:
            _unlink_owned(path, identity)
        raise
    finally:
        for path in temporary:
            path.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm", "-journal"):
                Path(str(path) + suffix).unlink(missing_ok=True)
        _unlink_owned(lock, (lock_stat.st_dev, lock_stat.st_ino))


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--capture-references", action="store_true")
    parser.add_argument("--retention-cursor", type=Path)
    parser.add_argument("--capture-review-event-proof", action="store_true")
    parser.add_argument("--scratch-dir", type=Path)
    args = parser.parse_args()
    result = backup_database(args.source, args.destination, timeout=args.timeout,
                             capture_references=args.capture_references, retention_cursor=args.retention_cursor,
                             capture_review_event_proof=args.capture_review_event_proof,
                             scratch_dir=args.scratch_dir)
    print(json.dumps(dict(status="ok", destination=str(args.destination), **result)))


if __name__ == "__main__":
    main()
