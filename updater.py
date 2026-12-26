# -*- coding: utf-8 -*-
"""喵踪时录 · 内置版本更新模块（纯标准库实现）

设计要点：
- 清单直链优先、多镜像并发请求、按版本号取最高、每条带 ?_t= 破 CDN 缓存
- 不使用 jsDelivr（@main 会锁旧 commit 导致误报已是最新）
- 1 字节 Range 探测 + 最多 5 路并发分段 + 每段独立重试/续传 + 镜像轮流
- MZ + size + SHA256 三重校验
- 程序内 os.rename 自替换，失败自动还原且绝不退出
"""

import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass


REPO = "H-ZHOWEI/miaozongshilu"
BRANCH = "main"
MANIFEST_NAME = "version.json"
USER_AGENT = "MiaoZongShiLu-Updater/1.1"


@dataclass
class UpdateInfo:
    version: str
    download_url: str
    notes: str = ""
    sha256: str = ""
    size: int = 0
    pub_date: str = ""
    mandatory: bool = False


def parse_version(v):
    """把 '1.10.2' 转成可比较的数字元组，1.10 > 1.9"""
    parts = []
    for seg in str(v).lstrip("vV").split("."):
        digits = ""
        for ch in seg:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def version_newer(remote, local):
    return parse_version(remote) > parse_version(local)


def _with_cache_bust(url):
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}_t={int(time.time() * 1000)}"


def mirror_urls(raw_url):
    """按「直连 → ghproxy.net → gh-proxy.com → github.com/raw」顺序生成候选"""
    candidates = [raw_url]
    if "raw.githubusercontent.com/" in raw_url:
        candidates.append("https://ghproxy.net/" + raw_url)
        candidates.append("https://gh-proxy.com/" + raw_url)
        tail = raw_url.split("raw.githubusercontent.com/", 1)[1]
        candidates.append("https://github.com/" + tail.replace("/", "/raw/", 1))
    elif "github.com/" in raw_url and "/raw/" in raw_url:
        tail = raw_url.split("github.com/", 1)[1].replace("/raw/", "/", 1)
        candidates.append("https://raw.githubusercontent.com/" + tail)
        candidates.append("https://ghproxy.net/https://raw.githubusercontent.com/" + tail)
        candidates.append("https://gh-proxy.com/https://raw.githubusercontent.com/" + tail)
    # 去重保序
    seen, out = set(), []
    for u in candidates:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _http_get(url, timeout=8, range_header=None, retries=1):
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            if range_header:
                req.add_header("Range", range_header)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(), dict(resp.headers)
        except Exception as e:
            last_err = e
    raise last_err


