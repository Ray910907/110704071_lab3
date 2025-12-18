import os, sys, json, zipfile, subprocess, threading, queue, time, signal, atexit
from pathlib import Path
import socket
import shutil

from net import send_json, recv_json, send_frame, recv_frame

SERVER_HOST = "140.113.17.12"
SERVER_PORT = 40001

PLAYER_ID = None
BASE_DIR = None
CURRENT_ROOM = None

IN_GAME = False
ROOM_STATE = "idle"
GAME_RUNNING = threading.Event()


# TCP Lobby connection (like earlier model)
class LobbyConn(threading.Thread):
    def __init__(self, host, port, inbound: queue.Queue):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.inbound = inbound
        self.sock = None
        self.running = True

        self.expect_blob = False
        self.expect_size = 0
    
    def send(self, obj: dict):
        if self.sock:
            send_json(self.sock, obj)

    def run(self):
        while self.running:
            try:
                self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.sock.connect((self.host, self.port))
                break
            except:
                time.sleep(0.5)

        while self.running:
            if not self.expect_blob:
                msg = recv_json(self.sock)
                if msg is None:
                    break

                if msg.get("type") == "DOWNLOAD_INIT_RESP" and msg.get("status") == "OK":
                    self.expect_blob = True
                    self.expect_size = msg.get("size", 0)
                    self.inbound.put(msg)
                else:
                    self.inbound.put(msg)
            else:
                blob = recv_frame(self.sock)
                if blob is None:
                    break
                self.inbound.put({
                    "type": "DOWNLOAD_BLOB",
                    "data": blob
                })
                self.expect_blob = False


# lifecycle cleanup
def on_exit():
    global CURRENT_ROOM
    try:
        if CURRENT_ROOM:
            lobby.send({"type":"ROOM_LEAVE","room_id":CURRENT_ROOM})
            CURRENT_ROOM = None
    except:
        pass

def handle_signal(sig, frame):
    on_exit()
    sys.exit(0)

signal.signal(signal.SIGINT, handle_signal)
signal.signal(signal.SIGTERM, handle_signal)
atexit.register(on_exit)


# helpers
def has_version(game_id, version):
    return os.path.isdir(os.path.join(BASE_DIR, game_id, f"v{version}"))

def local_versions(game_id):
    path = os.path.join(BASE_DIR, game_id)
    if not os.path.isdir(path):
        return []
    out = []
    for v in os.listdir(path):
        if v.startswith("v"):
            try: out.append(int(v[1:]))
            except: pass
    return sorted(out)

def download_game(game_id, version):
    game_dir = Path(BASE_DIR) / game_id / f"v{version}"
    game_dir.mkdir(parents=True, exist_ok=True)

    lobby.send({"type":"DOWNLOAD_INIT","game_id":game_id,"version":version})

    resp = inbound.get()
    if resp.get("type") != "DOWNLOAD_INIT_RESP" or resp.get("status") != "OK":
        print("下載失敗")
        return False

    blob_msg = inbound.get()
    if blob_msg.get("type") != "DOWNLOAD_BLOB":
        print("下載失敗")
        return False

    blob = blob_msg["data"]

    zip_path = game_dir / "game.zip"
    zip_path.write_bytes(blob)

    try:
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(game_dir)
    except zipfile.BadZipFile:
        print("ZIP 損毀")
        return False

    print("下載完成")
    return True

def uninstall_game(game_id):
    game_path = Path(BASE_DIR) / game_id
    if not game_path.exists():
        print("尚未下載此遊戲")
        return

    confirm = input(f"確定要卸載 {game_id}？(y/N): ").strip().lower()
    if confirm != "y":
        print("已取消卸載")
        return

    try:
        shutil.rmtree(game_path)
        print(f"已卸載遊戲 {game_id}")
    except Exception as e:
        print("卸載失敗：", e)

def launch_game_client(start_info):
    global IN_GAME

    game_id = start_info["game_id"]
    version = start_info["version"]
    host = start_info["server"]["host"]
    port = start_info["server"]["port"]

    game_dir = Path(BASE_DIR) / game_id / f"v{version}"
    spec = json.loads((game_dir / "game.json").read_text())
    entry = spec["entry"]["client"]

    cmd = [sys.executable, entry["cmd"]]
    for a in entry.get("args", []):
        cmd.append(a.format(host=host, port=port))

    IN_GAME = True
    print("[Lobby] 遊戲進行中，Lobby 暫停操作...")

    p = subprocess.Popen(cmd, cwd=str(game_dir))
    ret = p.wait()
    IN_GAME = False
    print("[Lobby] 遊戲結束，返回大廳選單。")

    lobby.send({
        "type": "GAME_CLIENT_EXIT",
        "room_id": CURRENT_ROOM,
        "returncode": ret
    })


