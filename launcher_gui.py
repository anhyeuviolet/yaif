import os, sys, subprocess, threading, webbrowser, signal, socket, time
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import configparser

if os.name == 'nt':
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        ctypes = None
        wintypes = None

# DEBUG MODE - Set to True for debugging
DEBUG_MODE = os.environ.get('IMAGEFINDER_DEBUG', 'False').lower() in ('true', '1', 'yes')

# Quick fix for Windows window visibility
if os.name == 'nt':
    try:
        import ctypes
        from ctypes import wintypes
        
        def force_window_visible():
            """Force window to be visible and on top briefly"""
            if os.name != 'nt' or not ctypes:
                return
            try:
                # Get foreground window
                hwnd = ctypes.windll.user32.GetForegroundWindow()
                if hwnd:
                    # Set topmost briefly then remove
                    ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)
                    time.sleep(0.1)  # Brief pause
                    ctypes.windll.user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002)
            except Exception as e:
                debug_print(f"force_window_visible error: {e}")                    
    except ImportError:
        force_window_visible = lambda: None
else:
    force_window_visible = lambda: None

def debug_print(*args, **kwargs):
    """Print debug messages only if DEBUG_MODE is enabled"""
    if DEBUG_MODE:
        print("[DEBUG]", *args, **kwargs, file=sys.stderr)
        sys.stderr.flush()

def error_print(*args, **kwargs):
    """Always print error messages"""
    print("[ERROR]", *args, **kwargs, file=sys.stderr)
    sys.stderr.flush()

# Ẩn console window nếu đang chạy từ .exe hoặc script
if os.name == 'nt':  # Windows only
    try:
        import ctypes
        # Ẩn console window (trừ khi debug mode)
        if not DEBUG_MODE:
            ctypes.windll.user32.ShowWindow(ctypes.windll.kernel32.GetConsoleWindow(), 0)
    except Exception:
        pass
try:
    import pystray
    from PIL import Image as PILImage
    TRAY_AVAILABLE = True
except ImportError:
    TRAY_AVAILABLE = False

# Port Manager class
class PortManager:
    """Manages port allocation and Web UI instances"""
    
    def __init__(self, start_port, end_port):
        self.start_port = start_port
        self.end_port = end_port
        self.active_processes = {}  # port -> process
    
    def is_port_available(self, port):
        """Check if a port is available"""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(1)
                result = sock.connect_ex(('127.0.0.1', port))
                return result != 0
        except Exception:
            return False
    
    def find_available_port(self):
        """Find the first available port in range"""
        for port in range(self.start_port, self.end_port + 1):
            if self.is_port_available(port) and port not in self.active_processes:
                return port
        return None
    
    def register_process(self, port, process):
        """Register a running process on a port"""
        self.active_processes[port] = process
    
    def unregister_process(self, port):
        """Unregister a process from a port"""
        if port in self.active_processes:
            del self.active_processes[port]
    
    def get_active_ports(self):
        """Get list of active ports"""
        # Clean up dead processes
        dead_ports = []
        for port, process in self.active_processes.items():
            if process.poll() is not None:
                dead_ports.append(port)
        
        for port in dead_ports:
            self.unregister_process(port)
        
        return list(self.active_processes.keys())
    
    def stop_all_processes(self):
        """Stop all registered processes gracefully"""
        debug_print(f"Stopping all processes: {list(self.active_processes.keys())}")
        stopped_count = 0
        
        for port, process in list(self.active_processes.items()):
            try:
                if process.poll() is None:  # Still running
                    debug_print(f"Gracefully terminating process PID {process.pid} on port {port}")
                    
                    # Try graceful shutdown first
                    process.terminate()
                    
                    # Wait longer for graceful shutdown
                    try:
                        process.wait(timeout=5)  # Tăng từ 3 lên 5 giây
                        debug_print(f"Process PID {process.pid} terminated gracefully")
                    except subprocess.TimeoutExpired:
                        debug_print(f"Force killing process PID {process.pid} on port {port}")
                        process.kill()
                        # Wait for kill to complete
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            debug_print(f"Process PID {process.pid} failed to die completely")
                    
                    stopped_count += 1
                else:
                    debug_print(f"Process on port {port} already terminated")
                    
                self.unregister_process(port)
                
            except Exception as e:
                error_print(f"Error stopping process on port {port}: {e}")
                # Force unregister even if stop failed
                self.unregister_process(port)
        
        debug_print(f"Stopped {stopped_count} processes")
        
        # Give a moment for ports to be released
        time.sleep(0.5)
        
        return stopped_count
    
