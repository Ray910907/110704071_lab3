import os, json, shutil, zipfile, threading, socket, subprocess, signal, time
from datetime import datetime
from pathlib import Path

from net import send_json, recv_json, send_frame, recv_frame

DATA_DIR = Path("server_data")
VERSIONS_DIR = Path("versions")

GAMES_FILE = DATA_DIR / "games.json"
ROOMS_FILE = DATA_DIR / "rooms.json"
REVIEWS_FILE = DATA_DIR / "reviews.json"
PLAYERS_FILE = DATA_DIR / "players.json"
DEVS_FILE = DATA_DIR / "developers.json"

LOCK = threading.Lock()

USED_PORTS = set()
PORT_RANGE = range(15000, 20000)

def ensure_dirs():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
    for p, default in [
        (GAMES_FILE, {}),
        (ROOMS_FILE, {}),
        (REVIEWS_FILE, {}),
        (PLAYERS_FILE, {}),
        (DEVS_FILE, {}),
    ]:
        if not p.exists():
            p.write_text(json.dumps(default, ensure_ascii=False, indent=2), encoding="utf-8")

def load_json(path: Path) -> dict:
    with LOCK:
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except:
            return {}

def save_json(path: Path, data: dict):
    with LOCK:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def load_users(role: str) -> dict:
    return load_json(PLAYERS_FILE if role == "player" else DEVS_FILE)

def save_users(role: str, users: dict):
    save_json(PLAYERS_FILE if role == "player" else DEVS_FILE, users)

def load_games(): return load_json(GAMES_FILE)
def save_games(g): save_json(GAMES_FILE, g)
def load_rooms(): return load_json(ROOMS_FILE)
def save_rooms(r): save_json(ROOMS_FILE, r)
def load_reviews(): return load_json(REVIEWS_FILE)
def save_reviews(r): save_json(REVIEWS_FILE, r)

def allocate_port():
    with LOCK:
        for p in PORT_RANGE:
            if p not in USED_PORTS:
                USED_PORTS.add(p)
                return p
    return None

def release_port(p: int):
    with LOCK:
        USED_PORTS.discard(p)

def load_game_spec(game_dir: Path):
    spec_path = game_dir / "game.json"
    if not spec_path.exists():
        return None
    try:
        return json.loads(spec_path.read_text(encoding="utf-8"))
    except:
        return None


# Session (in-memory, socket-aware)
# key = f"{role}:{username}" -> {"sock": sock, "addr": addr, "loginAt": iso}
SESSIONS = {}

def session_key(role, username): return f"{role}:{username}"

def close_session(role, username, reason=""):
    k = session_key(role, username)
    s = None
    with LOCK:
        info = SESSIONS.pop(k, None)
        if info:
            s = info.get("sock")
    if s:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except:
            pass
        try:
            s.close()
        except:
            pass

def is_logged_in(role, username):
    with LOCK:
        return session_key(role, username) in SESSIONS

def set_session(role, username, sock, addr):
    k = session_key(role, username)
    with LOCK:
        SESSIONS[k] = {
            "sock": sock,
            "addr": addr,
            "loginAt": datetime.utcnow().isoformat()
        }


def list_online_players():
    with LOCK:
        return [k.split(":", 1)[1] for k in SESSIONS.keys() if k.startswith("player:")]

def push_to(role, username, msg: dict):
    k = session_key(role, username)
    with LOCK:
        info = SESSIONS.get(k)
        sock = info.get("sock") if info else None
    if not sock:
        return False
    return send_json(sock, msg)

# Room helpers
def create_room(game_id: str, host: str):
    games = load_games()
    g = games.get(game_id)
    if not g or not g.get("active", False):
        return None
    rooms = load_rooms()
    room_id = f"room_{len(rooms) + 1}"
    rooms[room_id] = {
        "room_id": room_id,
        "game_id": game_id,
        "host": host,
        "version": g["latest_version"],
        "players": [host],
        "status": "waiting",
        "max_players": int(g.get("max_players", 2)),
        "server": {"host": None, "port": None, "pid": None},
    }
    save_rooms(rooms)
    return room_id

