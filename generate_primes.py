#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
generate_primes.py
------------------

Generate the first 1 000 000 000 prime numbers and write them to
a pipe-delimited file called "primes.txt".

Architecture (OOP)
~~~~~~~~~~~~~~~~~~
* HardwareProfile   – detects available CPU cores and system RAM.
* PrimeConfig       – validated configuration for count, segment size,
                      output path, and write buffer size.
* SegmentSieve      – abstract base class for segmented Eratosthenes sieves.
  * CpuSegmentSieve – odd-only, 30,030-wheel pre-sieved CPU sieve with
                      zero-copy slice clearing and C-level prime formatting.
* NativeSieve       – the same job compiled from C and run on threads.
* NumbaSieve        – the same job compiled by Numba and run on threads.
* PrimeWriter       – buffered streaming file writer enforcing exact count.
* PhaseProgress     – per-phase progress bar with elapsed time and ETA.
* PrimeGenerator    – coordinates the phases and reports total elapsed time.
* PrimeCLI          – command-line interface entry point.

Requirements
~~~~~~~~~~~~
Python >= 3.10
    pip install psutil   # optional
    pip install numba    # optional, only for --sieve numba
    A C compiler (gcc or clang) is optional but makes the program much faster.
    On Ubuntu / Kubuntu: sudo apt install build-essential

Choosing the sieve
~~~~~~~~~~~~~~~~~~
    --sieve auto     compiled C if it can be built, else pure Python (default)
    --sieve c        compiled C only; stops with an error if it cannot be built
    --sieve python   pure Python only; no compiler is looked for
    --sieve numba    Numba only; needs no C compiler. The first run spends a few
                     extra seconds compiling, and the result is then cached.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import itertools
import math
import multiprocessing as mp
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Iterator, List, Optional, Sequence, Tuple

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore[assignment]

# --------------------------------------------------------------------------- #
# Progress reporting
# --------------------------------------------------------------------------- #

