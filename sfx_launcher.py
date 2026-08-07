"""MEECI self-extracting installer.

MEECI.zip (containing MEECI.exe / _internal / icon) is bundled into
this exe at build time via --add-data (see build_sfx.bat).  Running
the exe opens an installer window that asks where to install, extracts
the files there (with progress) and then launches MEECI.

For automated testing, set MEECI_SFX_TEST_DIR to install headlessly
(no window) to that directory.
"""

import os
import subprocess
import sys
import zipfile
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

DEFAULT_DIR = os.path.join(
    os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'MEECI')


def payload_path():
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, 'MEECI.zip')


def extract_all(payload, target, progress_cb=None):
    """Extract the appended zip to *target*, reporting progress."""
    with zipfile.ZipFile(payload) as z:
        infos = z.infolist()
        total = len(infos)
        for i, info in enumerate(infos):
            z.extract(info, target)
            if progress_cb:
                progress_cb(i + 1, total)


class Installer(tk.Tk):

    def __init__(self, payload):
        super().__init__()
        self.payload = payload
        self.title('MEECI 觅词 - 安装')
        self.resizable(False, False)

        pad = {'padx': 14, 'pady': 6}
        ttk.Label(self, text='选择 MEECI 的安装位置：').grid(
            row=0, column=0, columnspan=3, sticky='w', **pad)

        self.dir_var = tk.StringVar(value=DEFAULT_DIR)
        ttk.Entry(self, textvariable=self.dir_var, width=46).grid(
            row=1, column=0, sticky='we', padx=(14, 6), pady=6)
        ttk.Button(self, text='浏览…', command=self._browse).grid(
            row=1, column=1, pady=6)
        self.install_btn = ttk.Button(self, text='安装', command=self._install)
        self.install_btn.grid(row=1, column=2, padx=(6, 14), pady=6)

        self.progress = ttk.Progressbar(self, length=430, mode='determinate')
        self.progress.grid(row=2, column=0, columnspan=3, **pad)

        self.status = ttk.Label(self, text='', foreground='#666')
        self.status.grid(row=3, column=0, columnspan=3, sticky='w', **pad)

        self.launch_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(self, text='安装完成后启动 MEECI',
                        variable=self.launch_var).grid(
            row=4, column=0, columnspan=3, sticky='w', **pad)

        self.protocol('WM_DELETE_WINDOW', self._close)

    def _browse(self):
        d = filedialog.askdirectory(title='选择安装位置', initialdir=self.dir_var.get())
        if d:
            self.dir_var.set(d)

    def _close(self):
        self.destroy()

    def _install(self):
        target = self.dir_var.get().strip()
        if not target:
            return
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            messagebox.showerror('安装失败', '无法创建目录：%s' % e)
            return
        if os.path.exists(os.path.join(target, 'MEECI', 'MEECI.exe')):
            if not messagebox.askyesno(
                    'MEECI 觅词',
                    '目标位置已存在 MEECI，是否覆盖安装？'):
                return
        self.install_btn.config(state='disabled')
        self.status.config(text='正在解压…请稍候')
        self.update_idletasks()
        try:
            extract_all(self.payload, target, self._on_progress)
        except Exception as e:
            messagebox.showerror('安装失败', '解压出错：%s' % e)
            self.install_btn.config(state='normal')
            self.status.config(text='')
            return
        self.status.config(text='安装完成')
        self.update_idletasks()
        if self.launch_var.get():
            try:
                subprocess.Popen([os.path.join(target, 'MEECI', 'MEECI.exe')])
            except Exception as e:
                messagebox.showerror('MEECI 觅词', '启动失败：%s' % e)
        messagebox.showinfo(
            '安装完成', 'MEECI 已安装到：\n%s\n\n可以关闭本窗口了。' % target)
        self.destroy()

    def _on_progress(self, done, total):
        self.progress['value'] = done * 100.0 / total
        if done % 20 == 0:
            self.update_idletasks()


def main():
    payload = payload_path()
    test_dir = os.environ.get('MEECI_SFX_TEST_DIR')
    if test_dir:
        # headless install (used by automated checks)
        os.makedirs(test_dir, exist_ok=True)
        extract_all(payload, test_dir)
        return 0
    if not os.path.isfile(payload):
        messagebox.showerror('MEECI 觅词', '找不到安装数据')
        return 1
    try:
        with zipfile.ZipFile(payload):
            pass
    except zipfile.BadZipFile:
        messagebox.showerror('MEECI 觅词', '安装包数据损坏')
        return 1
    Installer(payload).mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
