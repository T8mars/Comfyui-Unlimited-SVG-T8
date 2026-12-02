"""Download an immutable asset into a local cache, with size and SHA-256 checks."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import file_digest, sha256
import os
from pathlib import Path
import shutil
import time
from urllib.request import Request, urlopen

CHUNK_SIZE = 32 * 1024 * 1024


@contextmanager
def file_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"Another process is using {path.name}. Wait for it to finish and retry.") from exc
        yield


def digest_file(path):
    with Path(path).open("rb") as stream:
        return file_digest(stream, sha256).hexdigest()

def matches_download(path, size, expected_sha256):
    return path.is_file() and path.stat().st_size == size and digest_file(path) == expected_sha256.lower()


def _request(url, **headers):
    return urlopen(Request(url, headers={"User-Agent": "Unlimited-SVG-Portable/1", **headers}), timeout=45)


def _fetch_chunk(url, destination, start, stop, size):
    expected = stop - start + 1
    if destination.is_file() and destination.stat().st_size == expected:
        return destination
    partial = destination.with_suffix(".part")
    for attempt in range(4):
        try:
            with _request(url, Range=f"bytes={start}-{stop}") as response:
                if response.status != 206 or response.headers.get("Content-Range") != f"bytes {start}-{stop}/{size}":
                    raise OSError("Unexpected byte range received")
                with partial.open("wb") as stream:
                    shutil.copyfileobj(response, stream, length=1024 * 1024)
            if partial.stat().st_size != expected:
                raise OSError(f"Incomplete response for byte {start}")
            partial.replace(destination)
            return destination
        except OSError:
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def download(url, destination, size, expected_sha256, workers=8, *, replace_invalid_cache=False):
    destination = Path(destination)
    expected_sha256 = expected_sha256.lower()
    with file_lock(destination.with_suffix(destination.suffix + ".lock")):
        if destination.is_file():
            if matches_download(destination, size, expected_sha256):
                return destination
            if not replace_invalid_cache:
                raise ValueError(f"Existing file failed SHA-256: {destination}. Move that file aside and retry.")
            from uuid import uuid4

            bad = destination.with_name(f"{destination.name}.invalid-{uuid4().hex}")
            destination.replace(bad)
            print(f"Isolated invalid download cache: {bad}", flush=True)

        partial = destination.with_suffix(destination.suffix + ".assembling")
        if size <= CHUNK_SIZE:
            with _request(url) as response, partial.open("wb") as stream:
                shutil.copyfileobj(response, stream, length=1024 * 1024)
        else:
            origin = sha256(url.encode()).hexdigest()[:12]
            chunks = destination.parent / f".{destination.name}.{expected_sha256}.{origin}.chunks"
            chunks.mkdir(exist_ok=True)
            offsets = list(range(0, size, CHUNK_SIZE))
            cached_bytes = sum((chunks / f"{start:016x}.bin").stat().st_size for start in offsets
                               if (chunks / f"{start:016x}.bin").is_file())
            available = shutil.disk_usage(destination.parent).free + (partial.stat().st_size if partial.exists() else 0)
            if available < size * 2 - cached_bytes:
                raise OSError(f"Not enough free disk space to download and verify {destination.name}.")
            with ThreadPoolExecutor(max_workers=workers) as pool:
                tasks = [pool.submit(_fetch_chunk, url, chunks / f"{start:016x}.bin", start,
                                     min(start + CHUNK_SIZE, size) - 1, size) for start in offsets]
                with partial.open("wb") as stream:
                    for i, task in enumerate(tasks, 1):
                        with task.result().open("rb") as chunk:
                            shutil.copyfileobj(chunk, stream, length=1024 * 1024)
                        if i % 16 == 0 or i == len(tasks):
                            print(f"{destination.name}: {i}/{len(tasks)} chunks", flush=True)

        if partial.stat().st_size != size or digest_file(partial) != expected_sha256:
            if size > CHUNK_SIZE:
                for start in offsets:
                    (chunks / f"{start:016x}.bin").unlink(missing_ok=True)
            partial.unlink(missing_ok=True)
            raise ValueError(f"Downloaded asset failed SHA-256: {destination.name}. A retry will fetch fresh bytes.")
        partial.replace(destination)
        if size > CHUNK_SIZE:
            for start in offsets:
                (chunks / f"{start:016x}.bin").unlink(missing_ok=True)
            chunks.rmdir()
        return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("destination", type=Path)
    parser.add_argument("size", type=int)
    parser.add_argument("sha256")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    print(download(args.url, args.destination, args.size, args.sha256, args.workers))
