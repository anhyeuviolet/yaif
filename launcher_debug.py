import os
import sys

# Force debug mode
os.environ['IMAGEFINDER_DEBUG'] = 'True'

# Enable console window on Windows
if os.name == 'nt':
    try:
        import ctypes
        # Show console window
        ctypes.windll.user32.ShowWindow(ctypes.windll.kernel32.GetConsoleWindow(), 1)
    except Exception:
        pass

# Enable all error output
import traceback
sys.excepthook = lambda exc_type, exc_value, exc_traceback: traceback.print_exception(exc_type, exc_value, exc_traceback)

# Import and run the main launcher
from launcher_gui import App

if __name__ == "__main__":
    print("Starting Image Finder Launcher in DEBUG mode")
    print("All debug messages will be displayed")
    print("Console window is visible for error output")
    print("-" * 50)
    
    app = App()
    app.mainloop()