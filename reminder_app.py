import tkinter as tk
from tkinter import ttk, messagebox, simpledialog
import psutil
import time
import threading
import json
import os
from datetime import datetime, timedelta
import subprocess
import sys
import pystray
from PIL import Image, ImageDraw
import socket


class AppTimeTracker:
    def __init__(self, root):
        self.root = root
        self.root.title("喵踪时录 - 版权所有 © 爱吃蟹黄先生")
        self.root.geometry("900x700")

        # 检查是否已经有实例在运行
        if self.is_already_running():
            messagebox.showwarning("警告", "喵踪时录已经在运行中！")
            sys.exit(1)

        # 设置程序图标
        self.icon_path = self.get_icon_path()
        try:
            self.root.iconbitmap(self.icon_path)
        except:
            print("无法加载图标文件，程序将继续运行但没有自定义图标")

        # 存储程序使用时间的数据
        self.programs = {}  # 全局程序时间数据
        self.tracking_programs = {}  # 当前方案中监控的程序
        self.is_tracking = False
        self.tracking_thread = None
        self.current_scheme = "default"
        self.schemes = {}
        self.last_save_time = time.time()  # 记录上次保存时间
        self.tracking_lock = threading.Lock()  # 添加锁来保护数据访问
        self.hidden_programs = set()  # 存储被隐藏的程序名称
        # 存储程序备注的数据 - 提前初始化
        self.program_notes = {}  # 程序名 -> 备注

        # 新增：方案修改状态跟踪
        self.scheme_modified = False  # 标记当前方案是否被修改
        self.last_highlighted_program = None  # 最后高亮的程序
        self.highlight_timer = None  # 高亮定时器

        # 托盘图标相关
        self.tray_icon = None
        self.is_minimized_to_tray = False
        self.shutting_down = False  # 添加关闭标志
        self.tray_thread = None  # 托盘图标线程

        # 创建界面
        self.create_widgets()

        # 加载之前的数据和方案
        self.load_data()
        self.load_schemes()
        self.load_hidden_programs()
        # 加载备注数据 - 提前加载
        self.load_notes()

        # 应用当前方案
        self.apply_current_scheme()

        # 更新程序列表
        self.update_program_list()

        # 默认开始监控
        self.start_tracking_automatically()

        # 修改窗口关闭行为
        self.root.protocol("WM_DELETE_WINDOW", self.on_window_close)

        # 创建托盘图标并启动
        self.create_and_start_tray_icon()

    def on_window_close(self):
        """窗口关闭事件处理"""
        if self.scheme_modified:
            response = messagebox.askyesnocancel("保存方案",
                                                 "当前方案已修改，是否保存？\n\n"
                                                 "是 - 保存并退出\n"
                                                 "否 - 不保存退出\n"
                                                 "取消 - 返回程序")
            if response is None:  # 取消
                return
            elif response:  # 是
                self.save_current_scheme()

        # 如果用户没有取消，则最小化到托盘
        self.minimize_to_tray()

    def mark_scheme_modified(self):
        """标记方案已被修改"""
        self.scheme_modified = True
        # 在方案名称后添加星号表示未保存
        current_scheme = self.scheme_combo.get()
        if not current_scheme.endswith(' *'):
            self.scheme_combo.set(current_scheme + ' *')

    def clear_scheme_modified(self):
        """清除方案修改标记"""
        self.scheme_modified = False
        # 移除方案名称后的星号
        current_scheme = self.scheme_combo.get()
        if current_scheme.endswith(' *'):
            self.scheme_combo.set(current_scheme.replace(' *', ''))

    def highlight_program(self, program_name):
        """高亮显示指定程序"""
        # 取消之前的高亮
        self.clear_highlight()

        # 记录当前高亮的程序
        self.last_highlighted_program = program_name

        # 在两个Treeview中高亮匹配的程序
        self.highlight_in_treeview(self.program_tree, program_name)
        self.highlight_in_treeview(self.tracking_tree, program_name)

        # 设置1分钟后取消高亮
        self.highlight_timer = self.root.after(60000, self.clear_highlight)

    def highlight_in_treeview(self, treeview, program_name):
        """在指定Treeview中高亮程序"""
        for item in treeview.get_children():
            values = treeview.item(item)["values"]
            if values:  # 确保有值
                display_name = values[0]
                # 提取原始程序名（去掉备注部分）
                raw_name = display_name.split(" (")[0] if " (" in display_name else display_name
                if raw_name == program_name:
                    treeview.item(item, tags=('highlight',))
                    treeview.see(item)  # 滚动到可见位置
                    # 强制更新显示
                    treeview.update_idletasks()

    def clear_highlight(self):
        """清除所有高亮"""
        if self.highlight_timer:
            self.root.after_cancel(self.highlight_timer)
            self.highlight_timer = None

        self.last_highlighted_program = None

        # 清除两个Treeview的高亮
        for treeview in [self.program_tree, self.tracking_tree]:
            for item in treeview.get_children():
                treeview.item(item, tags=())
            # 强制更新显示
            treeview.update_idletasks()

    def on_treeview_click(self, event, treeview):
        """Treeview点击事件处理"""
        # 获取点击的项目
        item = treeview.identify_row(event.y)
        if item:
            # 获取程序名
            values = treeview.item(item)["values"]
            if values:
                program_name = values[0]
                # 提取原始程序名（去掉备注部分）
                if " (" in program_name:
                    program_name = program_name.split(" (")[0]

                # 高亮该程序
                self.highlight_program(program_name)

    def get_icon_path(self):
        """获取图标文件路径"""
        # 首先检查当前目录
        if os.path.exists("application-note.ico"):
            return "application-note.ico"

        # 检查打包后的路径
        try:
            # 移除这里的 import 语句，因为已经在文件开头导入了
            base_path = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
            icon_path = os.path.join(base_path, "application-note.ico")
            if os.path.exists(icon_path):
                return icon_path
        except:
            pass

        # 如果都没有找到，返回一个默认路径（虽然可能不存在）
        return "application-note.ico"

    def is_already_running(self):
        """检查是否已经有实例在运行"""
        try:
            # 使用socket端口绑定方式来检查单实例
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.bind(('localhost', 24389))  # 使用一个特定的端口
            return False
        except socket.error:
            # 如果端口已被占用，说明已经有实例在运行
            return True

    def create_and_start_tray_icon(self):
        """创建并启动系统托盘图标"""
        try:
            # 尝试加载图标文件
            if os.path.exists(self.icon_path):
                image = Image.open(self.icon_path)
            else:
                # 如果图标文件不存在，创建一个简单的图标
                image = Image.new('RGB', (64, 64), color='white')
                draw = ImageDraw.Draw(image)
                draw.rectangle([16, 16, 48, 48], fill='blue')

            # 创建托盘菜单
            menu = pystray.Menu(
                pystray.MenuItem("显示窗口", self.show_window),
                pystray.MenuItem("退出", self.quit_application)
            )

            # 创建托盘图标
            self.tray_icon = pystray.Icon("喵踪时录", image, "喵踪时录", menu)

            # 在单独的线程中启动托盘图标
            self.tray_thread = threading.Thread(target=self.run_tray_icon, daemon=True)
            self.tray_thread.start()

        except Exception as e:
            print(f"创建托盘图标失败: {e}")
            self.tray_icon = None

    def run_tray_icon(self):
        """运行托盘图标（在单独的线程中）"""
        try:
            if self.tray_icon:
                self.tray_icon.run()
        except Exception as e:
            print(f"托盘图标运行错误: {e}")

    def minimize_to_tray(self):
        """最小化到系统托盘"""
        self.root.withdraw()  # 隐藏窗口
        self.is_minimized_to_tray = True
        self.status_var.set("程序已最小化到系统托盘")

    def show_window(self, icon=None, item=None):
        """从托盘显示窗口"""
        # 注意：这个方法会在托盘图标的线程中被调用
        # 使用 after 方法在 GUI 线程中执行窗口显示操作
        self.root.after(0, self._show_window_delayed)

    def _show_window_delayed(self):
        """延迟显示窗口（在GUI线程中执行）"""
        self.root.deiconify()  # 显示窗口
        self.root.lift()  # 置于顶层
        self.root.focus_force()  # 获取焦点
        self.is_minimized_to_tray = False
        self.status_var.set("窗口已显示")

    def quit_application(self, icon=None, item=None):
        """退出应用程序"""
        # 设置关闭标志
        self.shutting_down = True

        # 在主线程中安排退出
        self.root.after(0, self._safe_quit)

    def _safe_quit(self):
        """安全退出应用程序（在主线程中执行）"""
        # 检查方案是否修改
        if self.scheme_modified:
            response = messagebox.askyesnocancel("保存方案",
                                                 "当前方案已修改，是否保存？\n\n"
                                                 "是 - 保存并退出\n"
                                                 "否 - 不保存退出\n"
                                                 "取消 - 返回程序")
            if response is None:  # 取消
                return
            elif response:  # 是
                self.save_current_scheme()

        # 停止托盘图标
        if self.tray_icon:
            self.tray_icon.stop()

        # 保存数据并退出
        self.on_closing()
        self.root.quit()
        self.root.destroy()

    def load_notes(self):
        """加载程序备注数据"""
        try:
            if os.path.exists("program_notes.json"):
                with open("program_notes.json", "r", encoding='utf-8') as f:
                    self.program_notes = json.load(f)
        except Exception as e:
            print(f"加载程序备注时出错: {e}")
            self.program_notes = {}

    def save_notes(self):
        """保存程序备注数据"""
        try:
            with open("program_notes.json", "w", encoding='utf-8') as f:
                json.dump(self.program_notes, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"保存程序备注时出错: {e}")

    def manage_notes(self):
        """管理程序备注"""
        notes_window = tk.Toplevel(self.root)
        notes_window.title("管理程序备注")
        notes_window.geometry("700x500")

        # 为窗口设置图标
        try:
            notes_window.iconbitmap(self.icon_path)
        except:
            pass

        # 主框架
        main_frame = ttk.Frame(notes_window, padding="10")
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 标题和搜索框架
        header_frame = ttk.Frame(main_frame)
        header_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(header_frame, text="程序备注管理", font=("Arial", 12, "bold")).pack(side=tk.LEFT)

        # 搜索框
        search_frame = ttk.Frame(header_frame)
        search_frame.pack(side=tk.RIGHT)

        ttk.Label(search_frame, text="搜索:").pack(side=tk.LEFT, padx=(0, 5))
        search_var = tk.StringVar()
        search_entry = ttk.Entry(search_frame, textvariable=search_var, width=20)
        search_entry.pack(side=tk.LEFT, padx=(0, 5))

        def perform_search(*args):
            search_text = search_var.get().lower()
            for item in notes_tree.get_children():
                program_name = notes_tree.item(item)["values"][0]
                note_text = notes_tree.item(item)["values"][1]
                if search_text in program_name.lower() or search_text in note_text.lower():
                    notes_tree.item(item, tags=('match',))
                    notes_tree.selection_set(item)
                else:
                    notes_tree.item(item, tags=('nomatch',))

            # 配置标签样式
            notes_tree.tag_configure('match', background='light yellow')
            notes_tree.tag_configure('nomatch', background='white')

        search_entry.bind('<KeyRelease>', perform_search)

        # 列表框架
        list_frame = ttk.Frame(main_frame)
        list_frame.pack(fill=tk.BOTH, expand=True)

        # 备注列表
        columns = ("程序名", "备注")
        notes_tree = ttk.Treeview(list_frame, columns=columns, show="headings")

        # 设置列标题
        notes_tree.heading("程序名", text="程序名")
        notes_tree.heading("备注", text="备注")

        # 设置列宽
        notes_tree.column("程序名", width=200)
        notes_tree.column("备注", width=400)

        notes_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # 滚动条
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=notes_tree.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        notes_tree.configure(yscrollcommand=scrollbar.set)

        # 填充备注列表
        def refresh_notes_list():
            # 清空列表
            for item in notes_tree.get_children():
                notes_tree.delete(item)

            # 添加所有已知的程序（包括有备注和没有备注的）
            all_programs = set(self.program_notes.keys())
            all_programs.update(self.tracking_programs.keys())
            all_programs.update(self.programs.keys())

            for program in sorted(all_programs):
                note = self.program_notes.get(program, "")
                notes_tree.insert("", tk.END, values=(program, note))

        refresh_notes_list()

        # 按钮框架
        button_frame = ttk.Frame(main_frame)
        button_frame.pack(fill=tk.X, pady=(10, 0))

        def add_or_edit_note():
            """添加或编辑备注"""
            selected_items = notes_tree.selection()
            if selected_items:
                # 编辑选中的程序
                program_name = notes_tree.item(selected_items[0])["values"][0]
            else:
                # 添加新程序备注
                program_name = simpledialog.askstring("添加程序", "请输入程序名称:", parent=notes_window)
                if not program_name:
                    return

            current_note = self.program_notes.get(program_name, "")
            new_note = simpledialog.askstring("编辑备注", f"请输入 '{program_name}' 的备注:",
                                              parent=notes_window, initialvalue=current_note)

            if new_note is not None:  # 用户可能点击取消
                self.program_notes[program_name] = new_note
                self.save_notes()
                refresh_notes_list()
                self.update_tracking_display()  # 更新主界面显示

        def delete_note():
            """删除选中程序的备注"""
            selected_items = notes_tree.selection()
            if not selected_items:
                messagebox.showwarning("警告", "请先选择要删除备注的程序")
                return

            program_name = notes_tree.item(selected_items[0])["values"][0]
            if program_name in self.program_notes:
                del self.program_notes[program_name]
                self.save_notes()
                refresh_notes_list()
                self.update_tracking_display()  # 更新主界面显示

        ttk.Button(button_frame, text="添加/编辑备注", command=add_or_edit_note).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(button_frame, text="删除备注", command=delete_note).pack(side=tk.LEFT, padx=(0, 10))

        # 状态标签
        status_label = ttk.Label(main_frame, text=f"共 {len(self.program_notes)} 个程序有备注")
        status_label.pack(pady=(10, 0))

    def hide_selected_programs(self):
        """隐藏选中的程序"""
        selected_items = self.program_tree.selection()
        if not selected_items:
            messagebox.showwarning("警告", "请先选择要隐藏的程序")
            return

        for item in selected_items:
            program_name = self.program_tree.item(item)["values"][0]
            self.hidden_programs.add(program_name)

        # 保存隐藏程序列表
        self.save_hidden_programs()

        # 更新程序列表
        self.update_program_list()

        messagebox.showinfo("成功", f"已隐藏 {len(selected_items)} 个程序")

    def manage_hidden_programs(self):
        """管理隐藏的程序"""
        hidden_window = tk.Toplevel(self.root)
        hidden_window.title("管理隐藏的程序")
        hidden_window.geometry("600x400")

        # 为窗口设置图标
        try:
            hidden_window.iconbitmap(self.icon_path)
        except:
            pass

        # 主框架
        main_frame = ttk.Frame(hidden_window, padding="10")
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 标题
        title_label = ttk.Label(main_frame, text="已隐藏的程序", font=("Arial", 12, "bold"))
        title_label.pack(pady=(0, 10))

        # 列表框架
        list_frame = ttk.Frame(main_frame)
        list_frame.pack(fill=tk.BOTH, expand=True)

        # 隐藏程序列表
        hidden_listbox = tk.Listbox(list_frame, selectmode=tk.MULTIPLE)
        hidden_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # 滚动条
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=hidden_listbox.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        hidden_listbox.configure(yscrollcommand=scrollbar.set)

        # 填充隐藏程序列表
        for program in sorted(self.hidden_programs):
            hidden_listbox.insert(tk.END, program)

        # 按钮框架
        button_frame = ttk.Frame(main_frame)
        button_frame.pack(fill=tk.X, pady=(10, 0))

        # 恢复选中按钮
        def restore_selected():
            selected_indices = hidden_listbox.curselection()
            if not selected_indices:
                messagebox.showwarning("警告", "请先选择要恢复显示的程序")
                return

            for i in selected_indices:
                program_name = hidden_listbox.get(i)
                self.hidden_programs.discard(program_name)
                hidden_listbox.delete(i)

            # 保存隐藏程序列表
            self.save_hidden_programs()

            # 更新主界面的程序列表
            self.update_program_list()

            messagebox.showinfo("成功", f"已恢复显示 {len(selected_indices)} 个程序")

        # 恢复全部按钮
        def restore_all():
            if not self.hidden_programs:
                messagebox.showwarning("警告", "没有已隐藏的程序")
                return

            count = len(self.hidden_programs)
            self.hidden_programs.clear()
            hidden_listbox.delete(0, tk.END)

            # 保存隐藏程序列表
            self.save_hidden_programs()

            # 更新主界面的程序列表
            self.update_program_list()

            messagebox.showinfo("成功", f"已恢复显示全部 {count} 个程序")

        ttk.Button(button_frame, text="恢复选中程序", command=restore_selected).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(button_frame, text="恢复全部程序", command=restore_all).pack(side=tk.LEFT)

        # 状态标签
        status_label = ttk.Label(main_frame, text=f"共隐藏 {len(self.hidden_programs)} 个程序")
        status_label.pack(pady=(10, 0))

    def load_hidden_programs(self):
        """加载隐藏的程序列表"""
        try:
            if os.path.exists("hidden_programs.json"):
                with open("hidden_programs.json", "r", encoding='utf-8') as f:
                    self.hidden_programs = set(json.load(f))
        except Exception as e:
            print(f"加载隐藏程序列表时出错: {e}")

    def save_hidden_programs(self):
        """保存隐藏的程序列表"""
        try:
            with open("hidden_programs.json", "w", encoding='utf-8') as f:
                json.dump(list(self.hidden_programs), f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"保存隐藏程序列表时出错: {e}")

    def start_tracking_automatically(self):
        """程序启动时自动开始监控"""
        if self.tracking_programs:
            self.is_tracking = True
            self.track_button.config(text="停止监控")
            self.status_var.set("监控中...")

            # 启动监控线程
            self.tracking_thread = threading.Thread(target=self.track_programs, daemon=True)
            self.tracking_thread.start()

    def on_scheme_selected(self, event):
        """当选择方案时的处理"""
        scheme_name = self.scheme_combo.get().replace(' *', '')  # 移除可能的星号
        if scheme_name in self.schemes:
            # 保存当前方案的状态
            if self.current_scheme in self.schemes:
                self.save_current_scheme_data()

            self.current_scheme = scheme_name
            self.apply_current_scheme()
            # 保存当前选择的方案
            self.save_schemes_to_file()
            # 清除修改标记
            self.clear_scheme_modified()

    def save_current_scheme_data(self):
        """保存当前方案的数据到schemes中"""
        if self.current_scheme in self.schemes:
            scheme_data = {}
            for program, data in self.tracking_programs.items():
                scheme_data[program] = {
                    "type": data["type"]
                }
            self.schemes[self.current_scheme] = scheme_data

    def apply_current_scheme(self):
        """应用当前方案"""
        if self.current_scheme in self.schemes:
            scheme_data = self.schemes[self.current_scheme]

            # 使用锁保护数据访问
            with self.tracking_lock:
                # 清空当前监控列表
                self.tracking_programs.clear()

                # 应用方案中的程序设置，但时间数据从全局数据中获取
                for program, data in scheme_data.items():
                    # 从全局数据中获取时间数据，如果不存在则初始化为0
                    global_data = self.programs.get(program, {
                        "total_time": 0,
                        "foreground_time": 0,
                        "background_time": 0,
                        "daily_data": {}
                    })

                    self.tracking_programs[program] = {
                        "type": data.get("type", "background"),
                        "total_time": global_data.get("total_time", 0),
                        "foreground_time": global_data.get("foreground_time", 0),
                        "background_time": global_data.get("background_time", 0),
                        "last_start": None,
                        "is_running": False,
                        "is_foreground": False,
                        "daily_data": global_data.get("daily_data", {})
                    }

            self.update_tracking_display()
            self.update_program_list()

    def update_program_list(self):
        """更新当前运行的程序列表，按照内存占用排序"""
        # 清空Treeview
        for item in self.program_tree.get_children():
            self.program_tree.delete(item)

        processes = []

        # 收集进程信息，包括名称和内存占用
        for proc in psutil.process_iter(['pid', 'name', 'memory_info']):
            try:
                process_name = proc.info['name']
                # 计算内存占用（MB）
                memory_usage = proc.info['memory_info'].rss / (1024 * 1024)  # 转换为MB
                processes.append((process_name, memory_usage))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        # 按进程名分组，合并相同进程名的内存占用
        process_dict = {}
        for process_name, memory_usage in processes:
            if process_name in process_dict:
                process_dict[process_name] += memory_usage
            else:
                process_dict[process_name] = memory_usage

        # 按照内存占用从高到低排序
        sorted_processes = sorted(process_dict.items(), key=lambda x: x[1], reverse=True)

        # 添加数据到Treeview
        for process_name, memory_usage in sorted_processes:
            # 只显示不在监控列表中和没有被隐藏的程序
            if process_name not in self.tracking_programs and process_name not in self.hidden_programs:
                self.program_tree.insert("", tk.END, values=(process_name, f"{memory_usage:.1f} MB"))

        total_memory = sum(memory for _, memory in sorted_processes)
        self.status_var.set(
            f"找到 {len(sorted_processes)} 个运行中的程序，已隐藏 {len(self.hidden_programs)} 个程序，总内存占用: {total_memory:.1f} MB")

    def add_to_tracking(self):
        """添加选中的程序到监控列表"""
        selected_items = self.program_tree.selection()
        if not selected_items:
            messagebox.showwarning("警告", "请先选择要监控的程序")
            return

        for item in selected_items:
            program_name = self.program_tree.item(item)["values"][0]

            # 检查是否已经添加
            if program_name not in self.tracking_programs:
                # 弹出对话框选择监控类型
                self.ask_tracking_type(program_name)

        # 更新程序列表，移除已添加的程序
        self.update_program_list()
        # 标记方案已修改
        self.mark_scheme_modified()

    def ask_tracking_type(self, program_name):
        """询问用户监控类型（前台/后台）"""
        dialog = tk.Toplevel(self.root)
        dialog.title("选择监控类型")
        dialog.geometry("300x150")
        dialog.transient(self.root)
        dialog.grab_set()

        # 为对话框设置图标
        try:
            dialog.iconbitmap(self.icon_path)
        except:
            pass

        ttk.Label(dialog, text=f"选择 {program_name} 的监控类型:").pack(pady=10)

        tracking_type = tk.StringVar(value="background")

        ttk.Radiobutton(dialog, text="后台监控（从运行到结束）", variable=tracking_type, value="background").pack(
            anchor=tk.W, padx=20)
        ttk.Radiobutton(dialog, text="前台监控（仅焦点时间）", variable=tracking_type, value="foreground").pack(
            anchor=tk.W, padx=20)

        def confirm():
            # 从全局数据中获取时间数据，如果不存在则初始化为0
            global_data = self.programs.get(program_name, {
                "total_time": 0,
                "foreground_time": 0,
                "background_time": 0,
                "daily_data": {}
            })

            # 使用锁保护数据访问
            with self.tracking_lock:
                self.tracking_programs[program_name] = {
                    "type": tracking_type.get(),
                    "total_time": global_data.get("total_time", 0),
                    "foreground_time": global_data.get("foreground_time", 0),
                    "background_time": global_data.get("background_time", 0),
                    "last_start": None,
                    "is_running": False,
                    "is_foreground": False,
                    "daily_data": global_data.get("daily_data", {})
                }

            self.update_tracking_display()
            # 标记方案已修改
            self.mark_scheme_modified()
            dialog.destroy()

        ttk.Button(dialog, text="确定", command=confirm).pack(pady=10)

    def remove_from_tracking(self):
        """从监控列表中删除选中的程序"""
        selected_item = self.tracking_tree.selection()
        if not selected_item:
            messagebox.showwarning("警告", "请先选择要删除的程序")
            return

        # 使用锁保护数据访问
        with self.tracking_lock:
            for item in selected_item:
                program_name = self.tracking_tree.item(item)["values"][0]
                # 注意：由于备注显示，程序名可能包含备注，需要提取原始程序名
                if " (" in program_name:
                    # 提取原始程序名（去掉备注部分）
                    program_name = program_name.split(" (")[0]

                if program_name in self.tracking_programs:
                    del self.tracking_programs[program_name]

        self.update_tracking_display()
        self.update_program_list()  # 更新程序列表，将删除的程序重新显示
        # 标记方案已修改
        self.mark_scheme_modified()

    def update_tracking_display(self):
        """更新监控程序的显示"""
        # 清空Treeview
        for item in self.tracking_tree.get_children():
            self.tracking_tree.delete(item)

        # 添加数据
        for program, data in self.tracking_programs.items():
            tracking_type = "后台" if data["type"] == "background" else "前台"
            total_time = self.format_time(data["total_time"])
            foreground_time = self.format_time(data["foreground_time"])
            background_time = self.format_time(data["background_time"])

            # 获取程序备注
            note = self.program_notes.get(program, "")

            # 如果有备注，在程序名后面显示备注
            display_name = f"{program} ({note})" if note else program

            self.tracking_tree.insert("", tk.END, values=(
                display_name, tracking_type, total_time, foreground_time, background_time
            ))

    def format_time(self, seconds):
        """将秒数格式化为时:分:秒"""
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        seconds = int(seconds % 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

    def toggle_tracking(self):
        """开始或停止监控"""
        if not self.is_tracking:
            if not self.tracking_programs:
                messagebox.showwarning("警告", "请先添加要监控的程序")
                return

            self.is_tracking = True
            self.track_button.config(text="停止监控")
            self.status_var.set("监控中...")

            # 启动监控线程
            self.tracking_thread = threading.Thread(target=self.track_programs, daemon=True)
            self.tracking_thread.start()
        else:
            self.is_tracking = False
            self.track_button.config(text="开始监控")
            self.status_var.set("监控已停止")

    def track_programs(self):
        """监控程序的运行状态"""
        # 初始化每个程序的运行状态
        with self.tracking_lock:
            for program, data in self.tracking_programs.items():
                data["is_running"] = False
                data["last_start"] = None

        while self.is_tracking:
            # 获取当前活动窗口的进程名（仅Windows）
            active_program = None
            try:
                import win32gui
                import win32process

                hwnd = win32gui.GetForegroundWindow()
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                active_proc = psutil.Process(pid)
                active_program = active_proc.name()
            except:
                # 如果无法获取活动窗口，则跳过前台时间统计
                pass

            # 检查每个被监控的程序
            current_processes = {}
            for proc in psutil.process_iter(['pid', 'name']):
                try:
                    current_processes[proc.info['name']] = True
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass

            # 获取当前日期
            current_date = datetime.now().strftime("%Y-%m-%d")

            # 使用锁保护数据访问
            with self.tracking_lock:
                for program, data in self.tracking_programs.items():
                    is_running = program in current_processes
                    is_foreground = program == active_program

                    # 如果程序正在运行
                    if is_running:
                        # 如果之前没有运行，记录开始时间
                        if not data["is_running"]:
                            data["last_start"] = time.time()
                            data["is_running"] = True

                        # 计算时间增量
                        if data["last_start"]:
                            time_delta = time.time() - data["last_start"]
                            data["total_time"] += time_delta

                            # 更新全局数据
                            if program not in self.programs:
                                self.programs[program] = {
                                    "total_time": 0,
                                    "foreground_time": 0,
                                    "background_time": 0,
                                    "daily_data": {}
                                }

                            self.programs[program]["total_time"] += time_delta

                            # 更新每日数据
                            if current_date not in data["daily_data"]:
                                data["daily_data"][current_date] = {
                                    "total_time": 0,
                                    "foreground_time": 0,
                                    "background_time": 0
                                }

                            if current_date not in self.programs[program]["daily_data"]:
                                self.programs[program]["daily_data"][current_date] = {
                                    "total_time": 0,
                                    "foreground_time": 0,
                                    "background_time": 0
                                }

                            data["daily_data"][current_date]["total_time"] += time_delta
                            self.programs[program]["daily_data"][current_date]["total_time"] += time_delta

                            # 根据程序类型和状态分配时间
                            if data["type"] == "background":
                                data["background_time"] += time_delta
                                data["daily_data"][current_date]["background_time"] += time_delta
                                self.programs[program]["background_time"] += time_delta
                                self.programs[program]["daily_data"][current_date]["background_time"] += time_delta
                            else:  # foreground
                                if is_foreground:
                                    data["foreground_time"] += time_delta
                                    data["daily_data"][current_date]["foreground_time"] += time_delta
                                    self.programs[program]["foreground_time"] += time_delta
                                    self.programs[program]["daily_data"][current_date]["foreground_time"] += time_delta
                                else:
                                    # 前台程序但不在前台，不记录时间
                                    pass

                            data["last_start"] = time.time()

                    # 如果程序不再运行
                    else:
                        if data["is_running"]:
                            data["is_running"] = False
                            data["last_start"] = None

            # 定期保存数据（每30秒）
            current_time = time.time()
            if current_time - self.last_save_time > 30:
                self.save_data()
                self.last_save_time = current_time

            # 更新显示
            self.root.after(0, self.update_tracking_display)

            # 每1秒检查一次
            time.sleep(1)

    def clear_data(self):
        """清除所有监控数据"""
        if messagebox.askyesno("确认", "确定要清除所有监控数据吗？"):
            # 使用锁保护数据访问
            with self.tracking_lock:
                for program in self.tracking_programs:
                    self.tracking_programs[program].update({
                        "total_time": 0,
                        "foreground_time": 0,
                        "background_time": 0,
                        "daily_data": {}
                    })

                # 同时清除全局数据
                self.programs.clear()

            self.update_tracking_display()

    def create_new_scheme(self):
        """创建新方案"""
        scheme_name = simpledialog.askstring("新增方案", "请输入新方案名称:", parent=self.root)
        if not scheme_name:
            return

        if scheme_name in self.schemes:
            messagebox.showwarning("警告", f"方案 '{scheme_name}' 已存在")
            return

        # 创建空方案
        self.schemes[scheme_name] = {}
        self.current_scheme = scheme_name

        # 更新方案下拉框
        self.scheme_combo['values'] = list(self.schemes.keys())
        self.scheme_combo.set(scheme_name)

        # 清空当前监控列表
        with self.tracking_lock:
            self.tracking_programs.clear()

        self.update_tracking_display()
        self.update_program_list()

        # 保存方案到文件
        self.save_schemes_to_file()

        # 清除修改标记
        self.clear_scheme_modified()

        messagebox.showinfo("成功", f"已创建新方案 '{scheme_name}'，请添加程序到该方案")

    def save_current_scheme(self):
        """保存当前方案"""
        if not self.current_scheme:
            messagebox.showwarning("警告", "没有选中的方案")
            return

        # 获取当前监控的程序和设置（只保存程序名和类型，不保存时间数据）
        scheme_data = {}
        with self.tracking_lock:
            for program, data in self.tracking_programs.items():
                scheme_data[program] = {
                    "type": data["type"]
                }

        self.schemes[self.current_scheme] = scheme_data

        # 保存方案到文件
        self.save_schemes_to_file()

        # 清除修改标记
        self.clear_scheme_modified()

        messagebox.showinfo("成功", f"方案 '{self.current_scheme}' 已保存")

    def delete_scheme(self):
        """删除当前选中的方案"""
        scheme_name = self.scheme_combo.get().replace(' *', '')  # 移除可能的星号
        if not scheme_name or scheme_name not in self.schemes:
            messagebox.showwarning("警告", "请选择要删除的方案")
            return

        if messagebox.askyesno("确认", f"确定要删除方案 '{scheme_name}' 吗？"):
            del self.schemes[scheme_name]

            # 更新方案下拉框
            self.scheme_combo['values'] = list(self.schemes.keys())
            if self.schemes:
                new_scheme = list(self.schemes.keys())[0]
                self.scheme_combo.set(new_scheme)
                self.current_scheme = new_scheme
                self.apply_current_scheme()
            else:
                self.scheme_combo.set("")
                self.current_scheme = "default"
                with self.tracking_lock:
                    self.tracking_programs.clear()
                self.update_tracking_display()
                self.update_program_list()

            # 保存方案到文件
            self.save_schemes_to_file()

            # 清除修改标记
            self.clear_scheme_modified()

    def load_schemes(self):
        """加载保存的方案"""
        try:
            if os.path.exists("tracking_schemes.json"):
                with open("tracking_schemes.json", "r", encoding='utf-8') as f:
                    schemes_data = json.load(f)
                    self.schemes = schemes_data.get("schemes", {})
                    self.current_scheme = schemes_data.get("current_scheme", "default")

                    # 确保方案下拉框有正确的值
                    if hasattr(self, 'scheme_combo'):
                        self.scheme_combo['values'] = list(self.schemes.keys())
                        if self.current_scheme in self.schemes:
                            self.scheme_combo.set(self.current_scheme)
                        elif self.schemes:
                            first_scheme = list(self.schemes.keys())[0]
                            self.scheme_combo.set(first_scheme)
                            self.current_scheme = first_scheme
        except Exception as e:
            print(f"加载方案时出错: {e}")

    def save_schemes_to_file(self):
        """保存方案到文件"""
        try:
            schemes_data = {
                "schemes": self.schemes,
                "current_scheme": self.current_scheme
            }
            with open("tracking_schemes.json", "w", encoding='utf-8') as f:
                json.dump(schemes_data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"保存方案时出错: {e}")

    def load_data(self):
        """加载之前保存的数据"""
        try:
            if os.path.exists("program_times.json"):
                with open("program_times.json", "r", encoding='utf-8') as f:
                    data = json.load(f)

                # 加载全局程序时间数据
                for program, program_data in data.items():
                    self.programs[program] = {
                        "total_time": program_data.get("total_time", 0),
                        "foreground_time": program_data.get("foreground_time", 0),
                        "background_time": program_data.get("background_time", 0),
                        "daily_data": program_data.get("daily_data", {})
                    }

        except Exception as e:
            print(f"加载数据时出错: {e}")

    def save_data(self):
        """保存监控数据到文件"""
        try:
            # 准备保存的数据（全局程序时间数据）
            with open("program_times.json", "w", encoding='utf-8') as f:
                json.dump(self.programs, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"保存数据时出错: {e}")

    def show_statistics(self):
        """显示统计窗口"""
        stats_window = tk.Toplevel(self.root)
        stats_window.title("喵踪时录 - 版权所有 © 爱吃蟹黄先生")
        stats_window.geometry("800x600")

        # 为统计窗口设置图标
        try:
            stats_window.iconbitmap(self.icon_path)
        except:
            pass

        # 创建统计界面
        self.create_statistics_widgets(stats_window)

    def create_statistics_widgets(self, parent):
        """创建统计界面组件"""
        # 时间范围选择框架
        range_frame = ttk.LabelFrame(parent, text="统计时间范围", padding="10")
        range_frame.pack(fill=tk.X, padx=10, pady=10)

        # 时间范围选项
        range_var = tk.StringVar(value="day")

        ttk.Radiobutton(range_frame, text="今日", variable=range_var, value="day").grid(row=0, column=0, sticky=tk.W)
        ttk.Radiobutton(range_frame, text="本周", variable=range_var, value="week").grid(row=0, column=1, sticky=tk.W)
        ttk.Radiobutton(range_frame, text="本月", variable=range_var, value="month").grid(row=0, column=2, sticky=tk.W)
        ttk.Radiobutton(range_frame, text="自定义", variable=range_var, value="custom").grid(row=0, column=3,
                                                                                             sticky=tk.W)

        # 自定义时间范围框架
        custom_frame = ttk.Frame(range_frame)
        custom_frame.grid(row=1, column=0, columnspan=4, sticky=tk.W, pady=5)

        ttk.Label(custom_frame, text="从:").pack(side=tk.LEFT)
        start_date_entry = ttk.Entry(custom_frame, width=12)
        start_date_entry.pack(side=tk.LEFT, padx=5)
        start_date_entry.insert(0, datetime.now().strftime("%Y-%m-%d"))

        ttk.Label(custom_frame, text="到:").pack(side=tk.LEFT, padx=(10, 0))
        end_date_entry = ttk.Entry(custom_frame, width=12)
        end_date_entry.pack(side=tk.LEFT, padx=5)
        end_date_entry.insert(0, datetime.now().strftime("%Y-%m-%d"))

        # 生成报告按钮
        def generate_report():
            time_range = range_var.get()
            start_date = None
            end_date = None

            if time_range == "custom":
                try:
                    start_date = datetime.strptime(start_date_entry.get(), "%Y-%m-%d")
                    end_date = datetime.strptime(end_date_entry.get(), "%Y-%m-%d")
                except ValueError:
                    messagebox.showerror("错误", "日期格式错误，请使用 YYYY-MM-DD 格式")
                    return
            else:
                end_date = datetime.now()
                if time_range == "day":
                    start_date = end_date.replace(hour=0, minute=0, second=0, microsecond=0)
                elif time_range == "week":
                    start_date = end_date - timedelta(days=end_date.weekday())
                    start_date = start_date.replace(hour=0, minute=0, second=0, microsecond=0)
                elif time_range == "month":
                    start_date = end_date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

            # 生成统计报告
            self.generate_statistics_report(stats_tree, start_date, end_date)

        ttk.Button(range_frame, text="生成报告", command=generate_report).grid(row=2, column=0, pady=10)

        # 统计结果框架
        result_frame = ttk.LabelFrame(parent, text="统计结果", padding="10")
        result_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # 统计结果表格
        columns = ("程序名", "总时间", "前台时间", "后台时间")
        stats_tree = ttk.Treeview(result_frame, columns=columns, show="headings")

        # 设置列标题和排序功能
        for col in columns:
            stats_tree.heading(col, text=col,
                               command=lambda c=col: self.treeview_sort_column(stats_tree, c, False))
            stats_tree.column(col, width=150)

        stats_tree.pack(fill=tk.BOTH, expand=True)

        # 初始生成今日报告
        end_date = datetime.now()
        start_date = end_date.replace(hour=0, minute=0, second=0, microsecond=0)
        self.generate_statistics_report(stats_tree, start_date, end_date)

    def generate_statistics_report(self, tree, start_date, end_date):
        """生成统计报告"""
        # 清空表格
        for item in tree.get_children():
            tree.delete(item)

        # 统计每个程序在指定时间范围内的使用时间（从全局数据中获取）
        program_stats = {}

        for program, data in self.programs.items():
            total_time = 0
            foreground_time = 0
            background_time = 0

            # 遍历每日数据，统计在时间范围内的数据
            for date_str, daily_data in data.get("daily_data", {}).items():
                try:
                    date = datetime.strptime(date_str, "%Y-%m-%d")
                    if start_date.date() <= date.date() <= end_date.date():
                        total_time += daily_data.get("total_time", 0)
                        foreground_time += daily_data.get("foreground_time", 0)
                        background_time += daily_data.get("background_time", 0)
                except ValueError:
                    continue

            if total_time > 0:
                program_stats[program] = {
                    "total_time": total_time,
                    "foreground_time": foreground_time,
                    "background_time": background_time
                }

        # 按总时间排序并添加到表格
        sorted_programs = sorted(program_stats.items(), key=lambda x: x[1]["total_time"], reverse=True)

        for program, stats in sorted_programs:
            # 获取程序备注
            note = self.program_notes.get(program, "")
            # 如果有备注，在程序名后面显示备注
            display_name = f"{program} ({note})" if note else program

            tree.insert("", tk.END, values=(
                display_name,
                self.format_time(stats["total_time"]),
                self.format_time(stats["foreground_time"]),
                self.format_time(stats["background_time"])
            ))

        # 确保按总时间列降序排列（时间最长的在最上面）
        tree.heading("总时间", command=lambda: self.treeview_sort_column(tree, "总时间", False))
        tree.heading("总时间", text="总时间 ↓")

    def treeview_sort_column(self, tree, col, reverse):
        """对Treeview的列进行排序"""
        # 获取所有项目
        l = [(tree.set(k, col), k) for k in tree.get_children('')]

        # 根据列类型决定排序方式
        if col in ["总时间", "前台时间", "后台时间"]:
            # 时间列：将时间字符串转换为秒数进行排序
            def time_to_seconds(time_str):
                try:
                    h, m, s = map(int, time_str.split(':'))
                    return h * 3600 + m * 60 + s
                except:
                    return 0

            l.sort(key=lambda x: time_to_seconds(x[0]), reverse=reverse)
        else:
            # 文本列：按字母顺序排序
            l.sort(key=lambda x: x[0].lower(), reverse=reverse)

        # 重新排列项目
        for index, (_, k) in enumerate(l):
            tree.move(k, '', index)

        # 切换排序方向并更新列标题
        reverse = not reverse
        arrow = " ↑" if reverse else " ↓"
        tree.heading(col, command=lambda: self.treeview_sort_column(tree, col, reverse))
        tree.heading(col, text=col + arrow)

    def on_closing(self):
        """程序关闭时的处理"""
        self.is_tracking = False
        # 等待监控线程结束（最多等待2秒）
        if self.tracking_thread and self.tracking_thread.is_alive():
            self.tracking_thread.join(timeout=2)

        # 保存当前方案数据
        self.save_current_scheme_data()
        self.save_data()
        self.save_schemes_to_file()
        self.save_hidden_programs()
        self.save_notes()  # 保存备注数据

        # 关闭socket
        try:
            if hasattr(self, 'socket'):
                self.socket.close()
        except:
            pass

    def create_widgets(self):
        # 主框架
        main_frame = ttk.Frame(self.root, padding="10")
        main_frame.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        # 配置网格权重
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        main_frame.columnconfigure(1, weight=1)
        main_frame.rowconfigure(1, weight=1)

        # 标题和方案管理框架
        header_frame = ttk.Frame(main_frame)
        header_frame.grid(row=0, column=0, columnspan=3, pady=(0, 10), sticky=(tk.W, tk.E))
        header_frame.columnconfigure(1, weight=1)

        # 标题
        title_label = ttk.Label(header_frame, text="程序使用时间统计", font=("Arial", 16, "bold"))
        title_label.grid(row=0, column=0, sticky=tk.W)

        # 方案管理框架
        scheme_frame = ttk.Frame(header_frame)
        scheme_frame.grid(row=0, column=1, sticky=tk.E)

        ttk.Label(scheme_frame, text="当前方案:").grid(row=0, column=0, padx=(0, 5))

        self.scheme_combo = ttk.Combobox(scheme_frame, values=list(self.schemes.keys()), width=15)
        self.scheme_combo.grid(row=0, column=1, padx=(0, 5))
        self.scheme_combo.bind('<<ComboboxSelected>>', self.on_scheme_selected)

        # 在创建界面时设置方案下拉框的初始值
        if self.current_scheme in self.schemes:
            self.scheme_combo.set(self.current_scheme)
        elif self.schemes:
            # 如果有方案但当前方案不在其中，选择第一个方案
            first_scheme = list(self.schemes.keys())[0]
            self.scheme_combo.set(first_scheme)
            self.current_scheme = first_scheme

        # 修改按钮：新增方案和保存当前方案
        ttk.Button(scheme_frame, text="新增方案", command=self.create_new_scheme).grid(row=0, column=2, padx=(0, 5))
        ttk.Button(scheme_frame, text="保存当前方案", command=self.save_current_scheme).grid(row=0, column=3,
                                                                                             padx=(0, 5))
        ttk.Button(scheme_frame, text="删除方案", command=self.delete_scheme).grid(row=0, column=4)

        # 程序列表框架
        list_frame = ttk.LabelFrame(main_frame, text="当前运行的程序 (按内存占用排序)", padding="5")
        list_frame.grid(row=1, column=0, columnspan=3, sticky=(tk.W, tk.E, tk.N, tk.S), pady=(0, 10))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)

        # 使用Treeview代替Listbox，显示程序名和内存占用两列
        columns = ("程序名", "内存占用")
        self.program_tree = ttk.Treeview(list_frame, columns=columns, show="headings", selectmode="extended")

        # 设置列标题
        self.program_tree.heading("程序名", text="程序名")
        self.program_tree.heading("内存占用", text="内存占用")

        # 设置列宽
        self.program_tree.column("程序名", width=300)
        self.program_tree.column("内存占用", width=100)

        # 配置高亮样式 - 使用更明显的颜色
        style = ttk.Style()
        style.configure("Highlight.Treeview", background="#FFD700")  # 使用金色背景，更明显
        self.program_tree.tag_configure('highlight', background='#FFD700')

        self.program_tree.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        # 绑定点击事件 - 使用ButtonPress-1而不是ButtonRelease-1
        self.program_tree.bind("<Button-1>", lambda e: self.on_treeview_click(e, self.program_tree))
        # 绑定双击事件
        self.program_tree.bind("<Double-1>", self.on_program_double_click)

        # 滚动条
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.program_tree.yview)
        scrollbar.grid(row=0, column=1, sticky=(tk.N, tk.S))
        self.program_tree.configure(yscrollcommand=scrollbar.set)

        # 按钮框架
        button_frame = ttk.Frame(main_frame)
        button_frame.grid(row=2, column=0, columnspan=3, pady=(0, 10))

        # 刷新按钮
        refresh_button = ttk.Button(button_frame, text="刷新程序列表", command=self.update_program_list)
        refresh_button.grid(row=0, column=0, padx=(0, 10))

        # 添加监控按钮
        add_button = ttk.Button(button_frame, text="添加选中程序到监控", command=self.add_to_tracking)
        add_button.grid(row=0, column=1, padx=(0, 10))

        # 隐藏程序按钮
        hide_button = ttk.Button(button_frame, text="隐藏选中程序", command=self.hide_selected_programs)
        hide_button.grid(row=0, column=2, padx=(0, 10))

        # 开始/停止监控按钮
        self.track_button = ttk.Button(button_frame, text="停止监控", command=self.toggle_tracking)
        self.track_button.grid(row=0, column=3, padx=(0, 10))

        # 清除数据按钮
        clear_button = ttk.Button(button_frame, text="清除数据", command=self.clear_data)
        clear_button.grid(row=0, column=4, padx=(0, 10))

        # 管理隐藏程序按钮
        manage_hidden_button = ttk.Button(button_frame, text="管理隐藏程序", command=self.manage_hidden_programs)
        manage_hidden_button.grid(row=0, column=5, padx=(0, 10))

        # 在按钮框架中添加备注按钮（在 manage_hidden_button 后面）
        notes_button = ttk.Button(button_frame, text="管理备注", command=self.manage_notes)
        notes_button.grid(row=0, column=6, padx=(0, 10))

        # 修改统计按钮的位置
        stats_button = ttk.Button(button_frame, text="查看统计", command=self.show_statistics)
        stats_button.grid(row=0, column=7)

        # 监控程序框架
        tracking_frame = ttk.LabelFrame(main_frame, text="监控中的程序", padding="5")
        tracking_frame.grid(row=3, column=0, columnspan=3, sticky=(tk.W, tk.E, tk.N, tk.S), pady=(0, 10))
        tracking_frame.columnconfigure(0, weight=1)
        tracking_frame.rowconfigure(0, weight=1)

        # 创建Treeview来显示监控数据
        columns = ("程序名", "类型", "总时间", "前台时间", "后台时间")
        self.tracking_tree = ttk.Treeview(tracking_frame, columns=columns, show="headings")

        # 设置列标题
        for col in columns:
            self.tracking_tree.heading(col, text=col)
            self.tracking_tree.column(col, width=120)

        # 配置高亮样式 - 使用更明显的颜色
        self.tracking_tree.tag_configure('highlight', background='#FFD700')

        self.tracking_tree.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        # 绑定点击事件 - 使用ButtonPress-1而不是ButtonRelease-1
        self.tracking_tree.bind("<Button-1>", lambda e: self.on_treeview_click(e, self.tracking_tree))

        # 滚动条
        tree_scrollbar = ttk.Scrollbar(tracking_frame, orient=tk.VERTICAL, command=self.tracking_tree.yview)
        tree_scrollbar.grid(row=0, column=1, sticky=(tk.N, tk.S))
        self.tracking_tree.configure(yscrollcommand=tree_scrollbar.set)

        # 删除选中按钮
        remove_button = ttk.Button(tracking_frame, text="删除选中程序", command=self.remove_from_tracking)
        remove_button.grid(row=1, column=0, pady=(5, 0))

        # 状态栏
        self.status_var = tk.StringVar()
        self.status_var.set("就绪")
        status_bar = ttk.Label(main_frame, textvariable=self.status_var, relief=tk.SUNKEN)
        status_bar.grid(row=4, column=0, columnspan=3, sticky=(tk.W, tk.E))

    def on_program_double_click(self, event):
        """双击程序名时尝试启动该程序"""
        item = self.program_tree.selection()[0] if self.program_tree.selection() else None
        if item:
            program_name = self.program_tree.item(item)["values"][0]
            self.launch_application(program_name)

    def launch_application(self, program_name):
        """尝试启动应用程序 - 修复版本"""
        try:
            # 首先尝试直接启动（对于带路径的程序）
            if os.path.exists(program_name) and program_name.endswith('.exe'):
                subprocess.Popen(program_name, shell=True)
                self.status_var.set(f"已启动: {program_name}")
                return

            # 尝试在系统路径中查找可执行文件
            paths = os.environ["PATH"].split(os.pathsep)
            for path in paths:
                exe_path = os.path.join(path, program_name)
                if os.path.exists(exe_path) and os.path.isfile(exe_path):
                    subprocess.Popen(exe_path, shell=True)
                    self.status_var.set(f"已启动: {program_name}")
                    return

                # 尝试添加.exe后缀
                if not program_name.endswith('.exe'):
                    exe_name = program_name + '.exe'
                    exe_path = os.path.join(path, exe_name)
                    if os.path.exists(exe_path) and os.path.isfile(exe_path):
                        subprocess.Popen(exe_path, shell=True)
                        self.status_var.set(f"已启动: {exe_name}")
                        return

            # 如果以上方法都失败，尝试使用Windows的start命令
            try:
                subprocess.Popen(f'start "" "{program_name}"', shell=True)
                self.status_var.set(f"尝试启动: {program_name}")
            except Exception as e:
                self.status_var.set(f"无法启动: {program_name}")
                messagebox.showerror("错误", f"无法启动程序: {program_name}\n错误信息: {str(e)}")

        except Exception as e:
            self.status_var.set(f"启动失败: {program_name}")
            messagebox.showerror("错误", f"启动程序时出错: {str(e)}")


if __name__ == "__main__":
    root = tk.Tk()
    app = AppTimeTracker(root)

    try:
        root.mainloop()
    except KeyboardInterrupt:
        # 处理Ctrl+C等中断信号
        app.on_closing()
    except Exception as e:
        print(f"程序运行出错: {e}")
        app.on_closing()