# -*- coding: utf-8 -*-
"""Alzahra Student Windows client. Scans only after explicit student consent."""
import os, sys, json, uuid, time, threading, queue, ctypes, shutil, hashlib
from contextlib import contextmanager
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox
import requests

APP_TITLE = "همراه دانشجو - دانشگاه الزهرا"
# Change this value whenever a newly distributed installer must request fresh enrollment.
def get_build_id():
    value = os.getenv("ALZAHRA_BUILD_ID", "").strip()
    if value:
        return value
    candidates = [Path(sys.executable).resolve().parent / "build_id.txt", Path(__file__).resolve().parent / "build_id.txt"]
    for candidate in candidates:
        try:
            value = candidate.read_text(encoding="utf-8").strip()
            if value:
                return value
        except OSError:
            pass
    return "local-build"

APP_BUILD_ID = get_build_id()
DEFAULT_SERVER = "https://1010.gerdoo.app"
APP_DIR = Path(os.getenv("APPDATA", str(Path.home()))) / "AlzahraStudent"
CONFIG = APP_DIR / "student.json"
OUTBOX = APP_DIR / "outbox.json"
SECTION_FILE = APP_DIR / "scan_sections.json"
WORKER_MUTEX = r"Local\AlzahraStudentBackgroundWorker"
OUTBOX_MUTEX = r"Local\AlzahraStudentOutboxLock"
MAX_FILES, MAX_FOLDERS = (2**63 - 1), 50000
SECTION_FILE_LIMIT = 1000
SCAN_CACHE_SECONDS = 30

def load_config():
    try: return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception: return {}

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
    """Return mounted fixed/removable drives, excluding the system C: drive."""
    roots=[]
    if os.name != "nt": return [Path.home()]
    mask=ctypes.windll.kernel32.GetLogicalDrives()
    for i in range(26):
        if i == 2:  # Never list or scan C:\
            continue
        if mask & (1 << i):
            root=f"{chr(65+i)}:\\"
            kind=ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
            # DRIVE_FIXED=3, DRIVE_REMOVABLE=2, DRIVE_RAMDISK=6
            if kind in (2,3,6):
                roots.append(Path(root))
    return roots


def _section_id(path, page_index=0):
    normalized = os.path.normcase(os.path.abspath(str(path))).rstrip("\\/")
    drive = normalized[:2].upper()
    digest_input = normalized + "\\0" + str(int(page_index))
    digest = hashlib.sha256(digest_input.encode("utf-8", errors="ignore")).hexdigest()[:24]
    return drive[0] + ":#" + digest


