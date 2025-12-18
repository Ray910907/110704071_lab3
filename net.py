import socket, struct, json

MAX_LEN = 50 * 1024 * 1024

def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data

def send_frame(sock: socket.socket, payload: bytes) -> bool:
    if payload is None:
        return False
    if len(payload) == 0 or len(payload) > MAX_LEN:
        return False
    hdr = struct.pack("!I", len(payload))
    try:
        sock.sendall(hdr + payload)
        return True
    except:
        return False

def recv_frame(sock: socket.socket) -> bytes | None:
    hdr = recv_exact(sock, 4)
    if not hdr:
        return None
    (length,) = struct.unpack("!I", hdr)
    if length == 0 or length > MAX_LEN:
        return None
    return recv_exact(sock, length)

def send_json(sock: socket.socket, obj: dict) -> bool:
    return send_frame(sock, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

def recv_json(sock: socket.socket) -> dict | None:
    b = recv_frame(sock)
    if b is None:
        return None
    try:
        return json.loads(b.decode("utf-8"))
    except:
        return None
