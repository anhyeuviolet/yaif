"""Sua chua tinh nhat quan giua index.faiss va paths.jsonl/hashes.jsonl.

Quy trinh (KHONG PHA HUY):
  1. Backup paths.jsonl, hashes.jsonl, objects.jsonl voi timestamp.
  2. Recover orphan chunks: merge cac index_chunk_*.faiss con sot vao index.faiss.
  3. Truncate paths.jsonl + hashes.jsonl (hoac objects.jsonl) ve dung ntotal dong dau.
  4. Ghi marker repair.json -> chay lan 2 se la no-op (idempotent).

Tat ca file goc deu duoc backup truoc khi cham vao. Rollback bang cach
rename file .bak.<timestamp> ve ten cu.

Usage:
    python tools/repair_alignment.py --index <duong-dan-thu-muc-index>
    python tools/repair_alignment.py --index <...> --force   # bo qua marker idempotent
"""
import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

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


def ts_tag() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


def backup(p: Path, tag: str) -> Path:
    """Copy p -> p.bak.<tag>, return backup path. Raise on failure."""
    if not p.exists():
        return None
    bak = p.with_suffix(p.suffix + f".bak.{tag}")
    shutil.copy2(p, bak)
    return bak


def count_lines(p: Path) -> int:
    if not p.exists():
        return 0
    n = 0
    with open(p, 'r', encoding='utf-8') as f:
        for line in f:
            if line.strip():
                n += 1
    return n


def truncate_jsonl(p: Path, keep_lines: int) -> int:
    """Giu lai keep_lines dong dau (khong tinh dong rong). Tra ve so dong da cat bo.

    Ghi qua file tam roi rename de an toan."""
    if not p.exists():
        return 0
    tmp = p.with_suffix(p.suffix + ".tmp")
    written = 0
    cut = 0
    with open(p, 'r', encoding='utf-8') as src, open(tmp, 'w', encoding='utf-8') as dst:
        for line in src:
            if not line.strip():
                continue
            if written < keep_lines:
                dst.write(line if line.endswith('\n') else line + '\n')
                written += 1
            else:
                cut += 1
    # Atomic-ish replace
    os.replace(tmp, p)
    return cut


def merge_orphan_chunks(folder: Path, log) -> int:
    """Merge cac index_chunk_*.faiss vao index.faiss (giu vector cu).

    Tra ve so vector duoc them. Cac chunk file da merge thanh cong se bi xoa."""
    chunks = sorted(folder.glob("index_chunk_*.faiss"),
                    key=lambda x: int(x.stem.split('_')[-1]) if x.stem.split('_')[-1].isdigit() else 0)
    if not chunks:
        return 0

    fidx = folder / "index.faiss"
    if fidx.exists():
        try:
            base_index = faiss.read_index(str(fidx))
        except Exception as e:
            log(f"  [CANH BAO] Khong doc duoc index.faiss hien tai: {e}. Bo qua merge orphan.")
            return 0
    else:
        # Khong co index.faiss -> tao tu chunk dau
        try:
            base_index = faiss.read_index(str(chunks[0]))
            chunks = chunks[1:]
            log(f"  Khoi tao index.faiss tu {chunks[0].name if chunks else '(chunk dau)'}.")
        except Exception as e:
            log(f"  [LOI] Khong doc duoc chunk dau: {e}.")
            return 0

    added = 0
    merged_files = []
    for ch in chunks:
        try:
            ci = faiss.read_index(str(ch))
            if ci.ntotal > 0:
                if ci.d != base_index.d:
                    log(f"  [BO QUA] {ch.name} co dim={ci.d} khac base dim={base_index.d}.")
                    continue
                vecs = ci.reconstruct_n(0, ci.ntotal)
                base_index.add(vecs)
                added += int(ci.ntotal)
            merged_files.append(ch)
        except Exception as e:
            log(f"  [BO QUA] {ch.name}: {e}")

    if added > 0 or merged_files:
        # Backup index.faiss truoc khi ghi de
        if fidx.exists():
            bak = fidx.with_suffix(fidx.suffix + f".bak.{ts_tag()}")
            shutil.copy2(fidx, bak)
            log(f"  Backup index.faiss -> {bak.name}")
        # Ghi qua tmp
        tmp = fidx.with_suffix(fidx.suffix + ".tmp")
        faiss.write_index(base_index, str(tmp))
        os.replace(tmp, fidx)
        # Don dep chunk da merge
        for ch in merged_files:
            try:
                ch.unlink()
            except Exception:
                pass
    return added


