"""Minimal RFC5389 STUN binding server with source-IP evidence logging.

Every binding request logs its source ip:port - this is the on-wire truth
about which network path the browser's UDP traffic actually takes.
Responds with correct XOR-MAPPED-ADDRESS so srflx gathering completes.
IPv4 only (fixture coverage limitation, stated in the report).
"""
import socket
import struct
import sys
import time

MAGIC = 0x2112A442
BINDING_REQUEST = 0x0001
BINDING_SUCCESS = 0x0101
XOR_MAPPED = 0x0020


def log(msg):
    ms = int(time.time() * 1000) % 1000
    print(f"{time.strftime('%H:%M:%S')}.{ms:03d} {msg}", flush=True)


def xor_mapped_ipv4(port, addr_bytes):
    xport = port ^ (MAGIC >> 16)
    xaddr = bytes(a ^ b for a, b in zip(addr_bytes, struct.pack("!I", MAGIC)))
    val = struct.pack("!BBH", 0, 0x01, xport) + xaddr
    return struct.pack("!HH", XOR_MAPPED, len(val)) + val


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 3478
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", port))
    log(f"stun-server listening on 0.0.0.0:{port}")
    while True:
        try:
            data, src = sock.recvfrom(2048)
        except OSError:
            continue
        if len(data) < 20:
            log(f"NONSTUN-short src={src[0]}:{src[1]} len={len(data)}")
            continue
        mtype, mlen, cookie = struct.unpack("!HHI", data[:8])
        if cookie != MAGIC:
            log(f"NONSTUN-badcookie src={src[0]}:{src[1]} type=0x{mtype:04x} len={len(data)}")
            continue
        txn = data[8:20]
        if mtype == BINDING_REQUEST:
            log(f"BINDING-REQ src={src[0]}:{src[1]} txn={txn.hex()}")
            try:
                attrs = xor_mapped_ipv4(src[1], socket.inet_aton(src[0]))
                resp = struct.pack("!HHI", BINDING_SUCCESS, len(attrs), MAGIC) + txn + attrs
                sock.sendto(resp, src)
            except OSError as exc:
                log(f"RESPONSE-ERROR src={src[0]}:{src[1]} err={exc}")
        else:
            log(f"STUN-other type=0x{mtype:04x} src={src[0]}:{src[1]}")


if __name__ == "__main__":
    main()
