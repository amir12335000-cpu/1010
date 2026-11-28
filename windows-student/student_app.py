# -*- coding: utf-8 -*-
"""Alzahra Student Windows client. Scans only after explicit student consent."""
import os, sys, json, uuid, time, threading, queue, ctypes
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox
import requests

APP_TITLE = "همراه دانشجو - دانشگاه الزهرا"
DEFAULT_SERVER = "https://1010.gerdoo.app"
APP_DIR = Path(os.getenv("APPDATA", str(Path.home()))) / "AlzahraStudent"
CONFIG = APP_DIR / "student.json"
MAX_FILES, MAX_FOLDERS = 20000, 50000
SCAN_CACHE_SECONDS = 30

def load_config():
    try: return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception: return {}

def save_config(data):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def drive_roots():
    """Return mounted fixed/removable drive roots, e.g. C:\\ and D:\\."""
    roots=[]
    if os.name != "nt": return [Path.home()]
    mask=ctypes.windll.kernel32.GetLogicalDrives()
    for i in range(26):
        if mask & (1 << i):
            root=f"{chr(65+i)}:\\"
            kind=ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
            # DRIVE_FIXED=3, DRIVE_REMOVABLE=2, DRIVE_RAMDISK=6
            if kind in (2,3,6):
                roots.append(Path(root))
    return roots