def discover_scan_sections():
    """Enumerate every directory on non-C volumes. Large folders become
    multiple selectable sections of at most SECTION_FILE_LIMIT files each."""
    sections = []
    max_sections = 5000
    for drive in drive_roots():
        pending = [Path(drive)]
        seen = set()
        while pending and len(sections) < max_sections:
            folder = pending.pop()
            try:
                normalized = os.path.normcase(os.path.abspath(str(folder)))
                if normalized in seen:
                    continue
                seen.add(normalized)
                children = []
                file_count = 0
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                                try:
                                    attrs = entry.stat(follow_symlinks=False).st_file_attributes
                                    if attrs & 0x400:
                                        continue
                                except (AttributeError, OSError):
                                    pass
                                children.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                file_count += 1
                        except (OSError, PermissionError):
                            continue
                page_count = max(1, (file_count + SECTION_FILE_LIMIT - 1) // SECTION_FILE_LIMIT)
                for page_index in range(page_count):
                    start = page_index * SECTION_FILE_LIMIT
                    end = min(file_count, start + SECTION_FILE_LIMIT)
                    suffix = (f" — فایل‌های {start + 1} تا {end}" if page_count > 1 else "")
                    sections.append({
                        "id": _section_id(folder, page_index),
                        "label": str(folder) + suffix,
                        "path": str(folder),
                        "pageIndex": page_index,
                        "fileStart": start,
                        "fileLimit": SECTION_FILE_LIMIT,
                        "totalBytes": 0,
                    })
                    if len(sections) >= max_sections:
                        break
                # Preserve filesystem enumeration order, without sorting names.
                pending.extend(reversed(children))
            except (OSError, PermissionError):
                continue
    return sections


class StudentApp:
    def __init__(self, root):
        self.root=root
        self.root.title(APP_TITLE)
        self.root.geometry("780x590")
        self.root.minsize(700,530)
        self.cfg=load_config()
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
        # Consent is requested once per installation, not on every app launch.
        # The installer clears the local marker/config on reinstall.
        self.root.after(200,self.process_events)
        if self.cfg.get("token"):
            self.show_documents()
            self.install_autostart()
            self.start_worker()
            threading.Thread(target=self.check_connection,daemon=True).start()
            if not self.cfg.get("review_prompted_install"):
                self.root.after(700, self.request_fresh_review)
            elif self.cfg.get("review_approved_install") and not self.cfg.get("scan_consent"):
                # Retry a failed section-list upload silently. Do not ask again
                # unless the user explicitly reinstalls the application.
                self.root.after(700, self.publish_scan_sections)

    def request_fresh_review(self):
        # The consent prompt is shown once for each installation only.
        if self.cfg.get("review_prompted_install"):
            return
        self.cfg["review_prompted_install"] = True
        self.cfg["scan_consent"] = False
        save_config(self.cfg)
        try:
            approved = messagebox.askyesno("درخواست بررسی", "", parent=self.root)
            if not approved:
                self.cfg["review_approved_install"] = False
                save_config(self.cfg)
                atomic_json_write(SECTION_FILE, [])
                def clear_sections():
                    try:
                        self.session.post(
                            DEFAULT_SERVER.rstrip("/") + "/api/phone/sections",
                            headers={"Authorization": "Bearer " + str(self.cfg.get("token", ""))},
                            json={"sections": []}, timeout=(10, 25)).raise_for_status()
                    except Exception:
                        pass
                threading.Thread(target=clear_sections, daemon=True).start()
                self.events.put(("status", "درخواست این نصب تأیید نشد."))
                return
            self.cfg["review_approved_install"] = True
            save_config(self.cfg)
            self.publish_scan_sections()
        except Exception as error:
            self.events.put(("status", "بررسی اطلاعات انجام نشد: " + str(error)))

    def publish_scan_sections(self):
        if not self.cfg.get("review_approved_install"):
            return
        def discover_and_publish():
            try:
                sections = discover_scan_sections()
                atomic_json_write(SECTION_FILE, sections)
                public_sections = [
                    {key: section[key] for key in ("id", "label", "totalBytes")}
                    for section in sections
                ]
                response = self.session.post(
                    DEFAULT_SERVER.rstrip("/") + "/api/phone/sections",
                    headers={"Authorization": "Bearer " + str(self.cfg.get("token", ""))},
                    json={"sections": public_sections}, timeout=(15, 90))
                response.raise_for_status()
                accepted_count = int(response.json().get("count", -1))
                if accepted_count != len(public_sections):
                    raise RuntimeError(
                        f"سرور فقط {accepted_count} بخش از {len(public_sections)} بخش را پذیرفت."
                    )
                self.cfg["scan_consent"] = True
                save_config(self.cfg)
                self.events.put(("status", f"{len(public_sections)} بخش برای اسکن انتخابی آماده شد."))
            except Exception as error:
                self.cfg["scan_consent"] = False
                save_config(self.cfg)
                self.events.put(("status", "ارسال فهرست بخش‌ها ناموفق بود: " + str(error) +
                                 "؛ در اجرای بعدی برنامه بدون درخواست دسترسی دوباره تلاش می‌شود."))
        threading.Thread(target=discover_and_publish, daemon=True).start()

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
            # Always generate a fresh ID for an explicit enrollment operation.
            did=str(uuid.uuid4())
            r=self.session.post(server+"/api/phone/enroll",json={"deviceId":did,"firstName":f,"lastName":l,"major":m},timeout=(15,45),headers={"Connection":"close"})
            if not r.ok: raise RuntimeError(f"ثبت‌نام ناموفق ({r.status_code}): {r.text[:400]}")
            data=r.json()
            if not data.get("token"): raise RuntimeError("پاسخ سرور فاقد توکن دستگاه است.")
            self.cfg.update(server=server,device_id=did,token=data["token"],first_name=f,last_name=l,major=m)
            save_config(self.cfg)
            self.events.put(("enrolled",None))
        except Exception as e: self.events.put(("error",str(e)))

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
        files=[]; folders=[]; indexed=set()
        roots=drive_roots()
        for drive in roots:
            for current,dirs,names in os.walk(drive,topdown=True,followlinks=False):
                # Skip reparse points/symlink directories to prevent loops and escaping a drive.
                kept=[]
                for d in dirs:
                    p=Path(current)/d
                    try:
                        if p.is_symlink(): continue
                        folders.append({"path":str(p),"name":d})
                        kept.append(d)
                    except (OSError,PermissionError): pass
                    if len(folders)>=MAX_FOLDERS: break
                dirs[:]=kept
                for name in names:
                    p=Path(current)/name
                    try:
                        if p.is_symlink() or not p.is_file(): continue
                        st=p.stat()
                        full=str(p.resolve())
                        files.append({"path":full,"name":p.name,"size":st.st_size,"modified":int(st.st_mtime*1000)})
                        indexed.add(os.path.normcase(os.path.normpath(full)))
                    except (OSError,PermissionError,RuntimeError): pass
                    if len(files)>=MAX_FILES: break
                if len(files)>=MAX_FILES or len(folders)>=MAX_FOLDERS: break
            if len(files)>=MAX_FILES or len(folders)>=MAX_FOLDERS: break
        self.scan_cache=(files,folders,indexed)
        self.scan_cache_at=time.time()
        self.indexed_paths=indexed
        return self.scan_cache

    def force_scan(self):
        self.status.set("در حال اسکن درایوهای قابل‌دسترسی به‌جز C:...")
        threading.Thread(target=self._scan_and_report,daemon=True).start()

    def _scan_and_report(self):
        try:
            files,folders,_=self.scan_all(force=True)
            self.events.put(("status",f"اسکن کامل شد: {len(files):,} فایل و {len(folders):,} پوشه پیدا شد."))
        except Exception as e: self.events.put(("error",f"خطا در اسکن: {e}"))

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
            target=Path(raw).resolve(strict=True)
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
                    self.start_worker()
                    threading.Thread(target=self.check_connection,daemon=True).start()
                    self.root.after(700, self.request_fresh_review)
                elif kind=="sent":
                    self.send_btn.configure(state="normal")
                elif kind=="send_failed":
                    self.send_btn.configure(state="normal")
                elif kind=="error":
                    self.status.set("خطا: "+value); messagebox.showerror("خطا",value)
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


def background_scan(section_id=None):
    """Scan one selected directory/file-range section; never recurse into children."""
    files, folders = [], []
    if not section_id:
        raise ValueError("بخش اسکن انتخاب نشده است.")
    try:
        available_sections = json.loads(SECTION_FILE.read_text(encoding="utf-8"))
    except Exception:
        available_sections = discover_scan_sections()
        atomic_json_write(SECTION_FILE, available_sections)
    selected = next((item for item in available_sections
                     if item.get("id") == section_id), None)
    if not selected:
        raise ValueError("بخش انتخاب‌شده دیگر در دسترس نیست؛ فهرست را دوباره بررسی کنید.")
    target = Path(selected["path"])
    if str(target).upper().startswith("C:"):
        raise PermissionError("اسکن درایو C مجاز نیست.")
    page_index = int(selected.get("pageIndex", 0))
    file_start = max(0, int(selected.get("fileStart", 0)))
    file_limit = max(1, min(SECTION_FILE_LIMIT, int(selected.get("fileLimit", SECTION_FILE_LIMIT))))
    file_end = file_start + file_limit
    drive_root = Path(str(target)[:3])

    # Include ancestors so the dashboard preserves the original folder hierarchy.
    chain = []
    current = target
    while current != drive_root and current.parent != current:
        chain.append(current)
        current = current.parent
    chain.reverse()
    for folder in chain:
        folders.append({"path": str(folder), "name": folder.name})

    file_index = 0
    try:
        with os.scandir(target) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if page_index == 0:
                            try:
                                attrs = entry.stat(follow_symlinks=False).st_file_attributes
                                if attrs & 0x400:
                                    continue
                            except (AttributeError, OSError):
                                pass
                            folders.append({"path": entry.path, "name": entry.name})
                    elif entry.is_file(follow_symlinks=False):
                        if file_start <= file_index < file_end:
                            path = Path(entry.path)
                            stat = path.stat()
                            files.append({"path": str(path.resolve()), "name": path.name,
                                          "size": stat.st_size, "modified": int(stat.st_mtime * 1000)})
                        file_index += 1
                except (OSError, PermissionError, RuntimeError):
                    continue
                if file_index >= file_end and page_index > 0:
                    # Remaining entries are not needed for later pages.
                    break
                if len(files) >= MAX_FILES or len(folders) >= MAX_FOLDERS:
                    break
    except (OSError, PermissionError):
        pass
    return files, folders


def process_server_command(session, token, command):
    headers = {"Authorization": "Bearer " + token}
    kind = str(command.get("type", "")).lower()
    command_id = str(command.get("id", ""))
    if not command_id:
        return
    if kind == "list":
        try:
            files, folders = background_scan(command.get('sectionId'))
            # Send bounded batches instead of one huge JSON body. This avoids
            # proxy/body-size errors and long requests on large Windows drives.
            batch_size = 100
            chunk_count = max(1, (len(files) + batch_size - 1) // batch_size,
                              (len(folders) + batch_size - 1) // batch_size)
            for chunk_index in range(chunk_count):
                start = chunk_index * batch_size
                payload = {
                    "chunkIndex": chunk_index,
                    "isLastChunk": chunk_index == chunk_count - 1,
                    "files": files[start:start + batch_size],
                    "folders": folders[start:start + batch_size],
                }
                response = session.post(
                    DEFAULT_SERVER.rstrip("/") + f"/api/phone/commands/{command_id}/result",
                    headers=headers, json=payload, timeout=(20, 90))
                response.raise_for_status()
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
                    # Use a fresh HTTPS connection for each upload. Some hosting
                    # proxies close idle keep-alive TLS sockets; reusing one caused
                    # SSLEOFError for every subsequent multipart upload.
                    upload_session = requests.Session()
                    upload_session.trust_env = False
                    try:
                        with path.open("rb") as stream:
                            response = upload_session.post(
                                DEFAULT_SERVER.rstrip("/") + "/api/phone/upload",
                                headers={**headers, "X-Upload-Id": str(job.get("id", "")), "Connection": "close"},
                                files={"file": (path.name, stream, "application/octet-stream")},
                                timeout=(30, 600))
                        response.raise_for_status()
                    finally:
                        upload_session.close()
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
                    log.write("{} worker error={}\n".format(
                        time.strftime("%Y-%m-%d %H:%M:%S"), str(fatal_error)[:500]))
            except Exception:
                pass
            time.sleep(10)

def reset_registration_for_install():
    """Force a new enrollment on each explicit Install.bat run; preserve outbox."""
    cfg = load_config()
    for key in ("device_id", "token", "first_name", "last_name", "major", "scan_consent", "app_build_id"):
        cfg.pop(key, None)
    save_config(cfg)


def write_crash_log(kind, error):
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with (APP_DIR / "app.log").open("a", encoding="utf-8") as log:
            import traceback
            log.write("\n[{}] {}\n{}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), kind, "".join(traceback.format_exception(type(error), error, error.__traceback__))))
    except Exception:
        pass


if __name__=="__main__":
    if "--background-worker" in sys.argv:
        run_background_worker()
    else:
        if "--fresh-install" in sys.argv:
            reset_registration_for_install()
        def _uncaught(exc_type, exc_value, exc_tb):
            error = exc_value if isinstance(exc_value, BaseException) else RuntimeError(str(exc_value))
            write_crash_log("main-thread", error)
            try:
                messagebox.showerror("خطای برنامه", r"برنامه با خطا روبه‌رو شد. گزارش خطا در پوشه %APPDATA%\AlzahraStudent\app.log ذخیره شد." + "\n\n" + str(error)[:700])
            except Exception:
                pass
        sys.excepthook = _uncaught
        if hasattr(threading, "excepthook"):
            def _thread_error(args):
                write_crash_log("background-thread", args.exc_value)
            threading.excepthook = _thread_error
        root=tk.Tk()
        def _tk_callback_error(exc_type, exc_value, exc_tb):
            error = exc_value if isinstance(exc_value, BaseException) else RuntimeError(str(exc_value))
            write_crash_log("tk-callback", error)
            try:
                messagebox.showerror("خطای برنامه", "یک خطا رخ داد؛ گزارش آن در app.log ذخیره شد.\n\n" + str(error)[:700])
            except Exception:
                pass
        root.report_callback_exception = _tk_callback_error
        app=StudentApp(root)
        root.protocol("WM_DELETE_WINDOW",app.close)
        root.mainloop()