# login flow via TCP
def login_flow():
    while True:
        print("\n=== Player 登入 ===")
        print("1. 註冊")
        print("2. 登入")
        print("0. 離開")
        c = input("選擇: ").strip()
        if c == "0":
            sys.exit(0)

        username = input("帳號: ").strip()
        password = input("密碼: ").strip()

        if c == "1":
            lobby.send({"type":"AUTH_REGISTER","role":"player","username":username,"password":password})
        else:
            lobby.send({"type":"AUTH_LOGIN","role":"player","username":username,"password":password})

        resp = inbound.get()
        if resp.get("status") == "OK":
            if resp["type"] == "AUTH_LOGIN_RESP":
                print("登入成功（若同帳號已登入，舊連線會被踢）")
                return username
            else:
                print("註冊成功，請再登入")
        else:
            print("失敗：", resp.get("error") or resp.get("message"))

# menus
def pump_inbound():
    global CURRENT_ROOM, ROOM_STATE

    while not inbound.empty():
        msg = inbound.get_nowait()
        t = msg.get("type")

        if t and t.endswith("_RESP"):
            inbound.put(msg)
            return

        if t == "GAME_START":
            ROOM_STATE = "playing"
            GAME_RUNNING.set()

            print("\n[Lobby PUSH] GAME_START, launching game client...")
            launch_game_client(msg)

            GAME_RUNNING.clear()


        elif t == "ROOM_START_RESP":
            if msg.get("status") != "OK":
                ROOM_STATE = "idle"
                print("無法開始遊戲：", msg.get("error") or msg.get("reason"))

        elif t == "ROOM_CLOSED":
            print(f"\n[Lobby PUSH] 房間被關閉：{msg.get('room_id')} reason={msg.get('reason')}")
            CURRENT_ROOM = None
            ROOM_STATE = "idle"

        elif t == "DOWNLOAD_DONE":
            print("\n[Lobby PUSH] 下載完成")

        else:
            print("\n[PUSH]", msg)


def store_menu():
    lobby.send({"type":"STORE_LIST"})
    while True:
        resp = inbound.get()
        if resp.get("type") == "STORE_LIST_RESP":
            break
    games = resp.get("games", {})
    print("\n=== 遊戲商城 ===")
    for gid, g in games.items():
        print(f"- {gid}: {g['name']} (v{g['latest_version']})")

    gid = input("輸入遊戲 ID 查看（0 離開）: ").strip()
    if gid == "0":
        return

    lobby.send({"type":"STORE_DETAIL","game_id":gid})
    d = inbound.get()
    if d.get("status") != "OK":
        print("找不到遊戲")
        return
    g = d["game"]
    latest = g["latest_version"]
    locals_ = local_versions(gid)

    print(f"""
=== 遊戲資訊 ===
名稱: {g['name']}
作者: {g['developer']}
版本: v{latest}
評分: {g.get('rating')}
評論數: {g.get('review_count')}
""")
    
    reviews = g.get("reviews", {})

    print("\n=== 玩家評論 ===")
    if not reviews:
        print("（目前尚無評論）")
    else:
        for user, r in reviews.items():
            print(f"- {user}：{r['score']} 分")
            if r.get("comment"):
                print(f"  「{r['comment']}」")


    if not locals_:
        print("[尚未下載]")
        print("3. 下載")
    elif max(locals_) < latest:
        print("[有更新]")
        print("3. 更新")
        print("4. 卸載")
    else:
        print("[已下載]")
        print("3. 卸載")

    print("1. 評分與留言")
    print("2. 返回商城")
    print("3. 刷新頁面")

    c = input("選擇: ").strip()
    if c == "3":
        if not locals_ or max(locals_) < latest:
            download_game(gid, latest)
        else:
            uninstall_game(gid)
    elif c == "4" and max(locals_) < latest:
        uninstall_game(gid)
    elif c == "1":
        review_menu(gid)
    elif c == "2":
        store_menu()
    else:
        print("無效指令")


def review_menu(game_id):
    try:
        score = int(input("評分 (1-5): ").strip())
    except:
        print("分數需為數字")
        return
    comment = input("留言: ")
    lobby.send({"type":"REVIEW_POST","game_id":game_id,"score":score,"comment":comment})
    resp = inbound.get()
    if resp.get("status") == "OK":
        print("已送出")
    else:
        print("失敗：", resp.get("error"))

