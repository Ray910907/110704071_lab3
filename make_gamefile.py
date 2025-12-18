import json
import zipfile
import tempfile
import shutil
from pathlib import Path

ALLOWED_CODE_FILES = {"client.py", "server.py"}
GAME_JSON_NAME = "game.json"


def _fail(reason: str):
    return False, f"不符合規定：{reason}"


def _build_game_json():
    return {
        "entry": {
            "server": {
                "type": "python",
                "cmd": "server.py",
                "args": ["{port}"]
            },
            "client": {
                "type": "python",
                "cmd": "client.py",
                "args": ["{host}", "{port}"]
            }
        }
    }


def _validate_zip_structure(zf: zipfile.ZipFile, zip_name: str):
    files = [n for n in zf.namelist() if not n.endswith("/")]


    forbidden_prefix = zip_name + "/"
    for name in zf.namelist():
        if name.startswith(forbidden_prefix):
            return _fail(f"zip 內不可包含與壓縮檔同名的資料夾：{zip_name}/")

   
    py_files = [Path(f).name for f in files if f.endswith(".py")]

   
    client_py = [f for f in py_files if "client" in f]
    server_py = [f for f in py_files if "server" in f]

   
    if len(client_py) != 1 or client_py[0] != "client.py":
        return _fail(f"client 相關的 Python 檔案只能有一個且必須命名為 client.py，發現：{client_py}")


    if len(server_py) != 1 or server_py[0] != "server.py":
        return _fail(f"server 相關的 Python 檔案只能有一個且必須命名為 server.py，發現：{server_py}")

    return True, ""




def check_and_rebuild_zip(src_zip: Path) -> tuple[bool, Path | str]:
    """
    檢查 zip → 補 game.json → 產生新 zip
    成功回傳 (True, new_zip_path)
    失敗回傳 (False, error_message)
    """
    if not src_zip.exists() or src_zip.suffix != ".zip":
        return False, "請提供合法的 .zip 檔案"

    try:
        with zipfile.ZipFile(src_zip, "r") as zf:
            zip_name = src_zip.stem
            ok, msg = _validate_zip_structure(zf, zip_name)
            if not ok:
                return False, msg

            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                zf.extractall(td_path)

                game_json_path = td_path / GAME_JSON_NAME
                game_json_path.write_text(
                    json.dumps(_build_game_json(), ensure_ascii=False, indent=2),
                    encoding="utf-8"
                )

                new_zip = src_zip.with_name(src_zip.stem + "_checked.zip")
                if new_zip.exists():
                    new_zip.unlink()

                with zipfile.ZipFile(new_zip, "w", zipfile.ZIP_DEFLATED) as out:
                    for f in td_path.iterdir():
                        if f.is_file():
                            out.write(f, arcname=f.name)

                return True, new_zip

    except zipfile.BadZipFile:
        return False, "zip 檔案損毀或格式錯誤"
    except Exception as e:
        return False, f"處理失敗：{e}"
