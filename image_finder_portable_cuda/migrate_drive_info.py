import json, sys, os, argparse, re
from pathlib import Path
import argparse
def canonical_drive(path_str: str) -> str:
    s = str(path_str or '').strip()
    if not s:
        return ''
    lower = s.lower()
    if s.startswith('\\\\'):
        parts = s.split('\\')
        if len(parts) >= 4 and parts[2] and parts[3]:
            return f"\\\\{parts[2]}\\{parts[3]}"
        if len(parts) >= 3 and parts[2]:
            return f"\\\\{parts[2]}"
        return s
    if lower.startswith('smb://'):
        rest = s[6:]
        segs = [p for p in re.split(r'[\\/]+', rest) if p]
        if len(segs) >= 2:
            return f"\\\\{segs[0]}\\{segs[1]}"
        if segs:
            return f"\\\\{segs[0]}"
    for scheme in ('nfs://','ftp://','sftp://'):
        if lower.startswith(scheme):
            rest = s[len(scheme):]
            segs = [p for p in re.split(r'[\\/]+', rest) if p]
            if len(segs) >= 2:
                return f"\\\\{segs[0]}\\{segs[1]}"
            if segs:
                return f"\\\\{segs[0]}"
    if lower.startswith('/mnt/') or lower.startswith('/media/'):
        parts = s.split('/')
        if len(parts) >= 3 and parts[2]:
            return f"/{parts[1]}/{parts[2]}"
    m = re.match(r'^[A-Za-z]:', s)
    if m:
        return m.group(0).upper()
    ip = re.search(r'(?:\d{1,3}\.){3}\d{1,3}', s)
    if ip:
        after = s[ip.end():]
        segs = [p for p in re.split(r'[\\/]+', after) if p]
        if segs:
            return f"\\\\{ip.group(0)}\\{segs[0]}"
        return f"\\\\{ip.group(0)}"
    try:
        anchor = str(Path(s).anchor).rstrip('\\/')
        if anchor:
            return anchor
    except Exception:
        pass
    return s

def process_jsonl(path, dry_run=False):
    tmp = Path(str(path)+'.tmp')
    changed = 0
    total = 0
    with open(path,'r',encoding='utf-8') as fin, open(tmp,'w',encoding='utf-8') as fout:
        for line in fin:
            if not line.strip():
                continue
            total += 1
            obj = json.loads(line)
            before = obj.get('drive')
            canon = canonical_drive(obj.get('drive') or obj.get('path',""))
            if before != canon:
                obj['drive'] = canon
                changed += 1
            fout.write(json.dumps(obj,ensure_ascii=False)+'\n')
    if dry_run:
        print(f"DRY-RUN {path}: would change {changed}/{total}")
        tmp.unlink(missing_ok=True)
    else:
        os.replace(tmp, path)
        print(f"MIGRATED {path}: changed {changed}/{total}")

def get_drive_from_path(path_str):
    """Extract drive/partition identifier from path"""
    path = Path(path_str)
    
    if os.name == 'nt':  # Windows
        # Get drive letter (C:, D:, etc.)
        drive = str(path.anchor)  # C:\, D:\, etc.
        return drive.rstrip('\\')  # C:, D:, etc.
    else:  # Unix-like
        parts = path.parts
        if len(parts) >= 2:
            # For network paths like /mnt/nas or similar
            if parts[1] in ['mnt', 'media', 'Volumes']:  # Common mount points
                if len(parts) >= 3:
                    return f"/{parts[1]}/{parts[2]}"
                else:
                    return f"/{parts[1]}"
            else:
                return f"/{parts[1]}"
        else:
            return "/"

def detect_network_path(path_str):
    """Detect if path is a network location"""
    path_lower = path_str.lower()
    
    # Windows UNC paths
    if path_str.startswith('\\\\'):
        parts = path_str.split('\\')
        if len(parts) >= 4:
            return f"\\\\{parts[2]}"  # \\server
        else:
            return path_str
    
    # Check for IP addresses in path
    import re
    ip_pattern = r'\b(?:\d{1,3}\.){3}\d{1,3}\b'
    ip_matches = re.findall(ip_pattern, path_str)
    if ip_matches:
        return f"NAS {ip_matches[0]}"
    
    # Common network indicators
    network_indicators = ['smb://', 'nfs://', 'ftp://', 'sftp://', '/mnt/', '/media/']
    for indicator in network_indicators:
        if indicator in path_lower:
            if indicator == '/mnt/' or indicator == '/media/':
                # Extract mount point name
                try:
                    parts = path_str.split('/')
                    mount_idx = parts.index('mnt') if 'mnt' in parts else parts.index('media')
                    if mount_idx + 1 < len(parts):
                        return f"/{parts[mount_idx]}/{parts[mount_idx + 1]}"
                except:
                    pass
            break
    
    return get_drive_from_path(path_str)

