"""Diagnostic read-only: kiểm tra tính nhất quán giữa index.faiss và paths.jsonl/hashes.jsonl.

Không sửa gì. Chỉ in báo cáo. An toàn chạy bao nhiêu lần cũng được.

Usage:
    python tools/check_alignment.py --index <đường-dẫn-thư-mục-index>
"""
import argparse
import json
import os
import sys
from pathlib import Path

# UTF-8 console fix for Windows
if os.name == 'nt':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

try:
    import faiss
except ImportError:
    print("[LOI] Thieu thu vien faiss. Vui long chay tu .venv da co cua app.")
    sys.exit(2)


def count_lines(p: Path) -> int:
    if not p.exists():
        return -1
    n = 0
    with open(p, 'r', encoding='utf-8') as f:
        for line in f:
            if line.strip():
                n += 1
    return n


def list_orphan_chunks(folder: Path):
    if not folder.exists():
        return []
    return sorted(folder.glob("index_chunk_*.faiss"))


def report_section(name: str, folder: Path, paths_name: str, hashes_name: str = None):
    print(f"\n=== {name} ===")
    if not folder.exists():
        print(f"  (Khong co thu muc {folder})")
        return None

    fidx = folder / "index.faiss"
    fpaths = folder / paths_name
    fhashes = folder / hashes_name if hashes_name else None

    ntotal = -1
    if fidx.exists():
        try:
            idx = faiss.read_index(str(fidx))
            ntotal = int(idx.ntotal)
            del idx
        except Exception as e:
            print(f"  [LOI] Khong doc duoc {fidx}: {e}")
    else:
        print(f"  (Khong co {fidx.name})")

    n_paths = count_lines(fpaths)
    n_hashes = count_lines(fhashes) if fhashes else None
    orphans = list_orphan_chunks(folder)

    print(f"  index.faiss ntotal     : {ntotal if ntotal >= 0 else '(khong co)'}")
    print(f"  {paths_name:<22}: {n_paths if n_paths >= 0 else '(khong co)'}")
    if hashes_name:
        print(f"  {hashes_name:<22}: {n_hashes if n_hashes >= 0 else '(khong co)'}")
    print(f"  index_chunk_*.faiss    : {len(orphans)} file(s)")
    if orphans:
        for c in orphans[:5]:
            print(f"      - {c.name}")
        if len(orphans) > 5:
            print(f"      ... va {len(orphans) - 5} file khac")

    # Phan tich
    issues = []
    if ntotal >= 0 and n_paths >= 0 and ntotal != n_paths:
        delta = n_paths - ntotal
        if delta > 0:
            issues.append(f"LECH: {delta} duong dan trong {paths_name} KHONG co vector trong index.faiss "
                          f"(anh moi index khong tim duoc se la {delta} anh nay).")
        else:
            issues.append(f"LECH NGUOC: index.faiss co nhieu vector hon paths.jsonl ({-delta}) — bat thuong.")
    if hashes_name and n_paths >= 0 and n_hashes >= 0 and n_paths != n_hashes:
        issues.append(f"LECH HASH: {paths_name} co {n_paths} dong, {hashes_name} co {n_hashes} dong.")
    if orphans:
        issues.append(f"CHUNK MO COI: {len(orphans)} chunk(s) chua duoc merge vao index.faiss "
                      f"(co the cuu them mot phan vector).")

    if not issues:
        print(f"  -> Trang thai: OK, khong phat hien lech.")
    else:
        print(f"  -> Phat hien {len(issues)} van de:")
        for i, msg in enumerate(issues, 1):
            print(f"     [{i}] {msg}")

    return {
        "ntotal": ntotal,
        "n_paths": n_paths,
        "n_hashes": n_hashes,
        "orphans": len(orphans),
        "issues": issues,
    }


def _auto_detect_index() -> Path:
    """Tu dong tim thu muc index dua tren imagefinder_config.ini canh script."""
    # tools/check_alignment.py -> install_dir = parent of tools/
    install_dir = Path(__file__).resolve().parent.parent
    ini = install_dir / "imagefinder_config.ini"
    if ini.exists():
        try:
            import configparser
            cp = configparser.ConfigParser()
            cp.read(ini, encoding='utf-8')
            v = cp.get('SCAN', 'index_directory', fallback='').strip()
            if v:
                return Path(v).expanduser().resolve()
        except Exception:
            pass
    return (install_dir / "index").resolve()


def main():
    ap = argparse.ArgumentParser(description="Kiem tra tinh nhat quan cua index Image Finder.")
    ap.add_argument("--index", required=False, default=None,
                    help="Duong dan thu muc index (chua global/ va objects/). "
                         "Neu khong cung cap, tu dong tim qua imagefinder_config.ini.")
    args = ap.parse_args()

    if args.index:
        base = Path(args.index).expanduser().resolve()
    else:
        base = _auto_detect_index()
        print(f"[AUTO] Dung index tu config: {base}")
    print(f"Kiem tra index tai: {base}")
    if not base.exists():
        print("[LOI] Thu muc index khong ton tai.")
        return 2

    g_info = report_section("GLOBAL INDEX", base / "global", "paths.jsonl", "hashes.jsonl")
    o_info = report_section("OBJECT INDEX", base / "objects", "objects.jsonl")

    # Marker repair
    marker = base / "global" / "repair.json"
    if marker.exists():
        try:
            data = json.loads(marker.read_text(encoding='utf-8'))
            print(f"\n[INFO] Da chay repair truoc do: {data.get('ts', '?')} "
                  f"(trim {data.get('trimmed_paths_count', 0)} paths)")
        except Exception:
            pass

    print("\n=== TONG KET ===")
    total_issues = 0
    for info in (g_info, o_info):
        if info:
            total_issues += len(info["issues"])
    if total_issues == 0:
        print("OK: Index nhat quan, khong can sua.")
        return 0
    else:
        print(f"Co {total_issues} van de. Chay 'tools/repair_alignment.py' de sua "
              f"(hoac double-click Fix-ImageFinder.bat).")
        return 1


if __name__ == "__main__":
    sys.exit(main())