def join_room(room_id: str, player: str):
    rooms = load_rooms()
    room = rooms.get(room_id)
    if not room or room.get("status") != "waiting":
        return False, "room not joinable"
    if player not in room["players"]:
        if len(room["players"]) >= room.get("max_players", 2):
            return False, "room full"
        room["players"].append(player)
    rooms[room_id] = room
    save_rooms(rooms)
    return True, ""

def leave_room(room_id: str, player: str):
    rooms = load_rooms()
    room = rooms.get(room_id)
    if not room:
        return False, "room not found"

    if player in room.get("players", []):
        room["players"].remove(player)

    if player == room.get("host"):
        for u in list(room.get("players", [])):
            push_to("player", u, {"type":"ROOM_CLOSED", "room_id": room_id, "reason":"host_left"})
        server = room.get("server", {})
        pid = server.get("pid")
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except:
                pass
        port = server.get("port")
        if port:
            release_port(int(port))
        rooms.pop(room_id, None)
        save_rooms(rooms)
        return True, ""

    if len(room.get("players", [])) == 0:
        server = room.get("server", {})
        pid = server.get("pid")
        if pid:
            try: os.kill(pid, signal.SIGTERM)
            except: pass
        port = server.get("port")
        if port:
            release_port(int(port))
        rooms.pop(room_id, None)
        save_rooms(rooms)
        return True, ""

    rooms[room_id] = room
    save_rooms(rooms)
    return True, ""

def start_room(room_id: str):
    rooms = load_rooms()
    room = rooms.get(room_id)
    if not room or room.get("status") != "waiting":
        return None, "room not startable"

    game_id = room["game_id"]
    version = room["version"]
    game_dir = VERSIONS_DIR / game_id / f"v{version}"
    spec = load_game_spec(game_dir)
    if not spec:
        return None, "missing game.json"
    port = allocate_port()
    if port is None:
        return None, "no port available"

    entry = spec["entry"]["server"]
    cmd = []
    if entry.get("type") == "binary":
        cmd.append(entry["cmd"])
    else:
        cmd.extend([os.environ.get("PYTHON", "python3"), entry["cmd"]])
    for a in entry.get("args", []):
        cmd.append(a.format(port=port))

    try:
        proc = subprocess.Popen(cmd, cwd=str(game_dir))
    except Exception as e:
        release_port(port)
        return None, f"spawn failed: {e}"

    room["server"] = {"host": "140.113.17.12", "port": port, "pid": proc.pid}
    room["status"] = "playing"
    rooms[room_id] = room
    save_rooms(rooms)

    return {
        "room_id": room_id,
        "game_id": game_id,
        "version": version,
        "server": room["server"],
        "players": room["players"],
    }, ""

# Store helpers
def store_list():
    games = load_games()
    out = {}
    for gid, g in games.items():
        if g.get("active", False):
            out[gid] = {
                "game_id": gid,
                "name": g.get("name"),
                "latest_version": g.get("latest_version"),
                "type": g.get("type"),
                "max_players": g.get("max_players"),
                "developer": g.get("developer"),
            }
    return out

def store_detail(game_id: str):
    games = load_games()
    g = games.get(game_id)
    if not g:
        return None

    reviews = load_reviews().get(game_id, {})

    if reviews:
        avg = sum(r["score"] for r in reviews.values()) / len(reviews)
    else:
        avg = None

    out = dict(g)
    out["rating"] = avg
    out["review_count"] = len(reviews)

    out["reviews"] = reviews

    return out


def unpack_zip(zip_path: Path, extract_dir: Path):
    extract_dir.mkdir(parents=True, exist_ok=True)

    if extract_dir.exists():
        shutil.rmtree(extract_dir)
        extract_dir.mkdir(parents=True, exist_ok=True)
    shutil.unpack_archive(str(zip_path), str(extract_dir))