# Configuration Manager tích hợp
class ConfigManager:
    def __init__(self, config_file: str = "imagefinder_config.ini"):
        if getattr(sys, "frozen", False):
            self.app_dir = Path(sys.executable).resolve().parent
        else:
            self.app_dir = Path(__file__).resolve().parent
            
        self.config_path = self.app_dir / config_file
        self.config = configparser.ConfigParser()
        self._set_defaults()
        self.load_config()
    
    def _set_defaults(self):
        self.config['SCAN'] = {
            'image_roots': '',
            'index_directory': str((self.app_dir / "index").resolve()),
            'last_scan_mode': 'both',
            'batch_size': '256',
            'device': 'cpu'
        }
        self.config['DETECTION'] = {
            'confidence': '0.25',
            'iou_threshold': '0.45',
            'image_size': '1024'
        }
        self.config['UI'] = {
            'default_topk': '12',
            'port_range_start': '7860',  # NEW: Port range start
            'port_range_end': '9000',    # NEW: Port range end
            'window_geometry': '920x750',
            'remember_window_size': 'true'
        }
        self.config['MIGRATION'] = {
            'default_dry_run': 'false',
            'auto_backup': 'true'
        }
        self.config['RECENT'] = {
            'recent_scan_paths': '',
            'recent_index_dirs': ''
        }
    
    def load_config(self):
        if self.config_path.exists():
            try:
                self.config.read(self.config_path, encoding='utf-8')
            except Exception as e:
                print(f"Warning: Could not load config: {e}")
     
    def save_config(self):
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.config_path, 'w', encoding='utf-8') as f:
                self.config.write(f)
            return True
        except Exception as e:
            print(f"Error saving config: {e}")
            return False
    
    def reset_to_defaults(self):
        """Reset all settings to default values"""
        self.config.clear()
        self._set_defaults()
    
    # Getter/Setter methods
    def get_image_roots(self):
        roots_str = self.config.get('SCAN', 'image_roots', fallback='')
        return [p.strip() for p in roots_str.split('|') if p.strip()] if roots_str else []
    
    def set_image_roots(self, roots):
        self.config.set('SCAN', 'image_roots', '|'.join(roots))
    
    def get_index_directory(self):
        return self.config.get('SCAN', 'index_directory', 
                              fallback=str((self.app_dir / "index").resolve()))
    
    def set_index_directory(self, path):
        self.config.set('SCAN', 'index_directory', path)
    
    def get_scan_mode(self):
        return self.config.get('SCAN', 'last_scan_mode', fallback='both')
    
    def set_scan_mode(self, mode):
        if mode in ['global', 'object', 'both']:
            self.config.set('SCAN', 'last_scan_mode', mode)
    
    def get_batch_size(self):
        return self.config.getint('SCAN', 'batch_size', fallback=256)
    
    def set_batch_size(self, size):
        self.config.set('SCAN', 'batch_size', str(size))
    
    def get_device(self):
        return self.config.get('SCAN', 'device', fallback='cpu')
    
    def set_device(self, device):
        if device in ['cpu', 'cuda', 'auto']:
            self.config.set('SCAN', 'device', device)
    
    def get_detection_confidence(self):
        return self.config.getfloat('DETECTION', 'confidence', fallback=0.25)
    
    def set_detection_confidence(self, conf):
        self.config.set('DETECTION', 'confidence', str(conf))
    
    def get_detection_iou(self):
        return self.config.getfloat('DETECTION', 'iou_threshold', fallback=0.45)
    
    def set_detection_iou(self, iou):
        self.config.set('DETECTION', 'iou_threshold', str(iou))
    
    def get_detection_image_size(self):
        return self.config.getint('DETECTION', 'image_size', fallback=1024)
    
    def set_detection_image_size(self, size):
        self.config.set('DETECTION', 'image_size', str(size))
    
    def get_default_topk(self):
        return self.config.getint('UI', 'default_topk', fallback=12)
    
    def set_default_topk(self, topk):
        self.config.set('UI', 'default_topk', str(topk))
    
    # NEW: Port range methods
    def get_port_range_start(self):
        return self.config.getint('UI', 'port_range_start', fallback=7860)
    
    def set_port_range_start(self, port):
        self.config.set('UI', 'port_range_start', str(port))
    
    def get_port_range_end(self):
        return self.config.getint('UI', 'port_range_end', fallback=9000)
    
    def set_port_range_end(self, port):
        self.config.set('UI', 'port_range_end', str(port))
    
    def get_window_geometry(self):
        return self.config.get('UI', 'window_geometry', fallback='920x750')
    
    def set_window_geometry(self, geometry):
        self.config.set('UI', 'window_geometry', geometry)
    
    def get_default_dry_run(self):
        return self.config.getboolean('MIGRATION', 'default_dry_run', fallback=False)
    
    def set_default_dry_run(self, dry_run):
        self.config.set('MIGRATION', 'default_dry_run', str(dry_run).lower())
    
    def get_recent_scan_paths(self):
        paths_str = self.config.get('RECENT', 'recent_scan_paths', fallback='')
        return [p.strip() for p in paths_str.split('|') if p.strip()] if paths_str else []
    
    def add_recent_scan_path(self, path):
        recent = self.get_recent_scan_paths()
        if path in recent:
            recent.remove(path)
        recent.insert(0, path)
        recent = recent[:10]
        self.config.set('RECENT', 'recent_scan_paths', '|'.join(recent))
    
    def get_recent_index_dirs(self):
        dirs_str = self.config.get('RECENT', 'recent_index_dirs', fallback='')
        return [d.strip() for d in dirs_str.split('|') if d.strip()] if dirs_str else []
    
    def add_recent_index_dir(self, path):
        recent = self.get_recent_index_dirs()
        if path in recent:
            recent.remove(path)
        recent.insert(0, path)
        recent = recent[:5]
        self.config.set('RECENT', 'recent_index_dirs', '|'.join(recent))

# Existing utility functions remain the same
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
    DATA_DIR = Path(getattr(sys, "_MEIPASS"))
else:
    APP_DIR = Path(__file__).resolve().parent
    DATA_DIR = APP_DIR

VENV_DIR = APP_DIR / ".venv"
REQ_PATH = DATA_DIR / "requirements.txt"
INDEXER = DATA_DIR / "indexer.py"
APP = DATA_DIR / "app.py"
MIGRATOR = DATA_DIR / "migrate_drive_info.py"

def which_python(venv_dir: Path) -> str:
    return str(venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))

def ensure_venv_and_deps(log_cb=print):
    def create_venv():
        py_path = Path(which_python(VENV_DIR))
        if py_path.exists():
            return True
        if getattr(sys, "frozen", False):
            for cmd in (["py","-3"], ["python"]):
                try:
                    log_cb(f"Tạo .venv bằng: {' '.join(cmd)} -m venv {VENV_DIR}")
                    subprocess.check_call(cmd + ["-m","venv", str(VENV_DIR)])
                    return True
                except Exception as e:
                    log_cb(f"Không tạo được venv bằng {' '.join(cmd)}: {e}")
            return False
        else:
            subprocess.check_call([sys.executable, "-m", "venv", str(VENV_DIR)])
            return True
    if not create_venv():
        raise FileNotFoundError("Không thể tạo .venv. Cài Python 3 cho Windows (có 'py' hoặc 'python' trong PATH).")

    py = which_python(VENV_DIR)
    log_cb("Nâng cấp pip ...")
    subprocess.check_call([py, "-m", "pip", "install", "--upgrade", "pip", "wheel", "setuptools"])
    idx_url = "https://download.pytorch.org/whl/cpu"
    log_cb(f"Cài torch/torchvision (CPU) từ {idx_url} ...")
    subprocess.check_call([py, "-m", "pip", "install", "--index-url", idx_url, "torch", "torchvision"])
    log_cb("Cài thư viện còn lại từ requirements.txt ...")
    subprocess.check_call([py, "-m", "pip", "install", "-r", str(REQ_PATH)])
    log_cb("Hoàn tất cài đặt.")