def format_duration(seconds: float) -> str:
    """Format seconds as HH:MM:SS.ss."""
    hours, remainder = divmod(round(seconds, 2), 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{int(hours):02d}:{int(minutes):02d}:{secs:05.2f}"


class PhaseProgress:
    """
    Progress bar for one phase of a run, with percentage, elapsed time, and ETA.

    Redraws one line in a terminal. When output is redirected, it prints a new
    line at each 10% step instead, so log files stay readable.
    """

    def __init__(self, number: int, phases: int, name: str, total: int) -> None:
        self.label = f"[{number}/{phases}] {name:<24}"
        self.total = max(1, total)
        self.done = 0
        self.elapsed = 0.0
        self._start = 0.0
        self._last_drawn = (0.0, -1)  # (time, 10% step) of the latest redraw
        self._interactive = sys.stderr.isatty()

    def __enter__(self) -> "PhaseProgress":
        self._start = time.perf_counter()
        self._draw(force=True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.elapsed = time.perf_counter() - self._start
        self._draw(force=True)
        if self._interactive:
            print(file=sys.stderr, flush=True)
        return False

    def update(self, n: int = 1) -> None:
        """Advance the progress by n steps."""
        self.done = min(self.total, self.done + n)
        self._draw()

    def _draw(self, force: bool = False) -> None:
        """Draw from segment"""
        now = time.perf_counter()
        step = self.done * 10 // self.total
        if self._interactive:
            if not force and now - self._last_drawn[0] < 0.2:
                return
        elif step == self._last_drawn[1]:
            return
        self._last_drawn = (now, step)

        fraction = self.done / self.total
        elapsed = now - self._start
        filled = int(fraction * 20)
        line = (
            f"{self.label} |{'#' * filled}{'-' * (20 - filled)}| "
            f"{int(fraction * 100):3d}% {self.done:,}/{self.total:,} "
            f"elapsed {format_duration(elapsed)}"
        )
        if 0 < self.done < self.total:
            line += f" ETA {format_duration(elapsed * (self.total - self.done) / self.done)}"

        if self._interactive:
            print(f"\r{line}\033[K", end="", file=sys.stderr, flush=True)
        else:
            print(line, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Hardware detection
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class HardwareProfile:
    """Snapshot of the host machine's CPU and memory resources."""

    cpu_cores: int
    total_ram_bytes: int

    @property
    def total_ram_gib(self) -> int:
        """Total system RAM in whole GiB."""
        return self.total_ram_bytes // (1024 ** 3)

    def __str__(self) -> str:
        return f"{self.cpu_cores} CPU core(s), {self.total_ram_gib} GiB RAM"

    @classmethod
    def detect(cls) -> "HardwareProfile":
        """Build a profile of the current machine."""
        return cls(
            cpu_cores=cls._detect_cpu_cores(),
            total_ram_bytes=cls._detect_memory_bytes(),
        )

    @staticmethod
    def _detect_cpu_cores() -> int:
        try:
            return len(os.sched_getaffinity(0))
        except (AttributeError, OSError):  # not available on macOS / Windows
            return os.cpu_count() or 1

    @staticmethod
    def _detect_memory_bytes() -> int:
        if psutil is not None:
            try:
                return int(psutil.virtual_memory().total // (1024 * 1024) * (1024 * 1024))
            except (OSError, RuntimeError):  # pragma: no cover
                pass
        if sys.platform.startswith("linux"):
            try:
                with open("/proc/meminfo", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("MemTotal:"):
                            return int(line.split()[1]) * 1024
            except (OSError, ValueError):
                pass
        elif sys.platform == "darwin":
            try:
                out = subprocess.check_output(["sysctl", "-n", "hw.memsize"])
                return int(out)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        return 8 * 1024 ** 3


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class PrimeConfig:
    """Validated parameters for a prime-generation run."""

    limit: int = 1_000_000_000
    segment_size: int = 1 << 20
    out_path: Path = Path("primes.txt")
    output_buffer_size: int = 4 << 20
    sieve: str = "auto"  # one of SIEVE_CHOICES

    SIEVE_CHOICES = ("auto", "c", "python", "numba")  # unannotated, so not a field

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("limit must be a positive integer")
        if self.segment_size < 1:
            raise ValueError("segment_size must be a positive integer")
        if self.output_buffer_size < 1:
            raise ValueError("output_buffer_size must be a positive integer")
        if self.sieve not in self.SIEVE_CHOICES:
            raise ValueError(f"sieve must be one of {', '.join(self.SIEVE_CHOICES)}")

    @staticmethod
    def parse_size(size_str: str) -> int:
        """Parse a human-readable size such as '1M', '512K', '2G', or '10000'."""
        cleaned = size_str.strip().upper()
        if not cleaned:
            raise ValueError("Size cannot be empty")
        suffixes = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}
        if cleaned[-1] in suffixes:
            size = int(cleaned[:-1]) * suffixes[cleaned[-1]]
        else:
            size = int(cleaned)
        if size < 1:
            raise ValueError("Size must be positive")
        return size


# --------------------------------------------------------------------------- #
# Sieve implementations
# --------------------------------------------------------------------------- #

class SegmentSieve(ABC):
    """Base class for segmented sieve of Eratosthenes implementations."""

    def __init__(self, base_primes: Sequence[int]) -> None:
        self.base_primes: List[int] = list(base_primes)

    @abstractmethod
    def sieve_segment(self, low: int, high: int) -> bytes:
        """Return pipe-delimited ASCII primes in the half-open interval [low, high)."""

    @staticmethod
    def nth_prime_upper_bound(n: int) -> int:
        """
        Tight upper bound for the n-th prime:
        * n >= 688,383: Dusart (2010) Prop. 6.6 with a 0.2% safety margin (~0.21% overshoot at 1B).
        * 6 <= n < 688,383: Rosser-Schoenfeld (1962) inequality.
        """
        if n < 1:
            raise ValueError("n must be at least 1")
        if n < 6:
            small = (2, 3, 5, 7, 11)
            return small[n - 1] + 1
        ln_n = math.log(n)
        ln_ln_n = math.log(ln_n)
        if n >= 688_383:
            bound = n * (ln_n + ln_ln_n - 1.0 + (ln_ln_n - 2.0) / ln_n)
            return int(bound * 1.002) + 100
        return int(n * (ln_n + ln_ln_n)) + 2

    @staticmethod
    def simple_sieve(
        limit: int, on_progress: Optional[Callable[[int], None]] = None
    ) -> List[int]:
        """Odd-only sieve of Eratosthenes up to `limit` (inclusive)."""
        if limit < 2:
            return []
        if limit == 2:
            return [2]

        odd_count = (limit - 1) // 2 + 1  # index i -> odd number 2*i + 1
        is_prime = bytearray(b"\x01") * odd_count
        is_prime[0] = 0  # 1 is not prime

        root = math.isqrt(limit)
        for p in range(3, root + 1, 2):
            if on_progress:
                on_progress(2)
            if is_prime[p >> 1]:
                start_idx = (p * p) >> 1
                is_prime[start_idx::p] = b"\x00" * ((odd_count - 1 - start_idx) // p + 1)

        return [2, *itertools.compress(range(1, limit + 1, 2), is_prime)]


class CpuSegmentSieve(SegmentSieve):
    """
    Optimized CPU segmented sieve:
    * Stores only odd candidates (halves memory and cache footprint).
    * Pre-sieves multiples of 3, 5, 7, 11, and 13 via a repeating 15,015-byte
      wheel pattern (30,030-number period) copied in a single C memcpy.
    * Computes odd-array offsets directly via `(half_p - k_low) % p`, with
      cached zero-byte slices for small counts and a reusable memoryview for
      larger counts.
    * Formats primes from a table of ready-made 4-digit endings: primes in the
      same block of 10,000 share their leading digits, so no number-to-text
      conversion is needed per prime.
    """

    _WHEEL_PRIMES = (3, 5, 7, 11, 13)
    _SMALL_PRIMES = (2, 3, 5, 7, 11, 13)
    _WHEEL_PERIOD = 3 * 5 * 7 * 11 * 13  # 15,015 odd numbers (30,030 integers)
    _MAX_WHEEL_PRIME = 13
    _ZERO_CACHE_LIMIT = 64
    _BLOCK = 10_000  # numbers sharing the same leading digits
    _ENDINGS: Tuple[bytes, ...] = tuple(b"%04d|" % i for i in range(1, _BLOCK, 2))
    _ZERO_CACHE: Tuple[bytes, ...] = tuple(b"\x00" * i for i in range(_ZERO_CACHE_LIMIT))

    def __init__(self, base_primes: Sequence[int], max_segment_size: int = 1 << 20) -> None:
        super().__init__(base_primes)
        filtered = [p for p in self.base_primes if p > self._MAX_WHEEL_PRIME]
        self._base_triples: List[Tuple[int, int, int]] = [
            (p, p * p, p >> 1) for p in filtered
        ]
        self._base_halves: List[Tuple[int, int]] = [(p, p >> 1) for p in filtered]
        self._max_p_sq: int = filtered[-1] * filtered[-1] if filtered else 0
        self._wheel_unit: bytes = self._build_wheel_unit()
        self._max_odd: int = 0
        self._wheel_view: memoryview = memoryview(b"")
        self._zero_view: memoryview = memoryview(b"")
        self._ensure_buffers((max_segment_size + 1) >> 1)

    @classmethod
    def _build_wheel_unit(cls) -> bytes:
        pattern = bytearray(b"\x01") * cls._WHEEL_PERIOD
        for p in cls._WHEEL_PRIMES:
            start = (p - 1) >> 1
            pattern[start::p] = b"\x00" * ((cls._WHEEL_PERIOD - 1 - start) // p + 1)
        return bytes(pattern)

    def _ensure_buffers(self, odd_count: int) -> None:
        if odd_count <= self._max_odd:
            return
        self._max_odd = odd_count
        repeats = odd_count // self._WHEEL_PERIOD + 2
        self._wheel_view = memoryview(self._wheel_unit * repeats)
        self._zero_view = memoryview(bytes(odd_count))

    def sieve_segment(self, low: int, high: int) -> bytes:
        return self.sieve_counted(low, high)[1]

    def sieve_counted(self, low: int, high: int) -> Tuple[int, bytes]:
        """Return the number of primes in [low, high) and their encoded bytes."""
        if high <= low:
            return 0, b""

        odd_start = low | 1
        odd_count = (high - odd_start + 1) >> 1
        prefix = self._small_prime_prefix(low, high)
        if odd_count <= 0:
            return prefix.count(b"|"), prefix

        sieve = self._presieved_segment(odd_start, odd_count)
        if odd_start >= self._max_p_sq:
            self._mark_steady_state(sieve, odd_start >> 1)
        else:
            self._mark_early(sieve, odd_start, high)

        count = prefix.count(b"|") + sieve.count(1)
        return count, b"".join((prefix, *self._format_primes(sieve, odd_start)))

    def _format_primes(self, sieve: bytearray, odd_start: int) -> List[bytes]:
        """Encode the surviving primes, one block of 10,000 numbers at a time."""
        half = self._BLOCK >> 1  # odd numbers per block
        flags = memoryview(sieve)
        first = odd_start >> 1
        end = first + len(sieve)
        parts: List[bytes] = []
        index = first
        while index < end:
            block, offset = divmod(index, half)
            stop = min(end, index - offset + half)
            selected = flags[index - first : stop - first]
            if block:
                head = b"%d" % block
                body = head.join(
                    itertools.compress(self._ENDINGS[offset : offset + stop - index], selected)
                )
                if body:
                    parts += (head, body)
            else:  # numbers below 10,000 have no shared leading digits
                parts += (
                    b"%d|" % n
                    for n in itertools.compress(range(2 * index + 1, 2 * stop, 2), selected)
                )
            index = stop
        return parts

    def _small_prime_prefix(self, low: int, high: int) -> bytes:
        """Encode the primes up to 13 that fall in [low, high)."""
        if low > self._MAX_WHEEL_PRIME:
            return b""
        return "".join(
            f"{sp}|" for sp in self._SMALL_PRIMES if low <= sp < high
        ).encode("ascii")

    def _presieved_segment(self, odd_start: int, odd_count: int) -> bytearray:
        """Copy the wheel pattern that starts this segment."""
        if odd_count > self._max_odd:
            self._ensure_buffers(odd_count)
        offset = (odd_start >> 1) % self._WHEEL_PERIOD
        sieve = bytearray(self._wheel_view[offset : offset + odd_count])
        if odd_start == 1:
            sieve[0] = 0
        return sieve

    def _mark_steady_state(self, sieve: bytearray, k_low: int) -> None:
        """Fast path: every base prime already satisfies p*p <= odd_start."""
        odd_count = len(sieve)
        oc1 = odd_count - 1
        zero_view, zero_cache = self._zero_view, self._ZERO_CACHE
        zero_limit = self._ZERO_CACHE_LIMIT
        for p, half_p in self._base_halves:
            idx = (half_p - k_low) % p
            if idx < odd_count:
                count = (oc1 - idx) // p + 1
                sieve[idx::p] = zero_cache[count] if count < zero_limit else zero_view[:count]

    def _mark_early(self, sieve: bytearray, odd_start: int, high: int) -> None:
        """Mark composites in segments where some p*p is not yet reached."""
        odd_count = len(sieve)
        k_low = odd_start >> 1
        zero_view, zero_cache = self._zero_view, self._ZERO_CACHE
        zero_limit = self._ZERO_CACHE_LIMIT
        for p, p_sq, half_p in self._base_triples:
            if p_sq >= high:
                break
            if p_sq >= odd_start:
                idx = (p_sq - odd_start) >> 1
            else:
                idx = (half_p - k_low) % p
            if idx < odd_count:
                count = (odd_count - 1 - idx) // p + 1
                sieve[idx::p] = zero_cache[count] if count < zero_limit else zero_view[:count]


# --------------------------------------------------------------------------- #
# Compiled C sieve
# --------------------------------------------------------------------------- #

_C_SOURCE = r"""
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define BLOCK 32768          /* odd numbers sieved at once: fits the L1 cache */
#define PERIOD 15015         /* 3 * 5 * 7 * 11 * 13 */

static uint8_t wheel[PERIOD + BLOCK];
static char endings[10000][8];

void setup(void) {
    static const int small[] = {3, 5, 7, 11, 13};
    for (int i = 0; i < PERIOD + BLOCK; i++) {
        uint64_t n = 2 * (uint64_t)i + 1;
        wheel[i] = 1;
        for (int j = 0; j < 5; j++) if (n % small[j] == 0) wheel[i] = 0;
    }
    for (int i = 0; i < 10000; i++) snprintf(endings[i], 8, "%04d|", i);
}

/* Write "prime|" for every prime in [low, high) to out; return the byte count.
   primes[] holds the base primes above 13 in increasing order. */
size_t sieve_segment(uint64_t low, uint64_t high, const uint32_t *primes,
                     size_t nprimes, uint64_t *next, char *out, uint64_t *count) {
    static const uint64_t small[] = {2, 3, 5, 7, 11, 13};
    char *pos = out;
    uint64_t found = 0;
    for (int i = 0; i < 6; i++)
        if (small[i] >= low && small[i] < high) {
            pos += sprintf(pos, "%llu|", (unsigned long long)small[i]);
            found++;
        }

    uint64_t first = low >> 1, end = high >> 1;   /* k stands for 2k + 1 */
    uint64_t odd_start = 2 * first + 1;
    size_t used = 0;
    while (used < nprimes) {
        uint64_t p = primes[used], square = p * p;
        if (square >= high) break;
        next[used++] = first + (square >= odd_start
            ? (square - odd_start) >> 1
            : ((p >> 1) + p - first % p) % p);
    }

    uint8_t flags[BLOCK + 8];
    char head[24] = {0};
    size_t head_len = 0;
    uint64_t current = 0;
    for (uint64_t base = first; base < end; base += BLOCK) {
        size_t size = end - base < BLOCK ? (size_t)(end - base) : BLOCK;
        memcpy(flags, wheel + base % PERIOD, size);
        memset(flags + size, 0, 8);
        for (size_t i = 0; i < used; i++) {
            uint64_t k = next[i], p = primes[i];
            for (; k < base + size; k += p) flags[k - base] = 0;
            next[i] = k;
        }
        if (base < 7)   /* 1 is not prime; 3..13 were already written above */
            for (uint64_t k = base; k < 7 && k < base + size; k++) flags[k - base] = 0;

        for (size_t at = 0; at < size; at += 8) {
            uint64_t word;
            memcpy(&word, flags + at, 8);
            while (word) {
                uint64_t n = 2 * (base + at + (__builtin_ctzll(word) >> 3)) + 1;
                word &= word - 1;
                if (n < 10000) {
                    pos += sprintf(pos, "%llu|", (unsigned long long)n);
                } else {
                    /* Neighbouring primes share every digit but the last four. */
                    if (n - current >= 10000) {
                        current = n - n % 10000;
                        head_len = (size_t)sprintf(head, "%llu",
                                                   (unsigned long long)(n / 10000));
                    }
                    memcpy(pos, head, 16);
                    pos += head_len;
                    memcpy(pos, endings[n - current], 8);
                    pos += 5;
                }
                found++;
            }
        }
    }
    *count = found;
    return (size_t)(pos - out);
}
"""


class NativeBuildError(RuntimeError):
    """The C sieve could not be compiled or loaded."""


class NativeSieve:
    """
    Runs the C sieve on a thread pool and yields results in segment order.

    ctypes releases Python's global lock during each C call, so the threads run
    in parallel and results never have to be copied between processes.
    """

    def __init__(self, library: ctypes.CDLL, base_primes: Sequence[int]) -> None:
        self._library = library
        large = [p for p in base_primes if p > 13]
        self._primes = (ctypes.c_uint32 * len(large))(*large)
        self._scratch = threading.local()

    @staticmethod
    def load() -> ctypes.CDLL:
        """Compile and load the library, or raise NativeBuildError with the reason."""
        compiler = next(filter(None, map(shutil.which, ("cc", "gcc", "clang"))), None)
        if compiler is None:
            raise NativeBuildError("No C compiler (cc, gcc or clang) was found.")
        if sys.byteorder != "little":
            raise NativeBuildError("The C sieve requires a little-endian machine.")
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                return NativeSieve._build(compiler, Path(folder))
        except (OSError, subprocess.SubprocessError) as error:
            detail = getattr(error, "stderr", None) or str(error)
            raise NativeBuildError(f"The C sieve could not be built.\n{detail}") from error

    @staticmethod
    def _build(compiler: str, folder: Path) -> ctypes.CDLL:
        source, target = folder / "sieve.c", folder / "sieve.so"
        source.write_text(_C_SOURCE, encoding="utf-8")
        command = [compiler, "-O3", "-shared", "-fPIC", str(source), "-o", str(target)]
        try:
            subprocess.run(command + ["-march=native"], check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError:  # not every compiler accepts -march=native
            subprocess.run(command, check=True, capture_output=True, text=True)
        library = ctypes.CDLL(str(target))
        library.setup.restype = None
        library.sieve_segment.restype = ctypes.c_size_t
        library.sieve_segment.argtypes = [
            ctypes.c_uint64, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint64),
        ]
        library.setup()
        return library

    def _sieve(
        self, segment: Tuple[int, int], out: ctypes.Array
    ) -> Tuple[int, int, ctypes.Array]:
        """Sieve one segment into `out`; return (primes, bytes used, out)."""
        if not hasattr(self._scratch, "next"):
            self._scratch.next = (ctypes.c_uint64 * max(1, len(self._primes)))()
        count = ctypes.c_uint64()
        length = self._library.sieve_segment(
            segment[0], segment[1], self._primes, len(self._primes),
            self._scratch.next, out, ctypes.byref(count),
        )
        return count.value, length, out

    def chunks(
        self, segments: Sequence[Tuple[int, int]], workers: int
    ) -> Iterator[Tuple[int, memoryview]]:
        """
        Yield (count, data) per segment, in order.

        `data` is only valid until the next item is requested, because its
        buffer is then reused. Only two segments per worker are held at once.
        """
        low, high = segments[0]
        # Most primes one segment can hold (Montgomery-Vaughan: 2y / ln y),
        # times the longest "prime|" entry, plus copy slack.
        length = max(3, high - low)
        most_primes = min(length, int(2 * length / math.log(length))) + 16
        capacity = most_primes * (len(str(segments[-1][1])) + 1) + 64
        todo = iter(segments)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = deque(
                pool.submit(self._sieve, segment, ctypes.create_string_buffer(capacity))
                for segment in itertools.islice(todo, 2 * workers)
            )
            while pending:
                count, length, out = pending.popleft().result()
                yield count, memoryview(out).cast("B")[:length]
                for segment in itertools.islice(todo, 1):
                    pending.append(pool.submit(self._sieve, segment, out))


# --------------------------------------------------------------------------- #
# Numba compiled sieve
# --------------------------------------------------------------------------- #

_NUMBA_BLOCK = 32768    # odd numbers sieved at once: fits the L1 cache
_NUMBA_PERIOD = 15015   # 3 * 5 * 7 * 11 * 13


def _numba_kernel(low, high, primes, nxt, wheel, endings, out):
    """
    Write "prime|" for every prime in [low, high) to out.

    Returns (prime count, byte count). Compiled by NumbaSieve.load(); `primes`
    holds the base primes above 13 in increasing order.
    """
    pos = 0
    found = 0
    for s in (2, 3, 5, 7, 11, 13):
        if low <= s < high:
            if s >= 10:
                out[pos] = 48 + s // 10
                pos += 1
            out[pos] = 48 + s % 10
            out[pos + 1] = 124  # "|"
            pos += 2
            found += 1

    first = low >> 1  # k stands for 2k + 1
    end = high >> 1
    odd_start = 2 * first + 1
    used = 0
    while used < primes.size:
        p = primes[used]
        square = p * p
        if square >= high:
            break
        if square >= odd_start:
            nxt[used] = first + ((square - odd_start) >> 1)
        else:
            nxt[used] = first + ((p >> 1) + p - first % p) % p
        used += 1

    flags = np.empty(_NUMBA_BLOCK, np.uint8)
    digits = np.empty(24, np.uint8)
    for base in range(first, end, _NUMBA_BLOCK):
        size = min(_NUMBA_BLOCK, end - base)
        offset = base % _NUMBA_PERIOD
        flags[:size] = wheel[offset : offset + size]
        for i in range(used):
            k = nxt[i] - base
            p = primes[i]
            while k < size:
                flags[k] = 0
                k += p
            nxt[i] = k + base
        for k in range(base, min(7, base + size)):  # 1..13 are handled above
            flags[k - base] = 0

        for j in range(size):
            if flags[j]:
                n = 2 * (base + j) + 1
                head = n // 10000 if n >= 10000 else n
                length = 0
                while head:
                    digits[length] = 48 + head % 10
                    head //= 10
                    length += 1
                while length:
                    length -= 1
                    out[pos] = digits[length]
                    pos += 1
                if n >= 10000:
                    tail = n % 10000
                    for c in range(5):
                        out[pos + c] = endings[tail, c]
                    pos += 5
                else:
                    out[pos] = 124
                    pos += 1
                found += 1
    return found, pos


class NumbaSieve(NativeSieve):
    """Runs the Numba kernel on the same thread pool as the C sieve."""

    def __init__(self, kernel: Callable, base_primes: Sequence[int]) -> None:
        self._kernel = kernel
        self._primes = np.array([p for p in base_primes if p > 13], dtype=np.int64)
        odd = 2 * np.arange(_NUMBA_PERIOD + _NUMBA_BLOCK) + 1
        self._wheel = np.ones(odd.size, dtype=np.uint8)
        for p in (3, 5, 7, 11, 13):
            self._wheel[odd % p == 0] = 0
        endings = b"".join(b"%04d|" % i for i in range(10_000))
        self._endings = np.frombuffer(endings, dtype=np.uint8).reshape(10_000, 5).copy()
        self._scratch = threading.local()

    @staticmethod
    def load() -> Callable:
        """Compile the kernel, or raise NativeBuildError with the reason."""
        global np
        try:
            import numpy as np
            import numba

            kernel = numba.njit(nogil=True, cache=True)(_numba_kernel)
            # Compile now, on one thread, so the progress phases stay accurate.
            warm_up = NumbaSieve(kernel, [17])
            warm_up._sieve((0, 100), ctypes.create_string_buffer(256))
        except ImportError as error:
            raise NativeBuildError(
                f"Numba could not be imported ({error}). Install it with: pip install numba"
            ) from error
        except Exception as error:  # Numba raises many unrelated error types
            raise NativeBuildError(f"Numba could not compile the sieve.\n{error}") from error
        return kernel

    def _sieve(
        self, segment: Tuple[int, int], out: ctypes.Array
    ) -> Tuple[int, int, ctypes.Array]:
        """Sieve one segment into `out`; return (primes, bytes used, out)."""
        if not hasattr(self._scratch, "next"):
            self._scratch.next = np.empty(max(1, self._primes.size), dtype=np.int64)
        count, length = self._kernel(
            segment[0], segment[1], self._primes, self._scratch.next,
            self._wheel, self._endings, np.frombuffer(out, dtype=np.uint8),
        )
        return count, length, out


# --------------------------------------------------------------------------- #
# Multiprocessing worker hooks (top-level for pickling across processes)
# --------------------------------------------------------------------------- #

class CpuWorker:
    """Holds the sieve that each multiprocessing worker process reuses."""

    sieve: Optional[CpuSegmentSieve] = None

    @classmethod
    def initialize(cls, base_primes: List[int], segment_size: int) -> None:
        """Create this process's sieve."""
        cls.sieve = CpuSegmentSieve(base_primes, max_segment_size=segment_size)

    @classmethod
    def run_segment(cls, task: Tuple[int, int]) -> Tuple[int, bytes]:
        """Sieve one [low, high) segment."""
        if cls.sieve is None:
            raise RuntimeError("CPU worker sieve was not initialized")
        low, high = task
        return cls.sieve.sieve_counted(low, high)


# --------------------------------------------------------------------------- #
# Streaming file writer
# --------------------------------------------------------------------------- #

class PrimeWriter:
    """
    Writes pipe-delimited prime chunks to disk and stops at an exact count.

    Small chunks are batched in a buffer. Large ones are written directly,
    which avoids copying gigabytes through the buffer on big runs.
    """

    _DIRECT_WRITE_SIZE = 64 * 1024

    def __init__(self, out_path: Path, limit: int, buffer_size: int = 4 << 20) -> None:
        if buffer_size < 1:
            raise ValueError("buffer_size must be a positive integer")
        self.out_path = out_path
        self.limit = limit
        self.buffer_size = buffer_size
        self.primes_written = 0
        self._file: Optional[BinaryIO] = None
        self._buffer = bytearray()

    def __enter__(self) -> "PrimeWriter":
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        # PrimeWriter owns batching, so use an unbuffered handle and flush in large blocks.
        self._file = open(self.out_path, "wb", buffering=0)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        if self._file is not None:
            self._flush()
            self._file.close()
            self._file = None
        return False

    @property
    def is_complete(self) -> bool:
        """True once the requested number of primes has been written."""
        return self.primes_written >= self.limit

    @staticmethod
    def trim_chunk(chunk: bytes, count: int) -> bytes:
        """Return the prefix of `chunk` containing exactly `count` pipe-delimited primes."""
        if count <= 0:
            return b""
        pos = -1
        for _ in range(count):
            pos = chunk.find(b"|", pos + 1)
            if pos == -1:
                return chunk
        return chunk[: pos + 1]

    def _flush(self) -> None:
        if self._file is None:
            raise RuntimeError("PrimeWriter must be used as a context manager")
        if self._buffer:
            self._file.write(self._buffer)
            self._buffer.clear()

    def _store(self, chunk: bytes) -> None:
        if len(chunk) < min(self._DIRECT_WRITE_SIZE, self.buffer_size):
            self._buffer.extend(chunk)
            if len(self._buffer) >= self.buffer_size:
                self._flush()
            return
        self._flush()
        remaining = memoryview(chunk)
        while remaining:  # an unbuffered write may accept only part of the data
            remaining = remaining[self._file.write(remaining) :]

    def write_chunk(self, chunk: bytes, count: Optional[int] = None) -> bool:
        """
        Write `chunk` to the buffer/disk, trimming if it exceeds the remaining limit.
        Returns True once the requested `limit` has been reached.
        """
        if self._file is None:
            raise RuntimeError("PrimeWriter must be used as a context manager")
        if not chunk or self.is_complete:
            return self.is_complete

        chunk_primes = chunk.count(b"|") if count is None else count
        remaining = self.limit - self.primes_written

        if chunk_primes >= remaining:
            self._store(self.trim_chunk(bytes(chunk), remaining))
            self.primes_written += remaining
            self._flush()
            return True

        self._store(chunk)
        self.primes_written += chunk_primes
        return False


# --------------------------------------------------------------------------- #
# Orchestrator
# --------------------------------------------------------------------------- #

class PrimeGenerator:
    """Coordinates parallel CPU sieving, progress reporting, and buffered output."""

    _PHASES = 4

    def __init__(
        self,
        config: PrimeConfig,
        hardware: Optional[HardwareProfile] = None,
    ) -> None:
        self.config = config
        self.hardware = hardware or HardwareProfile.detect()
        self.library: Optional[ctypes.CDLL] = None
        self.kernel: Optional[Callable] = None  # set only for --sieve numba

    def build_segments(
        self, upper: int, on_progress: Optional[Callable[[int], None]] = None
    ) -> List[Tuple[int, int]]:
        """Partition [0, upper] into contiguous [low, high) segments."""
        segments: List[Tuple[int, int]] = []
        low = 0
        while low <= upper:
            high = min(low + self.config.segment_size, upper + 1)
            segments.append((low, high))
            low = high
            if on_progress:
                on_progress(1)
        return segments

    def run(self) -> int:
        """Generate the configured number of primes and return the count written."""
        run_start = time.perf_counter()
        phase_times: List[Tuple[str, float]] = []

        upper, sqrt_up = self._prepare(phase_times)
        base_primes = self._find_base_primes(sqrt_up, phase_times)
        segments = self._plan_segments(upper, phase_times)
        written = self._sieve_and_write(base_primes, segments, phase_times)

        self._report(written, phase_times, time.perf_counter() - run_start)
        return written

    def _prepare(self, phase_times: List[Tuple[str, float]]) -> Tuple[int, int]:
        """Phase 1: compute the search bounds."""
        with PhaseProgress(1, self._PHASES, "Preparing", 1) as progress:
            upper = SegmentSieve.nth_prime_upper_bound(self.config.limit)
            sqrt_up = math.isqrt(upper) + 1
            if self.config.sieve == "numba":
                self.kernel = NumbaSieve.load()
            else:
                self.library = self._load_library()
            progress.update(1)
        phase_times.append(("preparing", progress.elapsed))
        print(f"\nDetected {self.hardware}.", flush=True)
        print(f"\nUpper bound for the {self.config.limit:,}-th prime: {upper:,}", flush=True)
        return upper, sqrt_up
        print()

    def _load_library(self) -> Optional[ctypes.CDLL]:
        """Return the C library, or None when pure Python is to be used."""
        if self.config.sieve == "python":
            return None
        try:
            return NativeSieve.load()
        except NativeBuildError as error:
            if self.config.sieve == "c":
                raise
            print(f"\n{error}\nUsing the slower pure-Python sieve.", flush=True)
            return None

    def _find_base_primes(
        self, sqrt_up: int, phase_times: List[Tuple[str, float]]
    ) -> List[int]:
        """Phase 2: sieve the primes up to the square root of the bound."""
        # One step per odd candidate divisor, counted in units of 2.
        base_steps = max(1, math.isqrt(sqrt_up) - 1)
        with PhaseProgress(2, self._PHASES, "Finding base primes", base_steps) as progress:
            base_primes = SegmentSieve.simple_sieve(sqrt_up, progress.update)
            progress.update(base_steps)
        phase_times.append(("base primes", progress.elapsed))
        print(f"\nBase primes up to {sqrt_up:,}: {len(base_primes):,}", flush=True)
        print()
        return base_primes

    def _plan_segments(
        self, upper: int, phase_times: List[Tuple[str, float]]
    ) -> List[Tuple[int, int]]:
        """Phase 3: split the search range into segments."""
        segment_total = upper // self.config.segment_size + 1
        with PhaseProgress(3, self._PHASES, "Planning segments", segment_total) as progress:
            segments = self.build_segments(upper, progress.update)
        phase_times.append(("planning", progress.elapsed))
        return segments

    def _sieve_and_write(
        self,
        base_primes: List[int],
        segments: List[Tuple[int, int]],
        phase_times: List[Tuple[str, float]],
    ) -> int:
        """Phase 4: sieve the segments and stream the primes to disk."""
        worker_count = min(self.hardware.cpu_cores, len(segments))
        print(
            f"{len(segments):,} segment(s) of {self.config.segment_size:,} numbers, "
            f"{worker_count} CPU worker(s), "
            f"{'Numba' if self.kernel else 'compiled C' if self.library else 'pure Python'} sieve.",
            flush=True,
        )

        with PrimeWriter(
            self.config.out_path,
            self.config.limit,
            self.config.output_buffer_size,
        ) as writer, PhaseProgress(
            4, self._PHASES, "Sieving and writing", self.config.limit
        ) as progress:

            if self.library or self.kernel:
                native = (
                    NumbaSieve(self.kernel, base_primes)
                    if self.kernel
                    else NativeSieve(self.library, base_primes)
                )
                with contextlib.closing(native.chunks(segments, worker_count)) as chunks:
                    self._write_chunks(chunks, writer, progress)
            elif worker_count == 1:
                sieve = CpuSegmentSieve(base_primes, max_segment_size=self.config.segment_size)
                chunks = (sieve.sieve_counted(low, high) for low, high in segments)
                self._write_chunks(chunks, writer, progress)
            else:
                chunksize = max(1, min(8, len(segments) // (worker_count * 4)))
                with mp.Pool(
                    processes=worker_count,
                    initializer=CpuWorker.initialize,
                    initargs=(base_primes, self.config.segment_size),
                ) as pool:
                    chunks = pool.imap(CpuWorker.run_segment, segments, chunksize=chunksize)
                    self._write_chunks(chunks, writer, progress)

        phase_times.append(("sieving and writing", progress.elapsed))
        return writer.primes_written

    @staticmethod
    def _write_chunks(
        chunks: Iterable[Tuple[int, bytes]], writer: PrimeWriter, progress: PhaseProgress
    ) -> None:
        """Write chunks in order until the requested count is reached."""
        for count, chunk in chunks:
            previous = writer.primes_written
            done = writer.write_chunk(chunk, count)
            progress.update(writer.primes_written - previous)
            if done:
                break

    def _report(
        self, written: int, phase_times: List[Tuple[str, float]], total_elapsed: float
    ) -> None:
        """Print the summary, per-phase times, and total time elapsed."""
        print(f"\nFinished - {written:,} prime(s) written to '{self.config.out_path}'.")
        print(
            "\nEach prime is followed by a pipe character '|'. "
            f"You can `tr '|' '\\n' < {self.config.out_path}` to get one prime per line."
        )
        times = ", ".join(f"{name} {format_duration(secs)}" for name, secs in phase_times)
        print(f"\nPhase times: {times}")
        print(f"\nTotal time elapsed: {format_duration(total_elapsed)}")


# --------------------------------------------------------------------------- #
# Command-line interface
# --------------------------------------------------------------------------- #

class PrimeCLI:
    """Command-line interface for running PrimeGenerator."""

    def __init__(self) -> None:
        self.parser = self._build_parser()

    @staticmethod
    def _build_parser() -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            description="Generate the first N prime numbers and store them pipe-delimited."
        )
        parser.add_argument(
            "count",
            nargs="?",
            type=int,
            default=1_000_000_000,
            help="How many primes to generate (default: 1 000 000 000).",
        )
        parser.add_argument(
            "--segments",
            type=str,
            default="1M",
            help=(
                "Segment size – a suffix of K, M or G is accepted. "
                "E.g., '--segments=2M' -> 2 MiB per segment (default: 1M)."
            ),
        )
        parser.add_argument(
            "--output",
            type=str,
            default="primes.txt",
            help="Output file name (default: primes.txt).",
        )
        parser.add_argument(
            "--output-buffer",
            type=str,
            default="4M",
            help=(
                "Output write buffer size; accepts K, M, or G suffixes "
                "(default: 4M)."
            ),
        )
        parser.add_argument(
            "--sieve",
            choices=PrimeConfig.SIEVE_CHOICES,
            default="auto",
            help=(
                "Sieve engine: 'c' requires a C compiler, 'python' never uses one, "
                "'numba' requires the numba package, "
                "'auto' uses C when possible (default: auto)."
            ),
        )
        return parser

    def parse_config(self, argv: Optional[Sequence[str]] = None) -> PrimeConfig:
        """Parse command-line arguments into a validated PrimeConfig."""
        args = self.parser.parse_args(argv)
        if args.count < 1:
            self.parser.error("count must be a positive integer")
        try:
            seg_size = PrimeConfig.parse_size(args.segments)
        except ValueError as exc:
            self.parser.error(f"invalid --segments value '{args.segments}': {exc}")
        try:
            output_buffer_size = PrimeConfig.parse_size(args.output_buffer)
        except ValueError as exc:
            self.parser.error(f"invalid --output-buffer value '{args.output_buffer}': {exc}")

        return PrimeConfig(
            limit=args.count,
            segment_size=seg_size,
            out_path=Path(args.output),
            output_buffer_size=output_buffer_size,
            sieve=args.sieve,
        )

    def run(self, argv: Optional[Sequence[str]] = None) -> int:
        """Run the generator from command-line arguments."""
        config = self.parse_config(argv)
        try:
            return PrimeGenerator(config).run()
        except NativeBuildError as error:
            self.parser.exit(1, f"\nerror: --sieve {config.sieve}: {error}\n")


if __name__ == "__main__":
    PrimeCLI().run()
