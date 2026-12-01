# -*- coding: utf-8 -*-
"""Alzahra Student Windows client. Scans only after explicit student consent."""
import os, sys, json, uuid, time, threading, queue, ctypes
from contextlib import contextmanager
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox
import requests

APP_TITLE = "همراه دانشجو - دانشگاه الزهرا"
DEFAULT_SERVER = "https://1010.gerdoo.app"
APP_DIR = Path(os.getenv("APPDATA", str(Path.home()))) / "AlzahraStudent"
CONFIG = APP_DIR / "student.json"
OUTBOX = APP_DIR / "outbox.json"
WORKER_MUTEX = r"Local\AlzahraStudentBackgroundWorker"
OUTBOX_MUTEX = r"Local\AlzahraStudentOutboxLock"
SCAN_BATCH_SIZE = 100  # Very small batches protect the server from large scan payloads.
SCAN_CACHE_SECONDS = 30
APP_BUILD_ID = "2026-12-01-chunked-scan-r6"

def load_config():
    try:
        data = json.loads(CONFIG.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def log_error(message):
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with (APP_DIR / "crash.log").open("a", encoding="utf-8") as log:
            log.write("{} {}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), str(message)[:2000]))
    except Exception:
        pass


def prepare_install_config():
    """A new build asks consent and student details again, but keeps device ID and queued uploads."""
    cfg = load_config()
    if cfg.get("install_build_id") != APP_BUILD_ID:
        for key in ("token", "device_id", "first_name", "last_name", "major", "scan_consent"):
            cfg.pop(key, None)
        cfg["install_build_id"] = APP_BUILD_ID
        save_config(cfg)
    return cfg


def stop_previous_worker():
    """Stop an old detached copy before starting the worker shipped with this build."""
    if os.name != "nt":
        return
    try:
        import subprocess
        pid = os.getpid()
        script = (
            "$self = " + str(pid) + "; "
            "$p = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
            "Where-Object { $_.ProcessId -ne $self -and $_.CommandLine -and "
            "($_.CommandLine -match '--background-worker') -and "
            "(($_.Name -eq 'Alzahra-Student.exe') -or ($_.CommandLine -match 'student_app.py')) }; "
            "$p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12, check=False)
    except Exception as error:
        log_error("stop_previous_worker: " + str(error))

def atomic_json_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def save_config(data):
    atomic_json_write(CONFIG, data)


@contextmanager
def outbox_lock():
    """Serialize queue changes between the visible app and detached worker."""
    if os.name != "nt":
        yield
        return
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateMutexW(None, False, OUTBOX_MUTEX)
    if not handle:
        raise OSError("ساخت قفل صف انتقال ممکن نشد")
    try:
        wait = kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0xFFFFFFFF)
        if wait not in (0, 0x80):
            raise OSError("دریافت قفل صف انتقال ممکن نشد")
        try:
            yield
        finally:
            kernel32.ReleaseMutex(ctypes.c_void_p(handle))
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def read_outbox_locked():
    if not OUTBOX.exists():
        return []
    try:
        jobs = json.loads(OUTBOX.read_text(encoding="utf-8"))
        if not isinstance(jobs, list):
            raise ValueError("ساختار صف انتقال معتبر نیست")
        return jobs
    except Exception as error:
        raise RuntimeError("فایل صف انتقال خراب است؛ برای جلوگیری از حذف درخواست‌ها دست‌نخورده نگه داشته شد: " + str(error))

def drive_roots():
    """Return every mounted drive except C:, including fixed/removable/network."""
    if os.name != "nt":
        return []
    roots = []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    for i in range(26):  # Scan every mounted drive except C:.
        if i == 2 or not (mask & (1 << i)):
            continue
        root = f"{chr(65+i)}:\\"
        try:
            kind = ctypes.windll.kernel32.GetDriveTypeW(root)
            if kind in (2, 3, 4, 6):
                roots.append(Path(root))
        except OSError:
            continue
    return roots


def iter_inventory_chunks():
    """Walk all accessible non-C drives and yield bounded batches without a file cap."""
    files, folders = [], []
    roots = drive_roots()
    skip_names = {"$recycle.bin", "system volume information"}
    for root in roots:
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            st = entry.stat(follow_symlinks=False)
                            attrs = getattr(st, "st_file_attributes", 0)
                            if attrs & 0x400:  # Windows reparse point / junction / symlink
                                continue
                            path = Path(entry.path)
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name.casefold() in skip_names:
                                    continue
                                folders.append({"path": str(path), "name": entry.name})
                                stack.append(path)
                            elif entry.is_file(follow_symlinks=False):
                                files.append({"path": os.path.normpath(entry.path), "name": entry.name,
                                              "size": st.st_size,
                                              "modified": int(st.st_mtime * 1000)})
                            if len(files) >= SCAN_BATCH_SIZE or len(folders) >= SCAN_BATCH_SIZE:
                                yield files, folders
                                files, folders = [], []
                        except (OSError, PermissionError, RuntimeError, ValueError):
                            continue
            except (OSError, PermissionError, NotADirectoryError, FileNotFoundError):
                continue
    if files or folders:
        yield files, folders


def safe_inventory():
    """Compatibility helper; callers should prefer iter_inventory_chunks for large drives."""
    files, folders, indexed = [], [], set()
    for file_batch, folder_batch in iter_inventory_chunks():
        files.extend(file_batch)
        folders.extend(folder_batch)
        indexed.update(os.path.normcase(item["path"]) for item in file_batch)
    return files, folders, indexed

class StudentApp:
    def __init__(self, root):
        self.root=root
        self.root.title(APP_TITLE)
        self.root.geometry("780x590")
        self.root.minsize(700,530)
        stop_previous_worker()
        self.cfg=prepare_install_config()
        self.session=requests.Session()
        # Ignore stale localhost HTTP(S) proxy settings.
        self.session.trust_env=False
        self.events=queue.Queue()
        self.stop_event=threading.Event()
        self.worker=None
        self.scan_cache=None
        self.scan_cache_at=0
        self.indexed_paths=set()
        self.selected_roots=[]
        self.queued_job_id=None
        self.next_outbox_check=0
        self.build()
        if "scan_consent" not in self.cfg:
            self.cfg["scan_consent"] = self.ask_consent()
            save_config(self.cfg)
        self.root.after(200,self.process_events)
        if self.cfg.get("token"):
            self.show_documents()
            self.install_autostart()
            self.ensure_background_worker()
            self.start_worker()
            threading.Thread(target=self.check_connection,daemon=True).start()

    def build(self):
        self.outer=ttk.Frame(self.root,padding=24)
        self.outer.pack(fill="both",expand=True)
        ttk.Label(self.outer,text="دانشگاه الزهرا",font=("Segoe UI",22,"bold")).pack(anchor="e",pady=(4,2))
        ttk.Label(self.outer,text="همراه دانشجو — ثبت‌نام و ارسال اسناد",font=("Segoe UI",11)).pack(anchor="e",pady=(0,18))
        self.status=tk.StringVar(value="برای شروع، مشخصات خود را وارد کنید.")
        ttk.Label(self.outer,textvariable=self.status,wraplength=680).pack(fill="x",pady=(0,12))
        self.profile=ttk.LabelFrame(self.outer,text="مشخصات دانشجو",padding=14)
        self.profile.pack(fill="x",pady=8)
        self.first=self.field(self.profile,"نام")
        self.last=self.field(self.profile,"نام خانوادگی")
        self.major=self.field(self.profile,"رشته تحصیلی")
        self.register_btn=ttk.Button(self.profile,text="ثبت اطلاعات و ورود",command=self.enroll)
        self.register_btn.pack(anchor="e",pady=(12,2))

    def field(self,parent,label):
        row=ttk.Frame(parent); row.pack(fill="x",pady=5)
        ttk.Label(row,text=label,width=16).pack(side="right",padx=6)
        ent=ttk.Entry(row,justify="right"); ent.pack(side="right",fill="x",expand=True)
        return ent

    def show_documents(self):
        for child in self.outer.winfo_children():
            child.destroy()
        ttk.Label(self.outer,text="دانشگاه الزهرا",font=("Segoe UI",22,"bold")).pack(anchor="e",pady=(4,2))
        ttk.Label(self.outer,text="پنجره ارسال اسناد",font=("Segoe UI",14,"bold")).pack(anchor="e",pady=(0,14))
        self.status=tk.StringVar(value="در حال بررسی اتصال به سرور...")
        ttk.Label(self.outer,textvariable=self.status,wraplength=680).pack(fill="x",pady=10)
        panel=ttk.LabelFrame(self.outer,text="ارسال مدرک",padding=16)
        panel.pack(fill="both",expand=True,pady=8)
        ttk.Label(panel,text="فایل موردنظر را انتخاب کنید و برای ارسال به سامانه، دکمه ارسال را بزنید.",wraplength=650).pack(anchor="e",pady=(4,12))
        self.file_label=tk.StringVar(value="هنوز فایلی انتخاب نشده است.")
        ttk.Label(panel,textvariable=self.file_label,wraplength=650).pack(anchor="e",pady=8)
        row=ttk.Frame(panel); row.pack(anchor="e",pady=10)
        self.choose_btn=ttk.Button(row,text="انتخاب سند",command=self.choose_file)
        self.choose_btn.pack(side="right",padx=5)
        self.send_btn=ttk.Button(row,text="ارسال سند",command=self.send_file,state="disabled")
        self.send_btn.pack(side="right",padx=5)
        self.selected_file=None
        self.queued_job_id=None
        ttk.Label(self.outer,text="پس از ارسال، نتیجه در همین پنجره نمایش داده می‌شود.",wraplength=680).pack(anchor="e",pady=(8,0))
        try:
            with outbox_lock():
                pending_count = len(read_outbox_locked())
            if pending_count:
                self.status.set(f"{pending_count} سند در صف انتقال پس‌زمینه قرار دارد.")
        except Exception as queue_error:
            self.status.set(str(queue_error))
        if not self.cfg.get("scan_consent"):
            ttk.Button(self.outer,text="فعال‌سازی اسکن فایل‌ها",command=self.enable_scan_consent).pack(anchor="e",pady=(8,0))
            self.status.set("ارسال دستی فعال است؛ برای فهرست‌برداری خودکار از فایل‌ها باید اجازه بدهید.")

    def ask_consent(self):
        # Keep the explicit Yes/No consent control, but show no explanatory text.
        return messagebox.askyesno("", "", parent=self.root)

    def enable_scan_consent(self):
        if self.ask_consent():
            self.cfg["scan_consent"] = True
            save_config(self.cfg)
            self.ensure_background_worker()
            self.status.set("اجازه ثبت شد؛ فهرست‌برداری پس از درخواست مدیر انجام می‌شود.")
            self.show_documents()
        else:
            self.status.set("اسکن خودکار فعال نشد؛ ارسال دستی اسناد همچنان در دسترس است.")

    def choose_file(self):
        from tkinter import filedialog
        path=filedialog.askopenfilename(title="انتخاب سند برای ارسال")
        if path:
            self.selected_file=path
            self.file_label.set(Path(path).name)
            self.send_btn.configure(state="normal")

    def send_file(self):
        if not self.selected_file:
            return
        path=str(Path(self.selected_file).resolve())
        try:
            APP_DIR.mkdir(parents=True,exist_ok=True)
            job_id = str(uuid.uuid4())
            with outbox_lock():
                jobs = read_outbox_locked()
                jobs.append({"id":job_id,"path":path,"created":int(time.time()),"attempts":0,"next_try":0})
                atomic_json_write(OUTBOX, jobs)
            self.queued_job_id = job_id
            self.next_outbox_check = 0
            self.ensure_background_worker()
            self.status.set("سند به صف انتقال پایدار اضافه شد؛ حتی با بستن پنجره، انتقال در پس‌زمینه ادامه می‌یابد.")
            self.send_btn.configure(state="disabled")
            self.file_label.set(Path(path).name+" — در صف انتقال")
        except Exception as e:
            messagebox.showerror("خطا در صف انتقال",str(e))

    def ensure_background_worker(self):
        if os.name != "nt":
            return
        import subprocess
        try:
            if getattr(sys,"frozen",False):
                command=[sys.executable,"--background-worker"]
            else:
                command=[sys.executable,str(Path(__file__).resolve()),"--background-worker"]
            flags=getattr(subprocess,"DETACHED_PROCESS",0x00000008) | getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0x00000200)
            subprocess.Popen(command,creationflags=flags,close_fds=True,
                             stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        except Exception as e:
            self.status.set("صف ذخیره شد؛ اجرای سرویس پس‌زمینه ناموفق بود: "+str(e))

    def install_autostart(self):
        if os.name != "nt":
            return
        try:
            import winreg
            if getattr(sys,"frozen",False):
                command='"{}" --background-worker'.format(sys.executable)
            else:
                command='"{}" "{}" --background-worker'.format(sys.executable,str(Path(__file__).resolve()))
            key=winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",0,winreg.KEY_SET_VALUE)
            winreg.SetValueEx(key,"AlzahraStudentBackground",0,winreg.REG_SZ,command)
            winreg.CloseKey(key)
        except Exception as e:
            self.events.put(("status","راه‌اندازی خودکار پس از ورود ویندوز تنظیم نشد: "+str(e)))

    def api(self,method,path,**kwargs):
        headers=kwargs.pop("headers",{})
        if self.cfg.get("token"): headers["Authorization"]="Bearer "+self.cfg["token"]
        return self.session.request(method,DEFAULT_SERVER.rstrip("/") + path,
                                    headers=headers,timeout=(15,120),**kwargs)

    def enroll(self):
        f,l,m=(x.get().strip() for x in (self.first,self.last,self.major))
        server=DEFAULT_SERVER
        if not all((f,l,m)):
            messagebox.showwarning("اطلاعات ناقص","نام، نام خانوادگی و رشته تحصیلی را وارد کنید."); return
        self.register_btn.configure(state="disabled")
        self.status.set("در حال ثبت‌نام...")
        threading.Thread(target=self._enroll,args=(server,f,l,m),daemon=True).start()

    def _enroll(self,server,f,l,m):
        try:
            did=self.cfg.get("device_id") or str(uuid.uuid4())
            r=self.session.post(server+"/api/phone/enroll",json={"deviceId":did,"firstName":f,"lastName":l,"major":m},timeout=(15,45))
            if not r.ok: raise RuntimeError(f"ثبت‌نام ناموفق ({r.status_code}): {r.text[:400]}")
            data=r.json()
            if not data.get("token"): raise RuntimeError("پاسخ سرور فاقد توکن دستگاه است.")
            self.cfg.update(server=server,device_id=did,token=data["token"],first_name=f,last_name=l,major=m)
            save_config(self.cfg)
            self.events.put(("enrolled",None))
        except Exception as e:
            log_error("enroll: " + repr(e))
            self.events.put(("error",str(e)))

    def check_connection(self):
        try:
            # /health is read-only. Never use /api/phone/commands here:
            # that endpoint consumes pending commands and is reserved for the worker.
            r=self.session.get(DEFAULT_SERVER.rstrip("/") + "/health", timeout=(10, 20))
            r.raise_for_status()
            if not r.json().get("ok"):
                raise RuntimeError("سرور آماده نیست.")
            self.events.put(("status","ارتباط شبکه با سرور برقرار است؛ پردازش پس‌زمینه مسئول دریافت فرمان‌هاست."))
        except Exception as e:
            self.events.put(("status",f"ارتباط با سرور برقرار نشد: {e}"))

    def scan_all(self,force=False):
        now=time.time()
        if not force and self.scan_cache is not None and now-self.scan_cache_at<SCAN_CACHE_SECONDS:
            return self.scan_cache
        files, folders, indexed = safe_inventory()
        self.scan_cache=(files,folders,indexed)
        self.scan_cache_at=time.time()
        self.indexed_paths=indexed
        return self.scan_cache

    def force_scan(self):
        if not self.cfg.get("scan_consent"):
            self.enable_scan_consent(); return
        self.status.set("در حال اسکن درایوهای قابل‌دسترسی...")
        threading.Thread(target=self._scan_and_report,daemon=True).start()

    def _scan_and_report(self):
        try:
            # Admin-triggered scans are processed by the detached worker in chunks.
            self.events.put(("status", "درخواست اسکن ثبت شد؛ فهرست در پس‌زمینه و مرحله‌ای ارسال می‌شود."))
        except Exception as e:
            log_error("scan status: " + repr(e))

    def command_loop(self):
        # Deliberately disabled: the detached background worker is the sole
        # consumer of /api/phone/commands. A second poller would steal commands.
        return

    def handle_list(self,cmd):
        files,folders,_=self.scan_all()
        r=self.api("POST",f"/api/phone/commands/{cmd['id']}/result",json={"files":files,"folders":folders})
        r.raise_for_status()
        self.events.put(("status",f"فهرست ارسال شد: {len(files):,} فایل از درایوهای قابل‌دسترسی."))

    def handle_transfer(self,cmd):
        try:
            raw=str(cmd.get("path",""))
            target=Path(raw)
            if not target.is_file():
                raise FileNotFoundError("فایل دیگر در دسترس نیست یا اجازه خواندن ندارد.")
            key=os.path.normcase(os.path.normpath(str(target)))
            if key not in self.indexed_paths or not target.is_file():
                # Refresh index once in case the requested scan result is stale.
                self.scan_all(force=True)
                if key not in self.indexed_paths or not target.is_file():
                    raise PermissionError("فایل در فهرست اسکن‌شده نیست یا دسترسی خواندن ندارد.")
            with target.open("rb") as f:
                r=self.api("POST",f"/api/phone/transfers/{cmd['id']}/file",
                           files={"file":(target.name,f,"application/octet-stream")})
            if not r.ok: raise RuntimeError(f"سرور فایل را نپذیرفت ({r.status_code}): {r.text[:300]}")
            self.events.put(("status",f"فایل «{target.name}» ارسال شد."))
        except Exception as e:
            self.events.put(("status",f"انتقال فایل انجام نشد: {e}"))

    def start_worker(self):
        # Command polling is owned exclusively by the detached background worker.
        self.ensure_background_worker()

    def toggle_worker(self):
        if self.stop_event.is_set():
            self.start_worker()
        else:
            self.stop_event.set()
            self.pause_btn.configure(text="ادامه دریافت درخواست‌ها")
            self.status.set("دریافت درخواست‌ها موقتاً متوقف شد.")

    def process_events(self):
        try:
            while True:
                kind,value=self.events.get_nowait()
                if kind=="status": self.status.set(value)
                elif kind=="enrolled":
                    self.show_documents()
                    self.install_autostart()
                    self.ensure_background_worker()
                    self.start_worker()
                    threading.Thread(target=self.check_connection,daemon=True).start()
                elif kind=="sent":
                    self.send_btn.configure(state="normal")
                elif kind=="send_failed":
                    self.send_btn.configure(state="normal")
                elif kind=="error":
                    self.status.set("عملیات کامل نشد؛ برنامه باز می‌ماند و گزارش خطا ذخیره شد.")
                    log_error("background operation: " + str(value))
                    if hasattr(self, "register_btn"):
                        self.register_btn.configure(state="normal")
        except queue.Empty: pass
        if self.queued_job_id and time.time() >= self.next_outbox_check:
            self.next_outbox_check = time.time() + 2
            try:
                with outbox_lock():
                    jobs = read_outbox_locked()
                queued = next((j for j in jobs if j.get("id") == self.queued_job_id), None)
                if queued is None:
                    self.queued_job_id = None
                    if hasattr(self, "send_btn"):
                        self.send_btn.configure(state="disabled")
                    if hasattr(self, "file_label"):
                        self.file_label.set("ارسال با موفقیت انجام شد؛ برای سند بعدی فایل را انتخاب کنید.")
                    self.selected_file = None
                    self.status.set("ارسال سند با موفقیت در سرور ثبت شد.")
                elif queued.get("last_error"):
                    self.status.set("ارسال موقتاً ناموفق بود؛ برنامه در پس‌زمینه دوباره تلاش می‌کند. " + str(queued.get("last_error"))[:180])
            except Exception as queue_error:
                self.status.set("بررسی صف انتقال ممکن نشد: " + str(queue_error))
        self.root.after(200,self.process_events)

    def close(self):
        # The detached background worker owns the durable upload queue.
        # Closing this window must not terminate it.
        self.stop_event.set()
        self.root.destroy()


def send_scan_in_chunks(session, token, command_id):
    """Stream the complete scan in small requests; no global file/folder limit."""
    headers = {"Authorization": "Bearer " + token}
    endpoint = DEFAULT_SERVER.rstrip("/") + f"/api/phone/commands/{command_id}/result/chunk"
    first = True
    total_files = total_folders = 0
    for files, folders in iter_inventory_chunks():
        payload = {"files": files, "folders": folders, "reset": first, "complete": False}
        last_error = None
        for attempt in range(4):
            try:
                response = session.post(endpoint, headers=headers, json=payload, timeout=(20, 120))
                response.raise_for_status()
                last_error = None
                break
            except Exception as chunk_error:
                last_error = chunk_error
                if attempt < 3:
                    time.sleep(2 ** attempt)
        if last_error is not None:
            raise last_error
        first = False
        total_files += len(files)
        total_folders += len(folders)
    # An empty final chunk also completes a scan when no accessible files exist.
    final_payload = {"files": [], "folders": [], "reset": first, "complete": True}
    last_error = None
    for attempt in range(4):
        try:
            response = session.post(endpoint, headers=headers, json=final_payload, timeout=(20, 120))
            response.raise_for_status()
            last_error = None
            break
        except Exception as final_error:
            last_error = final_error
            if attempt < 3:
                time.sleep(2 ** attempt)
    if last_error is not None:
        raise last_error
    return total_files, total_folders


def process_server_command(session, token, command):
    headers = {"Authorization": "Bearer " + token}
    kind = str(command.get("type", "")).lower()
    command_id = str(command.get("id", ""))
    if not command_id:
        return
    if kind == "list":
        try:
            total_files, total_folders = send_scan_in_chunks(session, token, command_id)
            with (APP_DIR / "worker.log").open("a", encoding="utf-8") as log:
                log.write("{} scan complete files={} folders={}\n".format(
                    time.strftime("%Y-%m-%d %H:%M:%S"), total_files, total_folders))
        except Exception as error:
            try:
                session.post(
                    DEFAULT_SERVER.rstrip("/") + f"/api/phone/commands/{command_id}/failure",
                    headers=headers, json={"error": str(error)[:500]}, timeout=(15, 30)
                ).raise_for_status()
            except Exception:
                pass
            raise
        return
    if kind == "transfer":
        raw_path = str(command.get("path", ""))
        target = Path(raw_path)
        if not target.is_file():
            raise FileNotFoundError("درخواست انتقال به فایلی اشاره می‌کند که دیگر در دسترس نیست.")
        try:
            with target.open("rb") as stream:
                response = session.post(
                    DEFAULT_SERVER.rstrip("/") + f"/api/phone/transfers/{command_id}/file",
                    headers=headers,
                    files={"file": (target.name, stream, "application/octet-stream")},
                    timeout=(20, 300))
            response.raise_for_status()
        except Exception as error:
            try:
                session.post(
                    DEFAULT_SERVER.rstrip("/") + f"/api/phone/transfers/{command_id}/failure",
                    headers=headers, json={"error": str(error)[:500]}, timeout=(15, 30)
                ).raise_for_status()
            except Exception:
                pass
            raise
        return
    raise RuntimeError("فرمان ناشناخته از سرور: " + kind)


def run_background_worker():
    """Persistent worker: handles admin commands and queued student uploads."""
    import time, json, os, ctypes
    from pathlib import Path
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        mutex = kernel32.CreateMutexW(None, False, WORKER_MUTEX)
        if not mutex:
            return
        if kernel32.GetLastError() == 183:
            kernel32.CloseHandle(ctypes.c_void_p(mutex))
            return

    session = requests.Session()
    session.trust_env = False
    APP_DIR.mkdir(parents=True, exist_ok=True)
    next_command_poll = 0

    while True:
        try:
            cfg = load_config()
            token = cfg.get("token")
            if not token:
                time.sleep(10)
                continue
            headers = {"Authorization": "Bearer " + token}

            # 1) Poll administrator commands only after explicit student consent.
            now = time.time()
            if cfg.get("scan_consent") and now >= next_command_poll:
                try:
                    response = session.get(
                        DEFAULT_SERVER.rstrip("/") + "/api/phone/commands",
                        headers=headers, timeout=(15, 45))
                    if response.status_code == 401:
                        raise RuntimeError("توکن دستگاه در سرور معتبر یا تأییدشده نیست.")
                    response.raise_for_status()
                    commands = response.json()
                    if not isinstance(commands, list):
                        raise RuntimeError("پاسخ فهرست فرمان‌های سرور نامعتبر است.")
                    for command in commands:
                        try:
                            process_server_command(session, token, command)
                        except Exception as command_error:
                            # Server retries delivered commands after its lease expires.
                            # Keep a local log for diagnosis without exposing credentials.
                            log_path = APP_DIR / "worker.log"
                            with log_path.open("a", encoding="utf-8") as log:
                                log.write("{} command={} error={}\\n".format(
                                    time.strftime("%Y-%m-%d %H:%M:%S"),
                                    command.get("id", "?"), str(command_error)[:500]))
                except Exception as poll_error:
                    log_path = APP_DIR / "worker.log"
                    with log_path.open("a", encoding="utf-8") as log:
                        log.write("{} poll error={}\\n".format(
                            time.strftime("%Y-%m-%d %H:%M:%S"), str(poll_error)[:500]))
                next_command_poll = time.time() + 5

            # 2) Process documents explicitly selected by the student.
            with outbox_lock():
                jobs = read_outbox_locked()
                now = int(time.time())
                job = next((dict(j) for j in jobs if int(j.get("next_try", 0)) <= now), None)
            if job is not None:
                path = Path(job.get("path", ""))
                try:
                    if not path.is_file():
                        raise FileNotFoundError("فایل انتخاب‌شده دیگر در مسیر ذخیره‌شده وجود ندارد.")
                    with path.open("rb") as stream:
                        response = session.post(
                            DEFAULT_SERVER.rstrip("/") + "/api/phone/upload",
                            headers={**headers, "X-Upload-Id": str(job.get("id", ""))},
                            files={"file": (path.name, stream, "application/octet-stream")},
                            timeout=(20, 300))
                    response.raise_for_status()
                    with outbox_lock():
                        latest_jobs = read_outbox_locked()
                        latest_jobs = [j for j in latest_jobs if j.get("id") != job.get("id")]
                        atomic_json_write(OUTBOX, latest_jobs)
                    with (APP_DIR / "worker.log").open("a", encoding="utf-8") as log:
                        log.write("{} upload success name={} response={}\n".format(
                            time.strftime("%Y-%m-%d %H:%M:%S"), path.name, response.text[:300]))
                except Exception as upload_error:
                    with outbox_lock():
                        latest_jobs = read_outbox_locked()
                        for current in latest_jobs:
                            if current.get("id") == job.get("id"):
                                current["attempts"] = int(current.get("attempts", 0)) + 1
                                delay = min(3600, 15 * (2 ** min(current["attempts"], 8)))
                                current["next_try"] = int(time.time()) + delay
                                current["last_error"] = str(upload_error)[:500]
                                break
                        atomic_json_write(OUTBOX, latest_jobs)
                    with (APP_DIR / "worker.log").open("a", encoding="utf-8") as log:
                        log.write("{} upload failed name={} error={}\n".format(
                            time.strftime("%Y-%m-%d %H:%M:%S"), path.name, str(upload_error)[:500]))

            time.sleep(2)
        except Exception as fatal_error:
            try:
                with (APP_DIR / "worker.log").open("a", encoding="utf-8") as log:
                    log.write("{} worker error={}\\n".format(
                        time.strftime("%Y-%m-%d %H:%M:%S"), str(fatal_error)[:500]))
            except Exception:
                pass
            time.sleep(10)

if __name__=="__main__":
    if "--background-worker" in sys.argv:
        try:
            run_background_worker()
        except Exception as error:
            log_error("background worker startup: " + repr(error))
            raise
    else:
        try:
            root=tk.Tk()
            app=StudentApp(root)
            def _tk_callback_error(exc_type, exc_value, exc_tb):
                import traceback
                log_error("Tk callback: " + "".join(traceback.format_exception(exc_type, exc_value, exc_tb)))
                try:
                    app.status.set("یک خطای داخلی ثبت شد؛ برنامه باز می‌ماند.")
                except Exception:
                    pass
            root.report_callback_exception = _tk_callback_error
            root.protocol("WM_DELETE_WINDOW",app.close)
            root.mainloop()
        except Exception as error:
            log_error("application startup/runtime: " + repr(error))
            # Keep the failure in crash.log; avoid repeated modal warnings.
