"""Pure-Python Ed25519 (RFC 8032), stdlib-only reference implementation.

``public_key(seed32)``, ``sign(seed32, msg)`` and ``verify(pub32, msg, sig64)``
implement PureEdDSA over edwards25519. Verification is the normative offline
check for receipt v1: it depends only on ``hashlib.sha512`` and integer
arithmetic.

Signing caveat: this reference implementation is not constant-time and is
meant for tests and offline tooling. Production signers should use the
optional ``receipts-ed25519`` extra (the ``cryptography`` package); the
receipt module selects it lazily when installed. Verification handles only
public data and stays pure-Python everywhere.

The formulas follow RFC 8032 §5.1 and §6 (extended coordinates, cofactor
verification [8][S]B = [8]R + [8][k]A).
"""
from __future__ import annotations

import hashlib

P = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493
D = (-121665 * pow(121666, P - 2, P)) % P
SQRT_M1 = pow(2, (P - 1) // 4, P)

# Extended homogeneous coordinates (X, Y, Z, T), x = X/Z, y = Y/Z, xy = T/Z.
Point = tuple[int, int, int, int]
IDENTITY: Point = (0, 1, 1, 0)


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def _sha512_mod_l(data: bytes) -> int:
    return int.from_bytes(_sha512(data), "little") % L


def _point_add(p: Point, q: Point) -> Point:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % P
    b = ((y1 + x1) * (y2 + x2)) % P
    c = (2 * t1 * t2 * D) % P
    d = (2 * z1 * z2) % P
    e, f, g, h = b - a, d - c, d + c, b + a
    return ((e * f) % P, (g * h) % P, (f * g) % P, (e * h) % P)


def _point_mul(scalar: int, point: Point) -> Point:
    result = IDENTITY
    addend = point
    while scalar > 0:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        scalar >>= 1
    return result


def _point_equal(p: Point, q: Point) -> bool:
    x1, y1, z1, _t1 = p
    x2, y2, z2, _t2 = q
    return (x1 * z2 - x2 * z1) % P == 0 and (y1 * z2 - y2 * z1) % P == 0


def _recover_x(y: int, sign: int) -> int | None:
    if y >= P:
        return None
    x2 = ((y * y - 1) * pow(D * y * y + 1, P - 2, P)) % P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (P + 3) // 8, P)
    if (x * x - x2) % P != 0:
        x = (x * SQRT_M1) % P
    if (x * x - x2) % P != 0:
        return None
    if (x & 1) != sign:
        x = P - x
    return x


_GY = (4 * pow(5, P - 2, P)) % P
_GX = _recover_x(_GY, 0)
BASE: Point = (_GX, _GY, 1, (_GX * _GY) % P)


def _point_compress(point: Point) -> bytes:
    x, y, z, _t = point
    zinv = pow(z, P - 2, P)
    ax = (x * zinv) % P
    ay = (y * zinv) % P
    return int.to_bytes(ay | ((ax & 1) << 255), 32, "little")


def _point_decompress(data: bytes) -> Point | None:
    if len(data) != 32:
        return None
    raw = int.from_bytes(data, "little")
    sign = raw >> 255
    y = raw & ((1 << 255) - 1)
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % P)


def _check_seed(seed: bytes) -> bytes:
    if not isinstance(seed, (bytes, bytearray)):
        raise TypeError("seed must be bytes")
    seed = bytes(seed)
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be exactly 32 bytes")
    return seed


def _secret_expand(seed: bytes) -> tuple[int, bytes]:
    digest = _sha512(seed)
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return scalar, digest[32:]


def public_key(seed32: bytes) -> bytes:
    """Derive the 32-byte Ed25519 public key from a 32-byte seed."""
    seed = _check_seed(seed32)
    scalar, _prefix = _secret_expand(seed)
    return _point_compress(_point_mul(scalar, BASE))


def sign(seed32: bytes, msg: bytes) -> bytes:
    """Return the 64-byte Ed25519 signature of ``msg`` under ``seed32``."""
    seed = _check_seed(seed32)
    if not isinstance(msg, (bytes, bytearray)):
        raise TypeError("message must be bytes")
    msg = bytes(msg)
    scalar, prefix = _secret_expand(seed)
    public = _point_compress(_point_mul(scalar, BASE))
    r = _sha512_mod_l(prefix + msg)
    encoded_r = _point_compress(_point_mul(r, BASE))
    k = _sha512_mod_l(encoded_r + public + msg)
    s = (r + k * scalar) % L
    return encoded_r + int.to_bytes(s, 32, "little")


def verify(pub32: bytes, msg: bytes, sig64: bytes) -> bool:
    """Verify an Ed25519 signature; malformed inputs return ``False``."""
    if not isinstance(pub32, (bytes, bytearray)):
        return False
    if not isinstance(sig64, (bytes, bytearray)):
        return False
    if not isinstance(msg, (bytes, bytearray)):
        return False
    pub = bytes(pub32)
    sig = bytes(sig64)
    msg = bytes(msg)
    if len(pub) != 32 or len(sig) != 64:
        return False
    point_a = _point_decompress(pub)
    if point_a is None:
        return False
    encoded_r = sig[:32]
    point_r = _point_decompress(encoded_r)
    if point_r is None:
        return False
    s = int.from_bytes(sig[32:], "little")
    if s >= L:
        return False
    k = _sha512_mod_l(encoded_r + pub + msg)
    s_b = _point_mul(s, BASE)
    k_a = _point_mul(k, point_a)
    # RFC 8032 §5.1.7 cofactor check: [8][S]B = [8]R + [8][k]A.
    lhs = _point_mul(8, s_b)
    rhs = _point_mul(8, _point_add(point_r, k_a))
    return _point_equal(lhs, rhs)