def repair_section(folder: Path, paths_name: str, hashes_name: str, label: str, tag: str, log) -> dict:
    """Sua mot phan (global hoac objects). Tra ve dict ket qua."""
    result = {
        "label": label,
        "skipped": False,
        "ntotal_before": 0,
        "ntotal_after": 0,
        "n_paths_before": 0,
        "n_paths_after": 0,
        "n_hashes_before": 0,
        "n_hashes_after": 0,
        "orphans_recovered": 0,
        "trimmed_paths": 0,
        "trimmed_hashes": 0,
        "backups": [],
    }

    if not folder.exists():
        log(f"\n[{label}] Bo qua: thu muc {folder} khong ton tai.")
        result["skipped"] = True
        return result

    fidx = folder / "index.faiss"
    fpaths = folder / paths_name
    fhashes = folder / hashes_name if hashes_name else None

    if not fidx.exists() or not fpaths.exists():
        log(f"\n[{label}] Bo qua: thieu index.faiss hoac {paths_name}.")
        result["skipped"] = True
        return result

    log(f"\n[{label}] Bat dau...")

    # ntotal truoc
    try:
        idx0 = faiss.read_index(str(fidx))
        result["ntotal_before"] = int(idx0.ntotal)
        del idx0
    except Exception as e:
        log(f"  [LOI] Khong doc duoc index.faiss: {e}.")
        result["skipped"] = True
        return result

    result["n_paths_before"] = count_lines(fpaths)
    if fhashes:
        result["n_hashes_before"] = count_lines(fhashes)

    # 1. Backup
    log(f"  Backup file goc (suffix .bak.{tag})...")
    try:
        bp = backup(fpaths, tag)
        if bp:
            result["backups"].append(bp.name)
            log(f"    + {bp.name}")
        if fhashes and fhashes.exists():
            bh = backup(fhashes, tag)
            if bh:
                result["backups"].append(bh.name)
                log(f"    + {bh.name}")
    except Exception as e:
        log(f"  [LOI] Backup that bai: {e}. DUNG.")
        raise

    # 2. Recover orphan chunks
    recovered = merge_orphan_chunks(folder, log)
    result["orphans_recovered"] = recovered
    if recovered > 0:
        log(f"  Da merge {recovered} vector tu chunk mo coi vao index.faiss.")
    else:
        log(f"  Khong co chunk mo coi.")

    # ntotal sau khi merge
    try:
        idx1 = faiss.read_index(str(fidx))
        ntotal_after = int(idx1.ntotal)
        del idx1
    except Exception as e:
        log(f"  [LOI] Khong doc lai duoc index.faiss sau merge: {e}.")
        ntotal_after = result["ntotal_before"]
    result["ntotal_after"] = ntotal_after

    # 3. Truncate paths/hashes ve ntotal_after
    n_paths_now = count_lines(fpaths)
    if n_paths_now > ntotal_after:
        cut = truncate_jsonl(fpaths, ntotal_after)
        result["trimmed_paths"] = cut
        log(f"  Cat bot {cut} dong khong co vector trong {paths_name}.")
    elif n_paths_now < ntotal_after:
        log(f"  [CANH BAO] {paths_name} co {n_paths_now} dong nhung index co {ntotal_after} vector "
            f"(it dong hon vector). Khong cat. Tinh huong bat thuong, khuyen nghi tao lai index.")

    if fhashes and fhashes.exists():
        n_h_now = count_lines(fhashes)
        if n_h_now > ntotal_after:
            cut = truncate_jsonl(fhashes, ntotal_after)
            result["trimmed_hashes"] = cut
            log(f"  Cat bot {cut} dong trong {hashes_name}.")
        elif n_h_now < ntotal_after:
            log(f"  [CANH BAO] {hashes_name} co {n_h_now} dong, it hon ntotal {ntotal_after}.")

    result["n_paths_after"] = count_lines(fpaths)
    if fhashes:
        result["n_hashes_after"] = count_lines(fhashes)

    log(f"  Hoan tat [{label}]: ntotal {result['ntotal_before']} -> {result['ntotal_after']}, "
        f"paths {result['n_paths_before']} -> {result['n_paths_after']}.")
    return result


