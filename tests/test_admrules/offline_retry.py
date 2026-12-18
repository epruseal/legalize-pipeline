"""Run one retry phase only after the Linux network guards are active."""

import ctypes
import errno
import socket
import sys
from pathlib import Path


def block_network():
    lib = ctypes.CDLL('libseccomp.so.2')
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x7fff0000))  # SCMP_ACT_ALLOW
    if not ctx.value:
        raise RuntimeError('Cannot initialize the socket guard')
    try:
        for name in (b'socket', b'connect', b'sendto', b'sendmsg', b'sendmmsg', b'io_uring_setup'):
            nr = lib.seccomp_syscall_resolve_name(name)
            if nr < 0 or lib.seccomp_rule_add(ctx, 0x50000 | errno.EPERM, nr, 0) != 0:
                raise RuntimeError(f'Cannot block {name!r}')
        if lib.seccomp_load(ctx) != 0:
            raise RuntimeError('Cannot load the socket guard')
    finally:
        lib.seccomp_release(ctx)

    def deny(*args, **kwargs):
        raise PermissionError('DNS denied')

    for name in ('getaddrinfo', 'gethostbyname', 'gethostbyname_ex', 'gethostbyaddr', 'getnameinfo'):
        setattr(socket, name, deny)
    try:
        with socket.socket():
            raise RuntimeError('Socket guard inactive')
    except PermissionError as exc:
        if exc.errno != errno.EPERM:
            raise
    if socket.getaddrinfo is not deny:
        raise RuntimeError('DNS guard inactive')
    print('Retry child: socket and DNS denied', flush=True)


def main():
    block_network()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tests.test_admrules.test_isolated_retry import attempt
    attempt(Path(sys.argv[1]), sys.argv[2])


if __name__ == '__main__':
    main()