def migrate_global_paths(index_dir):
    """Migrate global paths.jsonl to include drive information"""
    global_dir = Path(index_dir) / "global"
    paths_file = global_dir / "paths.jsonl"
    
    if not paths_file.exists():
        print(f"❌ Global paths file not found: {paths_file}")
        return False
    
    backup_file = global_dir / "paths.jsonl.backup"
    new_file = global_dir / "paths.jsonl.new"
    
    print(f"🔄 Migrating global paths: {paths_file}")
    
    try:
        # Create backup
        import shutil
        shutil.copy2(paths_file, backup_file)
        print(f"✅ Backup created: {backup_file}")
        
        migrated = 0
        skipped = 0
        
        with open(paths_file, "r", encoding="utf-8") as infile, \
             open(new_file, "w", encoding="utf-8") as outfile:
            
            for line_num, line in enumerate(infile, 1):
                line = line.strip()
                if not line:
                    continue
                
                try:
                    data = json.loads(line)
                    
                    # Check if it's old format (just string) or new format (dict)
                    if isinstance(data, str):
                        # Old format: just path string
                        path = data
                        drive = detect_network_path(path)
                        new_data = {"path": path, "drive": drive}
                        migrated += 1
                    elif isinstance(data, dict):
                        if "drive" not in data:
                            # New format but missing drive
                            path = data["path"]
                            drive = detect_network_path(path)
                            data["drive"] = drive
                            migrated += 1
                        else:
                            # Already has drive info
                            skipped += 1
                        new_data = data
                    else:
                        print(f"⚠️ Unexpected data format at line {line_num}: {data}")
                        continue
                    
                    outfile.write(json.dumps(new_data, ensure_ascii=False) + "\n")
                    
                except json.JSONDecodeError as e:
                    print(f"⚠️ JSON error at line {line_num}: {e}")
                    continue
                except Exception as e:
                    print(f"⚠️ Error processing line {line_num}: {e}")
                    continue
        
        # Replace original with new file
        paths_file.unlink()
        new_file.rename(paths_file)
        
        print(f"✅ Global paths migration completed: {migrated} migrated, {skipped} skipped")
        return True
        
    except Exception as e:
        print(f"❌ Error migrating global paths: {e}")
        # Restore backup if something went wrong
        if backup_file.exists() and not paths_file.exists():
            backup_file.rename(paths_file)
            print("🔄 Restored from backup")
        return False

def migrate_object_metadata(index_dir):
    """Migrate objects.jsonl to include drive information"""
    objects_dir = Path(index_dir) / "objects"
    objects_file = objects_dir / "objects.jsonl"
    
    if not objects_file.exists():
        print(f"❌ Objects file not found: {objects_file}")
        return False
    
    backup_file = objects_dir / "objects.jsonl.backup"
    new_file = objects_dir / "objects.jsonl.new"
    
    print(f"🔄 Migrating object metadata: {objects_file}")
    
    try:
        # Create backup
        import shutil
        shutil.copy2(objects_file, backup_file)
        print(f"✅ Backup created: {backup_file}")
        
        migrated = 0
        skipped = 0
        
        with open(objects_file, "r", encoding="utf-8") as infile, \
             open(new_file, "w", encoding="utf-8") as outfile:
            
            for line_num, line in enumerate(infile, 1):
                line = line.strip()
                if not line:
                    continue
                
                try:
                    data = json.loads(line)
                    
                    if "drive" not in data:
                        # Add drive information
                        path = data["path"]
                        drive = detect_network_path(path)
                        data["drive"] = drive
                        migrated += 1
                    else:
                        # Already has drive info
                        skipped += 1
                    
                    outfile.write(json.dumps(data, ensure_ascii=False) + "\n")
                    
                except json.JSONDecodeError as e:
                    print(f"⚠️ JSON error at line {line_num}: {e}")
                    continue
                except Exception as e:
                    print(f"⚠️ Error processing line {line_num}: {e}")
                    continue
        
        # Replace original with new file
        objects_file.unlink()
        new_file.rename(objects_file)
        
        print(f"✅ Object metadata migration completed: {migrated} migrated, {skipped} skipped")
        return True
        
    except Exception as e:
        print(f"❌ Error migrating object metadata: {e}")
        # Restore backup if something went wrong
        if backup_file.exists() and not objects_file.exists():
            backup_file.rename(objects_file)
            print("🔄 Restored from backup")
        return False

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--index', dest='index_dir', required=True,
                    help='Thư mục chứa subfolder global/ và objects/')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    base = Path(args.index_dir)

    for sub in ('global/paths.jsonl','objects/objects.jsonl'):
        f = base / sub
        if f.exists():
            process_jsonl(f, args.dry_run)
        else:
            print(f"SKIP missing {f}")
    print("DONE")
    return 0

if __name__ == '__main__':
    raise SystemExit(main())