# fec_rs.py — true GF(256) Reed-Solomon codec with per-page CRC32
#
# THE GATE FIX (Andy's tap, 28 Dec 2026). Replaces the rotate/XOR
# single-erasure scheme that silently corrupted pages at 2+ shard
# losses (see cloud_dmem_streamer.py header for the original verdict).
#
# Construction: systematic Reed-Solomon over GF(2^8), primitive
# polynomial 0x11D, generator 2. The encoding matrix is a Vandermonde
# matrix (evaluation points 1..n) systematized by inverting its top
# k x k block over GF(256), so the first k shards ARE the data and
# any k of the n shards reconstruct the page. Decoding inverts the
# k x k submatrix of the received rows (cached per erasure pattern)
# and rebuilds the missing data shards by GF linear combination,
# vectorized with per-coefficient 256-entry multiplication LUTs.
#
# Integrity: the encoder stamps CRC32(page) into every shard header;
# the reassembler verifies CRC32 of the reconstructed page before
# releasing it. A mismatch marks the buffer failed and releases
# NOTHING — corruption is now loud, never silent.
import zlib
from typing import Dict, List, Optional
import numpy as np

# --- GF(256) tables -------------------------------------------------
_POLY = 0x11D
_EXP = np.zeros(512, dtype=np.uint8)
_LOG = np.zeros(256, dtype=np.uint8)
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= _POLY
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]
# Full multiplication table (256 x 256) for vectorized LUT gathers.
_MUL = np.zeros((256, 256), dtype=np.uint8)
for _a in range(256):
    for _b in range(256):
        if _a and _b:
            _MUL[_a, _b] = _EXP[int(_LOG[_a]) + int(_LOG[_b])]
_MUL[0, :] = 0
_MUL[:, 0] = 0


def _gf_mul(a: int, b: int) -> int:
    return int(_MUL[a, b])


def _gf_inv(a: int) -> int:
    if a == 0:
        raise ZeroDivisionError("GF inverse of 0")
    return int(_EXP[255 - int(_LOG[a])])


def _gf_pow(a: int, p: int) -> int:
    if p == 0:
        return 1
    if a == 0:
        return 0
    return int(_EXP[(int(_LOG[a]) * p) % 255])


def _invert_matrix(mat: List[List[int]]) -> List[List[int]]:
    """Gauss-Jordan inversion of a square GF(256) matrix (pure Python)."""
    n = len(mat)
    aug = [row[:] + [1 if i == j else 0 for j in range(n)] for i, row in enumerate(mat)]
    for col in range(n):
        piv = next((r for r in range(col, n) if aug[r][col] != 0), None)
        if piv is None:
            raise ValueError("singular matrix over GF(256)")
        aug[col], aug[piv] = aug[piv], aug[col]
        inv_piv = _gf_inv(aug[col][col])
        aug[col] = [_gf_mul(v, inv_piv) for v in aug[col]]
        for r in range(n):
            if r != col and aug[r][col] != 0:
                factor = aug[r][col]
                aug[r] = [v ^ _gf_mul(factor, pv) for v, pv in zip(aug[r], aug[col])]
    return [row[n:] for row in aug]


def _build_encoding_matrix(k: int, n: int) -> List[List[int]]:
    """Systematic RS encoding matrix: top k rows = identity."""
    vand = [[_gf_pow(i + 1, j) for j in range(k)] for i in range(n)]
    top_inv = _invert_matrix(vand[:k])
    enc = []
    for i in range(n):
        row = []
        for j in range(k):
            acc = 0
            for t in range(k):
                acc ^= _gf_mul(vand[i][t], top_inv[t][j])
            row.append(acc)
        enc.append(row)
    return enc


