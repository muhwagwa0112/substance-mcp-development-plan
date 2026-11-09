import json
import struct
from . import MAX_FRAME


def _read(sock, size):
    data = bytearray()
    while len(data) < size:
        block = sock.recv(size - len(data))
        if not block:
            raise EOFError("Bridge connection closed before frame completion.")
        data.extend(block)
    return bytes(data)


def _invalid_constant(value):
    raise ValueError("Non-finite JSON number: " + value)


def receive(sock):
    size = struct.unpack("!I", _read(sock, 4))[0]
    if not 0 < size <= MAX_FRAME:
        raise ValueError("Invalid bridge frame size.")
    return json.loads(_read(sock, size).decode("utf-8"), parse_constant=_invalid_constant)


def send(sock, value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if not 0 < len(data) <= MAX_FRAME:
        raise ValueError("Bridge output exceeds its frame limit; narrow the query.")
    sock.sendall(struct.pack("!I", len(data)) + data)
