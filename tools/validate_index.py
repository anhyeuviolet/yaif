import json, sys, argparse
from pathlib import Path
from PIL import Image
import os

# Fix encoding for Windows console
if os.name == 'nt':
    import locale
    try:
        # Try to set UTF-8 encoding
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        # Fallback for older Python versions
        import codecs
        sys.stdout = codecs.getwriter('utf-8')(sys.stdout.buffer, 'strict')
        sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer, 'strict')

def validate_global_index(index_dir):
    """Kiem tra global index"""
    issues = []
    global_dir = Path(index_dir) / "global"
    
    # Kiem tra files ton tai
    paths_file = global_dir / "paths.jsonl"
    index_file = global_dir / "index.faiss"
    hashes_file = global_dir / "hashes.jsonl"
    
    if not paths_file.exists():
        issues.append("CRITICAL: Thieu file global/paths.jsonl")
        return issues
    
    if not index_file.exists():
        issues.append("CRITICAL: Thieu file global/index.faiss")
        return issues
    
    # Kiem tra paths format
    missing_drive = 0
    invalid_paths = 0
    total_paths = 0
    old_format = 0
    
    try:
        for line_num, line in enumerate(open(paths_file, 'r', encoding='utf-8'), 1):
            if not line.strip():
                continue
            
            try:
                data = json.loads(line)
                total_paths += 1
                
                if isinstance(data, str):
                    # Format cu: chi co path string
                    old_format += 1
                    missing_drive += 1
                elif isinstance(data, dict):
                    if "path" not in data:
                        invalid_paths += 1
                    elif "drive" not in data:
                        missing_drive += 1
                else:
                    invalid_paths += 1
                    
            except json.JSONDecodeError:
                issues.append(f"WARNING: JSON loi tai line {line_num} trong paths.jsonl")
                invalid_paths += 1
                
    except Exception as e:
        issues.append(f"ERROR: Khong doc duoc paths.jsonl: {e}")
        return issues
    
    # Kiem tra hashes
    total_hashes = 0
    if hashes_file.exists():
        try:
            for line in open(hashes_file, 'r', encoding='utf-8'):
                if line.strip():
                    total_hashes += 1
        except Exception as e:
            issues.append(f"WARNING: Loi doc hashes.jsonl: {e}")
    
    # Bao cao
    print(f"\n=== GLOBAL INDEX ===")
    print(f"Total paths: {total_paths}")
    print(f"Total hashes: {total_hashes}")
    
    if old_format > 0:
        issues.append(f"MAJOR: {old_format}/{total_paths} paths dung format cu (chi string)")
    
    if missing_drive > 0:
        issues.append(f"MAJOR: {missing_drive}/{total_paths} paths thieu drive info")
    
    if invalid_paths > 0:
        issues.append(f"ERROR: {invalid_paths}/{total_paths} paths co format khong hop le")
    
    if total_paths != total_hashes and hashes_file.exists():
        issues.append(f"WARNING: So paths ({total_paths}) khac so hashes ({total_hashes})")
    
    return issues

def validate_object_index(index_dir):
    """Kiem tra object index"""
    issues = []
    objects_dir = Path(index_dir) / "objects"
    
    objects_file = objects_dir / "objects.jsonl"
    index_file = objects_dir / "index.faiss"
    
    if not objects_file.exists():
        print("\n=== OBJECT INDEX ===")
        print("Khong co object index")
        return issues
    
    if not index_file.exists():
        issues.append("CRITICAL: Thieu file objects/index.faiss")
        return issues
    
    # Kiem tra objects
    missing_drive = 0
    invalid_boxes = 0
    invalid_paths = 0
    total_objects = 0
    missing_files = 0
    
    try:
        for line_num, line in enumerate(open(objects_file, 'r', encoding='utf-8'), 1):
            if not line.strip():
                continue
            
            try:
                data = json.loads(line)
                total_objects += 1
                
                # Kiem tra required fields
                if "path" not in data:
                    invalid_paths += 1
                    continue
                
                if "box" not in data:
                    invalid_boxes += 1
                    continue
                
                if "drive" not in data:
                    missing_drive += 1
                
                # Kiem tra box format
                box = data["box"]
                if (not isinstance(box, list) or len(box) != 4 or 
                    box[2] <= box[0] or box[3] <= box[1]):
                    invalid_boxes += 1
                
                # Kiem tra file ton tai (sample check)
                if total_objects <= 10:  # Chi check 10 files dau
                    if not Path(data["path"]).exists():
                        missing_files += 1
                        
            except json.JSONDecodeError:
                issues.append(f"WARNING: JSON loi tai line {line_num} trong objects.jsonl")
                invalid_paths += 1
                
    except Exception as e:
        issues.append(f"ERROR: Khong doc duoc objects.jsonl: {e}")
        return issues
    
    # Bao cao
    print(f"\n=== OBJECT INDEX ===")
    print(f"Total objects: {total_objects}")
    
    if missing_drive > 0:
        issues.append(f"MAJOR: {missing_drive}/{total_objects} objects thieu drive info")
    
    if invalid_boxes > 0:
        issues.append(f"ERROR: {invalid_boxes}/{total_objects} objects co bounding box khong hop le")
    
    if invalid_paths > 0:
        issues.append(f"ERROR: {invalid_paths}/{total_objects} objects co path khong hop le")
    
    if missing_files > 0:
        issues.append(f"WARNING: {missing_files}/10 files mau khong ton tai")
    
    return issues

def validate_index(index_dir):
    """Validate toan bo index"""
    print(f"Validating index at: {index_dir}")
    
    if not Path(index_dir).exists():
        print("ERROR: Thu muc index khong ton tai")
        return False
    
    all_issues = []
    
    # Validate global index
    global_issues = validate_global_index(index_dir)
    all_issues.extend(global_issues)
    
    # Validate object index
    object_issues = validate_object_index(index_dir)
    all_issues.extend(object_issues)
    
    # Tong ket
    print(f"\n=== TONG KET ===")
    if not all_issues:
        print("OK: Index o trang thai tot!")
        return True
    
    print(f"Tim thay {len(all_issues)} van de:")
    
    critical = [i for i in all_issues if i.startswith("CRITICAL")]
    major = [i for i in all_issues if i.startswith("MAJOR")]
    errors = [i for i in all_issues if i.startswith("ERROR")]
    warnings = [i for i in all_issues if i.startswith("WARNING")]
    
    for issue in critical + major + errors + warnings:
        print(f"  - {issue}")
    
    print(f"\nKhuyen nghi:")
    if critical:
        print("  CRITICAL: Index bi loi nghiem trong - can re-index")
        return False
    elif major:
        print("  MAJOR: Can chay migration script")
        return False
    elif errors:
        print("  ERROR: Can sua loi hoac re-index mot phan")
        return False
    else:
        print("  OK: Chi co canh bao nho - co the su dung")
        return True

def main():
    parser = argparse.ArgumentParser(description="Validate Image Finder index")
    parser.add_argument("--index", required=True, help="Duong dan den thu muc index")
    args = parser.parse_args()
    
    return validate_index(args.index)

if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)