# Protocol handler
def handle_request(conn: socket.socket, addr, state: dict, req: dict):
    t = req.get("type")
    if t == "AUTH_REGISTER":
        role = req.get("role"); username = req.get("username"); password = req.get("password")
        if role not in ("player","developer") or not username or not password:
            return {"type":"AUTH_REGISTER_RESP","status":"FAIL","error":"invalid input"}
        users = load_users(role)
        if username in users:
            return {"type":"AUTH_REGISTER_RESP","status":"FAIL","error":"username exists"}
        users[username] = {"password": password}
        save_users(role, users)
        return {"type":"AUTH_REGISTER_RESP","status":"OK"}

    if t == "AUTH_LOGIN":
        role = req.get("role"); username = req.get("username"); password = req.get("password")
        if role not in ("player","developer") or not username or not password:
            return {"type":"AUTH_LOGIN_RESP","status":"FAIL","error":"invalid input"}

        users = load_users(role)
        if username not in users or users[username].get("password") != password:
            return {"type":"AUTH_LOGIN_RESP","status":"FAIL","error":"invalid username or password"}

        if is_logged_in(role, username):
            return {
                "type": "AUTH_LOGIN_RESP",
                "status": "FAIL",
                "error": "account already logged in"
            }

        set_session(role, username, conn, addr)
        state["role"] = role
        state["username"] = username
        return {"type":"AUTH_LOGIN_RESP","status":"OK","role":role,"username":username}


    if t == "AUTH_LOGOUT":
        role = state.get("role"); username = state.get("username")
        if role and username:
            close_session(role, username, reason="logout")
        state["role"] = None; state["username"] = None
        return {"type":"AUTH_LOGOUT_RESP","status":"OK"}

    role = state.get("role"); username = state.get("username")
    if not role or not username or not is_logged_in(role, username):
        return {"type": f"{t}_RESP", "status":"FAIL", "error":"not logged in"}

    if t == "STORE_LIST":
        return {"type":"STORE_LIST_RESP","status":"OK","games": store_list()}

    if t == "STORE_DETAIL":
        gid = req.get("game_id")
        d = store_detail(gid)
        if not d:
            return {"type":"STORE_DETAIL_RESP","status":"FAIL","error":"not found"}
        return {"type":"STORE_DETAIL_RESP","status":"OK","game": d}

    if t == "STORE_LATEST":
        gid = req.get("game_id")
        g = load_games().get(gid)
        if not g or not g.get("active", False):
            return {"type":"STORE_LATEST_RESP","status":"FAIL","error":"not found"}
        return {"type":"STORE_LATEST_RESP","status":"OK","game_id":gid,"latest_version": g.get("latest_version")}

    if t == "DEV_REMOVE":
        if role != "developer":
            return {"type":"DEV_REMOVE_RESP","status":"FAIL","error":"permission denied"}
        gid = req.get("game_id")
        if not gid:
            return {"type":"DEV_REMOVE_RESP","status":"FAIL","error":"missing game_id"}
        games = load_games()
        g = games.get(gid)
        if not g:
            return {"type":"DEV_REMOVE_RESP","status":"FAIL","error":"game not found"}
        if g.get("developer") != username:
            return {"type":"DEV_REMOVE_RESP","status":"FAIL","error":"permission denied"}
        g["active"] = False
        games[gid] = g
        save_games(games)
        return {"type":"DEV_REMOVE_RESP","status":"OK"}

    if t == "DEV_UPLOAD_INIT":
        if role != "developer":
            return {"type":"DEV_UPLOAD_INIT_RESP","status":"FAIL","error":"permission denied"}
        gid = req.get("game_id")
        name = req.get("name")
        if not gid or not name:
            return {"type":"DEV_UPLOAD_INIT_RESP","status":"FAIL","error":"missing game_id/name"}
        size = int(req.get("size") or 0)
        if size <= 0 or size > 50*1024*1024:
            return {"type":"DEV_UPLOAD_INIT_RESP","status":"FAIL","error":"bad size"}

        games = load_games()
        g = games.get(gid)
        if not g:
            g = {
                "game_id": gid,
                "name": name,
                "developer": username,
                "description": req.get("description",""),
                "type": req.get("game_type","CLI"),
                "max_players": int(req.get("max_players", 2)),
                "latest_version": 1,
                "active": True,
                "versions": {},
                "played_by": []
            }
            version = 1
        else:
            if g.get("developer") != username:
                return {"type":"DEV_UPLOAD_INIT_RESP","status":"FAIL","error":"permission denied"}
            version = int(g.get("latest_version", 0)) + 1
            g["latest_version"] = version
            g["name"] = name or g.get("name")
            g["description"] = req.get("description", g.get("description",""))
            g["type"] = req.get("game_type", g.get("type","CLI"))
            g["max_players"] = int(req.get("max_players", g.get("max_players",2)))
            g["active"] = True

        send_json(conn, {"type":"DEV_UPLOAD_INIT_RESP","status":"OK","version":version})
        payload = recv_frame(conn)
        if payload is None or len(payload) != size:
            return None

        game_dir = VERSIONS_DIR / gid
        game_dir.mkdir(parents=True, exist_ok=True)
        zip_path = game_dir / f"v{version}.zip"
        zip_path.write_bytes(payload)

        extract_dir = game_dir / f"v{version}"
        try:
            unpack_zip(zip_path, extract_dir)
        except Exception as e:
            try:
                zip_path.unlink(missing_ok=True)
            except:
                pass
            return {"type":"DEV_UPLOAD_DONE","status":"FAIL","error":f"unpack failed: {e}"}

        g["versions"][str(version)] = {"file": str(zip_path)}
        games[gid] = g
        save_games(games)
        return {"type":"DEV_UPLOAD_DONE","status":"OK","game_id":gid,"version":version}

    if t == "DOWNLOAD_INIT":
        gid = req.get("game_id"); version = str(req.get("version"))
        games = load_games()
        g = games.get(gid)
        if not g or not g.get("active", False) or version not in (g.get("versions") or {}):
            return {"type":"DOWNLOAD_INIT_RESP","status":"FAIL","error":"not found"}
        zip_path = Path(g["versions"][version]["file"])
        if not zip_path.exists():
            return {"type":"DOWNLOAD_INIT_RESP","status":"FAIL","error":"file missing"}
        data = zip_path.read_bytes()
        send_json(conn, {"type":"DOWNLOAD_INIT_RESP","status":"OK","size": len(data)})
        send_frame(conn, data)
        return {"type":"DOWNLOAD_DONE","status":"OK"}

    if t == "REVIEW_POST":
        gid = req.get("game_id"); score = req.get("score"); comment = req.get("comment","")
        if not gid or score is None:
            return {"type":"REVIEW_POST_RESP","status":"FAIL","error":"missing field"}
        try:
            score = int(score)
        except:
            return {"type":"REVIEW_POST_RESP","status":"FAIL","error":"bad score"}
        if not (1 <= score <= 5):
            return {"type":"REVIEW_POST_RESP","status":"FAIL","error":"score must be 1-5"}
        games = load_games()
        g = games.get(gid)
        if not g:
            return {"type":"REVIEW_POST_RESP","status":"FAIL","error":"game not found"}
        if username not in g.get("played_by", []):
            return {"type":"REVIEW_POST_RESP","status":"FAIL","error":"player has not played this game"}
        reviews = load_reviews()
        game_reviews = reviews.setdefault(gid, {})
        game_reviews[username] = {"score": score, "comment": comment}
        save_reviews(reviews)
        return {"type":"REVIEW_POST_RESP","status":"OK"}

    if t == "ROOM_LIST":
        rooms = load_rooms()
        public_rooms = {
            rid: {
                "game_id": r.get("game_id"),
                "status": r.get("status"),
                "players": r.get("players", []),
                "host": r.get("host"),
                "max_players": r.get("max_players")
            }
            for rid, r in rooms.items()
        }
        return {"type":"ROOM_LIST_RESP","status":"OK","rooms": public_rooms}

    if t == "PLAYER_ONLINE":
        return {"type":"PLAYER_ONLINE_RESP","status":"OK","players": list_online_players()}

    if t == "ROOM_CREATE":
        if role != "player":
            return {"type":"ROOM_CREATE_RESP","status":"FAIL","error":"permission denied"}
        gid = req.get("game_id")
        if not gid:
            return {"type":"ROOM_CREATE_RESP","status":"FAIL","error":"missing game_id"}
        rid = create_room(gid, username)
        if not rid:
            return {"type":"ROOM_CREATE_RESP","status":"FAIL","error":"cannot create room"}
        state["current_room"] = rid
        return {"type":"ROOM_CREATE_RESP","status":"OK","room_id": rid}

    if t == "ROOM_JOIN":
        if role != "player":
            return {"type":"ROOM_JOIN_RESP","status":"FAIL","error":"permission denied"}
        rid = req.get("room_id")
        if not rid:
            return {"type":"ROOM_JOIN_RESP","status":"FAIL","error":"missing room_id"}
        ok, err = join_room(rid, username)
        if not ok:
            return {"type":"ROOM_JOIN_RESP","status":"FAIL","error": err}
        state["current_room"] = rid
        return {"type":"ROOM_JOIN_RESP","status":"OK","room_id": rid}

    if t == "ROOM_LEAVE":
        if role != "player":
            return {"type":"ROOM_LEAVE_RESP","status":"FAIL","error":"permission denied"}
        rid = req.get("room_id") or state.get("current_room")
        if not rid:
            return {"type":"ROOM_LEAVE_RESP","status":"FAIL","error":"missing room_id"}
        ok, err = leave_room(rid, username)
        state["current_room"] = None
        if not ok:
            return {"type":"ROOM_LEAVE_RESP","status":"FAIL","error": err}
        return {"type":"ROOM_LEAVE_RESP","status":"OK"}

    if t == "ROOM_START":
        rid = req.get("room_id")
        if not rid:
            return {"type":"ROOM_START_RESP","status":"FAIL","error":"missing room_id"}
        rooms = load_rooms()
        room = rooms.get(rid)
        if not room:
            return {"type":"ROOM_START_RESP","status":"FAIL","error":"room not found"}
        if username != room.get("host"):
            return {"type":"ROOM_START_RESP","status":"FAIL","error":"host only"}
        info, err = start_room(rid)
        if not info:
            return {"type":"ROOM_START_RESP","status":"FAIL","error": err}
        
        games = load_games()
        g = games.get(info["game_id"])
        if g:
            played = g.setdefault("played_by", [])
            for p in info.get("players", []):
                if p not in played:
                    played.append(p)
            games[info["game_id"]] = g
            save_games(games)

        for u in info.get("players", []):
            push_to("player", u, {"type":"GAME_START", **info})
        return {"type":"ROOM_START_RESP","status":"OK", **info}
    
    if t == "GAME_CLIENT_EXIT":
        rid = req.get("room_id")
        if not rid:
            return {"type":"GAME_CLIENT_EXIT_RESP","status":"FAIL","error":"missing room_id"}

        rooms = load_rooms()
        room = rooms.get(rid)
        if not room:
            return {"type":"GAME_CLIENT_EXIT_RESP","status":"OK"}

        server = room.get("server", {})
        pid = server.get("pid")
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except:
                pass

        port = server.get("port")
        if port:
            release_port(int(port))

        room["status"] = "waiting"
        room["players"] = []
        room["server"] = {"host": None, "port": None, "pid": None}

        rooms[rid] = room
        save_rooms(rooms)

        return {"type":"GAME_CLIENT_EXIT_RESP","status":"OK"}



    return {"type": f"{t}_RESP", "status":"FAIL", "error":"unknown type"}

    

def cleanup_on_disconnect(state: dict):
    role = state.get("role"); username = state.get("username")
    if role and username:
        with LOCK:
            SESSIONS.pop(session_key(role, username), None)
        if role == "player":
            rid = state.get("current_room")
            if rid:
                leave_room(rid, username)

def client_thread(conn: socket.socket, addr):
    state = {"role": None, "username": None, "current_room": None}
    try:
        while True:
            req = recv_json(conn)
            if req is None:
                break
            resp = handle_request(conn, addr, state, req)
            if resp is None:
                break
            send_json(conn, resp)
    except Exception as e:
        try:
            send_json(conn, {"type":"ERROR","message": str(e)})
        except:
            pass
    finally:
        cleanup_on_disconnect(state)
        try: conn.close()
        except: pass

def serve(host="0.0.0.0", port=40001):
    ensure_dirs()
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.listen(50)
    print(f"[TCP] listening on {host}:{port}")
    while True:
        conn, addr = s.accept()
        threading.Thread(target=client_thread, args=(conn, addr), daemon=True).start()

if __name__ == "__main__":
    serve()
