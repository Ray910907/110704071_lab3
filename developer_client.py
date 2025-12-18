#!/usr/bin/env python3
# tcp_developer_client.py
import os, sys, socket, queue, threading, time
from pathlib import Path

from net import send_json, recv_json, send_frame, recv_frame
from make_gamefile import check_and_rebuild_zip

SERVER_HOST = "140.113.17.12"
SERVER_PORT = 40001

def wait_resp(expect_type: str): 
    while True: 
        msg = inbound.get() 
        if msg.get("type") == expect_type: 
            return msg

class Conn(threading.Thread):
    def __init__(self, host, port, inbound: queue.Queue):
        super().__init__(daemon=True)
        self.host = host; self.port = port
        self.inbound = inbound
        self.sock = None
    def run(self):
        while True:
            try:
                self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.sock.connect((self.host, self.port))
                break
            except:
                time.sleep(0.5)
        while True:
            msg = recv_json(self.sock)
            if msg is None:
                break
            self.inbound.put(msg)
    def send(self, obj: dict):
        send_json(self.sock, obj)

def store_menu_dev():
    while True:
        conn.send({"type": "STORE_LIST"})
        resp = wait_resp("STORE_LIST_RESP")
        if resp.get("status") != "OK":
            print("無法取得商城列表：", resp.get("error"))
            return

        games = resp.get("games", {})
        print("\n=== 遊戲商城 ===")
        if not games:
            print("（目前沒有上架遊戲）")
            return

        for gid, g in games.items():
            print(f"- {gid}: {g['name']} (v{g['latest_version']})")

        gid = input("輸入遊戲 ID 查看（0 離開 / r 刷新）: ").strip()
        if gid == "0":
            return
        if gid.lower() == "r":
            continue

        conn.send({"type": "STORE_DETAIL", "game_id": gid})
        d = wait_resp("STORE_DETAIL_RESP")
        if d.get("status") != "OK":
            print("找不到遊戲：", d.get("error"))
            continue

        g = d["game"]
        print(f"""
=== 遊戲資訊 ===
名稱: {g.get('name')}
作者: {g.get('developer')}
版本: v{g.get('latest_version')}
評分: {g.get('rating')}
評論數: {g.get('review_count')}
""")

        reviews = g.get("reviews", {})
        print("=== 玩家評論 ===")
        if not reviews:
            print("（目前尚無評論）")
        else:
            for user, r in reviews.items():
                print(f"- {user}：{r.get('score')} 分")
                if r.get("comment"):
                    print(f"  「{r.get('comment')}」")

        input("\n按 Enter 回商城...")

def login_flow():
    while True:
        print("\n=== Developer 登入 ===")
        print("1. 註冊")
        print("2. 登入")
        print("0. 離開")
        c = input("選擇: ").strip()
        if c == "0":
            sys.exit(0)
        username = input("帳號: ").strip()
        password = input("密碼: ").strip()

        if c == "1":
            conn.send({"type":"AUTH_REGISTER","role":"developer","username":username,"password":password})
            resp = inbound.get()
            if resp.get("status") == "OK":
                print("註冊成功，請再登入")
            else:
                print("失敗：", resp.get("error"))
        else:
            conn.send({"type":"AUTH_LOGIN","role":"developer","username":username,"password":password})
            resp = inbound.get()
            if resp.get("status") == "OK":
                print("登入成功（若同帳號已登入，舊連線會被踢）")
                return username
            else:
                print("失敗：", resp.get("error"))