def run_index(roots, out_dir, batch_size, mode, det_conf, det_iou, det_imgsz, log_cb=print, device="auto"):
    py = which_python(VENV_DIR)
    argv = [str(INDEXER)]
    for r in roots:
        argv += ["--root", r]
    argv += ["--out", out_dir, "--batch-size", str(batch_size), "--mode", mode,
             "--det-conf", str(det_conf), "--det-iou", str(det_iou), "--det-imgsz", str(det_imgsz),
             "--device", device]
    
    debug_print(f"Running indexer with args: {argv}")
    
    code = ("import runpy,sys; "
            f"sys.path.insert(0, r'{str(DATA_DIR)}'); "
            "sys.argv = " + repr(argv) + "; "
            f"runpy.run_path(r'{str(INDEXER)}', run_name='__main__')")
    cmd = [py, "-u", "-c", code]
    
    debug_print(f"Command: {' '.join(cmd)}")
    log_cb("Chạy indexer (runpy).")
    
    # Ẩn terminal cho subprocess (trừ khi debug)
    startupinfo = None
    if os.name == 'nt' and not DEBUG_MODE:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    
    try:
        process = subprocess.Popen(
            cmd, cwd=str(APP_DIR), 
            stdout=subprocess.PIPE, 
            stderr=subprocess.STDOUT if not DEBUG_MODE else None,
            startupinfo=startupinfo
        )
        debug_print(f"Started indexer process with PID: {process.pid}")
        return process
    except Exception as e:
        error_print(f"Failed to start indexer: {e}")
        raise

def run_migrate(index_dir: str, dry_run: bool = False, log_cb=print):
    py = which_python(VENV_DIR)
    argv = [str(MIGRATOR), "--index", index_dir]
    if dry_run:
        argv += ["--dry-run"]
    code = ("import runpy,sys; "
            f"sys.path.insert(0, r'{str(DATA_DIR)}'); "
            "sys.argv = " + repr(argv) + "; "
            f"runpy.run_path(r'{str(MIGRATOR)}', run_name='__main__')")
    cmd = [py, "-X", "utf8", "-u", "-c", code]
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    log_cb("Chạy migrate_drive_info (runpy): " + " ".join(argv))
    
    # Ẩn terminal cho subprocess
    startupinfo = None
    if os.name == 'nt':
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    
    return subprocess.Popen(
        cmd, cwd=str(APP_DIR),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=env, startupinfo=startupinfo
    )