def _auto_detect_index() -> Path:
    """Tu dong tim thu muc index dua tren imagefinder_config.ini canh script."""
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
    ap = argparse.ArgumentParser(description="Sua chua tinh nhat quan cua index Image Finder.")
    ap.add_argument("--index", required=False, default=None,
                    help="Duong dan thu muc index. Neu khong cung cap, tu dong tim qua "
                         "imagefinder_config.ini.")
    ap.add_argument("--force", action="store_true", help="Bo qua marker idempotent, chay lai du da chay")
    args = ap.parse_args()

    if args.index:
        base = Path(args.index).expanduser().resolve()
    else:
        base = _auto_detect_index()
        print(f"[AUTO] Dung index tu config: {base}")
    if not base.exists():
        print(f"[LOI] Thu muc index khong ton tai: {base}")
        return 2

    print(f"Sua index tai: {base}")

    # Idempotent marker (per-section)
    g_marker = base / "global" / "repair.json"
    o_marker = base / "objects" / "repair.json"

    if not args.force:
        if g_marker.exists() and o_marker.exists():
            print("[INFO] Da chay repair truoc do (ca global + objects). Khong lam gi them.")
            print("       Dung --force neu muon chay lai.")
            return 0

    tag = ts_tag()
    log_lines = []

    def log(msg):
        print(msg)
        log_lines.append(msg)

    summary = {"ts": tag, "sections": []}
    try:
        if not args.force and g_marker.exists():
            log("\n[GLOBAL] Bo qua: da co marker repair.json (dung --force de chay lai).")
        else:
            r = repair_section(base / "global", "paths.jsonl", "hashes.jsonl", "GLOBAL", tag, log)
            summary["sections"].append(r)
            if not r["skipped"]:
                marker_data = {
                    "ts": tag,
                    "before_ntotal": r["ntotal_before"],
                    "after_ntotal": r["ntotal_after"],
                    "trimmed_paths_count": r["trimmed_paths"],
                    "orphans_recovered": r["orphans_recovered"],
                    "backups": r["backups"],
                }
                (base / "global" / "repair.json").write_text(
                    json.dumps(marker_data, ensure_ascii=False, indent=2), encoding='utf-8'
                )

        if not args.force and o_marker.exists():
            log("\n[OBJECTS] Bo qua: da co marker repair.json (dung --force de chay lai).")
        else:
            r = repair_section(base / "objects", "objects.jsonl", None, "OBJECTS", tag, log)
            summary["sections"].append(r)
            if not r["skipped"]:
                marker_data = {
                    "ts": tag,
                    "before_ntotal": r["ntotal_before"],
                    "after_ntotal": r["ntotal_after"],
                    "trimmed_paths_count": r["trimmed_paths"],
                    "orphans_recovered": r["orphans_recovered"],
                    "backups": r["backups"],
                }
                (base / "objects" / "repair.json").write_text(
                    json.dumps(marker_data, ensure_ascii=False, indent=2), encoding='utf-8'
                )

    except Exception as e:
        log(f"\n[LOI NGHIEM TRONG] {e}")
        log("Da dung. File backup .bak.<timestamp> van con, co the rollback bang tay.")
        return 3

    # Tong ket
    print("\n=== TONG KET ===")
    for r in summary["sections"]:
        if r["skipped"]:
            print(f"  [{r['label']}] (bo qua)")
        else:
            print(f"  [{r['label']}]")
            print(f"     Recover orphan : {r['orphans_recovered']} vector")
            print(f"     Cat paths      : {r['trimmed_paths']} dong (cac path nay se duoc index lai khi chay indexer)")
            print(f"     Cat hashes     : {r['trimmed_hashes']} dong")
            print(f"     ntotal         : {r['ntotal_before']} -> {r['ntotal_after']}")
            if r["backups"]:
                print(f"     Backup         : {', '.join(r['backups'])}")

    print("\nHoan tat. Mo Image Finder nhu thuong le; cac anh moi index sau day se tim duoc.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