def _http_probe(url, timeout=10):
    """1 字节 Range 探测，只读首块，避免服务器忽略 Range 时把整个文件拉下来"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        first = resp.read(1)
        return first, dict(resp.headers)


class AppUpdater:
    def __init__(self, current_version, repo=REPO, branch=BRANCH, data_dir=None):
        self.current_version = current_version
        self.repo = repo
        self.branch = branch
        self.data_dir = data_dir or os.path.dirname(os.path.abspath(sys.executable))
        encoded_exe = urllib.parse.quote("喵踪时录.exe")
        self.raw_exe_url = f"https://raw.githubusercontent.com/{repo}/{branch}/dist/{encoded_exe}"
        self.raw_manifest_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{MANIFEST_NAME}"
        self.update_dir = os.path.join(self.data_dir, "update_cache")
        os.makedirs(self.update_dir, exist_ok=True)

    def _manifest_candidates(self):
        return [(self._label(u), u) for u in mirror_urls(self.raw_manifest_url)]

    @staticmethod
    def _label(url):
        if "ghproxy.net" in url:
            return "ghproxy.net"
        if "gh-proxy.com" in url:
            return "gh-proxy.com"
        if "github.com/" in url and "raw.githubusercontent.com" not in url:
            return "github.com/raw"
        return "直连"

    def check(self, timeout=8):
        """并发查询清单，返回 (UpdateInfo|None, 命中来源, 错误信息)"""
        candidates = self._manifest_candidates()

        def fetch(item):
            label, url = item
            try:
                body, _ = _http_get(_with_cache_bust(url), timeout=timeout)
                text = body.decode("utf-8-sig").strip()
                if not text.startswith("{"):
                    raise ValueError("返回的不是 JSON 清单")
                data = json.loads(text)
                ver = str(data.get("version", "")).strip()
                url_dl = data.get("download_url", "")
                if not ver or not url_dl:
                    raise ValueError("清单缺少 version 或 download_url")
                info = UpdateInfo(
                    version=ver,
                    download_url=url_dl,
                    notes=str(data.get("notes", "")),
                    sha256=str(data.get("sha256", "")).lower().strip(),
                    size=int(data.get("size") or 0),
                    pub_date=str(data.get("pub_date", "")),
                    mandatory=bool(data.get("mandatory", False)),
                )
                return info, label, None
            except Exception as e:
                return None, label, str(e)

        best, best_source, errors = None, "", []
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(candidates)) as pool:
            for info, label, err in pool.map(fetch, candidates):
                if info:
                    if best is None or version_newer(info.version, best.version):
                        best, best_source = info, label
                else:
                    errors.append(f"{label}: {err}")

        if best is None:
            return None, "", "；".join(errors[:2]) or "无法连接更新服务器"
        if not version_newer(best.version, self.current_version):
            return None, best_source, None
        return best, best_source, None

    def download(self, info, progress=None, cancel=None):
        """下载新版安装包，返回本地文件路径。失败抛 RuntimeError（中文原因）。"""
        def report(pct, stage):
            if progress:
                try:
                    progress(max(0.0, min(1.0, pct)), stage)
                except Exception:
                    pass

        def cancelled():
            return bool(cancel and cancel.is_set())

        # 已有同版本且大小一致直接复用
        cached = os.path.join(self.update_dir, f"喵踪时录-v{info.version}.exe")
        if os.path.exists(cached) and info.size > 0 and os.path.getsize(cached) == info.size:
            if self._verify(cached, info):
                report(1.0, "已复用本地下载")
                return cached

        urls = mirror_urls(info.download_url)
        if self.raw_exe_url not in urls and "raw.githubusercontent.com" in self.raw_exe_url:
            urls += mirror_urls(self.raw_exe_url)

        # 1 字节 Range 探测
        total, range_ok, good_url = 0, False, urls[0]
        for url in urls:
            if cancelled():
                raise RuntimeError("已取消更新")
            try:
                first, headers = _http_probe(_with_cache_bust(url), timeout=10)
                if first != b"M":
                    continue
                cr = headers.get("Content-Range") or headers.get("content-range") or ""
                if "/" in cr:
                    total = int(cr.rsplit("/", 1)[1])
                good_url = url
                range_ok = total > 1
                break
            except Exception:
                continue

        if not range_ok:
            # 不支持分段：单路流式下载，镜像轮流
            last_err = "所有下载源均不可用"
            for url in urls:
                for _ in range(2):
                    if cancelled():
                        raise RuntimeError("已取消更新")
                    try:
                        req = urllib.request.Request(_with_cache_bust(url), headers={"User-Agent": USER_AGENT})
                        tmp = cached + ".part"
                        done = 0
                        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as f:
                            known = int(resp.headers.get("Content-Length") or info.size or 0)
                            while True:
                                if cancelled():
                                    raise RuntimeError("已取消更新")
                                chunk = resp.read(65536)
                                if not chunk:
                                    break
                                f.write(chunk)
                                done += len(chunk)
                                if known:
                                    report(done / known, "正在下载新版本")
                        if self._verify(tmp, info):
                            os.replace(tmp, cached)
                            report(1.0, "下载完成")
                            return cached
                        last_err = "文件校验失败（大小或 SHA256 与官方清单不一致）"
                    except RuntimeError:
                        raise
                    except Exception as e:
                        last_err = str(e)
            raise RuntimeError(f"下载失败：{last_err}")

        # 最多 5 路并发分段
        parts = 5
        chunk_size = (total + parts - 1) // parts
        ranges = []
        for i in range(parts):
            start = i * chunk_size
            end = min(total - 1, start + chunk_size - 1)
            if start <= end:
                ranges.append((i, start, end))

        progress_state = {i: 0 for i, _, _ in ranges}
        part_paths = {i: os.path.join(self.update_dir, f"喵踪时录-v{info.version}.part{i}") for i, _, _ in ranges}

        def download_range(item):
            idx, start, end = item
            expected = end - start + 1
            path = part_paths[idx]
            progress_state[idx] = os.path.getsize(path) if os.path.exists(path) else 0
            for attempt in range(6):
                if cancelled():
                    raise RuntimeError("已取消更新")
                url = urls[(idx + attempt) % len(urls)]
                done = os.path.getsize(path) if os.path.exists(path) else 0
                if done > expected:
                    done = 0
                try:
                    req = urllib.request.Request(_with_cache_bust(url), headers={"User-Agent": USER_AGENT})
                    req.add_header("Range", f"bytes={start + done}-{end}")
                    with urllib.request.urlopen(req, timeout=60) as resp, open(path, "ab" if done else "wb") as f:
                        while True:
                            if cancelled():
                                raise RuntimeError("已取消更新")
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            if f.tell() >= expected:
                                break
                            f.write(chunk)
                            progress_state[idx] = f.tell()
                            report(sum(progress_state.values()) / total, "正在分段下载新版本")
                    if os.path.getsize(path) == expected:
                        return idx
                except RuntimeError:
                    raise
                except Exception:
                    pass
            raise RuntimeError(f"分段 {idx + 1} 下载失败，请检查网络后重试")

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(parts, len(ranges))) as pool:
                list(pool.map(download_range, ranges))
            report(0.95, "正在合并与校验")
            with open(cached, "wb") as out:
                for idx, _, _ in ranges:
                    with open(part_paths[idx], "rb") as f:
                        shutil.copyfileobj(f, out, 1024 * 1024)
            if not self._verify(cached, info):
                raise RuntimeError("校验失败：文件大小或 SHA256 与官方清单不一致")
            report(1.0, "下载完成，校验通过")
            return cached
        except Exception:
            if os.path.exists(cached):
                try:
                    os.remove(cached)
                except OSError:
                    pass
            raise
        finally:
            for path in part_paths.values():
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError:
                    pass

    @staticmethod
    def _verify(path, info):
        try:
            if os.path.getsize(path) < 1024:
                return False
            with open(path, "rb") as f:
                if f.read(2) != b"MZ":
                    return False
            if info.size and os.path.getsize(path) != info.size:
                return False
            if info.sha256:
                h = hashlib.sha256()
                with open(path, "rb") as f:
                    while True:
                        b = f.read(1024 * 1024)
                        if not b:
                            break
                        h.update(b)
                if h.hexdigest().lower() != info.sha256:
                    return False
            return True
        except OSError:
            return False

    def apply(self, new_file):
        """程序内替换运行中的 exe，失败还原且绝不退出"""
        if not getattr(sys, "frozen", False):
            return False, "源码模式运行，请手动替换 exe 文件"
        current = os.path.abspath(sys.executable)
        if os.path.abspath(new_file) == current:
            return True, "已是当前程序"
        backup = current + ".bak"
        try:
            if os.path.exists(backup):
                os.remove(backup)
            os.rename(current, backup)
        except OSError as e:
            return False, f"无法重命名当前程序：{e}"

        try:
            shutil.copy2(new_file, current)
            if os.path.getsize(current) < 1024:
                raise RuntimeError("新文件过小")
            with open(current, "rb") as f:
                if f.read(2) != b"MZ":
                    raise RuntimeError("新文件不是有效的 exe")
            side = os.path.join(os.path.dirname(current), "喵踪时录_新版.exe")
            shutil.copy2(new_file, side)
            return True, "更新已安装"
        except Exception as e:
            try:
                if os.path.exists(current):
                    os.remove(current)
                os.rename(backup, current)
            except OSError:
                pass
            return False, f"安装失败并已还原：{e}"

    @staticmethod
    def restart():
        """拉起新实例，清除 PyInstaller 单文件环境变量避免 _MEI 冲突"""
        exe = os.path.abspath(sys.executable)
        env = os.environ.copy()
        for key in ("_MEIPASS2", "_PYI_APPLICATION_HOME_DIR", "_PYI_ARCHIVE_FILE"):
            env.pop(key, None)
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        try:
            subprocess.Popen([exe], cwd=os.path.dirname(exe), env=env)
            return True
        except Exception:
            return False

    @staticmethod
    def cleanup_old_mei(max_age_hours=24):
        """清理历史残留的 _MEI 临时解压目录"""
        if not getattr(sys, "frozen", False):
            return
        current = getattr(sys, "_MEIPASS", "") or ""
        cutoff = time.time() - max_age_hours * 3600
        tmp = tempfile.gettempdir()
        try:
            for name in os.listdir(tmp):
                if not name.startswith("_MEI"):
                    continue
                path = os.path.join(tmp, name)
                if os.path.abspath(path) == os.path.abspath(current):
                    continue
                try:
                    if os.path.isdir(path) and os.path.getmtime(path) < cutoff:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    pass
        except OSError:
            pass