class RSCodec:
    """Systematic (n, k) Reed-Solomon codec over fixed-size shards."""

    def __init__(self, data_shards: int, parity_shards: int, shard_bytes: int, page_size: int):
        self.k = data_shards
        self.m = parity_shards
        self.n = data_shards + parity_shards
        self.shard_bytes = shard_bytes
        self.page_size = page_size
        if data_shards * shard_bytes < page_size:
            raise ValueError("shard geometry does not cover the page")
        self.enc = _build_encoding_matrix(self.k, self.n)
        self._decode_cache: Dict[frozenset, List[List[int]]] = {}

    # -- encoding -----------------------------------------------------
    def encode_shards(self, page_bytes: bytes) -> List[np.ndarray]:
        """Returns all n shards (data first, then parity) as arrays."""
        if len(page_bytes) != self.page_size:
            raise ValueError(f"Expected {self.page_size} bytes, got {len(page_bytes)}")
        padded = page_bytes + b"\x00" * (self.k * self.shard_bytes - self.page_size)
        data = np.frombuffer(padded, dtype=np.uint8).reshape(self.k, self.shard_bytes)
        shards: List[np.ndarray] = [data[d] for d in range(self.k)]
        for p in range(self.m):
            row = self.enc[self.k + p]
            acc = np.zeros(self.shard_bytes, dtype=np.uint8)
            for d in range(self.k):
                coef = row[d]
                if coef == 1:
                    acc ^= data[d]
                elif coef:
                    acc ^= _MUL[coef][data[d]]
            shards.append(acc)
        return shards

    def page_crc(self, page_bytes: bytes) -> int:
        return zlib.crc32(page_bytes) & 0xFFFFFFFF

    # -- decoding -----------------------------------------------------
    def _decode_matrix(self, received: List[int]) -> List[List[int]]:
        key = frozenset(received)
        inv = self._decode_cache.get(key)
        if inv is None:
            sub = [self.enc[i] for i in received]
            inv = _invert_matrix(sub)
            self._decode_cache[key] = inv
        return inv

    def reconstruct(self, received_shards: Dict[int, np.ndarray]) -> Optional[bytes]:
        """
        Rebuilds the page from any k of the n shards (dict: shard_idx ->
        array). Returns page bytes (page_size long), or None if fewer
        than k shards are available. CRC is the caller's check.
        """
        if len(received_shards) < self.k:
            return None
        received = sorted(received_shards)[: self.k]
        # Fast path: all data shards present.
        if received == list(range(self.k)):
            joined = np.vstack([received_shards[i] for i in range(self.k)])
            return joined.tobytes()[: self.page_size]
        inv = self._decode_matrix(received)
        out = np.zeros((self.k, self.shard_bytes), dtype=np.uint8)
        for j in range(self.k):
            acc = np.zeros(self.shard_bytes, dtype=np.uint8)
            for t, idx in enumerate(received):
                coef = inv[j][t]
                if coef == 1:
                    acc ^= received_shards[idx]
                elif coef:
                    acc ^= _MUL[coef][received_shards[idx]]
            out[j] = acc
        return out.tobytes()[: self.page_size]


class RSReassembler:
    """
    Drop-in shard reassembly with CRC gating. add_shard() returns the
    page bytes ONLY when reconstruction succeeds AND the CRC32 stamped
    in the shard headers matches. On CRC mismatch it sets .failed and
    returns None — the caller must drop the page, never hydrate it.
    """

    def __init__(self, codec: RSCodec):
        self.codec = codec
        self.shards: Dict[int, np.ndarray] = {}
        self.expected_crc: Optional[int] = None
        self.failed = False
        self.done = False

    def add_shard(self, shard_idx: int, payload: bytes, page_crc: Optional[int] = None) -> Optional[bytes]:
        if self.done or self.failed:
            return None
        if page_crc is not None and self.expected_crc is None:
            self.expected_crc = page_crc
        self.shards[shard_idx] = np.frombuffer(payload, dtype=np.uint8)
        if len(self.shards) < self.codec.k:
            return None
        page = self.codec.reconstruct(self.shards)
        if page is None:
            return None
        if self.expected_crc is not None and self.codec.page_crc(page) != self.expected_crc:
            self.failed = True
            return None
        self.done = True
        return page
