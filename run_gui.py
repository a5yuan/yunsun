"""桌面 GUI / 服务器入口：子线程启动 uvicorn(FastAPI)，主线程打开 pywebview 窗口（或纯服务器模式）。

用法：
    python run_gui.py                     # 根据 .env 中的 BOSS_ENV 决定 dev/prod 模式
    python run_gui.py --dev              # 强制开发模式
    python run_gui.py --dev --port 5175  # 指定前端端口为 5175
    python run_gui.py --dev --no-window  # 仅启动服务，不弹客户端窗口（同 --no-open / --no-gui）
    python run_gui.py --build            # 构建前端（npm run build），并以 prod 模式运行
    python run_gui.py --stop             # 停止所有 boss run_gui 进程，释放端口
"""
import argparse
import ctypes
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser
from urllib.parse import urlsplit

# 真实启动才搬迁改名前的数据目录（boss-helper → yunsun）。
# 被测试 import 时不打开，避免跑测试去动用户真实的 %APPDATA%。
from src import app_paths as _app_paths  # noqa: E402

_app_paths.APP_DIR_MIGRATION_ENABLED = True


# ============================================================================
# exe 启动期 stdout/stderr 重定向
# ============================================================================
# 当 PyInstaller 打成 console=False 的 GUI 程序时，进程没有控制台，
# stdout/stderr 是 NULL 句柄。任何 print() 或异常 traceback 一旦走到
# 这两个流就会抛 ValueError，连锁导致启动失败（这就是"双击打不开"的真因）。
#
# 解决：把 stdout/stderr 重定向到 exe 同目录的 startup.log。
# 这样 GUI 模式下也能看到 print 输出和异常 traceback，方便排查。
# ============================================================================
def _setup_log_redirect():
    if getattr(sys, "frozen", False):
        # exe 所在目录：dist\云隼\
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        log_path = os.path.join(exe_dir, "startup.log")
    else:
        # 源码运行：当前目录
        log_path = os.path.join(os.getcwd(), "startup.log")

    try:
        # 每次启动换新日志，避免历史噪音干扰。但若另一个实例正开着它
        # （单实例锁检测到之前也会先走到这里），改名会失败 —— 此时追加，
        # 不能把正在运行实例的诊断信息冲掉。
        mode = "w"
        if os.path.exists(log_path):
            try:
                os.replace(log_path, log_path + ".prev")
            except OSError:
                mode = "a"
        log_file = open(log_path, mode, encoding="utf-8", errors="replace")
        sys.stdout = log_file
        sys.stderr = log_file
        # 让后续 print() 立即刷盘（不要等缓冲区满）
        sys.stdout.reconfigure(line_buffering=True) if hasattr(sys.stdout, "reconfigure") else None
        sys.stderr.reconfigure(line_buffering=True) if hasattr(sys.stderr, "reconfigure") else None
        print(f"[startup] pid={os.getpid()} argv={sys.argv} cwd={os.getcwd()} executable={sys.executable}")
        print(f"[startup] frozen={getattr(sys, 'frozen', False)} __file__={__file__}")
    except Exception:
        # 兜底：重定向失败也不要让启动挂掉
        pass

if __name__ == "__main__":
    # 只有真正启动时才接管 stdout/stderr。被测试/工具 import 时不能动，
    # 否则调用方的输出会全部被吞进 startup.log。
    _setup_log_redirect()

# 版本号（必须放在 uvicorn 之前，让启动日志第一行就能看到）
try:
    from src import APP_NAME as _APP_NAME
    from src import __version__ as _APP_VERSION  # noqa: E402
except Exception:
    _APP_VERSION = "0.0.0"
    _APP_NAME = "云隼"
print(f"[startup] {_APP_NAME} v{_APP_VERSION}")

import uvicorn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# 环境变量加载（手动解析 .env，不依赖 python-dotenv）
# ---------------------------------------------------------------------------

_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