def update_game_menu(dev_id):
    print("\n==== 更新遊戲 ====")
    print("1. 更新遊戲名")
    print("2. 更新遊戲內容")
    print("3. 更新人數上限")
    print("4. 更新檔案（升級版本）")
    print("0. 返回")

    game_id = input("game_id: ").strip()
    if not game_id:
        return

    pending = {}

    while True:
        c = input("選擇: ").strip()
        if c == "0":
            return

        elif c == "1":
            pending["name"] = input("新遊戲名: ").strip()
            print("（已暫存，需更新檔案才會真正套用）")

        elif c == "2":
            pending["description"] = input("新遊戲內容: ").strip()
            print("（已暫存，需更新檔案才會真正套用）")

        elif c == "3":
            try:
                pending["max_players"] = int(input("新人數上限: ").strip())
                print("（已暫存，需更新檔案才會真正套用）")
            except:
                print("人數需為數字")

        elif c == "4":
            zip_path = Path(input("請輸入新遊戲 zip 路徑: ").strip())
            if not zip_path.is_file():
                print("找不到 zip")
                return

            ok, result = check_and_rebuild_zip(zip_path)
            if not ok:
                print(result)
                return

            checked_zip = result
            data = checked_zip.read_bytes()

            conn.send({
                "type": "DEV_UPLOAD_INIT",
                "game_id": game_id,
                "name": pending.get("name", ""),
                "description": pending.get("description", ""),
                "max_players": pending.get("max_players", 2),
                "size": len(data)
            })
            resp = inbound.get()
            if resp.get("status") != "OK":
                print("更新失敗：", resp.get("error"))
                return

            version = resp.get("version")
            send_frame(conn.sock, data)
            done = inbound.get()
            if done.get("status") == "OK":
                print(f"更新成功：{game_id} v{version}")
            else:
                print("更新失敗：", done.get("error"))
            return

        else:
            print("無效選項")


def upload_game(dev_id):
    print(f"\n=== '上架新遊戲' ===")
    game_id = input("game_id: ").strip()
    name = input("name: ").strip()
    description = input("description (可空白): ").strip()
    try:
        max_players = int(input("max_players (default=2): ").strip() or "2")
    except:
        print("max_players 需為數字")
        return

    print("zip檔中不能有和zip檔同名之資料夾")
    print("所有程式檔案皆必須為.py檔")
    print("必須要有一個server.py和client.py，其他帶有其名的檔案不能出現")
    zip_path = Path(input("請輸入遊戲 zip 路徑: ").strip())
    if not zip_path.is_file():
        print("找不到 zip 檔")
        return

    ok, result = check_and_rebuild_zip(zip_path)
    if not ok:
        print(result)   # 不符合規定
        return

    checked_zip = result
    print(f"已自動產生符合規定的遊戲檔：{checked_zip.name}")

    data = checked_zip.read_bytes()

    conn.send({
        "type":"DEV_UPLOAD_INIT",
        "game_id": game_id,
        "name": name,
        "description": description,
        "game_type": gtype,
        "max_players": max_players,
        "size": len(data)
    })
    resp = inbound.get()
    if resp.get("status") != "OK":
        print("上傳失敗：", resp.get("error"))
        return
    version = resp.get("version")
    # send raw zip bytes frame
    send_frame(conn.sock, data)
    done = inbound.get()
    if done.get("status") == "OK":
        print(f"上傳成功：{game_id} v{version}")
    else:
        print("上傳失敗：", done.get("error"))

def remove_game(dev_id):
    game_id = input("game_id: ").strip()
    conn.send({"type":"DEV_REMOVE","game_id":game_id})
    resp = inbound.get()
    if resp.get("status") == "OK":
        print("下架成功")
    else:
        print("下架失敗：", resp.get("error"))

def list_store():
    conn.send({"type":"STORE_LIST"})
    resp = inbound.get()
    if resp.get("status") != "OK":
        print("無法取得商城列表")
        return
    games = resp.get("games", {})
    if not games:
        print("（目前沒有上架遊戲）")
        return
    print("\n=== 商城遊戲列表 ===")
    for gid, g in games.items():
        print(f"- {gid}: {g['name']} (v{g['latest_version']})")

def main():
    print("=== Developer Client (TCP) ===")
    while True:
        dev_id = login_flow()
        while True:
            print("\n=== Developer 主選單 ===")
            print("1. 上架新遊戲 (D1)")
            print("2. 更新遊戲版本 (D2)")
            print("3. 下架遊戲 (D3)")
            print("4. 查看商城列表")
            print("0. 登出")
            c = input("請選擇功能: ").strip()
            if c == "1":
                upload_game(dev_id)
            elif c == "2":
                update_game_menu(dev_id)
            elif c == "3":
                remove_game(dev_id)
            elif c == "4":
                store_menu_dev()
            elif c == "0":
                conn.send({"type":"AUTH_LOGOUT"})
                break
            else:
                print("無效選項")

if __name__ == "__main__":
    inbound = queue.Queue()
    conn = Conn(SERVER_HOST, SERVER_PORT, inbound)
    conn.start()
    main()