def list_rooms_menu():
    global CURRENT_ROOM
    lobby.send({"type":"ROOM_LIST"})
    resp = inbound.get()
    if resp.get("status") != "OK":
        print("無法取得房間列表")
        return
    rooms = resp.get("rooms", {})
    if not rooms:
        print("（目前沒有任何房間）")
        return

    print("\n=== 現有房間 ===")
    room_ids = list(rooms.keys())
    for i, rid in enumerate(room_ids, 1):
        r = rooms[rid]
        players = ", ".join(r.get("players", []))
        print(f"{i}. {rid} | {r.get('status')} | host={r.get('host')} | 玩家[{players}]")

    print("0. 返回")
    choice = input("選擇要加入的房間編號: ").strip()
    if choice == "0":
        return
    try:
        idx = int(choice) - 1
        room_id = room_ids[idx]
    except:
        print("無效選擇")
        return

    lobby.send({"type":"ROOM_JOIN","room_id":room_id})
    j = inbound.get()
    if j.get("status") != "OK":
        print("加入房間失敗：", j.get("error"))
        return
    CURRENT_ROOM = room_id
    room_menu(room_id)

def show_online_players():
    lobby.send({"type":"PLAYER_ONLINE"})
    resp = inbound.get()
    if resp.get("status") != "OK":
        print("無法取得上線玩家")
        return
    print("\n=== 上線玩家 ===")
    for p in resp.get("players", []):
        print("-", p)

def play_game_flow():
    
    lobby.send({"type":"STORE_LIST"})
    while True:
        resp = inbound.get()
        if resp.get("type") == "STORE_LIST_RESP":
            break
    games = resp.get("games", {}) if resp.get("status") == "OK" else {}
    if not games:
        print("目前沒有可遊玩的遊戲")
        return

    game_ids = list(games.keys())
    print("\n=== 選擇要遊玩的遊戲 ===")
    for i, gid in enumerate(game_ids, 1):
        print(f"{i}. {games[gid]['name']}")

    print("0. 返回")
    c = input("選擇: ").strip()
    if c == "0":
        return
    try:
        idx = int(c) - 1
        game_id = game_ids[idx]
    except:
        print("無效選擇")
        return

    lobby.send({"type":"ROOM_CREATE","game_id":game_id})
    r = inbound.get()
    if r.get("status") != "OK":
        print("建立房間失敗：", r.get("error"))
        return
    room_id = r["room_id"]
    print(f"已建立房間 {room_id}")
    global CURRENT_ROOM
    CURRENT_ROOM = room_id
    room_menu(room_id)

def start_room(room_id):
    global ROOM_STATE
    if ROOM_STATE != "idle":
        print("房間狀態異常，無法開始")
        return

    lobby.send({"type":"ROOM_START","room_id":room_id})
    ROOM_STATE = "starting"
    print("等待 GAME_START push...")


def leave_room(room_id):
    lobby.send({"type":"ROOM_LEAVE","room_id":room_id})
    resp = inbound.get()
    if resp.get("status") != "OK":
        print("離開房間失敗：", resp.get("error"))

def room_menu(room_id):
    global CURRENT_ROOM, ROOM_STATE

    while True:
        if GAME_RUNNING.is_set():
            time.sleep(0.5)
            continue

        pump_inbound()

        if ROOM_STATE == "starting":
            print("\n（遊戲啟動中，請等待...）")
            time.sleep(0.5)
            continue

        print(f"""
=== 房間 {room_id} ===
1. 開始遊玩
2. 刷新頁面
0. 離開
""")
        c = input("選擇: ").strip()

        if c == "1":
            start_room(room_id)
            continue
        elif c == "2":
            continue
        elif c == "0":
            leave_room(room_id)
            CURRENT_ROOM = None
            ROOM_STATE = "idle"
            return



def lobby_menu():
    while True:
        if IN_GAME:
            time.sleep(0.2)
            continue
        pump_inbound()
        print("""
=== 遊戲平台主選單 ===
1. 瀏覽遊戲商城
2. 遊玩遊戲
3. 查看現有房間
4. 查看上線玩家
0. 離開
""")
        c = input("選擇: ").strip()
        if c == "1":
            store_menu()
        elif c == "2":
            play_game_flow()
        elif c == "3":
            list_rooms_menu()
        elif c == "4":
            show_online_players()
        elif c == "0":
            lobby.send({"type":"AUTH_LOGOUT"})
            break

if __name__ == "__main__":
    inbound = queue.Queue()
    lobby = LobbyConn(SERVER_HOST, SERVER_PORT, inbound)
    lobby.start()
    
    while(True):
        PLAYER_ID = login_flow()
        BASE_DIR = f"downloads/{PLAYER_ID}"
        os.makedirs(BASE_DIR, exist_ok=True)

        lobby_menu()