def _load_env() -> dict[str, str]:
    defaults = {
        "BOSS_ENV": "prod",
        "BOSS_BACKEND_PORT": "8848",
        "BOSS_DEV_BACKEND_PORT": "8848",
        "BOSS_DEV_VITE_PORT": "5173",
        "BOSS_OUTPUT_DIR": "output/",
    }
    if os.path.exists(_ENV_FILE):
        with open(_ENV_FILE, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                    defaults[k.strip()] = v.strip()
    return defaults

_tenv = _load_env()

# 将所有加载的环境变量和默认值注入到 os.environ，供子线程和模块使用
for k, v in _tenv.items():
    os.environ.setdefault(k, v)

def _env(key: str, default: str = "") -> str:
    return _tenv.get(key, default)


# ---------------------------------------------------------------------------
# WebView2 配置
# ---------------------------------------------------------------------------

os.environ.setdefault(
    "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
    "--disable-extensions "
    "--disable-component-extensions-with-background-pages "
    "--disable-features=WebContentsForceDark",
)

HOST = "127.0.0.1"
WIN_W, WIN_H = 1280, 820
ENV_LOCAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env.local")


class _Server(uvicorn.Server):
    def install_signal_handlers(self):
        pass


def _find_free_port(host: str, start: int, tries: int = 20) -> int:
    for port in range(start, start + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"{host} 上 {start}~{start + tries} 端口均被占用")


_server: "_Server | None" = None


def _start_server(port: int):
    global _server
    from server.app import app

    config = uvicorn.Config(app, host=HOST, port=port, log_level="warning")
    server = _Server(config)
    _server = server
    try:
        server.run()
    finally:
        if _server is server:
            _server = None


def _stop_server():
    """让 uvicorn 线程退出。托盘「退出」时用，比直接杀进程干净。"""
    server = _server
    if server is not None:
        server.should_exit = True


def _wait_ready(port: int, timeout=15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"http://{HOST}:{port}/api/status", timeout=1)
            return True
        except Exception:
            time.sleep(0.25)
    return False


def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def _write_env_local(backend_port: int, vite_port: int):
    webui_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui")
    env_path = os.path.join(webui_dir, ".env.local")
    content = f"VITE_BACKEND_URL=http://127.0.0.1:{backend_port}\nVITE_PORT={vite_port}\n"
    with open(env_path, "w", encoding="utf-8") as f:
        f.write(content)


def _wait_port(host: str, port: int, timeout=40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_open(host, port):
            return True
        time.sleep(0.3)
    return False


def _start_vite(vite_port: int):
    if _port_open(HOST, vite_port):
        print(f"[-] 端口 {vite_port} 已被占用，Vite 无法启动")
        return None

    npm = shutil.which("npm")
    if not npm:
        print("[-] 未找到 npm，请先安装 Node.js 或手动运行 `npm run dev`")
        return None

    webui_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui")
    print(f"[*] 正在启动 Vite 开发服务器（端口 {vite_port}）...")
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen(
        [npm, "run", "dev"],
        cwd=webui_dir,
        shell=(os.name == "nt"),
        creationflags=creationflags,
    )


def _kill_proc_tree(proc: "subprocess.Popen | None"):
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            proc.terminate()
    except Exception:
        pass


def _force_light_webview2():
    try:
        from webview.platforms import edgechromium
    except Exception:
        return

    _orig = getattr(edgechromium.EdgeChrome, "on_webview_ready", None)
    if _orig is None:
        return

    def patched(self, sender, args):
        _orig(self, sender, args)
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2PreferredColorScheme
            sender.CoreWebView2.Profile.PreferredColorScheme = (
                CoreWebView2PreferredColorScheme.Light
            )
        except Exception:
            pass

    edgechromium.EdgeChrome.on_webview_ready = patched


def _center_xy(webview, w: int, h: int):
    try:
        screens = webview.screens
        if screens:
            sw, sh = screens[0].width, screens[0].height
            return max(0, int((sw - w) / 2)), max(0, int((sh - h) / 2))
    except Exception:
        pass
    return None, None


class _PickApi:
    def __init__(self):
        self._window = None
        self._webview = None
        self._base_url = ""
        self._on_quit = None
        self._window_action = None
        self._open_external = None

    # ── 文件选择 ───────────────────────────────────────────────
    def pick_folder(self):
        try:
            res = self._window.create_file_dialog(self._webview.FOLDER_DIALOG)
            if res:
                return res[0]
        except Exception:
            pass
        return ""

    def pick_file(self):
        try:
            res = self._window.create_file_dialog(
                self._webview.OPEN_DIALOG, allow_multiple=False
            )
            if res:
                return res[0]
        except Exception:
            pass
        return ""

    def save_file(self, filename: str, content: str) -> str:
        try:
            from server.tracer import tracer
            tracer.entry("PickApi:save_file", f"请求保存文件: {filename}", {"filename": filename})
            res = self._window.create_file_dialog(
                self._webview.SAVE_DIALOG,
                save_filename=filename,
                file_types=("CSV Files (*.csv)", "All Files (*.*)")
            )
            if res:
                save_path = res[0]
                with open(save_path, "w", encoding="utf-8-sig") as f:
                    f.write(content)
                tracer.entry("PickApi:save_file_success", f"文件成功保存至: {save_path}", {"path": save_path})
                return save_path
            else:
                tracer.entry("PickApi:save_file_cancelled", f"用户取消了保存文件: {filename}")
        except Exception as e:
            try:
                from server.tracer import tracer
                tracer.entry("PickApi:save_file_error", f"保存文件失败: {str(e)}", {"error": str(e)}, scope="error")
            except Exception:
                pass
            print(f"[PickApi] save_file error: {e}")
        return ""

    # ── 复核队列 ───────────────────────────────────────────────
    def open_review(self):
        """在系统浏览器打开复核队列，保留桌面窗口里的采集状态。"""
        try:
            import webbrowser
            url = (self._base_url or "").rstrip("/") + "/review"
            webbrowser.open(url)
            return True
        except Exception:
            return False

    # ── 通知 ───────────────────────────────────────────────────
    def flash_taskbar(self, count=6):
        """任务栏图标闪烁（Windows 原生，无需额外依赖）。"""
        try:
            from src.notify import flash_taskbar as _flash
            _flash(count=count)
        except Exception:
            pass

    def stop_flash(self):
        """停止任务栏闪烁。"""
        try:
            from src.notify import stop_flash_taskbar
            stop_flash_taskbar()
        except Exception:
            pass

    def play_sound(self, kind="alert"):
        """通过 Web Audio API 在前端播放提示音。
        kind: 'alert' | 'done' | 'error'
        前端会拦截 window.pywebview.api.play_sound() 并播放对应音频。
        """
        # 这里通过 evaluate_js 让前端播放声音（前端已注册全局回调）
        try:
            self._window.evaluate_js(
                f"window.__playSound && window.__playSound({repr(kind)})"
            )
        except Exception:
            pass

    def quit_app(self):
        """网页退出进度走完后，才真正关闭窗口并收尾服务。"""
        callback = self._on_quit
        if callback is None:
            return False
        callback()
        return True

    def window_action(self, action):
        """``window.expose`` 不可用时的兼容入口；语义与暴露函数一致。"""
        callback = self._window_action
        if callback is None:
            return {"ok": False, "error": "WINDOW_ACTION_UNAVAILABLE"}
        return callback(action)

    def open_external(self, url):
        """``open_external`` 的 js_api 兼容入口；打开规则与暴露函数一致。"""
        callback = self._open_external
        if callback is None:
            return {"ok": False, "error": "OPEN_EXTERNAL_UNAVAILABLE"}
        return callback(url)


def _request_page_close(window) -> bool:
    """请求网页弹关窗三选；桥不可用或调用失败时返回 False。

    返回值只表示「请求已经交给网页」，不代表用户已经选完。调用方拿到
    True 必须取消本次原生关闭，让网页在用户选择后再调 ``window_action``。
    """
    try:
        available = window.evaluate_js(
            "typeof window.__bossRequestClose === 'function'"
        )
    except Exception as exc:  # noqa: BLE001 - JS 不可用只能回退原生三选
        print(f"[gui] 检测网页关窗桥失败: {exc}")
        return False
    if not available:
        return False
    try:
        # 不等待 Promise：关窗对话框会在网页里自己异步打开。
        window.evaluate_js("void window.__bossRequestClose(); true")
    except Exception as exc:  # noqa: BLE001 - 页面脚本异常时回退原生三选
        print(f"[gui] 调用网页关窗桥失败: {exc}")
        return False
    return True


def _closing_decision(behavior: str, *, tray_available: bool, window) -> str:
    """关窗偏好 → ``hide`` / ``quit`` / ``ask`` / ``defer``。

    ``defer`` 表示已经交给网页三选，本次原生关闭必须取消；只有 ``ask``
    且网页桥不可用才返回 ``ask``，由调用方弹原生 MessageBox。
    """
    from src.desktop_runtime import resolve_close_action

    action = resolve_close_action(behavior, tray_available=tray_available)
    if action != "ask":
        return action
    return "defer" if _request_page_close(window) else "ask"


class _WindowActionBridge:
    """网页可调用的原生窗口动作；只做 hide / quit，不在这里弹窗。"""

    def __init__(self, window, on_quit):
        self._window = window
        self._on_quit = on_quit

    def window_action(self, action: str) -> dict[str, object]:
        name = str(action or "").strip().lower()
        if name == "hide":
            try:
                self._window.hide()
            except Exception as exc:  # noqa: BLE001 - 窗口可能正在销毁
                print(f"[gui] 隐藏窗口失败: {exc}")
                return {"ok": False, "error": "HIDE_FAILED"}
            return {"ok": True, "action": "hide"}
        if name == "quit":
            try:
                self._on_quit()
            except Exception as exc:  # noqa: BLE001 - 退出失败要留下线索
                print(f"[gui] 退出窗口失败: {exc}")
                return {"ok": False, "error": "QUIT_FAILED"}
            return {"ok": True, "action": "quit"}
        return {
            "ok": False,
            "error": "INVALID_ACTION",
            "detail": "action 只允许 hide / quit",
        }


def _expose_window_action(window, bridge: _WindowActionBridge) -> bool:
    """优先用 pywebview 的 ``window.expose``；老版本回退到 ``js_api``。"""
    try:
        window.expose(bridge.window_action)
        return True
    except Exception as exc:  # noqa: BLE001 - 老版本没有 expose 时继续用 js_api
        print(f"[gui] window.expose 不可用，改挂 js_api.window_action: {exc}")
        return False


# 原平台原文跳转：只允许公开 HTTPS 的平台域名。真正的岗位归属校验在
# `GET /api/library/jobs/{id}/detail`（can_open_original / original_url）；
# 桌面桥再挡一层，避免网页把任意 URL 交给系统浏览器打开。
EXTERNAL_HOSTS = ("zhipin.com", "zhaopin.com", "xiaohongshu.com")


def _allowed_external_url(url: str) -> bool:
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parsed = urlsplit(text)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return any(host == allowed or host.endswith("." + allowed) for allowed in EXTERNAL_HOSTS)


class _ExternalBridge:
    """网页 ``open_external(url)``：只打开服务端已校验过的平台原文。

    ``opener`` 可注入，测试用桩记录调用次数与 URL；生产默认系统浏览器。
    """

    def __init__(self, opener=None):
        self._opener = opener or webbrowser.open

    def open_external(self, url: str) -> dict[str, object]:
        text = str(url or "").strip()
        if not _allowed_external_url(text):
            return {"ok": False, "error": "URL_NOT_ALLOWED"}
        try:
            opened = self._opener(text)
        except Exception as exc:  # noqa: BLE001 - 打开失败交给网页提示
            print(f"[gui] 打开原文失败: {exc}")
            return {"ok": False, "error": "OPEN_FAILED"}
        return {"ok": opened is not False}


def _expose_open_external(window, bridge: _ExternalBridge) -> bool:
    """优先 ``window.expose``；老版本由 ``_PickApi.open_external`` 兜底。"""
    try:
        window.expose(bridge.open_external)
        return True
    except Exception as exc:  # noqa: BLE001 - 老版本没有 expose 时继续用 js_api
        print(f"[gui] window.expose 不可用，open_external 改由 js_api 提供: {exc}")
        return False


def _find_all_boss_procs() -> list[int]:
    try:
        out = subprocess.check_output(
            ["powershell", "-Command",
             "Get-NetTCPConnection -LocalPort 8848 -State Listen "
             "-ErrorAction SilentlyContinue | "
             "Select-Object -ExpandProperty OwningProcess"],
            text=True,
        )
        return [int(x) for x in out.strip().splitlines() if x.strip().isdigit()]
    except Exception:
        return []


def _stop_all():
    pids = _find_all_boss_procs()
    if not pids:
        print("[-] 未找到正在运行的 boss 实例（端口 8848 无监听）")
        return
    print(f"[*] 正在终止 {len(pids)} 个进程: {pids}")
    killed = []
    for pid in pids:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                killed.append(pid)
        except Exception:
            pass
    # 等待端口释放
    time.sleep(1)
    remaining = _find_all_boss_procs()
    if remaining:
        print(f"[!] 仍有进程残留 PIDs: {remaining}，请手动 `netstat -ano | findstr :8848` 查看")
    else:
        print("[+] 所有 boss 进程已终止，端口已释放")


def _build_frontend():
    """Build webui/dist，复制到 server/static/（仅 prod 模式需要）。"""
    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("未找到 npm，请先安装 Node.js")
    webui_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui")
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server", "static")
    print("[*] Building frontend...")
    subprocess.run([npm, "run", "build"], cwd=webui_dir, check=True)
    if os.path.exists(static_dir):
        shutil.rmtree(static_dir)
    dist_src = os.path.join(webui_dir, "dist")
    shutil.copytree(dist_src, static_dir)
    print("[+] 前端已构建到 server/static/")


def _asset_version(index: str | None = None) -> str:
    """从 server/static/index.html 里取构建哈希，拼成 `?v=xxx`。

    没有静态产物（开发时用 Vite）就返回空串。``index`` 只给测试用。
    """
    index = index or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "server", "static", "index.html")
    try:
        with open(index, "r", encoding="utf-8") as f:
            html = f.read()
    except OSError:
        return ""
    import re
    match = re.search(r"index-([A-Za-z0-9_-]+)\.js", html)
    return f"?v={match.group(1)}" if match else ""


def main():
    try:
        _main_impl()
    except Exception as e:
        # GUI 模式无控制台，必须把异常写进日志，否则用户看不到任何线索
        import traceback
        traceback.print_exc()
        print(f"[FATAL] main 启动失败: {type(e).__name__}: {e}")
        # 暂停 5 秒给用户/AI 时间看日志（双击不会一闪而过）
        time.sleep(5)


def _set_app_user_model_id():
    """给进程设唯一 AppUserModelID，任务栏才把云隼当成独立 app。

    源码模式跑的是 pythonw.exe，它没有自己的 AUMID，Windows 就把任务栏按钮
    归到「Python」这个分组、用 pythonw.exe 的蟒蛇图标 —— 光设窗口图标（
    webview.start(icon=)）只改标题栏，**任务栏按钮不吃窗口图标，只认 AUMID 分组**。
    早点设一个唯一 ID，任务栏就用本窗口的图标了。打包成 exe 时 exe 有独立身份，
    这条主要是补源码模式。

    光设 ID 还不够：通知气泡 / 任务栏悬浮名 会拿 AUMID 去注册表查「应用显示名」，
    没登记就直接显示原始 ID（``YunSun.DesktopApp``）。所以在 HKCU 登记
    DisplayName=云隼 + IconUri，这些地方才显示「云隼」而不是那串 ID。
    """
    if os.name != "nt":
        return
    aumid = "YunSun.DesktopApp"
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(aumid)
    except Exception:
        pass
    # 登记显示名 + 图标（HKCU，不需要管理员权限）
    try:
        import winreg

        from src.tray import _find_icon_path
        key_path = f"Software\\Classes\\AppUserModelId\\{aumid}"
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path, 0,
                                winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "云隼")
            icon_path = _find_icon_path()
            if icon_path:
                winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, icon_path)
    except Exception:
        pass


