import json
import struct
from . import MAX_FRAME


def recv_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        piece = sock.recv(size - len(data))
        if not piece:
            raise EOFError("Bridge connection closed before frame completed.")
        data.extend(piece)
    return bytes(data)


def receive(sock):
    size = struct.unpack("!I", recv_exact(sock, 4))[0]
    if size == 0 or size > MAX_FRAME:
        raise ValueError("Invalid bridge frame size.")
    return json.loads(recv_exact(sock, size).decode("utf-8"))


def send(sock, value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_FRAME:
        raise ValueError("Bridge output exceeds frame limit; narrow the query.")
    sock.sendall(struct.pack("!I", len(data)) + data)
