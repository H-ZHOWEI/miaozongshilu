# -*- coding: utf-8 -*-
"""喵踪时录 v1.1.0 —— Windows 程序使用时长统计工具

作者：爱吃蟹黄先生
优化要点：
1. 精确计时：monotonic 计时 + 跨天按日拆分 + 真实采样间隔归属 + ctypes 获取前台窗口（零 pywin32 依赖）
2. 数据安全：exe 所在目录为数据目录（兼容旧 cwd 数据）、原子写盘、自动滚动备份、异常日志
3. 交互修复：增量刷新消除闪烁、隐藏恢复索引修复、备注解析用 iid 不再截断、统计合计/导出/搜索
4. 内置更新：常驻版本号 + 启动静默检查 + 非模态横幅 + 分段下载校验 + 程序内自替换
"""

import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime, timedelta
from tkinter import filedialog, messagebox, simpledialog, ttk

import psutil
import pystray
from PIL import Image, ImageDraw

try:
    from updater import AppUpdater, cleanup_old_mei
except ImportError:  # 兼容旧的单文件打包方式
    AppUpdater = None
    cleanup_old_mei = lambda *a, **kw: None

APP_NAME = "喵踪时录"
APP_VERSION = "1.1.0"
DATA_FILES = ("program_times.json", "tracking_schemes.json", "hidden_programs.json", "program_notes.json")
FONT_FAMILY = "Microsoft YaHei UI"
MAX_TICK_DELTA = 5.0          # 超过 5 秒视为休眠/挂起，不按真实间隔计入
SAVE_INTERVAL = 20            # 自动保存间隔（秒）
LIST_REFRESH_INTERVAL = 5     # 程序列表自动刷新间隔（秒）
BACKUP_KEEP = 3               # 每个数据文件保留的自动备份份数


# ---------------------------------------------------------------------------
# 通用工具函数
# ---------------------------------------------------------------------------

def get_data_dir():
    """数据统一放在 exe（或源码）所在目录，与操作说明保持一致"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def get_icon_path():
    candidates = [
        os.path.join(get_data_dir(), "application-note.ico"),
        os.path.join(os.path.dirname(os.path.abspath(getattr(sys, "_MEIPASS", ""))), "application-note.ico"),
        "application-note.ico",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return ""


def safe_json_load(path, default):
    try:
        if not os.path.exists(path):
            return default
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except Exception as e:
        try:
            log_message(f"读取 {os.path.basename(path)} 失败，已使用默认值：{e}", "WARN")
        except Exception:
            pass
        return default


def atomic_write_json(path, obj):
    """先写临时文件再原子替换，避免写一半崩溃导致数据损坏"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def rotate_backup(path, keep=BACKUP_KEEP):
    """保存前滚动备份，最多保留 keep 份"""
    if not os.path.exists(path):
        return
    backup_dir = os.path.join(os.path.dirname(path), "自动备份")
    try:
        os.makedirs(backup_dir, exist_ok=True)
        base = os.path.basename(path)
        for i in range(keep - 1, 0, -1):
            src = os.path.join(backup_dir, f"{base}.{i}.bak")
            dst = os.path.join(backup_dir, f"{base}.{i + 1}.bak")
            if os.path.exists(src):
                os.replace(src, dst)
        shutil.copy2(path, os.path.join(backup_dir, f"{base}.1.bak"))
    except Exception:
        pass  # 备份失败不阻断主保存


def log_message(msg, level="INFO"):
    try:
        path = os.path.join(get_data_dir(), "喵踪时录.log")
        line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {level} {msg}\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
        if os.path.getsize(path) > 512 * 1024:
            with open(path, "r", encoding="utf-8") as f:
                tail = f.read()[-128 * 1024:]
            with open(path, "w", encoding="utf-8") as f:
                f.write(tail)
    except Exception:
        pass


def get_foreground_process_name():
    """通过 Windows API 获取当前活动窗口进程名，无需 pywin32"""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        return psutil.Process(pid.value).name() or None
    except Exception:
        return None


def get_running_processes():
    """一次遍历拿到所有进程名与内存占用（MB）"""
    result = {}
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            info = proc.info
            name = info["name"]
            if not name:  # 个别受保护进程可能返回空名，不能作为 Treeview iid
                continue
            mem = (info["memory_info"].rss / (1024 * 1024)) if info["memory_info"] else 0.0
            if name in result:
                result[name] += mem
            else:
                result[name] = mem
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return result


def format_time(seconds):
    """将秒数格式化为 时:分:秒"""
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def parse_time_to_seconds(text):
    try:
        h, m, s = map(int, str(text).split(":"))
        return h * 3600 + m * 60 + s
    except Exception:
        return 0


