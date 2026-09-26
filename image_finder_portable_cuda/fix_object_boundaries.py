import json, sys, argparse, os
from pathlib import Path
from PIL import Image, UnidentifiedImageError

# Fix encoding for Windows console
if os.name == 'nt':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except:
        import codecs
        sys.stdout = codecs.getwriter('utf-8')(sys.stdout.buffer, 'strict')
        sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer, 'strict')

def canonical_drive(path_str: str) -> str:
    """Drive canonicalization function - matches app.py"""
    import re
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
    
    for scheme in ('nfs://', 'ftp://', 'sftp://'):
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

def fix_object_boundaries(index_dir, dry_run=False):
    """Fix loi bounding box trong object index"""
    objects_dir = Path(index_dir) / "objects"
    objects_file = objects_dir / "objects.jsonl"
    
    if not objects_file.exists():
        print(f"Khong tim thay file: {objects_file}")
        return False
    
    backup_file = objects_file.with_suffix('.backup.jsonl')
    temp_file = objects_file.with_suffix('.temp.jsonl')
    
    fixed_count = 0
    removed_count = 0
    drive_added_count = 0
    total_count = 0
    error_count = 0
    
    print(f"Processing: {objects_file}")
    
    try:
        with open(objects_file, 'r', encoding='utf-8') as infile, \
             open(temp_file, 'w', encoding='utf-8') as outfile:
            
            for line_num, line in enumerate(infile, 1):
                if not line.strip():
                    continue
                
                try:
                    data = json.loads(line)
                    total_count += 1
                    
                    path = data.get("path", "")
                    box = data.get("box", [])
                    
                    if not path or len(box) != 4:
                        print(f"Line {line_num}: Invalid data format, skipping")
                        removed_count += 1
                        continue
                    
                    # Kiem tra file ton tai
                    if not os.path.exists(path):
                        print(f"Line {line_num}: File not found: {path}")
                        removed_count += 1
                        continue
                    
                    try:
                        # Lay kich thuoc anh
                        with Image.open(path) as img:
                            img_w, img_h = img.size
                            
                        x1, y1, x2, y2 = box
                        original_box = [x1, y1, x2, y2]
                        
                        # Fix boundaries
                        x1 = max(0, min(int(x1), img_w - 1))
                        y1 = max(0, min(int(y1), img_h - 1))
                        x2 = max(x1 + 1, min(int(x2), img_w))
                        y2 = max(y1 + 1, min(int(y2), img_h))
                        
                        # Kiem tra box hop le
                        if x2 <= x1 or y2 <= y1:
                            print(f"Line {line_num}: Invalid box after fixing: {original_box} -> {[x1,y1,x2,y2]}")
                            removed_count += 1
                            continue
                        
                        # Cap nhat box neu da thay doi
                        new_box = [x1, y1, x2, y2]
                        if new_box != original_box:
                            data["box"] = new_box
                            data["_fixed_boundary"] = True
                            fixed_count += 1
                            print(f"Line {line_num}: Fixed box {original_box} -> {new_box}")
                        
                        # Them drive info neu thieu
                        if "drive" not in data:
                            data["drive"] = canonical_drive(path)
                            drive_added_count += 1
                        
                        # Ghi object da duoc sua
                        outfile.write(json.dumps(data, ensure_ascii=False) + '\n')
                        
                    except (UnidentifiedImageError, OSError, IOError) as e:
                        print(f"Line {line_num}: Cannot open image {path}: {e}")
                        removed_count += 1
                        continue
                        
                except json.JSONDecodeError as e:
                    print(f"Line {line_num}: JSON decode error: {e}")
                    error_count += 1
                    continue
                except Exception as e:
                    print(f"Line {line_num}: Unexpected error: {e}")
                    error_count += 1
                    continue
    
    except Exception as e:
        print(f"Error processing file: {e}")
        if temp_file.exists():
            temp_file.unlink()
        return False
    
    # Bao cao ket qua
    print(f"\n=== KET QUA FIX BOUNDARIES ===")
    print(f"Total objects processed: {total_count}")
    print(f"Boundaries fixed: {fixed_count}")
    print(f"Drive info added: {drive_added_count}")
    print(f"Objects removed (invalid): {removed_count}")
    print(f"Errors encountered: {error_count}")
    print(f"Objects kept: {total_count - removed_count - error_count}")
    
    if dry_run:
        print(f"\nDRY RUN - No files modified")
        temp_file.unlink()
        return True
    
    # Thuc hien thay the files
    try:
        # Backup original
        if backup_file.exists():
            backup_file.unlink()
        objects_file.rename(backup_file)
        print(f"Backup created: {backup_file}")
        
        # Replace with fixed version
        temp_file.rename(objects_file)
        print(f"Fixed file saved: {objects_file}")
        
        return True
        
    except Exception as e:
        print(f"Error replacing files: {e}")
        # Restore from temp if possible
        if temp_file.exists() and not objects_file.exists():
            temp_file.rename(objects_file)
        return False

def main():
    parser = argparse.ArgumentParser(description="Fix object boundaries in Image Finder index")
    parser.add_argument("--index", required=True, help="Duong dan den thu muc index")
    parser.add_argument("--dry-run", action="store_true", help="Chi kiem tra, khong sua file")
    args = parser.parse_args()
    
    if not Path(args.index).exists():
        print(f"ERROR: Thu muc index khong ton tai: {args.index}")
        return 1
    
    success = fix_object_boundaries(args.index, args.dry_run)
    return 0 if success else 1

if __name__ == "__main__":
    sys.exit(main())