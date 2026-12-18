"""Local test harness. Restrict this process and its children to non-IP sockets."""

import ctypes as c
import errno
import os
import socket
import sys

lib = c.CDLL("libseccomp.so.2")


class Arg(c.Structure):
    _fields_ = [
        ("arg", c.c_uint),
        ("op", c.c_int),
        ("datum_a", c.c_uint64),
        ("datum_b", c.c_uint64),
    ]


lib.seccomp_init.restype = c.c_void_p
lib.seccomp_init.argtypes = [c.c_uint32]
lib.seccomp_rule_add_array.argtypes = [
    c.c_void_p,
    c.c_uint32,
    c.c_int,
    c.c_uint,
    c.POINTER(Arg),
]
lib.seccomp_load.argtypes = [c.c_void_p]
ctx = lib.seccomp_init(0x7FFF0000)
if not ctx:
    raise SystemExit("filter init failed")
nr = lib.seccomp_syscall_resolve_name(b"socket")
for family in (socket.AF_INET, socket.AF_INET6):
    comp = Arg(0, 4, family, 0)
    if (
        lib.seccomp_rule_add_array(ctx, 0x50000 | errno.EPERM, nr, 1, c.byref(comp))
        != 0
    ):
        raise SystemExit("filter rule failed")
if lib.seccomp_load(ctx) != 0:
    raise SystemExit("filter load failed")
for family in (socket.AF_INET, socket.AF_INET6):
    try:
        s = socket.socket(family)
    except PermissionError:
        continue
    raise SystemExit("network filter ineffective")
print(
    "PASS AF_INET and AF_INET6 socket creation blocked for this process tree",
    flush=True,
)
os.execv(sys.executable, [sys.executable, "-I", *sys.argv[1:]])
