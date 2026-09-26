import configparser
import os
import sys
from pathlib import Path
from typing import List, Dict, Any

class ConfigManager:
    """Configuration manager for Image Finder settings using INI files"""
    
    def __init__(self, config_file: str = "imagefinder_config.ini"):
        """
        Initialize config manager
        
        Args:
            config_file: Name of the config file (will be placed in app directory)
        """
        # Determine app directory
        if getattr(sys, "frozen", False):
            self.app_dir = Path(sys.executable).resolve().parent
        else:
            self.app_dir = Path(__file__).resolve().parent
            
        self.config_path = self.app_dir / config_file
        self.config = configparser.ConfigParser()
        
        # Set default values
        self._set_defaults()
        
        # Load existing config if it exists
        self.load_config()
    
    def _set_defaults(self):
        """Set default configuration values"""
        # Scan settings
        self.config['SCAN'] = {
            'image_roots': '',  # Will store as comma-separated paths
            'index_directory': str((self.app_dir / "index").resolve()),
            'last_scan_mode': 'both',
            'batch_size': '256',
            'device': 'cpu'
        }
        
        # Detection settings (YOLO)
        self.config['DETECTION'] = {
            'confidence': '0.25',
            'iou_threshold': '0.45',
            'image_size': '1024'
        }
        
        # UI settings
        self.config['UI'] = {
            'default_topk': '12',
            'server_port': '7860',
            'window_geometry': '920x750',
            'remember_window_size': 'true'
        }
        
        # Migration settings
        self.config['MIGRATION'] = {
            'default_dry_run': 'false',
            'auto_backup': 'true'
        }
        
        # Recent files/paths
        self.config['RECENT'] = {
            'recent_scan_paths': '',  # Last 10 scan paths
            'recent_index_dirs': ''   # Last 5 index directories
        }
    
    def load_config(self):
        """Load configuration from file"""
        if self.config_path.exists():
            try:
                self.config.read(self.config_path, encoding='utf-8')
                print(f"Loaded config from: {self.config_path}")
            except Exception as e:
                print(f"Warning: Could not load config file: {e}")
                # Keep defaults if loading fails
    
    def save_config(self):
        """Save current configuration to file"""
        try:
            # Ensure directory exists
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            
            with open(self.config_path, 'w', encoding='utf-8') as f:
                self.config.write(f)
            print(f"Saved config to: {self.config_path}")
            return True
        except Exception as e:
            print(f"Error saving config: {e}")
            return False
    
    # Scan settings methods
    def get_image_roots(self) -> List[str]:
        """Get list of image root directories"""
        roots_str = self.config.get('SCAN', 'image_roots', fallback='')
        if roots_str:
            return [p.strip() for p in roots_str.split('|') if p.strip()]
        return []
    
    def set_image_roots(self, roots: List[str]):
        """Set list of image root directories"""
        self.config.set('SCAN', 'image_roots', '|'.join(roots))
    
    def get_index_directory(self) -> str:
        """Get index directory path"""
        return self.config.get('SCAN', 'index_directory', 
                              fallback=str((self.app_dir / "index").resolve()))
    
    def set_index_directory(self, path: str):
        """Set index directory path"""
        self.config.set('SCAN', 'index_directory', path)
    
    def get_scan_mode(self) -> str:
        """Get last scan mode (global/object/both)"""
        return self.config.get('SCAN', 'last_scan_mode', fallback='both')
    
    def set_scan_mode(self, mode: str):
        """Set scan mode"""
        if mode in ['global', 'object', 'both']:
            self.config.set('SCAN', 'last_scan_mode', mode)
    
    def get_batch_size(self) -> int:
        """Get batch size for processing"""
        return self.config.getint('SCAN', 'batch_size', fallback=256)
    
    def set_batch_size(self, size: int):
        """Set batch size"""
        self.config.set('SCAN', 'batch_size', str(size))
    
    def get_device(self) -> str:
        """Get processing device (cpu/cuda/auto)"""
        return self.config.get('SCAN', 'device', fallback='cpu')
    
    def set_device(self, device: str):
        """Set processing device"""
        if device in ['cpu', 'cuda', 'auto']:
            self.config.set('SCAN', 'device', device)
    
    # Detection settings methods
    def get_detection_confidence(self) -> float:
        """Get YOLO detection confidence threshold"""
        return self.config.getfloat('DETECTION', 'confidence', fallback=0.25)
    
    def set_detection_confidence(self, conf: float):
        """Set detection confidence"""
        self.config.set('DETECTION', 'confidence', str(conf))
    
    def get_detection_iou(self) -> float:
        """Get YOLO IoU threshold"""
        return self.config.getfloat('DETECTION', 'iou_threshold', fallback=0.45)
    
    def set_detection_iou(self, iou: float):
        """Set IoU threshold"""
        self.config.set('DETECTION', 'iou_threshold', str(iou))
    
    def get_detection_image_size(self) -> int:
        """Get YOLO image size"""
        return self.config.getint('DETECTION', 'image_size', fallback=1024)
    
    def set_detection_image_size(self, size: int):
        """Set detection image size"""
        self.config.set('DETECTION', 'image_size', str(size))
    
    # UI settings methods
    def get_default_topk(self) -> int:
        """Get default top-K results"""
        return self.config.getint('UI', 'default_topk', fallback=12)
    
    def set_default_topk(self, topk: int):
        """Set default top-K"""
        self.config.set('UI', 'default_topk', str(topk))
    
    def get_server_port(self) -> int:
        """Get default server port"""
        return self.config.getint('UI', 'server_port', fallback=7860)
    
    def set_server_port(self, port: int):
        """Set server port"""
        self.config.set('UI', 'server_port', str(port))
    
    def get_window_geometry(self) -> str:
        """Get window geometry"""
        return self.config.get('UI', 'window_geometry', fallback='920x750')
    
    def set_window_geometry(self, geometry: str):
        """Set window geometry"""
        self.config.set('UI', 'window_geometry', geometry)
    
    def get_remember_window_size(self) -> bool:
        """Check if window size should be remembered"""
        return self.config.getboolean('UI', 'remember_window_size', fallback=True)
    
    def set_remember_window_size(self, remember: bool):
        """Set whether to remember window size"""
        self.config.set('UI', 'remember_window_size', str(remember).lower())
    
    # Migration settings methods
    def get_default_dry_run(self) -> bool:
        """Get default dry run setting for migration"""
        return self.config.getboolean('MIGRATION', 'default_dry_run', fallback=False)
    
    def set_default_dry_run(self, dry_run: bool):
        """Set default dry run setting"""
        self.config.set('MIGRATION', 'default_dry_run', str(dry_run).lower())
    
    def get_auto_backup(self) -> bool:
        """Get auto backup setting"""
        return self.config.getboolean('MIGRATION', 'auto_backup', fallback=True)
    
    def set_auto_backup(self, auto_backup: bool):
        """Set auto backup setting"""
        self.config.set('MIGRATION', 'auto_backup', str(auto_backup).lower())
    
    # Recent files methods
    def get_recent_scan_paths(self) -> List[str]:
        """Get recent scan paths"""
        paths_str = self.config.get('RECENT', 'recent_scan_paths', fallback='')
        if paths_str:
            return [p.strip() for p in paths_str.split('|') if p.strip()]
        return []
    
    def add_recent_scan_path(self, path: str):
        """Add a path to recent scan paths (max 10)"""
        recent = self.get_recent_scan_paths()
        if path in recent:
            recent.remove(path)
        recent.insert(0, path)
        recent = recent[:10]  # Keep only last 10
        self.config.set('RECENT', 'recent_scan_paths', '|'.join(recent))
    
    def get_recent_index_dirs(self) -> List[str]:
        """Get recent index directories"""
        dirs_str = self.config.get('RECENT', 'recent_index_dirs', fallback='')
        if dirs_str:
            return [d.strip() for d in dirs_str.split('|') if d.strip()]
        return []
    
    def add_recent_index_dir(self, path: str):
        """Add a directory to recent index dirs (max 5)"""
        recent = self.get_recent_index_dirs()
        if path in recent:
            recent.remove(path)
        recent.insert(0, path)
        recent = recent[:5]  # Keep only last 5
        self.config.set('RECENT', 'recent_index_dirs', '|'.join(recent))
    
    # Utility methods
    def export_settings(self, export_path: str) -> bool:
        """Export current settings to another INI file"""
        try:
            with open(export_path, 'w', encoding='utf-8') as f:
                self.config.write(f)
            return True
        except Exception as e:
            print(f"Error exporting settings: {e}")
            return False
    
    def import_settings(self, import_path: str) -> bool:
        """Import settings from another INI file"""
        try:
            temp_config = configparser.ConfigParser()
            temp_config.read(import_path, encoding='utf-8')
            
            # Merge settings (keeping structure validation)
            for section in temp_config.sections():
                if section not in self.config:
                    self.config.add_section(section)
                for key, value in temp_config[section].items():
                    self.config.set(section, key, value)
            
            return True
        except Exception as e:
            print(f"Error importing settings: {e}")
            return False
    
    def reset_to_defaults(self):
        """Reset all settings to default values"""
        self.config.clear()
        self._set_defaults()
    
    def get_all_settings(self) -> Dict[str, Dict[str, Any]]:
        """Get all settings as a nested dictionary"""
        result = {}
        for section_name in self.config.sections():
            result[section_name] = dict(self.config[section_name])
        return result
    
    def print_current_settings(self):
        """Print current settings to console (for debugging)"""
        print("=== Current Image Finder Settings ===")
        for section_name in self.config.sections():
            print(f"\n[{section_name}]")
            for key, value in self.config[section_name].items():
                print(f"  {key} = {value}")
        print("=====================================")