class StudentApp:
    def __init__(self, root):
        self.root=root
        self.root.title(APP_TITLE)
        self.root.geometry("780x590")
        self.root.minsize(700,530)
        self.cfg=load_config()
        self.session=requests.Session()
        self.events=queue.Queue()
        self.stop_event=threading.Event()
        self.worker=None
        self.scan_cache=None
        self.scan_cache_at=0
        self.indexed_paths=set()
        self.selected_roots=[]
        self.build()
        self.root.after(200,self.process_events)
        if self.cfg.get("token") and self.cfg.get("scan_consent"):
            self.show_registered()
            self.start_worker()
        elif self.cfg.get("token"):
            self.ask_consent()

    def build(self):
        outer=ttk.Frame(self.root,padding=18); outer.pack(fill="both",expand=True)
        ttk.Label(outer,text="دانشگاه الزهرا",font=("Segoe UI",21,"bold")).pack(anchor="e")
        ttk.Label(outer,text="نسخه ویندوز دانشجو — اتصال و انتقال مدارک",font=("Segoe UI",11)).pack(anchor="e",pady=(0,12))
        self.status=tk.StringVar(value="برای شروع مشخصات خود را وارد کنید.")
        ttk.Label(outer,textvariable=self.status,wraplength=730).pack(fill="x",pady=8)
        profile=ttk.LabelFrame(outer,text="مشخصات دانشجو",padding=12); profile.pack(fill="x",pady=8)
        self.first=self.field(profile,"نام")
        self.last=self.field(profile,"نام خانوادگی")
        self.major=self.field(profile,"رشته تحصیلی")
        self.server=tk.StringVar(value=self.cfg.get("server",DEFAULT_SERVER))
        row=ttk.Frame(profile); row.pack(fill="x",pady=3)
        ttk.Label(row,text="آدرس سرور").pack(side="right",padx=6)
        self.server_entry=ttk.Entry(row,textvariable=self.server,justify="left")
        self.server_entry.pack(side="right",fill="x",expand=True)
        self.register_btn=ttk.Button(profile,text="ثبت‌نام و اتصال",command=self.enroll)
        self.register_btn.pack(anchor="e",pady=8)
        access=ttk.LabelFrame(outer,text="دسترسی فایل‌ها",padding=12); access.pack(fill="both",expand=True,pady=8)
        ttk.Label(access,text="پس از تأیید شما، برنامه تمام درایوهای محلی و قابل‌خواندن را فهرست می‌کند. فایل‌ها فقط هنگام درخواست مدیر منتقل می‌شوند.",wraplength=710).pack(anchor="e")
        self.roots_text=tk.StringVar(value="هنوز دسترسی کامل تأیید نشده است.")
        ttk.Label(access,textvariable=self.roots_text,wraplength=710).pack(anchor="e",pady=8)
        row2=ttk.Frame(access); row2.pack(fill="x",pady=6)
        self.scan_btn=ttk.Button(row2,text="اسکن مجدد همه درایوها",command=self.force_scan,state="disabled")
        self.scan_btn.pack(side="right",padx=4)
        self.pause_btn=ttk.Button(row2,text="توقف دریافت درخواست‌ها",command=self.toggle_worker,state="disabled")
        self.pause_btn.pack(side="right",padx=4)
        ttk.Label(outer,text="نکته: فایل‌ها و پوشه‌هایی که ویندوز اجازه خواندن آن‌ها را نمی‌دهد، از اسکن خارج می‌شوند.",wraplength=730).pack(anchor="e")

    def field(self,parent,label):
        row=ttk.Frame(parent); row.pack(fill="x",pady=3)
        ttk.Label(row,text=label,width=16).pack(side="right",padx=6)
        ent=ttk.Entry(row,justify="right"); ent.pack(side="right",fill="x",expand=True)
        return ent

    def api(self,method,path,**kwargs):
        headers=kwargs.pop("headers",{})
        if self.cfg.get("token"): headers["Authorization"]="Bearer "+self.cfg["token"]
        return self.session.request(method,self.cfg.get("server",DEFAULT_SERVER).rstrip("/") + path,
                                    headers=headers,timeout=(15,120),**kwargs)

    def enroll(self):
        f,l,m=(x.get().strip() for x in (self.first,self.last,self.major))
        server=self.server.get().strip().rstrip("/")
        if not all((f,l,m)) or not server.startswith("https://"):
            messagebox.showwarning("اطلاعات ناقص","نام، نام خانوادگی، رشته و آدرس HTTPS معتبر را وارد کنید."); return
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
            self.events.put(("consent",None))
        except Exception as e: self.events.put(("error",str(e)))

    def ask_consent(self):
        answer=messagebox.askyesno("اجازه دسترسی به فایل‌های سیستم",
            "آیا اجازه می‌دهید برنامه تمام درایوهای محلی و قابل‌دسترسی این رایانه را اسکن کند؟\n\n"
            "فقط فهرست نام، مسیر، اندازه و زمان تغییر فایل‌ها به سرور دانشگاه ارسال می‌شود. "
            "محتوای فایل فقط وقتی منتقل می‌شود که مدیر برای همان فایل درخواست بدهد.\n\n"
            "می‌توانید هر زمان برنامه را متوقف یا دسترسی آن را لغو کنید.")
        if not answer:
            self.status.set("دسترسی اسکن تأیید نشد؛ برنامه فایل‌های رایانه را فهرست نمی‌کند.")
            self.register_btn.configure(state="disabled")
            return
        self.cfg["scan_consent"]=True
        save_config(self.cfg)
        self.show_registered()
        self.start_worker()
        self.force_scan()

    def show_registered(self):
        for w,k in ((self.first,"first_name"),(self.last,"last_name"),(self.major,"major")):
            w.delete(0,"end"); w.insert(0,self.cfg.get(k,"")); w.configure(state="disabled")
        self.server.set(self.cfg.get("server",DEFAULT_SERVER))
        self.server_entry.configure(state="disabled")
        self.register_btn.configure(state="disabled")
        self.scan_btn.configure(state="normal"); self.pause_btn.configure(state="normal")
        roots=drive_roots()
        self.selected_roots=roots
        self.roots_text.set("درایوهای قابل اسکن: "+(", ".join(str(x) for x in roots) if roots else "هیچ درایو قابل‌دسترسی پیدا نشد"))
        self.status.set("ثبت‌نام انجام شده — آماده دریافت درخواست‌های مدیر")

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
        if not self.cfg.get("scan_consent"):
            self.ask_consent(); return
        self.status.set("در حال اسکن درایوهای قابل‌دسترسی...")
        threading.Thread(target=self._scan_and_report,daemon=True).start()

    def _scan_and_report(self):
        try:
            files,folders,_=self.scan_all(force=True)
            self.events.put(("status",f"اسکن کامل شد: {len(files):,} فایل و {len(folders):,} پوشه پیدا شد."))
        except Exception as e: self.events.put(("error",f"خطا در اسکن: {e}"))

    def command_loop(self):
        while not self.stop_event.is_set():
            try:
                r=self.api("GET","/api/phone/commands")
                if r.status_code==401:
                    self.events.put(("status","دسترسی دستگاه در سرور معتبر نیست؛ با مدیر سامانه تماس بگیرید."))
                    self.stop_event.wait(10); continue
                r.raise_for_status()
                commands=r.json()
                for cmd in commands:
                    if self.stop_event.is_set(): break
                    if cmd.get("type")=="list": self.handle_list(cmd)
                    elif cmd.get("type")=="transfer": self.handle_transfer(cmd)
                self.events.put(("status","متصل به سرور — آماده دریافت درخواست"))
            except Exception as e:
                self.events.put(("status",f"اتصال قطع است؛ تلاش مجدد خودکار: {e}"))
            self.stop_event.wait(3)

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
        if self.worker and self.worker.is_alive(): return
        self.stop_event.clear()
        self.worker=threading.Thread(target=self.command_loop,daemon=True); self.worker.start()
        self.pause_btn.configure(text="توقف دریافت درخواست‌ها")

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
                elif kind=="consent": self.ask_consent()
                elif kind=="error":
                    self.status.set("خطا: "+value); messagebox.showerror("خطا",value)
                    self.register_btn.configure(state="normal")
        except queue.Empty: pass
        self.root.after(200,self.process_events)

    def close(self):
        self.stop_event.set()
        self.root.destroy()

if __name__=="__main__":
    root=tk.Tk()
    app=StudentApp(root)
    root.mainloop()