class AppTimeTracker:
    def __init__(self, root):
        self.root = root
        self.root.title(f"{APP_NAME} v{APP_VERSION} - 版权所有 © 爱吃蟹黄先生")
        self.root.geometry("980x720")
        self.root.minsize(880, 620)
        self.icon_path = get_icon_path()
        if self.icon_path:
            try:
                self.root.iconbitmap(self.icon_path)
            except Exception:
                pass

        # 单实例检查（必须在创建其他窗口前）
        if self.is_already_running():
            messagebox.showwarning("提示", f"{APP_NAME} 已经在运行中！\n可在系统托盘找到它，或右键托盘图标退出。")
            sys.exit(1)

        self.data_dir = get_data_dir()
        log_message(f"启动 {APP_NAME} v{APP_VERSION}，数据目录：{self.data_dir}")
        self._migrate_legacy_files()
        cleanup_old_mei()

        # 数据状态
        self.programs = {}           # 全局程序时间数据
        self.tracking_programs = {}  # 当前方案监控的程序
        self.tracking_row_ids = {}   # program -> Treeview iid（即程序名本身）
        self.is_tracking = False
        self.tracking_thread = None
        self.current_scheme = "default"
        self.schemes = {}
        self.hidden_programs = set()
        self.program_notes = {}
        self.scheme_modified = False
        self.last_highlighted_program = None
        self.highlight_timer = None
        self.auto_refresh = True
        self.process_snapshot = {}
        self.last_list_refresh = 0.0
        self.last_save_time = time.time()
        self.last_tick_mono = time.monotonic()
        self.last_tick_dt = datetime.now()
        self.tracking_lock = threading.Lock()
        self.save_lock = threading.Lock()

        # 托盘与退出
        self.tray_icon = None
        self.tray_thread = None
        self.is_minimized_to_tray = False
        self.shutting_down = False
        self.socket = None

        # 更新器
        self.updater = AppUpdater(APP_VERSION, data_dir=self.data_dir) if AppUpdater else None
        self.update_cancel = threading.Event()
        self.update_checking = False
        self.skipped_version = None

        self.create_widgets()
        self.load_data()
        self.load_schemes()
        self.load_hidden_programs()
        self.load_notes()
        anomalies = self.detect_data_anomalies()
        if anomalies:
            log_message(f"检测到 {len(anomalies)} 天历史数据存在旧版计时异常，已显示「数据体检」入口", "WARN")
            try:
                ttk.Style().configure("Warn.TButton", foreground="#B45309")
                self.health_button.configure(text=f"数据体检({len(anomalies)})", style="Warn.TButton")
            except Exception:
                self.health_button.configure(text=f"数据体检({len(anomalies)})")
            self.health_button.pack(side=tk.LEFT, padx=(0, 8), before=self.scheme_sep_label)
        self.apply_current_scheme()
        self.update_program_list()
        self.start_tracking_automatically()

        self.root.protocol("WM_DELETE_WINDOW", self.on_window_close)
        self.create_and_start_tray_icon()

        # 启动 2 秒后静默检查更新（不打断使用）
        self.root.after(2000, self.silent_check_update)

    # -----------------------------------------------------------------------
    # 单实例、路径与数据文件
    # -----------------------------------------------------------------------

    def is_already_running(self):
        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.bind(("127.0.0.1", 24389))
            return False
        except socket.error:
            if self.socket:
                try:
                    self.socket.close()
                except Exception:
                    pass
                self.socket = None
            return True

    def _migrate_legacy_files(self):
        """旧版本用相对路径（cwd）存数据，若 exe 目录没有则自动迁移过来"""
        cwd = os.path.abspath(os.getcwd())
        if cwd == self.data_dir:
            return
        for name in DATA_FILES:
            src, dst = os.path.join(cwd, name), os.path.join(self.data_dir, name)
            if os.path.exists(src) and not os.path.exists(dst):
                try:
                    shutil.copy2(src, dst)
                    log_message(f"已迁移旧数据文件：{src} -> {dst}")
                except Exception as e:
                    log_message(f"迁移 {name} 失败：{e}", "WARN")

    def _path(self, name):
        return os.path.join(self.data_dir, name)

    def load_data(self):
        data = safe_json_load(self._path("program_times.json"), {})
        for program, program_data in data.items():
            if not isinstance(program_data, dict):
                continue
            self.programs[program] = {
                "total_time": float(program_data.get("total_time", 0) or 0),
                "foreground_time": float(program_data.get("foreground_time", 0) or 0),
                "background_time": float(program_data.get("background_time", 0) or 0),
                "daily_data": program_data.get("daily_data", {}) or {},
            }

    def save_data(self):
        with self.save_lock:
            path = self._path("program_times.json")
            try:
                rotate_backup(path)
                atomic_write_json(path, self.programs)
            except Exception as e:
                log_message(f"保存 program_times.json 失败：{e}", "ERROR")

    def load_schemes(self):
        data = safe_json_load(self._path("tracking_schemes.json"), {})
        self.schemes = data.get("schemes", {}) if isinstance(data, dict) else {}
        self.current_scheme = data.get("current_scheme", "default") if isinstance(data, dict) else "default"
        if hasattr(self, "scheme_combo"):
            self.scheme_combo["values"] = list(self.schemes.keys())
            if self.current_scheme in self.schemes:
                self.scheme_combo.set(self.current_scheme)
            elif self.schemes:
                self.current_scheme = next(iter(self.schemes))
                self.scheme_combo.set(self.current_scheme)

    def save_schemes_to_file(self):
        with self.save_lock:
            path = self._path("tracking_schemes.json")
            try:
                rotate_backup(path)
                atomic_write_json(path, {"schemes": self.schemes, "current_scheme": self.current_scheme})
            except Exception as e:
                log_message(f"保存方案失败：{e}", "ERROR")

    def load_hidden_programs(self):
        data = safe_json_load(self._path("hidden_programs.json"), [])
        self.hidden_programs = set(data) if isinstance(data, list) else set()

    def save_hidden_programs(self):
        with self.save_lock:
            path = self._path("hidden_programs.json")
            try:
                rotate_backup(path)
                atomic_write_json(path, sorted(self.hidden_programs))
            except Exception as e:
                log_message(f"保存隐藏列表失败：{e}", "ERROR")

    def load_notes(self):
        self.program_notes = safe_json_load(self._path("program_notes.json"), {})

    def save_notes(self):
        with self.save_lock:
            path = self._path("program_notes.json")
            try:
                rotate_backup(path)
                atomic_write_json(path, self.program_notes)
            except Exception as e:
                log_message(f"保存备注失败：{e}", "ERROR")

    # -----------------------------------------------------------------------
    # 线程安全的 GUI 调度
    # -----------------------------------------------------------------------

    def ui_call(self, fn, *args, **kwargs):
        """供托盘线程等调用，安全切回 GUI 线程"""
        try:
            self.root.after(0, lambda: fn(*args, **kwargs))
        except Exception:
            pass

    # -----------------------------------------------------------------------
    # 托盘
    # -----------------------------------------------------------------------

    def create_and_start_tray_icon(self):
        try:
            if self.icon_path and os.path.exists(self.icon_path):
                image = Image.open(self.icon_path)
            else:
                image = Image.new("RGB", (64, 64), color="white")
                ImageDraw.Draw(image).rectangle([16, 16, 48, 48], fill="#00A985")

            def toggle_from_tray(icon=None, item=None):
                self.ui_call(self.toggle_tracking)

            menu = pystray.Menu(
                pystray.MenuItem("显示窗口", self.show_window),
                pystray.MenuItem("查看统计", lambda icon, item: self.ui_call(self.show_statistics)),
                pystray.MenuItem("开始/暂停监控", toggle_from_tray),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出", self.quit_application),
            )
            self.tray_icon = pystray.Icon(APP_NAME, image, APP_NAME, menu)
            self.tray_thread = threading.Thread(target=self._run_tray, daemon=True)
            self.tray_thread.start()
        except Exception as e:
            log_message(f"创建托盘图标失败：{e}", "WARN")
            self.tray_icon = None

    def _run_tray(self):
        try:
            if self.tray_icon:
                self.tray_icon.run()
        except Exception as e:
            log_message(f"托盘运行错误：{e}", "WARN")

    def minimize_to_tray(self):
        self.root.withdraw()
        self.is_minimized_to_tray = True
        self.status_var.set("已最小化到系统托盘，仍在继续计时")

    def show_window(self, icon=None, item=None):
        self.ui_call(self._show_window_delayed)

    def _show_window_delayed(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.is_minimized_to_tray = False
        self.status_var.set("窗口已显示")

    def quit_application(self, icon=None, item=None):
        self.shutting_down = True
        self.ui_call(self._safe_quit)

    def _safe_quit(self):
        if self.scheme_modified:
            response = messagebox.askyesnocancel(
                "保存方案",
                "当前方案已修改，是否保存？\n\n是 - 保存并退出\n否 - 不保存退出\n取消 - 返回程序",
            )
            if response is None:
                self.shutting_down = False
                return
            if response:
                self.save_current_scheme(silent=True)
        try:
            if self.tray_icon:
                self.tray_icon.stop()
        except Exception:
            pass
        self.on_closing()
        self.root.quit()
        self.root.destroy()

    def on_window_close(self):
        if self.scheme_modified:
            response = messagebox.askyesnocancel(
                "保存方案",
                "当前方案已修改，是否保存？\n\n是 - 保存并退出\n否 - 不保存退出\n取消 - 返回程序",
            )
            if response is None:
                return
            if response:
                self.save_current_scheme(silent=True)
        self.minimize_to_tray()

    # -----------------------------------------------------------------------
    # 方案与高亮
    # -----------------------------------------------------------------------

    def mark_scheme_modified(self):
        self.scheme_modified = True
        current = self.scheme_combo.get().replace(" *", "")
        self.scheme_combo.set(current + " *")

    def clear_scheme_modified(self):
        self.scheme_modified = False
        current = self.scheme_combo.get().replace(" *", "")
        self.scheme_combo.set(current)

    def highlight_program(self, program_name):
        self.clear_highlight()
        self.last_highlighted_program = program_name
        self.highlight_in_treeview(self.program_tree, program_name)
        self.highlight_in_treeview(self.tracking_tree, program_name)
        self.highlight_timer = self.root.after(60000, self.clear_highlight)

    def highlight_in_treeview(self, treeview, program_name):
        if treeview.exists(program_name):
            treeview.item(program_name, tags=("highlight",))
            treeview.see(program_name)

    def clear_highlight(self):
        if self.highlight_timer:
            try:
                self.root.after_cancel(self.highlight_timer)
            except Exception:
                pass
            self.highlight_timer = None
        self.last_highlighted_program = None
        for tree in (self.program_tree, self.tracking_tree):
            for item in tree.get_children():
                if "highlight" in tree.item(item, "tags"):
                    tree.item(item, tags=())

    def on_treeview_click(self, event, treeview):
        iid = treeview.identify_row(event.y)
        if iid:
            self.highlight_program(iid)

    def on_scheme_selected(self, event):
        scheme_name = self.scheme_combo.get().replace(" *", "")
        if scheme_name not in self.schemes:
            return
        if self.current_scheme in self.schemes:
            self.save_current_scheme_data()
        self.current_scheme = scheme_name
        self.apply_current_scheme()
        self.save_schemes_to_file()
        self.clear_scheme_modified()

    def save_current_scheme_data(self):
        if self.current_scheme in self.schemes:
            with self.tracking_lock:
                self.schemes[self.current_scheme] = {
                    program: {"type": data["type"]}
                    for program, data in self.tracking_programs.items()
                }

    def apply_current_scheme(self):
        if self.current_scheme not in self.schemes:
            return
        scheme_data = self.schemes[self.current_scheme]
        with self.tracking_lock:
            self.tracking_programs.clear()
            for program, data in scheme_data.items():
                g = self.programs.get(program, {
                    "total_time": 0, "foreground_time": 0, "background_time": 0, "daily_data": {}
                })
                self.tracking_programs[program] = {
                    "type": data.get("type", "background"),
                    "total_time": g.get("total_time", 0),
                    "foreground_time": g.get("foreground_time", 0),
                    "background_time": g.get("background_time", 0),
                    "daily_data": g.get("daily_data", {}),
                    "is_running": False,
                }
        self.update_tracking_display()
        self.update_program_list()

    def create_new_scheme(self):
        name = simpledialog.askstring("新增方案", "请输入新方案名称:", parent=self.root)
        if not name:
            return
        name = name.strip()
        if not name:
            return
        if name in self.schemes:
            messagebox.showwarning("警告", f"方案 '{name}' 已存在")
            return
        self.schemes[name] = {}
        self.current_scheme = name
        self.scheme_combo["values"] = list(self.schemes.keys())
        self.scheme_combo.set(name)
        with self.tracking_lock:
            self.tracking_programs.clear()
        self.update_tracking_display()
        self.update_program_list()
        self.save_schemes_to_file()
        self.clear_scheme_modified()
        messagebox.showinfo("成功", f"已创建新方案 '{name}'，请添加程序到该方案")

    def save_current_scheme(self, silent=False):
        if not self.current_scheme:
            messagebox.showwarning("警告", "没有选中的方案")
            return
        self.save_current_scheme_data()
        self.save_schemes_to_file()
        self.clear_scheme_modified()
        if not silent:
            messagebox.showinfo("成功", f"方案 '{self.current_scheme}' 已保存")

    def delete_scheme(self):
        scheme_name = self.scheme_combo.get().replace(" *", "")
        if not scheme_name or scheme_name not in self.schemes:
            messagebox.showwarning("警告", "请选择要删除的方案")
            return
        if not messagebox.askyesno("确认", f"确定要删除方案 '{scheme_name}' 吗？（不会删除已记录的时间数据）"):
            return
        del self.schemes[scheme_name]
        self.scheme_combo["values"] = list(self.schemes.keys())
        if self.schemes:
            new_scheme = next(iter(self.schemes))
            self.scheme_combo.set(new_scheme)
            self.current_scheme = new_scheme
            self.apply_current_scheme()
        else:
            self.schemes["default"] = {}
            self.scheme_combo["values"] = ["default"]
            self.scheme_combo.set("default")
            self.current_scheme = "default"
            with self.tracking_lock:
                self.tracking_programs.clear()
            self.update_tracking_display()
            self.update_program_list()
        self.save_schemes_to_file()
        self.clear_scheme_modified()

    # -----------------------------------------------------------------------
    # 程序列表与监控增删
    # -----------------------------------------------------------------------

    def update_program_list(self, force=False):
        if force or not self.process_snapshot:
            snapshots = get_running_processes()
            self.process_snapshot = snapshots
        else:
            snapshots = self.process_snapshot
        self.last_list_refresh = time.monotonic()

        selected = set(self.program_tree.selection())
        for item in self.program_tree.get_children():
            self.program_tree.delete(item)

        with self.tracking_lock:
            tracked = set(self.tracking_programs.keys())
        hidden = self.hidden_programs

        rows = [(name, mem) for name, mem in snapshots.items()
                if name and name not in tracked and name not in hidden]
        rows.sort(key=lambda x: x[1], reverse=True)
        for name, mem in rows:
            self.program_tree.insert("", tk.END, iid=name, values=(name, f"{mem:.1f} MB"))
            if name in selected and self.program_tree.exists(name):
                self.program_tree.selection_add(name)

        total_mem = sum(snapshots.values())
        if self.is_tracking:
            self.set_status(f"监控中 · {len(tracked)} 个程序 · 运行 {len(snapshots)} 个进程 · 总内存 {total_mem:.0f} MB")
        else:
            self.set_status(f"监控已暂停 · 运行 {len(snapshots)} 个进程 · 总内存 {total_mem:.0f} MB")

    def add_to_tracking(self):
        selected = list(self.program_tree.selection())
        if not selected:
            messagebox.showwarning("警告", "请先选择要监控的程序")
            return
        existing = set(selected) & set(self.tracking_programs.keys())
        selected = [p for p in selected if p not in existing]
        if not selected:
            messagebox.showinfo("提示", "选中的程序已在监控列表中")
            return
        # 多选时只问一次监控类型，统一应用；单选沿用原来的选择对话框
        if len(selected) == 1:
            t = self.ask_tracking_type(selected[0])
            if t is None:
                return
            types = {selected[0]: t}
        else:
            t = self.ask_tracking_type(f"已选中的 {len(selected)} 个程序", batch=True)
            if t is None:
                return
            types = {p: t for p in selected}

        with self.tracking_lock:
            for program, track_type in types.items():
                g = self.programs.get(program, {
                    "total_time": 0, "foreground_time": 0, "background_time": 0, "daily_data": {}
                })
                self.tracking_programs[program] = {
                    "type": track_type,
                    "total_time": g.get("total_time", 0),
                    "foreground_time": g.get("foreground_time", 0),
                    "background_time": g.get("background_time", 0),
                    "daily_data": g.get("daily_data", {}),
                    "is_running": False,
                }
        self.update_tracking_display()
        self.update_program_list()
        self.mark_scheme_modified()
        self.set_status(f"已添加 {len(types)} 个程序到监控")

    def ask_tracking_type(self, program_name, batch=False):
        dialog = tk.Toplevel(self.root)
        dialog.title("选择监控类型")
        dialog.geometry("340x160")
        dialog.transient(self.root)
        dialog.grab_set()
        if self.icon_path:
            try:
                dialog.iconbitmap(self.icon_path)
            except Exception:
                pass

        label = f"为 {program_name} 选择监控类型:" if not batch else f"为 {program_name} 统一选择监控类型:"
        ttk.Label(dialog, text=label, font=(FONT_FAMILY, 9)).pack(pady=10)
        tracking_type = tk.StringVar(value="foreground")
        ttk.Radiobutton(dialog, text="前台监控（仅统计成为活动窗口的时间）",
                        variable=tracking_type, value="foreground").pack(anchor=tk.W, padx=18)
        ttk.Radiobutton(dialog, text="后台监控（只要进程在运行就计入）",
                        variable=tracking_type, value="background").pack(anchor=tk.W, padx=18)

        result = {"value": None}

        def confirm():
            result["value"] = tracking_type.get()
            dialog.destroy()

        ttk.Button(dialog, text="确定", command=confirm).pack(pady=10)
        self.root.wait_window(dialog)
        return result["value"]

    def remove_from_tracking(self):
        selected = list(self.tracking_tree.selection())
        if not selected:
            messagebox.showwarning("警告", "请先选择要删除的程序")
            return
        with self.tracking_lock:
            for program in selected:
                self.tracking_programs.pop(program, None)
        self.update_tracking_display()
        self.update_program_list()
        self.mark_scheme_modified()
        self.set_status(f"已移出 {len(selected)} 个程序")

    def _tracking_values(self, program, data):
        note = self.program_notes.get(program, "")
        display_name = f"{program} ({note})" if note else program
        return (
            display_name,
            "后台" if data["type"] == "background" else "前台",
            format_time(data["total_time"]),
            format_time(data["foreground_time"]),
            format_time(data["background_time"]),
        )

    def update_tracking_display(self):
        """增量刷新：只更新时间变化的单元格，不重建整棵树，消除闪烁与选中态丢失"""
        with self.tracking_lock:
            items = [(p, dict(d)) for p, d in self.tracking_programs.items()]
        existing = set(self.tracking_tree.get_children())
        wanted = set()
        for program, data in items:
            wanted.add(program)
            values = self._tracking_values(program, data)
            if program in existing:
                if self.tracking_tree.item(program, "values") != values:
                    self.tracking_tree.item(program, values=values)
            else:
                self.tracking_tree.insert("", tk.END, iid=program, values=values)
        for iid in existing - wanted:
            self.tracking_tree.delete(iid)
        self.tracking_row_ids = {p: p for p, _ in items}
        if self.last_highlighted_program:
            self.highlight_in_treeview(self.tracking_tree, self.last_highlighted_program)

    # -----------------------------------------------------------------------
    # 监控引擎
    # -----------------------------------------------------------------------

    def start_tracking_automatically(self):
        if self.tracking_programs:
            self.is_tracking = True
            self.track_button.config(text="暂停监控")
            self.tracking_thread = threading.Thread(target=self.track_programs, daemon=True)
            self.tracking_thread.start()

    def toggle_tracking(self):
        if not self.is_tracking:
            if not self.tracking_programs:
                messagebox.showwarning("警告", "请先添加要监控的程序")
                return
            self.is_tracking = True
            self.track_button.config(text="暂停监控")
            self.tracking_thread = threading.Thread(target=self.track_programs, daemon=True)
            self.tracking_thread.start()
        else:
            self.is_tracking = False
            self.track_button.config(text="开始监控")
            self.set_status("监控已暂停")

    @staticmethod
    def _split_by_date(prev_dt, now_dt, delta):
        """把一段采样时间按自然日拆分，保证跨午夜不串日"""
        if prev_dt.date() == now_dt.date():
            return [(prev_dt.strftime("%Y-%m-%d"), delta)]
        midnight = (prev_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        first = max(0.0, (midnight - prev_dt).total_seconds())
        second = max(0.0, delta - first)
        out = []
        if first > 0:
            out.append((prev_dt.strftime("%Y-%m-%d"), first))
        if second > 0:
            out.append((now_dt.strftime("%Y-%m-%d"), second))
        return out

    @staticmethod
    def _accumulate(target, date_slots, total_delta, fg_delta, bg_delta):
        target["total_time"] += total_delta
        target["foreground_time"] += fg_delta
        target["background_time"] += bg_delta
        daily = target.setdefault("daily_data", {})
        for date_str, sec in date_slots:
            ratio = sec / total_delta if total_delta > 0 else 0
            d = daily.setdefault(date_str, {
                "total_time": 0, "foreground_time": 0, "background_time": 0
            })
            d["total_time"] += sec
            d["foreground_time"] += fg_delta * ratio
            d["background_time"] += bg_delta * ratio

    def track_programs(self):
        self.last_tick_mono = time.monotonic()
        self.last_tick_dt = datetime.now()
        while self.is_tracking:
            tick_start = time.monotonic()
            now_dt = datetime.now()
            delta = tick_start - self.last_tick_mono
            if delta <= 0:
                delta = 1.0
            elif delta > MAX_TICK_DELTA:
                log_message(f"检测到 {delta:.1f} 秒的长间隔（可能休眠），本轮仅计 1 秒")
                delta = 1.0

            active_program = get_foreground_process_name()
            snapshots = get_running_processes()
            self.process_snapshot = snapshots
            date_slots = self._split_by_date(self.last_tick_dt, now_dt, delta)

            with self.tracking_lock:
                for program, data in self.tracking_programs.items():
                    is_running = program in snapshots
                    data["is_running"] = is_running
                    if not is_running:
                        continue
                    is_fg = (program == active_program)
                    fg_delta = delta if (data["type"] == "foreground" and is_fg) else 0.0
                    bg_delta = delta if data["type"] == "background" else 0.0

                    self._accumulate(data, date_slots, delta, fg_delta, bg_delta)
                    g = self.programs.setdefault(program, {
                        "total_time": 0, "foreground_time": 0, "background_time": 0, "daily_data": {}
                    })
                    self._accumulate(g, date_slots, delta, fg_delta, bg_delta)

            self.ui_call(self.update_tracking_display)
            if self.auto_refresh and tick_start - self.last_list_refresh >= LIST_REFRESH_INTERVAL:
                self.ui_call(self.update_program_list)
            if tick_start - self.last_save_time >= SAVE_INTERVAL:
                with self.tracking_lock:
                    self.save_data()
                self.last_save_time = tick_start

            self.last_tick_mono = tick_start
            self.last_tick_dt = now_dt
            time.sleep(max(0.05, 1.0 - (time.monotonic() - tick_start)))

    def clear_data(self):
        if not messagebox.askyesno("确认", "确定要清除所有监控数据吗？\n（建议先使用「备份数据」保存一份）"):
            return
        with self.tracking_lock:
            self.programs.clear()
            for data in self.tracking_programs.values():
                data.update({
                    "total_time": 0, "foreground_time": 0, "background_time": 0, "daily_data": {}
                })
        self.save_data()
        self.update_tracking_display()
        self.set_status("已清除全部时间记录")

    def set_status(self, text):
        try:
            self.status_var.set(text)
        except Exception:
            pass

    # -----------------------------------------------------------------------
    # 隐藏程序 / 备注
    # -----------------------------------------------------------------------

    def hide_selected_programs(self):
        selected = list(self.program_tree.selection())
        if not selected:
            messagebox.showwarning("警告", "请先选择要隐藏的程序")
            return
        self.hidden_programs.update(selected)
        self.save_hidden_programs()
        self.update_program_list()
        messagebox.showinfo("成功", f"已隐藏 {len(selected)} 个程序")

    def manage_hidden_programs(self):
        win = tk.Toplevel(self.root)
        win.title("管理隐藏的程序")
        win.geometry("620x440")
        win.transient(self.root)
        if self.icon_path:
            try:
                win.iconbitmap(self.icon_path)
            except Exception:
                pass
        main = ttk.Frame(win, padding=10)
        main.pack(fill=tk.BOTH, expand=True)
        ttk.Label(main, text="已隐藏的程序", font=(FONT_FAMILY, 12, "bold")).pack(pady=(0, 8))
        list_frame = ttk.Frame(main)
        list_frame.pack(fill=tk.BOTH, expand=True)
        listbox = tk.Listbox(list_frame, selectmode=tk.MULTIPLE, font=(FONT_FAMILY, 9))
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=listbox.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        listbox.configure(yscrollcommand=sb.set)
        for program in sorted(self.hidden_programs):
            listbox.insert(tk.END, program)

        def refresh():
            listbox.delete(0, tk.END)
            for program in sorted(self.hidden_programs):
                listbox.insert(tk.END, program)
            status_label.config(text=f"共隐藏 {len(self.hidden_programs)} 个程序")
            self.update_program_list()

        def restore_selected():
            indices = listbox.curselection()
            if not indices:
                messagebox.showwarning("警告", "请先选择要恢复显示的程序", parent=win)
                return
            names = [listbox.get(i) for i in indices]
            self.hidden_programs.difference_update(names)
            refresh()
            messagebox.showinfo("成功", f"已恢复显示 {len(names)} 个程序", parent=win)

        def restore_all():
            count = len(self.hidden_programs)
            if not count:
                messagebox.showwarning("警告", "没有已隐藏的程序", parent=win)
                return
            self.hidden_programs.clear()
            refresh()
            messagebox.showinfo("成功", f"已恢复显示全部 {count} 个程序", parent=win)

        btn = ttk.Frame(main)
        btn.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btn, text="恢复选中程序", command=restore_selected).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(btn, text="恢复全部程序", command=restore_all).pack(side=tk.LEFT)
        status_label = ttk.Label(main, text=f"共隐藏 {len(self.hidden_programs)} 个程序")
        status_label.pack(pady=(8, 0))

    def manage_notes(self):
        win = tk.Toplevel(self.root)
        win.title("管理程序备注")
        win.geometry("720x500")
        win.transient(self.root)
        if self.icon_path:
            try:
                win.iconbitmap(self.icon_path)
            except Exception:
                pass
        main = ttk.Frame(win, padding=10)
        main.pack(fill=tk.BOTH, expand=True)
        header = ttk.Frame(main)
        header.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(header, text="程序备注管理", font=(FONT_FAMILY, 12, "bold")).pack(side=tk.LEFT)
        search_frame = ttk.Frame(header)
        search_frame.pack(side=tk.RIGHT)
        ttk.Label(search_frame, text="搜索:").pack(side=tk.LEFT, padx=(0, 5))
        search_var = tk.StringVar()
        search_entry = ttk.Entry(search_frame, textvariable=search_var, width=22)
        search_entry.pack(side=tk.LEFT)

        columns = ("程序名", "备注")
        tree = ttk.Treeview(main, columns=columns, show="headings")
        tree.heading("程序名", text="程序名")
        tree.heading("备注", text="备注")
        tree.column("程序名", width=230)
        tree.column("备注", width=400)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(main, orient=tk.VERTICAL, command=tree.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tree.configure(yscrollcommand=sb.set)
        tree.tag_configure("match", background="#FFF6C8")
        tree.tag_configure("nomatch", foreground="#AAAAAA")

        def all_program_names():
            names = set(self.program_notes.keys())
            names.update(self.tracking_programs.keys())
            names.update(self.programs.keys())
            return sorted(names)

        def refresh():
            for item in tree.get_children():
                tree.delete(item)
            for program in all_program_names():
                tree.insert("", tk.END, iid=program, values=(program, self.program_notes.get(program, "")))
            status_label.config(text=f"共 {len(self.program_notes)} 个程序有备注")

        def perform_search(*args):
            key = search_var.get().strip().lower()
            for item in tree.get_children():
                vals = tree.item(item, "values")
                hit = (not key) or key in vals[0].lower() or key in vals[1].lower()
                tree.item(item, tags=("match",) if (key and hit) else (() if not key else ("nomatch",)))
                if key and hit:
                    tree.see(item)

        search_var.trace_add("write", perform_search)
        refresh()

        def add_or_edit():
            selected = tree.selection()
            program = selected[0] if selected else simpledialog.askstring("添加程序", "请输入程序名称:", parent=win)
            if not program:
                return
            new_note = simpledialog.askstring(
                "编辑备注", f"请输入 '{program}' 的备注（留空则清除）:",
                parent=win, initialvalue=self.program_notes.get(program, "")
            )
            if new_note is None:
                return
            if new_note.strip():
                self.program_notes[program] = new_note.strip()
            else:
                self.program_notes.pop(program, None)
            self.save_notes()
            refresh()
            self.update_tracking_display()

        def delete_note():
            selected = tree.selection()
            if not selected:
                messagebox.showwarning("警告", "请先选择要删除备注的程序", parent=win)
                return
            for program in selected:
                self.program_notes.pop(program, None)
            self.save_notes()
            refresh()
            self.update_tracking_display()

        btn = ttk.Frame(main)
        btn.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btn, text="添加/编辑备注", command=add_or_edit).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(btn, text="删除备注", command=delete_note).pack(side=tk.LEFT)
        status_label = ttk.Label(main, text=f"共 {len(self.program_notes)} 个程序有备注")
        status_label.pack(pady=(8, 0))

    # -----------------------------------------------------------------------
    # 统计报表
    # -----------------------------------------------------------------------

    def show_statistics(self):
        win = tk.Toplevel(self.root)
        win.title(f"{APP_NAME} v{APP_VERSION} - 统计报表")
        win.geometry("880x620")
        win.minsize(720, 480)
        if self.icon_path:
            try:
                win.iconbitmap(self.icon_path)
            except Exception:
                pass
        self.create_statistics_widgets(win)

    def create_statistics_widgets(self, parent):
        range_frame = ttk.LabelFrame(parent, text="统计时间范围", padding=10)
        range_frame.pack(fill=tk.X, padx=10, pady=(10, 4))
        range_var = tk.StringVar(value="day")
        for idx, (text, val) in enumerate([("今日", "day"), ("本周", "week"), ("本月", "month"), ("全部", "all"), ("自定义", "custom")]):
            ttk.Radiobutton(range_frame, text=text, variable=range_var, value=val).grid(row=0, column=idx, sticky=tk.W, padx=(0, 12))

        custom_frame = ttk.Frame(range_frame)
        custom_frame.grid(row=1, column=0, columnspan=5, sticky=tk.W, pady=(6, 0))
        ttk.Label(custom_frame, text="从:").pack(side=tk.LEFT)
        start_entry = ttk.Entry(custom_frame, width=13)
        start_entry.pack(side=tk.LEFT, padx=5)
        start_entry.insert(0, datetime.now().strftime("%Y-%m-%d"))
        ttk.Label(custom_frame, text="到:").pack(side=tk.LEFT, padx=(12, 0))
        end_entry = ttk.Entry(custom_frame, width=13)
        end_entry.pack(side=tk.LEFT, padx=5)
        end_entry.insert(0, datetime.now().strftime("%Y-%m-%d"))
        ttk.Label(custom_frame, text="筛选:").pack(side=tk.LEFT, padx=(18, 5))
        filter_var = tk.StringVar()
        filter_entry = ttk.Entry(custom_frame, textvariable=filter_var, width=18)
        filter_entry.pack(side=tk.LEFT)

        def calc_range():
            mode = range_var.get()
            if mode == "custom":
                try:
                    return (datetime.strptime(start_entry.get(), "%Y-%m-%d"),
                            datetime.strptime(end_entry.get(), "%Y-%m-%d"))
                except ValueError:
                    messagebox.showerror("错误", "日期格式错误，请使用 YYYY-MM-DD 格式", parent=parent)
                    return None
            end = datetime.now()
            if mode == "day":
                start = end.replace(hour=0, minute=0, second=0, microsecond=0)
            elif mode == "week":
                start = (end - timedelta(days=end.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            elif mode == "month":
                start = end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            else:
                start = datetime(1970, 1, 1)
            return start, end

        result_frame = ttk.LabelFrame(parent, text="统计结果（点击列标题可排序）", padding=10)
        result_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        columns = ("程序名", "总时间", "前台时间", "后台时间")
        tree = ttk.Treeview(result_frame, columns=columns, show="headings")
        for col in columns:
            tree.heading(col, text=col, command=lambda c=col: self.treeview_sort_column(tree, c, False))
            tree.column(col, width=170 if col == "程序名" else 140, anchor=tk.W if col == "程序名" else tk.CENTER)
        tree.tag_configure("total_row", background="#E8F5F0", font=(FONT_FAMILY, 9, "bold"))
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(result_frame, orient=tk.VERTICAL, command=tree.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tree.configure(yscrollcommand=sb.set)

        state = {"start": None, "end": None, "rows": []}

        def report():
            r = calc_range()
            if r is None:
                return
            state["start"], state["end"] = r
            self.generate_statistics_report(tree, r[0], r[1], filter_var.get().strip().lower(), state)

        def export_csv():
            rows = state["rows"]
            if not rows:
                messagebox.showinfo("提示", "当前没有可导出的数据", parent=parent)
                return
            path = filedialog.asksaveasfilename(
                parent=parent, title="导出统计报表", defaultextension=".csv",
                filetypes=[("CSV 文件", "*.csv")],
                initialfilename=f"喵踪时录统计_{datetime.now():%Y%m%d}.csv"
            )
            if not path:
                return
            import csv
            try:
                with open(path, "w", encoding="utf-8-sig", newline="") as f:
                    w = csv.writer(f)
                    w.writerow(["程序名", "备注", "总时间", "前台时间", "后台时间"])
                    for program, (display, total, fg, bg) in rows:
                        w.writerow([program, self.program_notes.get(program, ""),
                                    format_time(total), format_time(fg), format_time(bg)])
                messagebox.showinfo("成功", f"已导出 {len(rows)} 条记录到：\n{path}", parent=parent)
            except Exception as e:
                messagebox.showerror("错误", f"导出失败：{e}", parent=parent)

        action_frame = ttk.Frame(parent)
        action_frame.pack(fill=tk.X, padx=10, pady=(4, 10))
        ttk.Button(action_frame, text="生成报告", command=report).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(action_frame, text="导出 CSV", command=export_csv).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(action_frame, text="数据体检", command=lambda: self.show_data_health(parent)).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(action_frame, text="备份全部数据", command=self.backup_data).pack(side=tk.LEFT)
        filter_var.trace_add("write", lambda *a: report())
        for rb in range_frame.winfo_children():
            if isinstance(rb, ttk.Radiobutton):
                rb.configure(command=report)
        report()

    def generate_statistics_report(self, tree, start_date, end_date, keyword="", state=None):
        for item in tree.get_children():
            tree.delete(item)
        program_stats = {}
        for program, data in self.programs.items():
            total = fg = bg = 0.0
            for date_str, daily in (data.get("daily_data") or {}).items():
                try:
                    d = datetime.strptime(date_str, "%Y-%m-%d")
                except ValueError:
                    continue
                if start_date.date() <= d.date() <= end_date.date():
                    total += daily.get("total_time", 0)
                    fg += daily.get("foreground_time", 0)
                    bg += daily.get("background_time", 0)
            if total > 0:
                program_stats[program] = (total, fg, bg)

        rows = []
        for program, (total, fg, bg) in program_stats.items():
            note = self.program_notes.get(program, "")
            display = f"{program} ({note})" if note else program
            if keyword and keyword not in display.lower():
                continue
            rows.append((program, (display, total, fg, bg)))
        rows.sort(key=lambda x: x[1][1], reverse=True)
        if state is not None:
            state["rows"] = rows

        for program, (display, total, fg, bg) in rows:
            tree.insert("", tk.END, iid=program, values=(display, format_time(total), format_time(fg), format_time(bg)))
        sum_total = sum(v[1] for _, v in rows)
        sum_fg = sum(v[2] for _, v in rows)
        sum_bg = sum(v[3] for _, v in rows)
        tree.insert("", tk.END, iid="__total__",
                    values=(f"合计（{len(rows)} 个程序）", format_time(sum_total), format_time(sum_fg), format_time(sum_bg)),
                    tags=("total_row",))
        tree.heading("总时间", text="总时间 ↓",
                     command=lambda: self.treeview_sort_column(tree, "总时间", False))

    def treeview_sort_column(self, tree, col, reverse):
        rows = [(tree.set(k, col), k) for k in tree.get_children("") if k != "__total__"]
        if col in ("总时间", "前台时间", "后台时间"):
            rows.sort(key=lambda x: parse_time_to_seconds(x[0]), reverse=reverse)
        else:
            rows.sort(key=lambda x: x[0].lower(), reverse=reverse)
        for idx, (_, k) in enumerate(rows):
            tree.move(k, "", idx)
        if tree.exists("__total__"):
            tree.move("__total__", "", tk.END)
        new_reverse = not reverse
        arrow = " ↑" if new_reverse else " ↓"
        tree.heading(col, text=col + arrow,
                     command=lambda: self.treeview_sort_column(tree, col, new_reverse))

    # -----------------------------------------------------------------------
    # 数据体检与修复
    # -----------------------------------------------------------------------

    def detect_data_anomalies(self):
        """识别旧版计时缺陷造成的数据污染：单日超 24 小时，或多个程序被同步累加相同大数值"""
        by_date = {}
        for program, data in self.programs.items():
            for date_str, daily in (data.get("daily_data") or {}).items():
                by_date.setdefault(date_str, []).append((
                    program,
                    float(daily.get("total_time", 0) or 0),
                    float(daily.get("foreground_time", 0) or 0),
                ))
        anomalies = []
        for date_str, rows in sorted(by_date.items(), reverse=True):
            bad = {}
            groups = {}
            for program, total, fg in rows:
                if total > 24 * 3600:
                    bad[program] = (total, fg, "单日超过 24 小时")
                if total > 6 * 3600:
                    groups.setdefault(round(total, 2), []).append(program)
            for val, programs in groups.items():
                if len(programs) >= 3:
                    fg_map = {p: fg for p, _, fg in rows}
                    for p in programs:
                        bad.setdefault(p, (val, fg_map.get(p, 0), "多程序同步异常累加"))
            if bad:
                anomalies.append((date_str, bad))
        return anomalies

    def repair_data_anomalies(self, anomalies):
        """备份后，将受污染日期的总/后台时间校正为可信的前台时间，并重算全局累计"""
        self.backup_data(silent=True)
        touched = set()
        for date_str, bad in anomalies:
            for program in bad:
                daily = self.programs.get(program, {}).get("daily_data", {}).get(date_str)
                if not daily:
                    continue
                daily["total_time"] = float(daily.get("foreground_time", 0) or 0)
                daily["background_time"] = 0.0
                touched.add(program)
        for program in touched:
            g = self.programs[program]
            g["total_time"] = sum(float(d.get("total_time", 0) or 0) for d in g["daily_data"].values())
            g["foreground_time"] = sum(float(d.get("foreground_time", 0) or 0) for d in g["daily_data"].values())
            g["background_time"] = sum(float(d.get("background_time", 0) or 0) for d in g["daily_data"].values())
            t = self.tracking_programs.get(program)
            if t:
                t["total_time"] = g["total_time"]
                t["foreground_time"] = g["foreground_time"]
                t["background_time"] = g["background_time"]
                t["daily_data"] = g["daily_data"]
        self.save_data()
        self.update_tracking_display()
        return len(touched)

    def show_data_health(self, parent):
        anomalies = self.detect_data_anomalies()
        win = tk.Toplevel(parent)
        win.title("数据体检")
        win.geometry("720x480")
        win.transient(parent)
        if self.icon_path:
            try:
                win.iconbitmap(self.icon_path)
            except Exception:
                pass
        main = ttk.Frame(win, padding=12)
        main.pack(fill=tk.BOTH, expand=True)
        if not anomalies:
            ttk.Label(main, text="数据体检通过：未发现异常累加工时。", font=(FONT_FAMILY, 11, "bold")).pack(pady=30)
            return

        affected = set()
        for _, bad in anomalies:
            affected.update(bad.keys())
        ttk.Label(main, text="发现疑似异常记录（旧版计时缺陷：单日所有程序被同步累加 24～48 小时）",
                  font=(FONT_FAMILY, 11, "bold"), foreground="#B45309").pack(anchor=tk.W)
        ttk.Label(main, text=f"异常日期：{len(anomalies)} 天 ｜ 涉及程序：{len(affected)} 个\n"
                             "前台时间相对可信；受污染的是「总时间」和「后台时间」。\n"
                             "修复会先自动备份全部数据，再把异常日期的总时间校正为前台时间、后台时间归零，并同步重算累计值。",
                  justify=tk.LEFT).pack(anchor=tk.W, pady=(8, 10))

        cols = ("日期", "涉及程序数", "异常总时长示例", "可信前台时长示例")
        tree = ttk.Treeview(main, columns=cols, show="headings", height=10)
        for c in cols:
            tree.heading(c, text=c)
            tree.column(c, width=150)
        tree.pack(fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(main, orient=tk.VERTICAL, command=tree.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tree.configure(yscrollcommand=sb.set)
        for date_str, bad in anomalies[:60]:
            sample = next(iter(bad.items()))
            tree.insert("", tk.END, values=(
                date_str, len(bad), format_time(sample[1][0]), format_time(sample[1][1])
            ))
        ttk.Label(main, text=f"（列表仅显示最近 60 天，共 {len(anomalies)} 天）").pack(anchor=tk.W, pady=(4, 0))

        def do_repair():
            if not messagebox.askyesno("确认修复",
                                       "修复前会自动备份当前全部数据。\n\n"
                                       "修复后，异常日期的「总时间/后台时间」将以可信的「前台时间」为准，\n"
                                       "无法还原的后台时长将被舍弃。确定继续吗？", parent=win):
                return
            count = self.repair_data_anomalies(anomalies)
            messagebox.showinfo("修复完成", f"已修复 {len(anomalies)} 天、{count} 个程序的异常记录，并已自动备份原数据。", parent=win)
            win.destroy()

        btn = ttk.Frame(main)
        btn.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btn, text="备份并修复异常数据", command=do_repair).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(btn, text="暂不修复", command=win.destroy).pack(side=tk.LEFT)

    # -----------------------------------------------------------------------
    # 数据备份与启动程序
    # -----------------------------------------------------------------------

    def backup_data(self, silent=False):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = os.path.join(self.data_dir, "手动备份", stamp)
        try:
            os.makedirs(dest, exist_ok=True)
            copied = []
            for name in DATA_FILES:
                src = self._path(name)
                if os.path.exists(src):
                    shutil.copy2(src, os.path.join(dest, name))
                    copied.append(name)
            if not silent:
                messagebox.showinfo("备份完成", f"已备份 {len(copied)} 个数据文件到：\n{dest}")
            return dest
        except Exception as e:
            if not silent:
                messagebox.showerror("错误", f"备份失败：{e}")
            return ""

    def on_program_double_click(self, event):
        iid = self.program_tree.identify_row(event.y)
        if iid:
            self.launch_application(iid)

    def launch_application(self, program_name):
        """按进程名查找并启动对应程序"""
        try:
            # 1) 通过注册表 App Paths 查找（覆盖大多数已安装软件）
            try:
                import winreg
                key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                     rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{program_name}")
                exe, _ = winreg.QueryValueEx(key, None)
                winreg.CloseKey(key)
                if exe and os.path.exists(exe.strip('"')):
                    subprocess.Popen(exe.strip('"'), shell=False)
                    self.set_status(f"已启动: {program_name}")
                    return
            except Exception:
                pass
            # 2) PATH 中查找
            for path in os.environ.get("PATH", "").split(os.pathsep):
                for candidate in (program_name, program_name + ".exe" if not program_name.endswith(".exe") else program_name):
                    full = os.path.join(path, candidate)
                    if os.path.isfile(full):
                        subprocess.Popen([full])
                        self.set_status(f"已启动: {program_name}")
                        return
            # 3) 交给 Windows 搜索
            subprocess.Popen(f'start "" "{program_name}"', shell=True)
            self.set_status(f"已尝试启动: {program_name}")
        except Exception as e:
            log_message(f"启动 {program_name} 失败：{e}", "WARN")
            messagebox.showerror("错误", f"无法启动程序：{program_name}\n{e}")

    # -----------------------------------------------------------------------
    # 版本更新（非模态横幅，不打断使用）
    # -----------------------------------------------------------------------

    def silent_check_update(self):
        if not self.updater:
            return
        def work():
            info, source, err = self.updater.check(timeout=6)
            if info and info.version != self.skipped_version:
                self.ui_call(self.show_update_banner, info, source)
        threading.Thread(target=work, daemon=True).start()

    def manual_check_update(self):
        if not self.updater:
            self.set_status("当前为源码运行模式，无内置更新")
            return
        if self.update_checking:
            self.set_status("正在检查更新，请稍候…")
            return
        self.update_checking = True
        self.check_button.config(state=tk.DISABLED, text="检查中…")
        self.set_status("正在检查更新…")

        def work():
            info, source, err = self.updater.check(timeout=8)
            self.ui_call(self._on_manual_check_done, info, source, err)

        threading.Thread(target=work, daemon=True).start()

    def _on_manual_check_done(self, info, source, err):
        self.update_checking = False
        self.check_button.config(state=tk.NORMAL, text="检查更新")
        if info:
            self.set_status(f"发现新版本 v{info.version}（来源：{source}）")
            self.show_update_banner(info, source)
        elif err:
            self.set_status(f"检查更新失败：{err}")
        else:
            self.set_status(f"已是最新版本 v{APP_VERSION}（来源：{source}）")

    def show_update_banner(self, info, source):
        self.pending_update = info
        self.banner_title.config(text=f"发现新版本 v{info.version}（当前 v{APP_VERSION} · 来源 {source}）")
        notes = (info.notes or "").strip().replace("\r", "")
        if len(notes) > 120:
            notes = notes[:120] + "…"
        self.banner_notes.config(text=notes or "已修复若干问题并优化体验，可随时更新。")
        self.banner_frame.pack(fill=tk.X, pady=(0, 8))
        self.banner_buttons.pack(fill=tk.X, pady=(4, 0))
        self.progress_bar.pack_forget()
        self.set_status(f"发现新版本 v{info.version}，可在顶部横幅选择更新")

    def dismiss_update_banner(self):
        self.banner_frame.pack_forget()
        self.progress_bar.pack_forget()

    def start_update(self):
        info = getattr(self, "pending_update", None)
        if not info or not self.updater:
            return
        self.update_cancel.clear()
        self.banner_buttons.pack_forget()
        self.progress_bar.pack(fill=tk.X, pady=(4, 0))
        self.progress_var.set(0)
        self.banner_notes.config(text="准备下载新版本…")
        self.set_status("正在下载新版本…")

        def work():
            try:
                path = self.updater.download(info, progress=self._on_download_progress, cancel=self.update_cancel)
                self.ui_call(self._on_download_done, path, None)
            except Exception as e:
                self.ui_call(self._on_download_done, None, str(e))

        threading.Thread(target=work, daemon=True).start()

    def _on_download_progress(self, pct, stage):
        def update():
            self.progress_var.set(pct)
            self.banner_notes.config(text=f"{stage} {int(pct * 100)}%")
            self.set_status(f"更新：{stage} {int(pct * 100)}%")
        self.ui_call(update)

    def _on_download_done(self, path, err):
        if err or not path:
            self.banner_notes.config(text=f"下载失败：{err}（不影响当前使用）")
            self.banner_buttons.pack(fill=tk.X, pady=(4, 0))
            self.set_status(f"更新下载失败：{err}")
            return
        ok, msg = self.updater.apply(path)
        if not ok:
            self.banner_notes.config(text=msg)
            self.banner_buttons.pack(fill=tk.X, pady=(4, 0))
            self.set_status(msg)
            return
        self.banner_notes.config(text=f"{msg}。软件不会自动关闭，可随时重启使用新版。")
        for w in self.banner_buttons.winfo_children():
            w.destroy()
        ttk.Button(self.banner_buttons, text="立即重启", command=self.restart_app).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(self.banner_buttons, text="稍后重启", command=self.dismiss_update_banner).pack(side=tk.LEFT)
        self.banner_buttons.pack(fill=tk.X, pady=(4, 0))
        self.set_status("新版本已安装，可点「立即重启」或稍后手动重开")

    def restart_app(self):
        self.on_closing()
        if self.updater and self.updater.restart():
            self.root.quit()
            self.root.destroy()
            # 3 秒兜底，确保单文件程序彻底退出
            def force_exit():
                time.sleep(3)
                os._exit(0)
            threading.Thread(target=force_exit, daemon=True).start()
        else:
            messagebox.showinfo("提示", "请手动关闭并重新打开程序以使用新版本")

    # -----------------------------------------------------------------------
    # 界面搭建
    # -----------------------------------------------------------------------

    def create_widgets(self):
        style = ttk.Style()
        try:
            style.configure(".", font=(FONT_FAMILY, 9))
            style.configure("Treeview", rowheight=24)
            style.configure("Treeview.Heading", font=(FONT_FAMILY, 9, "bold"))
        except Exception:
            pass

        main = ttk.Frame(self.root, padding=10)
        main.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        main.columnconfigure(1, weight=1)
        main.rowconfigure(1, weight=1)

        # 顶部抬头：标题 + 常驻版本号 + 检查更新
        header = ttk.Frame(main)
        header.grid(row=0, column=0, columnspan=3, pady=(0, 8), sticky=(tk.W, tk.E))
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text="程序使用时间统计", font=(FONT_FAMILY, 15, "bold")).grid(row=0, column=0, sticky=tk.W)
        right = ttk.Frame(header)
        right.grid(row=0, column=1, sticky=tk.E)
        ttk.Label(right, text=f"v{APP_VERSION}", foreground="#00806A", font=(FONT_FAMILY, 9, "bold")).pack(side=tk.LEFT, padx=(0, 8))
        self.check_button = ttk.Button(right, text="检查更新", command=self.manual_check_update, width=10)
        self.check_button.pack(side=tk.LEFT)
        self.health_button = ttk.Button(right, text="数据体检",
                                        command=lambda: self.show_data_health(self.root))
        self.scheme_sep_label = ttk.Label(right, text="  |  当前方案:", font=(FONT_FAMILY, 9))
        self.scheme_sep_label.pack(side=tk.LEFT, padx=(8, 5))

        self.scheme_combo = ttk.Combobox(right, values=list(self.schemes.keys()), width=14)
        self.scheme_combo.pack(side=tk.LEFT, padx=(0, 5))
        self.scheme_combo.bind("<<ComboboxSelected>>", self.on_scheme_selected)
        if self.current_scheme in self.schemes:
            self.scheme_combo.set(self.current_scheme)
        elif self.schemes:
            self.current_scheme = next(iter(self.schemes))
            self.scheme_combo.set(self.current_scheme)
        ttk.Button(right, text="新增方案", command=self.create_new_scheme).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(right, text="保存方案", command=self.save_current_scheme).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(right, text="删除方案", command=self.delete_scheme).pack(side=tk.LEFT)

        # 非模态更新横幅（默认隐藏）
        self.banner_frame = ttk.LabelFrame(main, text="版本更新", padding=8)
        self.banner_title = ttk.Label(self.banner_frame, text="", font=(FONT_FAMILY, 9, "bold"))
        self.banner_title.pack(fill=tk.X)
        self.banner_notes = ttk.Label(self.banner_frame, text="", wraplength=900, justify=tk.LEFT)
        self.banner_notes.pack(fill=tk.X, pady=(3, 0))
        self.banner_buttons = ttk.Frame(self.banner_frame)
        ttk.Button(self.banner_buttons, text="立即更新", command=self.start_update).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(self.banner_buttons, text="跳过此版本",
                   command=lambda: (setattr(self, "skipped_version", getattr(self, "pending_update", None).version
                                             if getattr(self, "pending_update", None) else None),
                                    self.dismiss_update_banner())).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(self.banner_buttons, text="稍后再说", command=self.dismiss_update_banner).pack(side=tk.LEFT)
        self.progress_var = tk.DoubleVar()
        self.progress_bar = ttk.Progressbar(self.banner_frame, variable=self.progress_var, maximum=1.0)

        # 运行中的程序列表
        list_frame = ttk.LabelFrame(main, text="当前运行的程序（按内存占用排序，双击可启动）", padding=5)
        list_frame.grid(row=1, column=0, columnspan=3, sticky=(tk.W, tk.E, tk.N, tk.S), pady=(0, 8))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        self.program_tree = ttk.Treeview(list_frame, columns=("程序名", "内存占用"), show="headings", selectmode="extended")
        self.program_tree.heading("程序名", text="程序名", command=lambda: self.sort_tree(self.program_tree, "程序名"))
        self.program_tree.heading("内存占用", text="内存占用", command=lambda: self.sort_tree(self.program_tree, "内存占用"))
        self.program_tree.column("程序名", width=340)
        self.program_tree.column("内存占用", width=120, anchor=tk.E)
        self.program_tree.tag_configure("highlight", background="#FFE066")
        self.program_tree.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        self.program_tree.bind("<Button-1>", lambda e: self.on_treeview_click(e, self.program_tree))
        self.program_tree.bind("<Double-1>", self.on_program_double_click)
        sb1 = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.program_tree.yview)
        sb1.grid(row=0, column=1, sticky=(tk.N, tk.S))
        self.program_tree.configure(yscrollcommand=sb1.set)

        # 操作按钮
        btn_frame = ttk.Frame(main)
        btn_frame.grid(row=2, column=0, columnspan=3, pady=(0, 8))
        buttons = [
            ("刷新列表", lambda: self.update_program_list(force=True)),
            ("添加监控", self.add_to_tracking),
            ("隐藏选中", self.hide_selected_programs),
            ("暂停监控", self.toggle_tracking),
            ("清除数据", self.clear_data),
            ("隐藏管理", self.manage_hidden_programs),
            ("备注管理", self.manage_notes),
            ("统计报表", self.show_statistics),
        ]
        for idx, (text, cmd) in enumerate(buttons):
            btn = ttk.Button(btn_frame, text=text, command=cmd)
            btn.grid(row=0, column=idx, padx=(0, 6))
            if text == "暂停监控":
                self.track_button = btn
        self.auto_refresh_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(btn_frame, text="自动刷新", variable=self.auto_refresh_var,
                        command=lambda: setattr(self, "auto_refresh", self.auto_refresh_var.get())).grid(row=0, column=8)

        # 监控列表
        track_frame = ttk.LabelFrame(main, text="监控中的程序（实时更新）", padding=5)
        track_frame.grid(row=3, column=0, columnspan=3, sticky=(tk.W, tk.E, tk.N, tk.S), pady=(0, 8))
        track_frame.columnconfigure(0, weight=1)
        track_frame.rowconfigure(0, weight=1)
        cols = ("程序名", "类型", "总时间", "前台时间", "后台时间")
        self.tracking_tree = ttk.Treeview(track_frame, columns=cols, show="headings")
        for col in cols:
            self.tracking_tree.heading(col, text=col)
            self.tracking_tree.column(col, width=160 if col == "程序名" else 110,
                                      anchor=tk.W if col == "程序名" else tk.CENTER)
        self.tracking_tree.tag_configure("highlight", background="#FFE066")
        self.tracking_tree.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        self.tracking_tree.bind("<Button-1>", lambda e: self.on_treeview_click(e, self.tracking_tree))
        sb2 = ttk.Scrollbar(track_frame, orient=tk.VERTICAL, command=self.tracking_tree.yview)
        sb2.grid(row=0, column=1, sticky=(tk.N, tk.S))
        self.tracking_tree.configure(yscrollcommand=sb2.set)
        ttk.Button(track_frame, text="删除选中程序", command=self.remove_from_tracking).grid(row=1, column=0, pady=(5, 0))

        # 状态栏
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(main, textvariable=self.status_var, relief=tk.SUNKEN, padding=(6, 3)).grid(
            row=4, column=0, columnspan=3, sticky=(tk.W, tk.E))

    @staticmethod
    def sort_tree(tree, col):
        rows = [(tree.set(k, col), k) for k in tree.get_children("")]
        if col == "内存占用":
            def mem_to_mb(s):
                try:
                    return float(s.replace("MB", "").strip())
                except ValueError:
                    return 0.0
            rows.sort(key=lambda x: mem_to_mb(x[0]), reverse=True)
            tree.heading(col, text="内存占用 ↓", command=lambda: AppTimeTracker.sort_tree_asc(tree, col))
        else:
            rows.sort(key=lambda x: x[0].lower())
            tree.heading(col, text="程序名 ↑", command=lambda: AppTimeTracker.sort_tree_desc(tree, col))
        for idx, (_, k) in enumerate(rows):
            tree.move(k, "", idx)

    @staticmethod
    def sort_tree_asc(tree, col):
        rows = [(tree.set(k, col), k) for k in tree.get_children("")]
        rows.sort(key=lambda x: (float(x[0].replace("MB", "").strip()) if col == "内存占用" else x[0].lower()))
        for idx, (_, k) in enumerate(rows):
            tree.move(k, "", idx)
        tree.heading(col, text=("内存占用 ↑" if col == "内存占用" else "程序名 ↑"),
                     command=lambda: AppTimeTracker.sort_tree_desc(tree, col))

    @staticmethod
    def sort_tree_desc(tree, col):
        rows = [(tree.set(k, col), k) for k in tree.get_children("")]
        rows.sort(key=lambda x: (float(x[0].replace("MB", "").strip()) if col == "内存占用" else x[0].lower()), reverse=True)
        for idx, (_, k) in enumerate(rows):
            tree.move(k, "", idx)
        tree.heading(col, text=("内存占用 ↓" if col == "内存占用" else "程序名 ↓"),
                     command=lambda: AppTimeTracker.sort_tree_asc(tree, col))

    def on_closing(self):
        self.is_tracking = False
        if self.tracking_thread and self.tracking_thread.is_alive():
            self.tracking_thread.join(timeout=2)
        self.save_current_scheme_data()
        self.save_data()
        self.save_schemes_to_file()
        self.save_hidden_programs()
        self.save_notes()
        try:
            if self.socket:
                self.socket.close()
        except Exception:
            pass
        log_message("正常退出")


def main():
    def handle_uncaught(exc_type, exc_value, exc_tb):
        import traceback
        detail = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        log_message(f"未捕获异常：\n{detail}", "ERROR")
        try:
            messagebox.showerror(f"{APP_NAME} 出错", f"程序遇到异常，已记录到日志文件：\n{get_data_dir()}\\喵踪时录.log\n\n{exc_value}")
        except Exception:
            pass

    sys.excepthook = handle_uncaught
    threading.excepthook = lambda args: handle_uncaught(args.exc_type, args.exc_value, args.exc_traceback)

    root = tk.Tk()
    try:
        app = AppTimeTracker(root)
        root.mainloop()
    except SystemExit:
        raise
    except Exception:
        handle_uncaught(*sys.exc_info())


if __name__ == "__main__":
    main()