def _wait_pid_exit(pid: int, timeout: float = 20.0) -> None:
    """等指定进程退出（托盘「重启」用：新实例等旧实例释放单实例锁再继续）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.OpenProcess(0x00100000, 0, pid)  # SYNCHRONIZE
            if not handle:
                return  # 旧进程已不在：直接继续
            try:
                kernel32.WaitForSingleObject(handle, int(timeout * 1000))
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            pass
        return
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.2)


def _relaunch_command(delay_pid: int) -> list[str]:
    """重建重启命令：源码模式带 run_gui.py 路径，打包模式直接 exe。"""
    if getattr(sys, "frozen", False):
        base = [sys.executable]
    else:
        base = [sys.executable, os.path.abspath(sys.argv[0])]
    return base + list(sys.argv[1:]) + ["--relaunch-after", str(int(delay_pid))]


def _main_impl():
    _set_app_user_model_id()
    parser = argparse.ArgumentParser(description="云隼 GUI")
    parser.add_argument("--dev", action="store_true", help="强制开发模式（忽略 .env 中的 BOSS_ENV）")
    parser.add_argument("--build", action="store_true", help="构建前端（npm run build），同时以 prod 模式运行")
    parser.add_argument("--stop", action="store_true", help="停止所有 boss run_gui 进程，释放端口")
    parser.add_argument("--port", type=int, help="指定前端/主服务端口 (Vite port)")
    parser.add_argument("--backend-port", type=int, help="指定后端 API 端口")
    parser.add_argument("--no-window", action="store_true", help="不打开桌面客户端窗口（纯服务器模式）")
    parser.add_argument("--no-open", action="store_true", help="同 --no-window，不自动打开桌面客户端窗口")
    parser.add_argument("--no-gui", action="store_true", help="同 --no-window，不自动打开桌面客户端窗口")
    parser.add_argument("--relaunch-after", type=int, default=0,
                        help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.relaunch_after:
        # 托盘「重启」拉起的新进程：先等旧进程退出、释放单实例锁，再正常启动。
        _wait_pid_exit(args.relaunch_after)

    if args.stop:
        _stop_all()
        return

    # 同一用户会话只允许一个实例：再双击时把已有窗口叫到前台，然后自己退出。
    # 不这么做会抢 8848 端口、两个窗口写同一份数据。
    from src.single_instance import SingleInstance, focus_existing_window

    _instance = SingleInstance()
    if not _instance.acquire():
        activated = focus_existing_window()
        if activated:
            print(f"[!] {_APP_NAME} 已在运行，已将该窗口置前；本进程退出。")
        else:
            print(f"[!] {_APP_NAME} 已在运行，但没找到它的窗口；本进程退出。")
        return

    no_window = args.no_window or args.no_open or args.no_gui

    # 判断模式：--build > --dev > .env
    is_build = args.build
    is_dev = args.dev or (not is_build and _env("BOSS_ENV", "prod") == "dev")

    if is_build:
        _build_frontend()
        os.environ.pop("BOSS_GUI_DEV", None)
        backend_port = args.backend_port or int(_env("BOSS_BACKEND_PORT", "8848"))
        vite_proc = None
    elif is_dev:
        os.environ["BOSS_GUI_DEV"] = "1"
        start_backend = args.backend_port or int(_env("BOSS_DEV_BACKEND_PORT", "8848"))
        start_vite = args.port or int(_env("BOSS_DEV_VITE_PORT", "5173"))
        backend_port = _find_free_port(HOST, start_backend)
        vite_port = _find_free_port(HOST, start_vite)
        vite_proc = None
    else:
        os.environ.pop("BOSS_GUI_DEV", None)
        backend_port = args.backend_port or args.port or int(_env("BOSS_BACKEND_PORT", "8848"))
        vite_proc = None

    # prod 模式必须有前端产物。缺了不会报错，只会打开一片空白窗口——
    # 这是新人克隆后最常见的"打不开"，所以在这里拦一次并给出下一步。
    if not is_dev:
        static_index = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "server", "static", "index.html")
        if not os.path.exists(static_index):
            print("[-] 缺少前端构建产物：server/static/index.html")
            print("    第一次运行请执行以下任一：")
            print("      python run_gui.py --build      （自动构建，需要 Node.js）")
            print("      cd webui && npm install && npm run build")
            time.sleep(8)
            return

    threading.Thread(target=_start_server, args=(backend_port,), daemon=True).start()
    if not _wait_ready(backend_port):
        print(f"[-] 后端在 http://{HOST}:{backend_port} 启动超时")
        return

    if is_dev:
        _write_env_local(backend_port, vite_port)
        vite_proc = _start_vite(vite_port)
        if not _wait_port(HOST, vite_port):
            print(f"[-] Vite 在 {HOST}:{vite_port} 启动超时，请检查 webui/ 依赖是否已 `npm install`")
            _kill_proc_tree(vite_proc)
            return
        url = f"http://{HOST}:{vite_port}"
        print(f"[*] dev 模式：后端 {backend_port}，Vite {vite_port}（HMR 已就绪）")
    else:
        mode = "build" if is_build else "prod"
        # 带上构建哈希：WebView2 会缓存 index.html，不换 URL 的话
        # 重新构建之后窗口里还是旧包 —— 表现为「更新了但没有新功能」。
        url = f"http://{HOST}:{backend_port}" + _asset_version()
        print(f"[*] {mode} 模式：后端 {backend_port}")

    if no_window:
        print("[+] 服务器模式已就绪（无桌面窗口）")
        if is_dev:
            print(f"    ➜  前端 Dev 地址: {url}")
            print(f"    ➜  后端 API 地址: http://{HOST}:{backend_port}")
        else:
            print(f"    ➜  Web 服务地址: {url}")
        print("    按 Ctrl+C 可停止服务...")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\n[*] 正在停止服务...")
        finally:
            _kill_proc_tree(vite_proc)
            try:
                from server.session import session
                session.stop()
            except Exception:
                pass
        return

    import webview

    _force_light_webview2()

    pick_api = _PickApi()
    pick_api._webview = webview
    pick_api._base_url = url

    x, y = _center_xy(webview, WIN_W, WIN_H)
    window = webview.create_window(
        "云隼",
        url,
        width=WIN_W,
        height=WIN_H,
        x=x,
        y=y,
        min_size=(1024, 680),
        text_select=True,
        js_api=pick_api,
    )
    pick_api._window = window

    def _on_loaded():
        try:
            window.evaluate_js(
                "document.addEventListener('contextmenu', e => e.preventDefault());"
            )
        except Exception:
            pass

        # 注入系统窗口句柄，让通知模块能闪烁任务栏
        try:
            from src.notify import set_window_hwnd
            hwnd = ctypes.windll.user32.GetActiveWindow()
            set_window_hwnd(hwnd)
        except Exception:
            pass

    # 关窗行为按用户偏好（ask / tray / quit）走；只有托盘「退出」才真退出。
    state = {"exiting": False, "minimized": False, "tray": None, "runtime": None}

    from server.routes_runtime import set_desktop_runtime
    from src.config import load_close_behavior, save_close_behavior
    from src.desktop_runtime import DesktopRuntime

    def _pending_count():
        try:
            from src.approval_service import ApprovalService
            return sum(1 for item in ApprovalService().list()
                       if item.get("status") == "pending")
        except Exception as exc:  # noqa: BLE001 - 托盘计数失败不能拖垮窗口
            print(f"[runtime] 读取待确认数量失败: {exc}")
            return 0

    def _cooperative_stop():
        """请求会话协作停止；返回仍在途的任务数，绝不在这里杀进程。"""
        try:
            from server.session import session
            inflight = len(session.controllers())
            session.stop()
            return {"inflight": inflight}
        except Exception as exc:  # noqa: BLE001 - 结果不明按仍有在途处理
            print(f"[runtime] 协作停止失败: {exc}")
            return {"inflight": 1}

    def _apply_window_visible(visible):
        try:
            if visible:
                _open_window()
            else:
                window.hide()
        except Exception as exc:  # noqa: BLE001 - 窗口可能正在销毁
            print(f"[gui] 应用窗口可见性失败: {exc}")

    runtime = DesktopRuntime(
        clock=lambda: int(time.time()),
        stop_callback=_cooperative_stop,
        pending_provider=_pending_count,
        window_callback=_apply_window_visible,
        tray_available=False,
    )
    state["runtime"] = runtime
    set_desktop_runtime(runtime)
    try:
        runtime.start()
        runtime.activate()
    except Exception as exc:  # noqa: BLE001 - 数据库不可用时仍允许前台使用
        print(f"[runtime] 运行记录不可用，继续前台运行: {exc}")

    def _request_quit():
        """触发一次显式退出；协作停止完成才落 stopped，超时不谎报成功。"""
        snapshot = runtime.state()
        if snapshot.get("phase") in ("stopping", "stopped", "interrupted"):
            return
        runtime.command({
            "request_id": uuid.uuid4().hex,
            "action": "quit",
            "run_id": snapshot.get("run_id"),
        })
        # A 切片不做十秒强制终止/杀进程核对；这里只等协作停止。
        deadline = time.time() + 10
        try:
            from server.session import session
        except Exception as exc:  # noqa: BLE001
            print(f"[runtime] 无法读取会话状态，按已停止收尾: {exc}")
            runtime.finish_stop(inflight=0)
            return
        while time.time() < deadline and session.running:
            time.sleep(0.1)
        if session.running:
            print("[runtime] 收尾超时，运行保持在 stopping 待核实")
        else:
            runtime.finish_stop(inflight=0)

    def _toggle_pause():
        from src.approval_service import ApprovalService
        service = ApprovalService()
        if service.paused():
            service.resume_all(actor="manual")
            message = "已恢复派发"
        else:
            service.pause_all(actor="manual")
            message = "已全部暂停"
        tray = state["tray"]
        if tray is not None:
            tray.refresh()
            tray.notify(message)

    def _tray_status():
        snapshot = runtime.state()
        return {
            "running": 1 if snapshot.get("phase") in ("starting", "active", "stopping") else 0,
            "pending": snapshot.get("pending", 0),
            "paused": bool(snapshot.get("paused")),
        }

    def _ask_close_choice(running: int, pending: int) -> str:
        """Windows 关窗三选一：是=留在托盘，否=彻底退出，取消=返回窗口。"""
        text = (
            f"正在执行 {running} 个任务，等待确认 {pending} 个。\n\n"
            "「是」留在托盘继续运行；「否」彻底退出；「取消」返回窗口。\n"
            "留在托盘后，已授权的计划仍可能运行。"
        )
        result = ctypes.windll.user32.MessageBoxW(
            None, text, "关闭云隼", 0x3 | 0x20 | 0x40000  # YESNOCANCEL | ICONQUESTION | TOPMOST
        )
        return {6: "tray", 7: "quit", 2: "cancel"}.get(result, "cancel")

    def _ask_remember() -> bool:
        """只有用户明确点「是」才记住关窗行为。"""
        result = ctypes.windll.user32.MessageBoxW(
            None,
            "记住这次选择吗？（之后可在设置中改回每次询问）",
            "关闭云隼",
            0x4 | 0x20 | 0x40000,  # YESNO | ICONQUESTION | TOPMOST
        )
        return result == 6

    def _stop_services():
        try:
            from server.session import session
            session.stop()
        except Exception:
            pass
        _kill_proc_tree(vite_proc)
        _stop_server()

    def _quit_app():
        if state["exiting"]:
            return
        state["exiting"] = True
        print("[*] 正在退出...")
        _request_quit()
        _stop_services()
        tray = state["tray"]
        if tray is not None:
            tray.stop()
        try:
            window.destroy()
        except Exception:
            pass

    def _restart_app():
        """托盘「重启」：先拉起一个等旧进程退出后再启动的新实例，再正常退出自己。

        单实例锁在旧进程里，直接启动新实例会立即退出，所以新进程带
        ``--relaunch-after <旧PID>`` 等锁释放。启动失败就只提示、不退出。
        """
        if state["exiting"]:
            return
        try:
            cmd = _relaunch_command(os.getpid())
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            subprocess.Popen(
                cmd,
                cwd=os.path.dirname(os.path.abspath(sys.argv[0])) or None,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=flags,
            )
        except Exception as exc:  # noqa: BLE001 - 拉不起新实例时不能把当前应用也关了
            print(f"[restart] 启动新实例失败: {exc}")
            tray = state["tray"]
            if tray is not None:
                tray.notify("重启失败，请手动退出后重新打开")
            return
        print("[*] 正在重启云隼 ...")
        _quit_app()

    def _open_window():
        if state["minimized"]:
            try:
                window.restore()
            except Exception:
                pass
        window.show()
        # pywebview 的 Activate 在后台进程里可能被前台锁忽略，再抢一次
        try:
            from src.single_instance import focus_existing_window
            focus_existing_window()
        except Exception:
            pass

    def _hide_to_tray() -> bool:
        """隐藏窗口到托盘。成功返回 True（调用方应取消本次关闭）。"""
        tray = state["tray"]
        if tray is None or not tray.started:
            return False
        result = runtime.command({
            "request_id": uuid.uuid4().hex,
            "action": "hide",
            "run_id": runtime.state().get("run_id"),
        })
        if result.get("window") != "hidden":
            return False
        tray.notify("已最小化到托盘，采集会继续在后台运行。右键托盘图标可退出。")
        return True

    def _ask_close_in_background():
        """后台线程里问关窗三选：网页优先，网页桥不可用才退回原生 MessageBox。

        不能在 closing 回调（UI 线程）里调 window.evaluate_js：pywebview 的
        evaluate_js 会 semaphore.acquire() 等一个「被调度回 UI 线程执行」的回调，
        在 UI 线程上等它 = 自己等自己 → 死锁，窗口变成「未响应」。
        """
        tray_ready = state["tray"] is not None and state["tray"].started
        action = _closing_decision(
            load_close_behavior(), tray_available=tray_ready, window=window
        )
        if action == "defer":
            return  # 网页自己弹三选；用户选完由页面调 window_action
        # action == "ask"：网页桥不可用 → 原生三选
        running = 1 if runtime.state().get("phase") == "active" else 0
        choice = _ask_close_choice(running=running, pending=_pending_count())
        if choice == "cancel":
            return  # 保留页面和未提交输入
        if choice == "tray" and not tray_ready:
            choice = "quit"  # 没有托盘入口，不允许无入口常驻
        if _ask_remember():
            save_close_behavior(choice)
        if choice == "tray":
            _hide_to_tray()
        else:
            _quit_app()

    def _on_closing():
        if state["exiting"]:
            return True  # 允许关闭

        tray = state["tray"]
        tray_ready = tray is not None and tray.started
        behavior = load_close_behavior()
        from src.desktop_runtime import resolve_close_action

        action = resolve_close_action(behavior, tray_available=tray_ready)

        if action == "ask":
            # closing 事件在 UI 线程同步执行（pywebview 的 Event(should_lock=True)）。
            # 直接在这里 evaluate_js 会死锁（见 _ask_close_in_background），所以
            # 先取消这次原生关闭，把「问网页三选」丢给后台线程。
            threading.Thread(
                target=_ask_close_in_background, name="close-ask", daemon=True
            ).start()
            return False

        if action == "hide" and tray_ready:
            if _hide_to_tray():
                return False  # 取消关闭
            # 隐藏失败（比如 runtime 已不可用）→ 放行关闭，避免卡在关不掉的状态
            return True

        # 彻底退出：放行关闭；服务收尾由 webview 主循环返回后统一完成。
        state["exiting"] = True
        threading.Thread(target=_request_quit, name="runtime-quit", daemon=True).start()
        return True

    def _on_start():
        from src.tray import TrayIcon

        tray = TrayIcon(
            on_open=_open_window,
            on_quit=_quit_app,
            on_pause=_toggle_pause,
            on_restart=_restart_app,
            status_provider=_tray_status,
        )
        if tray.start():
            state["tray"] = tray
            runtime.set_tray_available(True)
        else:
            print("[tray] 托盘不可用：关窗口将直接退出")
            runtime.set_tray_available(False)

    window.events.loaded += _on_loaded
    window.events.minimized += lambda: state.__setitem__("minimized", True)
    window.events.restored += lambda: state.__setitem__("minimized", False)
    window.events.closing += _on_closing
    # 网页退出进度走完后调 quit_app；window_action 则给页面直接控制原生窗口。
    pick_api._on_quit = _quit_app
    action_bridge = _WindowActionBridge(window, _quit_app)
    pick_api._window_action = action_bridge.window_action
    if not _expose_window_action(window, action_bridge):
        print("[gui] window_action 改由 js_api.window_action 提供")
    # 原文跳转：前端只在详情接口返回 can_open_original=true 后传 original_url。
    external_bridge = _ExternalBridge()
    pick_api._open_external = external_bridge.open_external
    if not _expose_open_external(window, external_bridge):
        print("[gui] open_external 改由 js_api.open_external 提供")
    # icon= 让 pywebview 的 winforms 后端把 yunsun.ico 设成窗体图标（标题栏 + 任务栏）。
    # 源码模式跑的是 pythonw.exe，不给图标 Windows 就用 Python 的蟒蛇图标。
    try:
        from src.tray import _find_icon_path
        _win_icon = _find_icon_path() or None
    except Exception:
        _win_icon = None
    webview.start(_on_start, icon=_win_icon)

    # 窗口销毁后走到这里（托盘退出或没有托盘时直接关窗）
    _stop_services()
    tray = state["tray"]
    if tray is not None:
        tray.stop()


if __name__ == "__main__":
    main()