def run_app(index_dir: str, topk: int, port: int, log_cb=print, device="cpu"):
    py = which_python(VENV_DIR)
    argv = [str(APP), "--index", index_dir, "--topk", str(topk), "--server-port", str(port), "--device", device]
    
    debug_print(f"Running app with args: {argv}")
    
    code = ("import runpy,sys; "
            f"sys.path.insert(0, r'{str(DATA_DIR)}'); "
            "sys.argv = " + repr(argv) + "; "
            f"runpy.run_path(r'{str(APP)}', run_name='__main__')")
    cmd = [py, "-u", "-c", code]
    
    debug_print(f"Command: {' '.join(cmd)}")
    log_cb("Khởi chạy Web UI (runpy).")
    
    # Ẩn terminal cho subprocess (trừ khi debug)
    startupinfo = None
    if os.name == 'nt' and not DEBUG_MODE:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    
    try:
        process = subprocess.Popen(
            cmd, cwd=str(APP_DIR), 
            stdout=subprocess.PIPE, 
            stderr=subprocess.STDOUT if not DEBUG_MODE else None,
            startupinfo=startupinfo
        )
        debug_print(f"Started Web UI process with PID: {process.pid} on port {port}")
        return process
    except Exception as e:
        error_print(f"Failed to start Web UI on port {port}: {e}")
        raise

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        
        # Initialize config manager
        self.config = ConfigManager()
        
        # Initialize port manager
        start_port = self.config.get_port_range_start()
        end_port = self.config.get_port_range_end()
        self.port_manager = PortManager(start_port, end_port)
        
        self.title("Image Finder — Portable Launcher (CPU/GPU + YOLO) [Enhanced with Port Range]")
        
        # Load window geometry from config
        geometry = self.config.get_window_geometry()
        self.geometry(geometry)
        self.minsize(900, 730)

        # Initialize variables with config values
        self.roots = self.config.get_image_roots()
        self.var_index = tk.StringVar(value=self.config.get_index_directory())
        self.var_topk = tk.IntVar(value=self.config.get_default_topk())
        self.var_port_start = tk.IntVar(value=self.config.get_port_range_start())
        self.var_port_end = tk.IntVar(value=self.config.get_port_range_end())
        self.var_batch = tk.IntVar(value=self.config.get_batch_size())

        self.var_mode = tk.StringVar(value=self.config.get_scan_mode())
        self.var_conf = tk.DoubleVar(value=self.config.get_detection_confidence())
        self.var_iou = tk.DoubleVar(value=self.config.get_detection_iou())
        self.var_imgsz = tk.IntVar(value=self.config.get_detection_image_size())
        self.var_device = tk.StringVar(value=self.config.get_device())

        # Process tracking
        self.indexer_process = None
        self.migrate_process = None
        self.is_indexing = False

        # Migration options
        self.var_dryrun = tk.BooleanVar(value=self.config.get_default_dry_run())

        self._build_ui()
        
        # Load saved roots into UI
        self._refresh_roots_list()
        
        # Update recent paths/index dirs in dropdowns
        self._update_recent_dropdowns()
        
        # Update active ports display
        self._update_active_ports()
        
        # Bind window close event to save config
        self.protocol("WM_DELETE_WINDOW", self._on_closing)
        self._ensure_window_visible()

    def _ensure_window_visible(self):
        """Ensure window is visible and properly positioned"""
        try:
            # Center window on screen
            self.update_idletasks()  # Ensure geometry is calculated
            
            # Get screen dimensions
            screen_width = self.winfo_screenwidth()
            screen_height = self.winfo_screenheight()
            
            # Parse current geometry
            geometry = self.config.get_window_geometry()
            if 'x' in geometry:
                width, rest = geometry.split('x')
                height = rest.split('+')[0] if '+' in rest else rest.split('-')[0]
            else:
                width, height = "920", "750"
            
            width, height = int(width), int(height)
            
            # Calculate center position
            x = (screen_width - width) // 2
            y = (screen_height - height) // 2
            
            # Set geometry with center position
            self.geometry(f"{width}x{height}+{x}+{y}")
            
            # Force window to front
            self.lift()
            self.attributes('-topmost', True)
            self.after(100, lambda: self.attributes('-topmost', False))  # Remove topmost after 100ms
            self.focus_force()
            
            debug_print(f"Window positioned at: {width}x{height}+{x}+{y}")
            
        except Exception as e:
            error_print(f"Error positioning window: {e}")
            # Fallback to simple centering
            self.geometry("920x750")
            self.lift()
            self.focus_force()
            
        if os.name == 'nt':
            self.after(200, force_window_visible)  # ← ĐÃ CÓ DÒNG NÀY RỒUI
            self.after(400, force_window_visible)  # ← THÊM DÒNG NÀY ĐỂ ĐẢM BẢO
        
    def _validate_window_visible(self):
        """Check if window is actually visible to user"""
        try:
            # Check if window is on screen
            x = self.winfo_x()
            y = self.winfo_y()
            width = self.winfo_width()
            height = self.winfo_height()
            
            screen_width = self.winfo_screenwidth()
            screen_height = self.winfo_screenheight()
            
            # Check if window is completely off-screen
            if (x + width < 0 or x > screen_width or 
                y + height < 0 or y > screen_height):
                debug_print(f"Window off-screen at {x},{y}, repositioning...")
                self._ensure_window_visible()
            
            # Check if window is minimized
            if self.state() == 'iconic':
                debug_print("Window is minimized, deiconifying...")
                self.deiconify()
                self.lift()
                self.focus_force()
                
        except Exception as e:
            debug_print(f"Error validating window visibility: {e}")
    def create_tray_icon(self):
        """Create system tray icon as backup"""
        if not TRAY_AVAILABLE:
            return None
        
        try:
            # Create simple icon
            img = PILImage.new('RGB', (64, 64), color='blue')
            
            def show_window(icon, item):
                self.after(0, self._show_window_from_tray)
            
            def quit_app(icon, item):
                self.after(0, self._on_closing)
            
            menu = pystray.Menu(
                pystray.MenuItem("Show Window", show_window),
                pystray.MenuItem("Quit", quit_app)
            )
            
            icon = pystray.Icon("ImageFinder", img, "Image Finder", menu)
            return icon
        except Exception as e:
            debug_print(f"Could not create tray icon: {e}")
            return None

    def _build_ui(self):
        # Tạo main container với scrollbar
        main_container = ttk.Frame(self)
        main_container.pack(fill="both", expand=True)
        
        # Tạo canvas và scrollbar
        canvas = tk.Canvas(main_container, highlightthickness=0)
        scrollbar = ttk.Scrollbar(main_container, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas)
        
        # Configure canvas scrolling
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Pack canvas và scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Bind mouse wheel
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
        canvas.bind_all("<MouseWheel>", _on_mousewheel)
        
        pad = {"padx": 10, "pady": 6}
        frm = scrollable_frame

        # --- CONFIG MANAGEMENT SECTION ---
        config_frame = ttk.LabelFrame(frm, text="⚙ Quản lý cấu hình", padding=10)
        config_frame.grid(row=0, column=0, columnspan=8, sticky="we", **pad)
        
        ttk.Button(config_frame, text="Lưu cài đặt hiện tại", command=self.on_save_config).pack(side="left", padx=5)
        ttk.Button(config_frame, text="Tải cài đặt từ file", command=self.on_load_config).pack(side="left", padx=5)
        ttk.Button(config_frame, text="Xuất cài đặt", command=self.on_export_config).pack(side="left", padx=5)
        ttk.Button(config_frame, text="Reset về mặc định", command=self.on_reset_config).pack(side="left", padx=5)
        
        ttk.Separator(frm, orient="horizontal").grid(row=1, column=0, columnspan=8, sticky="we", **pad)

        # --- Section: Prepare environment ---
        ttk.Label(frm, text="Bước 1 — Chuẩn bị môi trường:", font=("Segoe UI", 10, "bold")).grid(row=2, column=0, sticky="w", **pad)
        ttk.Button(frm, text="Cài đặt / Kiểm tra thư viện", command=self.on_install).grid(row=2, column=1, sticky="w", **pad)

        # --- Section: Select image roots ---
        ttk.Label(frm, text="Bước 2 — Chọn CÁC thư mục thư viện ảnh:", font=("Segoe UI", 10, "bold")).grid(row=3, column=0, sticky="w", **pad)
        
        # Recent paths dropdown
        recent_frame = ttk.Frame(frm)
        recent_frame.grid(row=4, column=0, columnspan=6, sticky="we", **pad)
        ttk.Label(recent_frame, text="Đường dẫn gần đây:").pack(side="left")
        self.recent_paths_combo = ttk.Combobox(recent_frame, width=60, state="readonly")
        self.recent_paths_combo.pack(side="left", padx=5, fill="x", expand=True)
        ttk.Button(recent_frame, text="Thêm", command=self.on_add_recent_path).pack(side="left", padx=5)
        
        self.roots_list = tk.Listbox(frm, height=4, selectmode="extended")
        self.roots_list.grid(row=5, column=0, columnspan=6, sticky="we", **pad)
        ttk.Button(frm, text="Thêm thư mục…", command=self.on_add_root).grid(row=6, column=0, sticky="w", **pad)
        ttk.Button(frm, text="Xóa mục đã chọn", command=self.on_remove_root).grid(row=6, column=1, sticky="w", **pad)
        ttk.Button(frm, text="Xóa TẤT CẢ", command=self.on_clear_roots).grid(row=6, column=2, sticky="w", **pad)

        # --- Section: Index directory + params ---
        ttk.Label(frm, text="Thư mục lưu index:", font=("Segoe UI", 10)).grid(row=7, column=0, sticky="e", **pad)
        
        # Recent index dirs dropdown
        index_frame = ttk.Frame(frm)
        index_frame.grid(row=7, column=1, columnspan=4, sticky="we", **pad)
        self.index_entry = ttk.Entry(index_frame, textvariable=self.var_index, width=50)
        self.index_entry.pack(side="left", fill="x", expand=True)
        self.recent_index_combo = ttk.Combobox(index_frame, width=20, state="readonly")
        self.recent_index_combo.pack(side="left", padx=5)
        self.recent_index_combo.bind("<<ComboboxSelected>>", self.on_select_recent_index)
        
        ttk.Button(frm, text="Chọn…", command=self.on_pick_index_dir).grid(row=7, column=5, sticky="w", **pad)

        # Mode selection
        ttk.Label(frm, text="Chế độ indexing:", font=("Segoe UI", 10, "bold")).grid(row=8, column=0, sticky="e", **pad)
        mode_frame = ttk.Frame(frm)
        mode_frame.grid(row=8, column=1, columnspan=4, sticky="w", **pad)
        
        ttk.Radiobutton(mode_frame, text="global (toàn ảnh)", variable=self.var_mode, value="global").pack(side="left", padx=5)
        ttk.Radiobutton(mode_frame, text="object (YOLO)", variable=self.var_mode, value="object").pack(side="left", padx=5)
        ttk.Radiobutton(mode_frame, text="both (cả hai)", variable=self.var_mode, value="both").pack(side="left", padx=5)
        
        mode_explain = ttk.Label(frm, text="• global: tìm theo toàn bộ ảnh | • object: tìm theo đối tượng YOLO | • both: tạo cả 2 loại index", 
                                font=("Segoe UI", 8), foreground="gray")
        mode_explain.grid(row=9, column=1, columnspan=4, sticky="w", **pad)

        # Parameters in compact layout
        params_frame = ttk.LabelFrame(frm, text="Thông số", padding=5)
        params_frame.grid(row=10, column=0, columnspan=8, sticky="we", **pad)
        
        # Row 1: Batch size, det_conf, det_iou
        ttk.Label(params_frame, text="Batch size:").grid(row=0, column=0, sticky="e", padx=5)
        ttk.Entry(params_frame, textvariable=self.var_batch, width=8).grid(row=0, column=1, sticky="w", padx=5)
        
        ttk.Label(params_frame, text="det_conf:").grid(row=0, column=2, sticky="e", padx=5)
        ttk.Entry(params_frame, textvariable=self.var_conf, width=8).grid(row=0, column=3, sticky="w", padx=5)
        
        ttk.Label(params_frame, text="det_iou:").grid(row=0, column=4, sticky="e", padx=5)
        ttk.Entry(params_frame, textvariable=self.var_iou, width=8).grid(row=0, column=5, sticky="w", padx=5)
        
        # Row 2: det_imgsz, device
        ttk.Label(params_frame, text="det_imgsz:").grid(row=1, column=0, sticky="e", padx=5)
        ttk.Entry(params_frame, textvariable=self.var_imgsz, width=8).grid(row=1, column=1, sticky="w", padx=5)
        
        ttk.Label(params_frame, text="Thiết bị:").grid(row=1, column=2, sticky="e", padx=5)
        device_combo = ttk.Combobox(params_frame, textvariable=self.var_device, values=["cpu", "cuda", "auto"], state="readonly", width=8)
        device_combo.grid(row=1, column=3, sticky="w", padx=5)
        
        device_explain = ttk.Label(params_frame, text="• cpu: dùng CPU | • cuda: dùng GPU (nếu có) | • auto: tự chọn GPU/CPU", 
                                  font=("Segoe UI", 8), foreground="gray")
        device_explain.grid(row=2, column=0, columnspan=6, sticky="w", padx=5)

        ttk.Separator(frm, orient="horizontal").grid(row=11, column=0, columnspan=8, sticky="we", **pad)

        # --- Indexing section ---
        indexing_frame = ttk.LabelFrame(frm, text="Bước 3 — Tạo/cập nhật chỉ mục", padding=5)
        indexing_frame.grid(row=12, column=0, columnspan=8, sticky="we", **pad)
        
        button_frame = ttk.Frame(indexing_frame)
        button_frame.grid(row=0, column=0, columnspan=3, sticky="w")
        
        self.btn_index = ttk.Button(button_frame, text="Chạy indexer", command=self.on_index)
        self.btn_index.pack(side="left", padx=(0, 5))
        
        self.btn_stop = ttk.Button(button_frame, text="DỪNG indexer", command=self.on_stop_index, state="disabled")
        self.btn_stop.pack(side="left", padx=5)
        
        # Status indicator
        self.lbl_status = ttk.Label(indexing_frame, text="(nhàn rỗi)")
        self.lbl_status.grid(row=0, column=3, columnspan=3, sticky="w", padx=10)

        # --- Migration section ---
        migration_frame = ttk.LabelFrame(frm, text="Tùy chọn — Migrate drive info", padding=5)
        migration_frame.grid(row=13, column=0, columnspan=8, sticky="we", **pad)
        
        ttk.Checkbutton(migration_frame, text="Dry-run (không ghi file)", variable=self.var_dryrun).pack(side="left", padx=5)
        ttk.Button(migration_frame, text="Migrate drive info", command=self.on_migrate).pack(side="left", padx=5)

        # --- Web UI section ---
        webui_frame = ttk.LabelFrame(frm, text="Bước 4 — Khởi chạy và mở Web UI", padding=5)
        webui_frame.grid(row=14, column=0, columnspan=8, sticky="we", **pad)
        
        # Top-K và Port Range
        ui_params_frame = ttk.Frame(webui_frame)
        ui_params_frame.grid(row=0, column=0, columnspan=8, sticky="w")
        
        ttk.Label(ui_params_frame, text="Top-K:").pack(side="left", padx=5)
        ttk.Entry(ui_params_frame, textvariable=self.var_topk, width=8).pack(side="left", padx=5)
        
        ttk.Label(ui_params_frame, text="Port range:").pack(side="left", padx=5)
        ttk.Entry(ui_params_frame, textvariable=self.var_port_start, width=8).pack(side="left", padx=2)
        ttk.Label(ui_params_frame, text="-").pack(side="left")
        ttk.Entry(ui_params_frame, textvariable=self.var_port_end, width=8).pack(side="left", padx=2)

        # Active ports display
        self.active_ports_label = ttk.Label(ui_params_frame, text="Active: ", foreground="green")
        self.active_ports_label.pack(side="left", padx=10)

        # Buttons
        ui_buttons_frame = ttk.Frame(webui_frame)
        ui_buttons_frame.grid(row=1, column=0, columnspan=8, sticky="w", pady=5)
        
        ttk.Button(ui_buttons_frame, text="Khởi chạy Web UI", command=self.on_launch).pack(side="left", padx=5)
        ttk.Button(ui_buttons_frame, text="Dừng TẤT CẢ Web UI", command=self.on_stop_all_apps).pack(side="left", padx=5)
        ttk.Button(ui_buttons_frame, text="Refresh ports", command=self._update_active_ports).pack(side="left", padx=5)
        
        # Quick browser buttons frame
        browser_frame = ttk.Frame(webui_frame)
        browser_frame.grid(row=2, column=0, columnspan=8, sticky="w", pady=2)
        
        self.browser_buttons_frame = browser_frame
        self._create_browser_buttons()

        ttk.Separator(frm, orient="horizontal").grid(row=15, column=0, columnspan=8, sticky="we", **pad)

        # --- Log console - Fixed at bottom ---
        log_frame = ttk.LabelFrame(frm, text="Log / Output", padding=5)
        log_frame.grid(row=16, column=0, columnspan=8, sticky="nsew", **pad)
        
        # Text widget với scrollbar riêng
        log_container = ttk.Frame(log_frame)
        log_container.pack(fill="both", expand=True)
        
        self.txt = tk.Text(log_container, height=8, wrap="word")
        log_scrollbar = ttk.Scrollbar(log_container, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=log_scrollbar.set)
        
        self.txt.pack(side="left", fill="both", expand=True)
        log_scrollbar.pack(side="right", fill="y")
        
        # Configure grid weights cho scrollable frame
        frm.columnconfigure(6, weight=1)
        frm.rowconfigure(16, weight=1)
        
        # Store canvas reference để có thể scroll programmatically
        self.canvas = canvas
        self.bind('<Map>', self._on_window_mapped)
        self.bind('<Unmap>', self._on_window_unmapped)
        
    def _on_window_mapped(self, event=None):
        """Called when window becomes visible"""
        if event and event.widget == self:
            debug_print("Window mapped (visible)")
            # Ensure window is properly focused
            self.after(50, self._ensure_focus)

    def _on_window_unmapped(self, event=None):
        """Called when window becomes hidden"""
        if event and event.widget == self:
            debug_print("Window unmapped (hidden)")

    def _ensure_focus(self):
        """Ensure window has focus"""
        try:
            if self.state() == 'normal':  # Only if window is not minimized
                self.lift()
                self.focus_force()
        except Exception as e:
            debug_print(f"Error ensuring focus: {e}")
        
    def _refresh_roots_list(self):
        """Refresh the roots listbox with current roots"""
        self.roots_list.delete(0, "end")
        for root in self.roots:
            self.roots_list.insert("end", root)

    def _update_recent_dropdowns(self):
        """Update the recent paths and index dirs dropdowns"""
        recent_paths = self.config.get_recent_scan_paths()
        self.recent_paths_combo['values'] = recent_paths
        
        recent_indices = self.config.get_recent_index_dirs()
        self.recent_index_combo['values'] = recent_indices

    def _update_active_ports(self):
        """Update active ports display and browser buttons"""
        active_ports = self.port_manager.get_active_ports()
        if active_ports:
            ports_text = f"Active: {', '.join(map(str, sorted(active_ports)))}"
            self.active_ports_label.config(text=ports_text, foreground="green")
        else:
            self.active_ports_label.config(text="Active: None", foreground="gray")
        
        self._create_browser_buttons()

    def _create_browser_buttons(self):
        """Create browser buttons for active ports"""
        # Clear existing buttons
        for widget in self.browser_buttons_frame.winfo_children():
            widget.destroy()
        
        active_ports = sorted(self.port_manager.get_active_ports())
        if active_ports:
            ttk.Label(self.browser_buttons_frame, text="Mở browser:").pack(side="left", padx=5)
            for port in active_ports:
                btn = ttk.Button(
                    self.browser_buttons_frame, 
                    text=f":{port}",
                    command=lambda p=port: self._open_browser_for_port(p),
                    width=8
                )
                btn.pack(side="left", padx=2)

    def _open_browser_for_port(self, port):
        """Open browser for specific port"""
        try:
            webbrowser.open(f"http://127.0.0.1:{port}")
        except Exception as e:
            messagebox.showerror("Lỗi", f"Cannot open browser for port {port}: {e}")

    def _save_current_settings(self):
        """Save current UI settings to config"""
        # Save current values
        self.config.set_image_roots(self.roots)
        self.config.set_index_directory(self.var_index.get())
        self.config.set_scan_mode(self.var_mode.get())
        self.config.set_batch_size(self.var_batch.get())
        self.config.set_device(self.var_device.get())
        self.config.set_detection_confidence(self.var_conf.get())
        self.config.set_detection_iou(self.var_iou.get())
        self.config.set_detection_image_size(self.var_imgsz.get())
        self.config.set_default_topk(self.var_topk.get())
        self.config.set_port_range_start(self.var_port_start.get())
        self.config.set_port_range_end(self.var_port_end.get())
        self.config.set_default_dry_run(self.var_dryrun.get())
        
        # Save window geometry
        self.config.set_window_geometry(self.geometry())

    def _on_closing(self):
        """Handle window close event - ensure all processes are terminated"""
        try:
            # Save current settings
            self._save_current_settings()
            try:
                current_geometry = self.geometry()
                self.config.set_window_geometry(current_geometry)
            except Exception:
                pass
            
            self.config.save_config()
            
            # Terminate all running processes
            processes_to_kill = []
            
            if self.indexer_process and self.indexer_process.poll() is None:
                processes_to_kill.append(("Indexer", self.indexer_process))
                
            if self.migrate_process and self.migrate_process.poll() is None:
                processes_to_kill.append(("Migration", self.migrate_process))
            
            # Add all Web UI processes
            active_ports = self.port_manager.get_active_ports()
            for port in active_ports:
                process = self.port_manager.active_processes[port]
                processes_to_kill.append((f"Web UI:{port}", process))
            
            # Kill processes if any are running
            if processes_to_kill:
                response = messagebox.askyesno(
                    "Xác nhận thoát", 
                    f"Có {len(processes_to_kill)} tiến trình đang chạy. Bạn có muốn dừng chúng và thoát?"
                )
                if not response:
                    return  # Don't close if user cancels
                
                # Stop all Web UI processes
                self.port_manager.stop_all_processes()
                
                # Stop other processes
                for name, process in processes_to_kill:
                    if "Web UI:" not in name:  # Skip Web UI processes (already handled)
                        try:
                            process.terminate()
                            try:
                                process.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                process.kill()
                            print(f"Đã dừng {name} process")
                        except Exception as e:
                            print(f"Lỗi khi dừng {name}: {e}")
            
            # Unbind mouse wheel to avoid errors
            try:
                self.canvas.unbind_all("<MouseWheel>")
            except Exception:
                pass
                
        except Exception as e:
            print(f"Error during cleanup: {e}")
        finally:
            # Force exit
            self.destroy()
            try:
                os._exit(0)  # Force exit entire Python process
            except Exception:
                pass

    # Config management methods
    def on_save_config(self):
        """Save current settings"""
        self._save_current_settings()
        if self.config.save_config():
            messagebox.showinfo("Thành công", "Đã lưu cài đặt hiện tại!")
            self.log("💾 Đã lưu cài đặt hiện tại")
        else:
            messagebox.showerror("Lỗi", "Không thể lưu cài đặt!")

    def on_load_config(self):
        """Load settings from file"""
        self.config.load_config()
        self._load_config_to_ui()
        self._update_recent_dropdowns()
        messagebox.showinfo("Thành công", "Đã tải lại cài đặt từ file!")
        self.log("📁 Đã tải lại cài đặt từ file")

    def on_export_config(self):
        """Export settings to file"""
        filename = filedialog.asksaveasfilename(
            title="Xuất cài đặt",
            filetypes=[("INI files", "*.ini"), ("All files", "*.*")],
            defaultextension=".ini"
        )
        if filename:
            self._save_current_settings()
            try:
                with open(filename, 'w', encoding='utf-8') as f:
                    self.config.config.write(f)
                messagebox.showinfo("Thành công", f"Đã xuất cài đặt ra: {filename}")
            except Exception as e:
                messagebox.showerror("Lỗi", f"Không thể xuất cài đặt: {e}")

    def on_reset_config(self):
        """Reset to default settings"""
        if messagebox.askyesno("Xác nhận", "Bạn có chắc muốn reset về cài đặt mặc định?"):
            self.config.reset_to_defaults()
            self._load_config_to_ui()
            self._update_recent_dropdowns()
            messagebox.showinfo("Thành công", "Đã reset về cài đặt mặc định!")
            self.log("🔄 Đã reset về cài đặt mặc định")

    def _load_config_to_ui(self):
        """Load config values to UI elements"""
        # Load basic settings
        self.roots = self.config.get_image_roots()
        self.var_index.set(self.config.get_index_directory())
        self.var_mode.set(self.config.get_scan_mode())
        self.var_batch.set(self.config.get_batch_size())
        self.var_device.set(self.config.get_device())
        self.var_conf.set(self.config.get_detection_confidence())
        self.var_iou.set(self.config.get_detection_iou())
        self.var_imgsz.set(self.config.get_detection_image_size())
        self.var_topk.set(self.config.get_default_topk())
        self.var_port_start.set(self.config.get_port_range_start())
        self.var_port_end.set(self.config.get_port_range_end())
        self.var_dryrun.set(self.config.get_default_dry_run())
        
        # Update port manager
        self.port_manager.start_port = self.var_port_start.get()
        self.port_manager.end_port = self.var_port_end.get()
        
        # Refresh UI lists
        self._refresh_roots_list()

    # Recent paths methods
    def on_add_recent_path(self):
        """Add selected recent path to roots"""
        selected = self.recent_paths_combo.get()
        if selected and selected not in self.roots:
            self.roots.append(selected)
            self._refresh_roots_list()
            self.log(f"Đã thêm đường dẫn gần đây: {selected}")

    def on_select_recent_index(self, event=None):
        """Select recent index directory"""
        selected = self.recent_index_combo.get()
        if selected:
            self.var_index.set(selected)
            self.log(f"Đã chọn index gần đây: {selected}")

    def log(self, s: str):
        self.txt.insert("end", s + "\n")
        self.txt.see("end")
        self.update_idletasks()

    def on_install(self):
        def worker():
            try:
                self.log("🔧 Đang chuẩn bị môi trường...")
                ensure_venv_and_deps(self.log)
                messagebox.showinfo("Xong", "Cài đặt xong. Bạn có thể chạy indexer.")
            except Exception as e:
                messagebox.showerror("Lỗi", str(e))
        threading.Thread(target=worker, daemon=True).start()

    def on_add_root(self):
        d = filedialog.askdirectory(title="Chọn thư mục ảnh")
        if d and d not in self.roots:
            self.roots.append(d)
            self.roots_list.insert("end", d)
            # Add to recent paths
            self.config.add_recent_scan_path(d)
            self._update_recent_dropdowns()

    def on_remove_root(self):
        sel = list(self.roots_list.curselection())
        if not sel:
            return
        for i in reversed(sel):
            self.roots_list.delete(i)
            del self.roots[i]

    def on_clear_roots(self):
        self.roots_list.delete(0, "end")
        self.roots.clear()

    def on_pick_index_dir(self):
        d = filedialog.askdirectory(title="Chọn thư mục lưu index")
        if d:
            self.var_index.set(d)
            # Add to recent index dirs
            self.config.add_recent_index_dir(d)
            self._update_recent_dropdowns()

    def _stream_logs_and_progress(self, proc: subprocess.Popen):
        """Stream logs from process without blocking UI"""
        if not proc or not proc.stdout:
            return
        
        def stream_worker():
            try:
                for line in iter(proc.stdout.readline, b""):
                    if not line:  # Process đã kết thúc
                        break
                    try:
                        s = line.decode(errors="replace").rstrip()
                        if s:
                            # Filter out some noisy Gradio messages
                            if not any(noise in s.lower() for noise in ['warning', 'connection broken']):
                                self.after(0, lambda msg=s: self.log(msg))
                            
                            if "100%" in s or "completed" in s.lower():
                                self.after(0, lambda: self.lbl_status.config(text="✅ Hoàn tất", foreground="green"))
                    except UnicodeDecodeError:
                        # Skip lines that can't be decoded
                        continue
                    except Exception as e:
                        debug_print(f"Log decode error: {e}")
                        
            except Exception as e:
                debug_print(f"Stream worker error: {e}")

        # Chạy streaming trong thread riêng
        threading.Thread(target=stream_worker, daemon=True).start()
    
    def _on_indexing_completed(self):
        self.is_indexing = False
        self.btn_index.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.lbl_status.config(text="✅ Hoàn tất", foreground="green")

    def _on_indexing_stopped(self):
        self.is_indexing = False
        self.btn_index.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.lbl_status.config(text="⏹ Đã dừng", foreground="orange")

    def on_index(self):
        if self.is_indexing:
            messagebox.showwarning("Đang chạy", "Indexer đang chạy. Hãy dừng trước khi chạy lại.")
            return
            
        out_dir = self.var_index.get().strip()
        batch = self.var_batch.get()
        mode = self.var_mode.get()
        conf = self.var_conf.get()
        iou = self.var_iou.get()
        imgsz = self.var_imgsz.get()
        
        if not self.roots:
            messagebox.showwarning("Thiếu thông tin", "Chưa chọn CÁC thư mục thư viện ảnh.")
            return
        if not out_dir:
            messagebox.showwarning("Thiếu thông tin", "Chưa chọn thư mục lưu index.")
            return
        
        if mode not in ["global", "object", "both"]:
            messagebox.showerror("Lỗi", f"Chế độ '{mode}' không hợp lệ. Chọn: global, object, hoặc both")
            return
            
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        
        # Save settings before indexing
        self._save_current_settings()
        self.config.save_config()
        
        def worker():
            try:
                self.is_indexing = True
                self.after(0, lambda: self.btn_index.config(state="disabled"))
                self.after(0, lambda: self.btn_stop.config(state="normal"))
                self.after(0, lambda: self.lbl_status.config(text="🔄 Đang chạy...", foreground="blue"))
                
                device = self.var_device.get()
                self.log(f"🚀 Bắt đầu indexing với chế độ: {mode}")
                self.indexer_process = run_index(self.roots, out_dir, batch, mode, conf, iou, imgsz, self.log, device=device)
                
                self._stream_logs_and_progress(self.indexer_process)
                
                return_code = self.indexer_process.wait()
                
                if return_code == 0:
                    self.after(0, self._on_indexing_completed)
                    messagebox.showinfo("Xong", f"Tạo chỉ mục '{mode}' hoàn tất.")
                else:
                    self.after(0, self._on_indexing_stopped)
                    if return_code != 1:
                        messagebox.showerror("Lỗi", f"Indexer lỗi (mã {return_code}).")
                        
            except Exception as e:
                self.after(0, self._on_indexing_stopped)
                messagebox.showerror("Lỗi", str(e))
            finally:
                self.indexer_process = None
                
        threading.Thread(target=worker, daemon=True).start()

    def on_stop_index(self):
        """Stop the indexing process"""
        if self.indexer_process and self.is_indexing:
            try:
                # Chỉ terminate process, không gửi signal có thể làm crash UI
                self.indexer_process.terminate()
                self.log("⏹ Đã gửi lệnh dừng cho indexer...")
                
                # Đợi một chút để process kết thúc
                try:
                    self.indexer_process.wait(timeout=3)  # Đợi tối đa 3 giây
                except subprocess.TimeoutExpired:
                    # Nếu không dừng được sau 3 giây, kill mạnh
                    self.indexer_process.kill()
                    self.log("⚠ Đã force kill indexer process")
                
                # Cập nhật UI state
                self._on_indexing_stopped()
                
            except Exception as e:
                self.log(f"Lỗi khi dừng indexer: {e}")
                # Vẫn cập nhật UI state ngay cả khi có lỗi
                self._on_indexing_stopped()
            finally:
                # Đảm bảo reset state
                self.indexer_process = None
                self.is_indexing = False
            
    def on_migrate(self):
        """Run migrate_drive_info.py for the selected index dir"""
        index_dir = self.var_index.get().strip()
        if not index_dir:
            messagebox.showwarning("Thiếu thông tin", "Chưa chọn thư mục lưu index.")
            return
        if not Path(index_dir).exists():
            messagebox.showwarning("Thiếu chỉ mục", "Thư mục index chưa tồn tại.")
            return

        def worker():
            try:
                self.log("🔄 Bắt đầu migrate drive info ...")
                self.migrate_process = run_migrate(index_dir, self.var_dryrun.get(), self.log)
                self._stream_logs_and_progress(self.migrate_process)
                rc = self.migrate_process.wait()
                if rc == 0:
                    self.log("🎉 Migration completed successfully!")
                    messagebox.showinfo("Xong", "Migration hoàn tất.")
                else:
                    messagebox.showerror("Lỗi", f"Migration lỗi (mã {rc}). Xem log chi tiết.")
            except Exception as e:
                messagebox.showerror("Lỗi", str(e))
            finally:
                self.migrate_process = None

        threading.Thread(target=worker, daemon=True).start()

    def on_launch(self):
        """Launch Web UI on available port in range"""
        idx = self.var_index.get().strip()
        if not idx:
            messagebox.showwarning("Thiếu thông tin", "Chưa chọn thư mục lưu index.")
            return
        if not Path(idx).exists():
            messagebox.showwarning("Thiếu chỉ mục", "Thư mục index chưa tồn tại.")
            return

        # Update port manager range if changed
        start_port = self.var_port_start.get()
        end_port = self.var_port_end.get()
        self.port_manager.start_port = start_port
        self.port_manager.end_port = end_port
        
        # Find available port
        available_port = self.port_manager.find_available_port()
        if available_port is None:
            messagebox.showerror("Lỗi", f"Không tìm thấy port trống trong range {start_port}-{end_port}")
            return

        topk = self.var_topk.get()
        device = self.var_device.get() if self.var_device.get() in ("cpu", "cuda") else "cpu"

        # Save settings before launching
        self._save_current_settings()
        self.config.save_config()

        def worker():
            try:
                self.log(f"🚀 Khởi chạy Web UI tại http://127.0.0.1:{available_port}")
                process = run_app(idx, topk, available_port, self.log, device=device)
                
                # Register process with port manager
                self.port_manager.register_process(available_port, process)
                self.after(0, self._update_active_ports)
                
                self._stream_logs_and_progress(process)
                
                # Wait for process to complete
                rc = process.wait()
                
                debug_print(f"Web UI process on port {available_port} exited with code {rc}")
                
            except Exception as e:
                error_print(f"Exception in Web UI worker for port {available_port}: {e}")
                self.after(0, lambda: self.log(f"❌ Lỗi Web UI port {available_port}: {e}"))
            finally:
                # Always cleanup, even if there was an exception
                try:
                    self.port_manager.unregister_process(available_port)
                    self.after(0, self._update_active_ports)
                except Exception as cleanup_error:
                    error_print(f"Error during cleanup for port {available_port}: {cleanup_error}")
                
                # Only show error dialog if process failed unexpectedly (not due to termination)
                if 'rc' in locals() and rc not in (0, -15, 1):  # 0=success, -15=SIGTERM, 1=normal error
                    self.after(0, lambda: messagebox.showerror("Lỗi", f"Web UI trên port {available_port} lỗi (mã {rc})."))

        threading.Thread(target=worker, daemon=True).start()
        
    def on_stop_all_apps(self):
        """Stop all running Web UI instances"""
        active_ports = self.port_manager.get_active_ports()
        if not active_ports:
            messagebox.showinfo("Thông báo", "Không có Web UI nào đang chạy.")
            return
        
        result = messagebox.askyesno(
            "Xác nhận", 
            f"Dừng {len(active_ports)} Web UI đang chạy trên ports: {', '.join(map(str, sorted(active_ports)))}?"
        )
        
        if result:
            try:
                # Log before stopping
                self.log(f"⏹ Đang dừng {len(active_ports)} Web UI instances...")
                
                # Stop processes
                stopped_count = self.port_manager.stop_all_processes()
                
                # Update UI
                self._update_active_ports()
                
                # Success message
                self.log(f"✅ Đã dừng {stopped_count} Web UI instances")
                messagebox.showinfo("Thành công", f"Đã dừng {stopped_count} Web UI instances.")
                
            except Exception as e:
                error_print(f"Error stopping Web UI instances: {e}")
                self.log(f"❌ Lỗi khi dừng Web UI: {e}")
                messagebox.showerror("Lỗi", f"Có lỗi khi dừng Web UI: {e}")
                # Still update UI even if there was an error
                self._update_active_ports()

    def _show_window_from_tray(self):
        """Show window from tray icon"""
        self.deiconify()
        self._ensure_window_visible()

def main():
    """Main entry point with window visibility checks"""
    if DEBUG_MODE:
        print("Starting in DEBUG mode")
    
    try:
        app = App()
        
        # FIX: Validate window is actually visible
        app.after(500, app._validate_window_visible)
        
        app.mainloop()
    except Exception as e:
        error_print(f"Fatal error in main: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    main()