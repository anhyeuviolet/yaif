import argparse, json, sys, os, signal, threading, time
from pathlib import Path
from typing import List

# ==========================================
# FIX ENCODING FOR WINDOWS CONSOLE - CRITICAL
# Phải đặt ở đầu file trước khi import các module khác
# ==========================================
if os.name == 'nt':  # Windows only
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except AttributeError:
        import codecs
        sys.stdout = codecs.getwriter('utf-8')(sys.stdout.buffer, 'strict')
        sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer, 'strict')

    os.environ['PYTHONIOENCODING'] = 'utf-8'
    os.environ['PYTHONUTF8'] = '1'

# Now safe to import other modules
from PIL import Image as _Image, UnidentifiedImageError, ImageFile
_Image.MAX_IMAGE_PIXELS=None; ImageFile.LOAD_TRUNCATED_IMAGES=True
import numpy as np, imagehash
import torch, open_clip

try:
    import faiss
except Exception:
    raise SystemExit("FAISS chưa được cài. Hãy: pip install faiss-cpu")
try:
    from ultralytics import YOLO
except Exception:
    YOLO=None

ALLOWED_EXTS = {".jpg",".jpeg",".png",".bmp",".webp",".tif",".tiff"}
from PIL import Image as _Image
MAX_SIDE_FOR_EMB = 1024

# Global stop flag
_stop_requested = threading.Event()


# =========================================================
# canonical_drive: inline copy de tuong thich voi ban cu cua designer.
# Khong import path_utils vi designer co the chua co file do.
# Logic phai khop voi app.py cua designer; KHONG sua noi dung.
# =========================================================
import re as _re

def canonical_drive(path_str: str) -> str:
    s = str(path_str or '').strip()
    if not s:
        return ''
    lower = s.lower()
    # UNC (Windows)
    if s.startswith('\\\\'):
        parts = s.split('\\')
        if len(parts) >= 4 and parts[2] and parts[3]:
            return f"\\\\{parts[2]}\\{parts[3]}"
        if len(parts) >= 3 and parts[2]:
            return f"\\\\{parts[2]}"
        return s
    # smb://server/share/...
    if lower.startswith('smb://'):
        rest = s[6:]
        segs = [p for p in _re.split(r'[\\/]+', rest) if p]
        if len(segs) >= 2:
            return f"\\\\{segs[0]}\\{segs[1]}"
        if segs:
            return f"\\\\{segs[0]}"
    # nfs/ftp/sftp
    for scheme in ('nfs://', 'ftp://', 'sftp://'):
        if lower.startswith(scheme):
            rest = s[len(scheme):]
            segs = [p for p in _re.split(r'[\\/]+', rest) if p]
            if len(segs) >= 2:
                return f"\\\\{segs[0]}\\{segs[1]}"
            if segs:
                return f"\\\\{segs[0]}"
    # Unix mounts
    if lower.startswith('/mnt/') or lower.startswith('/media/'):
        parts = s.split('/')
        if len(parts) >= 3 and parts[2]:
            return f"/{parts[1]}/{parts[2]}"
    # Windows drive letter
    m = _re.match(r'^[A-Za-z]:', s)
    if m:
        return m.group(0).upper()
    # IP/share detection
    ip = _re.search(r'(?:\d{1,3}\.){3}\d{1,3}', s)
    if ip:
        after = s[ip.end():]
        segs = [p for p in _re.split(r'[\\/]+', after) if p]
        if segs:
            return f"\\\\{ip.group(0)}\\{segs[0]}"
        return f"\\\\{ip.group(0)}"
    # Fallback anchor
    try:
        anchor = str(Path(s).anchor).rstrip('\\/')
        if anchor:
            return anchor
    except Exception:
        pass
    return s


def request_stop():
    _stop_requested.set()
    print("STOP_REQUESTED", flush=True)


def is_stop_requested():
    return _stop_requested.is_set()


def open_image_safely(p):
    im=_Image.open(p).convert("RGB")
    if max(im.size)>MAX_SIDE_FOR_EMB:
        im.thumbnail((MAX_SIDE_FOR_EMB,MAX_SIDE_FOR_EMB),_Image.Resampling.LANCZOS)
    return im


def load_clip(dev="auto"):
    dev = ("cuda" if (dev=="auto" and torch.cuda.is_available()) else (dev or "cpu"))
    m,_,prep=open_clip.create_model_and_transforms("ViT-B-32",pretrained="laion2b_s34b_b79k",device=dev); m.eval(); return m,prep


def embed_batch(m,t,dev):
    with torch.no_grad():
        f=m.encode_image(t.to(dev)).float(); f=torch.nn.functional.normalize(f,dim=-1)
    return f.cpu().numpy().astype("float32")


def list_images(roots: List[Path]):
    files=[]
    for r in roots:
        if is_stop_requested():
            break
        try:
            for d,_,fs in os.walk(r):
                if is_stop_requested():
                    break
                for fn in fs:
                    if is_stop_requested():
                        break
                    if Path(fn).suffix.lower() in ALLOWED_EXTS:
                        files.append(str(Path(d)/fn))
        except (OSError, PermissionError) as e:
            print(f"Warning: Cannot access {r}: {e}", flush=True)
            continue
    return files


# =========================================================
# FIX: Self-check tinh nhat quan truoc khi index.
# Neu index.faiss ntotal != so dong paths.jsonl ->
# tu choi index tiep va huong dan chay repair tool.
# Bao ve khoi viec tich luy them lech.
# =========================================================
def _count_jsonl_lines(p: Path) -> int:
    if not p.exists():
        return 0
    n = 0
    with open(p, 'r', encoding='utf-8') as f:
        for line in f:
            if line.strip():
                n += 1
    return n


def assert_alignment(out_dir: Path, paths_name: str = "paths.jsonl") -> None:
    """Raise SystemExit neu index.faiss va paths.jsonl khong nhat quan."""
    fidx = out_dir / "index.faiss"
    fpaths = out_dir / paths_name
    if not fidx.exists() or not fpaths.exists():
        return  # Index moi, chua co gi de check

    try:
        idx = faiss.read_index(str(fidx))
        ntotal = int(idx.ntotal)
        del idx
    except Exception as e:
        print(f"Warning: khong doc duoc {fidx} de self-check: {e}", flush=True)
        return

    n_paths = _count_jsonl_lines(fpaths)
    if ntotal == n_paths:
        return

    # FIX: tinh ca vector trong cac chunk chua commit. Neu indexer bi kill
    # cung (STOP_ALL_PYTHON, crash, tat may) sau khi save chunk + ghi paths
    # nhung truoc buoc merge, thi paths.jsonl se nhieu hon index.faiss dung
    # bang tong so vector trong index_chunk_*.faiss. Day la trang thai HOI
    # PHUC DUOC: _commit_chunks_with_existing se merge cac chunk nay ngay
    # sau khi ham nay tra ve, lam index nhat quan tro lai. KHONG duoc abort
    # o day, neu khong indexer se ket cung va anh moi khong bao gio search ra.
    pending = 0
    for chunk_file in out_dir.glob("index_chunk_*.faiss"):
        try:
            cidx = faiss.read_index(str(chunk_file))
            pending += int(cidx.ntotal)
            del cidx
        except Exception as e:
            print(f"Warning: khong doc duoc chunk {chunk_file} de self-check: {e}", flush=True)

    if ntotal + pending == n_paths:
        print(
            f"Info: {out_dir} co {pending} vector trong chunk chua commit "
            f"(index.faiss={ntotal}, {paths_name}={n_paths}). Se tu dong merge.",
            flush=True,
        )
        return

    raise SystemExit(
        f"\n[LOI NHAT QUAN] {out_dir}: index.faiss co {ntotal} vector "
        f"(+{pending} trong chunk chua commit) nhung {paths_name} co "
        f"{n_paths} dong.\n"
        f"Vui long chay 'Fix-ImageFinder.bat' (hoac "
        f"'python tools/repair_alignment.py --index <duong-dan-index>') "
        f"de sua truoc khi index tiep.\n"
    )


# =========================================================
# FIX: chunk_id luc khoi dong = max chunk_id ton tai + 1.
# Tranh ghi de chunk mo coi tu lan chay truoc.
# =========================================================
def _next_chunk_id(out_dir: Path) -> int:
    existing = list(out_dir.glob("index_chunk_*.faiss"))
    if not existing:
        return 0
    max_id = -1
    for c in existing:
        try:
            n = int(c.stem.split('_')[-1])
            if n > max_id:
                max_id = n
        except (ValueError, IndexError):
            continue
    return max_id + 1


def save_index_chunk(index, out_dir, chunk_id):
    chunk_file = out_dir / f"index_chunk_{chunk_id}.faiss"
    temp_file = out_dir / f"index_chunk_{chunk_id}.faiss.tmp"

    try:
        faiss.write_index(index, str(temp_file))
        if temp_file.exists():
            if chunk_file.exists():
                chunk_file.unlink()
            temp_file.rename(chunk_file)
        return True
    except Exception as e:
        print(f"Error saving chunk {chunk_id}: {e}", flush=True)
        if temp_file.exists():
            try:
                temp_file.unlink()
            except Exception:
                pass
        return False


def merge_index_chunks(out_dir, final_name="index.faiss"):
    """Merge tat ca chunk_*.faiss vao mot index moi (khong gop voi index cu).
    Tra ve final_index, hoac None neu khong co chunk."""
    chunks = list(out_dir.glob("index_chunk_*.faiss"))
    if not chunks:
        return None

    chunks.sort(key=lambda x: int(x.stem.split('_')[-1]))

    merged_index = faiss.read_index(str(chunks[0]))

    for chunk_file in chunks[1:]:
        try:
            chunk_index = faiss.read_index(str(chunk_file))
            new_index = faiss.IndexFlatIP(merged_index.d)

            if merged_index.ntotal > 0:
                vectors = merged_index.reconstruct_n(0, merged_index.ntotal)
                new_index.add(vectors)

            if chunk_index.ntotal > 0:
                vectors = chunk_index.reconstruct_n(0, chunk_index.ntotal)
                new_index.add(vectors)

            merged_index = new_index
        except Exception as e:
            print(f"Error merging chunk {chunk_file}: {e}", flush=True)
            continue

    final_path = out_dir / final_name
    temp_path = out_dir / f"{final_name}.tmp"

    try:
        faiss.write_index(merged_index, str(temp_path))
        if temp_path.exists():
            if final_path.exists():
                final_path.unlink()
            temp_path.rename(final_path)

        for chunk_file in chunks:
            try:
                chunk_file.unlink()
            except Exception:
                pass

        return merged_index
    except Exception as e:
        print(f"Error saving final index: {e}", flush=True)
        if temp_path.exists():
            try:
                temp_path.unlink()
            except Exception:
                pass
        return None


def _commit_chunks_with_existing(out_dir: Path, existing_index, final_name: str = "index.faiss"):
    """Merge chunks moi voi existing_index, ghi ket qua atomically.
    Tra ve final_index sau khi commit (hoac None neu khong co chunk)."""
    final_index = merge_index_chunks(out_dir, final_name)
    if final_index is None:
        return None

    if existing_index is not None and existing_index.ntotal > 0:
        try:
            new_index = faiss.IndexFlatIP(final_index.d)
            ev = existing_index.reconstruct_n(0, existing_index.ntotal)
            new_index.add(ev)
            if final_index.ntotal > 0:
                nv = final_index.reconstruct_n(0, final_index.ntotal)
                new_index.add(nv)
            final_index = new_index

            fidx = out_dir / final_name
            fidx_temp = out_dir / f"{final_name}.tmp"
            faiss.write_index(final_index, str(fidx_temp))
            if fidx_temp.exists():
                if fidx.exists():
                    fidx.unlink()
                fidx_temp.rename(fidx)
        except Exception as e:
            print(f"Error merging with existing index: {e}", flush=True)
    return final_index


def global_index(imgs,out,m,prep,dev,bs):
    out.mkdir(parents=True,exist_ok=True)

    # FIX: self-check truoc khi lam bat ky thay doi nao
    assert_alignment(out, "paths.jsonl")

    fidx=out/"index.faiss"; fpaths=out/"paths.jsonl"; fhash=out/"hashes.jsonl"

    exist=set()
    existing_count = 0

    if fpaths.exists():
        try:
            for l in open(fpaths,"r",encoding="utf-8"):
                if l.strip():
                    data = json.loads(l)
                    if isinstance(data, str):
                        path = data
                    else:
                        path = data["path"]
                    exist.add(path)
                    existing_count += 1
        except Exception as e:
            print(f"Warning: Error reading existing paths: {e}", flush=True)

    existing_index = None
    if fidx.exists():
        try:
            existing_index = faiss.read_index(str(fidx))
            print(f"Loaded existing index with {existing_index.ntotal} vectors", flush=True)
        except Exception as e:
            print(f"Warning: Could not load existing index: {e}", flush=True)

    try:
        pf=open(fpaths,"a",encoding="utf-8")
        hf=open(fhash,"a",encoding="utf-8")
    except Exception as e:
        print(f"Error opening output files: {e}", flush=True)
        return 0

    batch=[]; bpaths=[]; added=0; done=0; total=len(imgs)
    # FIX: chunk_id resume tu disk, khong reset ve 0
    chunk_id = _next_chunk_id(out)
    chunk_vectors = []

    print(f"EXISTING GLOBAL {existing_count}", flush=True)
    print(f"TOTAL IMAGES {total}", flush=True)
    if chunk_id > 0:
        print(f"RESUME chunk_id starting at {chunk_id}", flush=True)

    try:
        for i, p in enumerate(imgs):
            if is_stop_requested():
                print("STOPPED BY USER", flush=True)
                break

            if p in exist:
                done+=1
                if done % 20 == 0:
                    print(f"PROGRESS GLOBAL {done} {total}", flush=True)
                continue

            try:
                img=open_image_safely(p)
            except (UnidentifiedImageError,OSError) as e:
                print(f"Warning: Cannot open {p}: {e}", flush=True)
                done+=1
                if done % 20 == 0:
                    print(f"PROGRESS GLOBAL {done} {total}", flush=True)
                continue
            except Exception as e:
                print(f"Unexpected error with {p}: {e}", flush=True)
                done+=1
                if done % 20 == 0:
                    print(f"PROGRESS GLOBAL {done} {total}", flush=True)
                continue

            batch.append(prep(img)); bpaths.append(p)

            if len(batch)>=bs:
                if is_stop_requested():
                    break

                try:
                    feats=embed_batch(m,torch.stack(batch,0),dev)

                    chunk_index = faiss.IndexFlatIP(feats.shape[1])
                    chunk_index.add(feats)

                    if save_index_chunk(chunk_index, out, chunk_id):
                        chunk_vectors.append(feats.shape[0])
                        chunk_id += 1

                        for sp in bpaths:
                            try:
                                ph=str(imagehash.phash(open_image_safely(sp)))
                            except Exception:
                                ph=""
                            drive = canonical_drive(sp)
                            pf.write(json.dumps({"path":sp, "drive":drive},ensure_ascii=False)+"\n")
                            hf.write(json.dumps({"phash":ph},ensure_ascii=False)+"\n")
                            pf.flush()
                            hf.flush()

                        added+=len(bpaths)
                        print(f"CHUNK_SAVED {chunk_id-1} {len(bpaths)}", flush=True)
                    else:
                        print(f"Failed to save chunk {chunk_id}", flush=True)

                except Exception as e:
                    print(f"Error processing batch: {e}", flush=True)
                finally:
                    batch=[]; bpaths=[]
                    if 'feats' in locals():
                        del feats
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()

            done+=1
            if done % 20 == 0 or done == total:
                print(f"PROGRESS GLOBAL {done} {total}", flush=True)

        # Process remaining batch (chi khi chua stop, vi neu stop thi feats chua tinh xong cung khong sao)
        if batch and not is_stop_requested():
            try:
                feats=embed_batch(m,torch.stack(batch,0),dev)

                chunk_index = faiss.IndexFlatIP(feats.shape[1])
                chunk_index.add(feats)

                if save_index_chunk(chunk_index, out, chunk_id):
                    chunk_vectors.append(feats.shape[0])
                    chunk_id += 1

                    for sp in bpaths:
                        try:
                            ph=str(imagehash.phash(open_image_safely(sp)))
                        except Exception:
                            ph=""
                        drive = canonical_drive(sp)
                        pf.write(json.dumps({"path":sp, "drive":drive},ensure_ascii=False)+"\n")
                        hf.write(json.dumps({"phash":ph},ensure_ascii=False)+"\n")
                        pf.flush()
                        hf.flush()

                    added+=len(bpaths)
                    print(f"FINAL_CHUNK_SAVED {chunk_id-1} {len(bpaths)}", flush=True)
            except Exception as e:
                print(f"Error processing final batch: {e}", flush=True)
            finally:
                if 'feats' in locals():
                    del feats
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()

    finally:
        try:
            pf.close()
            hf.close()
        except Exception:
            pass

    # =====================================================
    # FIX: LUON merge chunks va commit, KHONG bail out som
    # khi co stop request. Day la sua loi cot loi cho bug
    # "anh moi index khong tim duoc" sau khi nhan DUNG.
    # =====================================================
    stopped = is_stop_requested()
    if stopped:
        print("MERGING_CHUNKS_AFTER_STOP", flush=True)
    else:
        print("MERGING_CHUNKS", flush=True)

    final_index = _commit_chunks_with_existing(out, existing_index, "index.faiss")

    if final_index is not None:
        try:
            meta_data = {"count": int(final_index.ntotal), "mode": "global"}
            (out/"meta.json").write_text(
                json.dumps(meta_data, ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
        except Exception as e:
            print(f"Error saving metadata: {e}", flush=True)

        if stopped:
            print(f"GLOBAL_INDEXING_STOPPED (committed {added} new)", flush=True)
        else:
            print(f"DONE GLOBAL {added}", flush=True)
    else:
        # Khong co chunk moi nao -> giu nguyen index cu
        if stopped:
            print("GLOBAL_INDEXING_STOPPED (no new chunks to commit)", flush=True)
        else:
            print(f"DONE GLOBAL {added} (no new chunks)", flush=True)

    return added


def obj_index(imgs,out,m,prep,dev,bs,conf,iou,imgsz):
    if YOLO is None:
        raise SystemExit("Thiếu ultralytics. pip install ultralytics")

    out.mkdir(parents=True,exist_ok=True)

    # FIX: self-check truoc khi index
    assert_alignment(out, "objects.jsonl")

    fidx=out/"index.faiss"; fobj=out/"objects.jsonl"

    exist=set()
    existing_count = 0

    if fobj.exists():
        try:
            for l in open(fobj,"r",encoding="utf-8"):
                if l.strip():
                    r=json.loads(l)
                    key = f"{r['path']}#{r['box'][0]},{r['box'][1]},{r['box'][2]},{r['box'][3]}"
                    exist.add(key)
                    existing_count += 1
        except Exception as e:
            print(f"Warning: Error reading existing objects: {e}", flush=True)

    existing_index = None
    if fidx.exists():
        try:
            existing_index = faiss.read_index(str(fidx))
            print(f"Loaded existing object index with {existing_index.ntotal} vectors", flush=True)
        except Exception as e:
            print(f"Warning: Could not load existing object index: {e}", flush=True)

    weights="yolov8s.pt"
    try:
        base_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
        for candidate in (base_dir / "models" / "yolov8s.pt", base_dir / "yolov8s.pt"):
            if candidate.exists():
                weights = str(candidate)
                break
    except Exception:
        pass

    try:
        det=YOLO(weights)
    except Exception as e:
        print(f"Error loading YOLO model: {e}", flush=True)
        return 0

    try:
        of=open(fobj,"a",encoding="utf-8")
    except Exception as e:
        print(f"Error opening objects file: {e}", flush=True)
        return 0

    batch=[]; metas=[]; added=0; done=0; total=len(imgs)
    # FIX: chunk_id resume
    chunk_id = _next_chunk_id(out)

    print(f"EXISTING OBJECTS {existing_count}", flush=True)
    print(f"TOTAL IMAGES {total}", flush=True)
    if chunk_id > 0:
        print(f"RESUME chunk_id starting at {chunk_id}", flush=True)

    embed_dev = dev if dev in ("cuda", "cpu") else ("cuda" if torch.cuda.is_available() else "cpu")

    try:
        for p in imgs:
            if is_stop_requested():
                print("STOPPED BY USER", flush=True)
                break

            try:
                pred_dev = embed_dev
                res=det.predict(source=p,device=pred_dev,conf=conf,iou=iou,imgsz=imgsz,verbose=False)

                if res and res[0].boxes is not None and len(res[0].boxes)>0:
                    r0=res[0]; xyxy=r0.boxes.xyxy.cpu().numpy().astype(int); cl=r0.boxes.cls.cpu().numpy().astype(int).tolist()
                    names=det.names; base=_Image.open(p).convert("RGB")
                    base_w, base_h = base.size

                    for (x1,y1,x2,y2),c in zip(xyxy,cl):
                        if is_stop_requested():
                            break

                        x1, y1, x2, y2 = max(0, int(x1)), max(0, int(y1)), min(base_w, int(x2)), min(base_h, int(y2))
                        if x2<=x1 or y2<=y1:
                            continue

                        key=f"{p}#{x1},{y1},{x2},{y2}"
                        if key in exist:
                            continue

                        try:
                            crop=base.crop((x1,y1,x2,y2))
                            if max(crop.size)>MAX_SIDE_FOR_EMB:
                                crop.thumbnail((MAX_SIDE_FOR_EMB,MAX_SIDE_FOR_EMB),_Image.Resampling.LANCZOS)

                            batch.append(prep(crop))
                            drive = canonical_drive(p)
                            metas.append({"path":p,"box":[x1,y1,x2,y2],"label":names.get(c,str(c)),"drive":drive})

                            if len(batch)>=bs:
                                if is_stop_requested():
                                    break

                                try:
                                    feats=embed_batch(m,torch.stack(batch,0),embed_dev)

                                    chunk_index = faiss.IndexFlatIP(feats.shape[1])
                                    chunk_index.add(feats)

                                    if save_index_chunk(chunk_index, out, chunk_id):
                                        chunk_id += 1

                                        for rec in metas:
                                            of.write(json.dumps(rec,ensure_ascii=False)+"\n")
                                            of.flush()
                                            exist.add(f"{rec['path']}#{rec['box'][0]},{rec['box'][1]},{rec['box'][2]},{rec['box'][3]}")

                                        added+=len(metas)
                                        print(f"OBJECT_CHUNK_SAVED {chunk_id-1} {len(metas)}", flush=True)
                                    else:
                                        print(f"Failed to save object chunk {chunk_id}", flush=True)

                                except Exception as e:
                                    print(f"Error processing object batch: {e}", flush=True)
                                finally:
                                    batch=[]; metas=[]
                                    if 'feats' in locals():
                                        del feats
                                    if torch.cuda.is_available():
                                        torch.cuda.empty_cache()
                        except Exception as e:
                            print(f"Error processing crop from {p}: {e}", flush=True)
                            continue

            except (UnidentifiedImageError,OSError) as e:
                print(f"Warning: Cannot process {p}: {e}", flush=True)
            except Exception as e:
                print(f"Detection error: {p} - {e}", flush=True)
            finally:
                done+=1
                if done % 10 == 0 or done == total:
                    print(f"PROGRESS OBJECT {done} {total}", flush=True)

        if batch and not is_stop_requested():
            try:
                feats=embed_batch(m,torch.stack(batch,0),embed_dev)

                chunk_index = faiss.IndexFlatIP(feats.shape[1])
                chunk_index.add(feats)

                if save_index_chunk(chunk_index, out, chunk_id):
                    for rec in metas:
                        of.write(json.dumps(rec,ensure_ascii=False)+"\n")
                        of.flush()
                    added+=len(metas)
                    chunk_id += 1
                    print(f"FINAL_OBJECT_CHUNK_SAVED {chunk_id-1} {len(metas)}", flush=True)
            except Exception as e:
                print(f"Error processing final object batch: {e}", flush=True)
            finally:
                if 'feats' in locals():
                    del feats
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()

    finally:
        try:
            of.close()
        except Exception:
            pass

    # FIX: LUON merge va commit, ngay ca khi stop
    stopped = is_stop_requested()
    if stopped:
        print("MERGING_OBJECT_CHUNKS_AFTER_STOP", flush=True)
    else:
        print("MERGING_OBJECT_CHUNKS", flush=True)

    final_index = _commit_chunks_with_existing(out, existing_index, "index.faiss")

    if final_index is not None:
        try:
            meta_data = {"count": int(final_index.ntotal), "mode": "objects"}
            (out/"meta.json").write_text(
                json.dumps(meta_data, ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
        except Exception as e:
            print(f"Error saving object metadata: {e}", flush=True)

        if stopped:
            print(f"OBJECT_INDEXING_STOPPED (committed {added} new)", flush=True)
        else:
            print(f"DONE OBJECT {added}", flush=True)
    else:
        if stopped:
            print("OBJECT_INDEXING_STOPPED (no new chunks to commit)", flush=True)
        else:
            print(f"DONE OBJECT {added} (no new chunks)", flush=True)

    return added


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--root",action="append",required=True)
    ap.add_argument("--out",required=True)
    ap.add_argument("--mode",choices=["global","object","both"],default="both")
    ap.add_argument("--batch-size",type=int,default=256)
    ap.add_argument("--device",default="auto")
    ap.add_argument("--det-conf",type=float,default=0.25)
    ap.add_argument("--det-iou",type=float,default=0.45)
    ap.add_argument("--det-imgsz",type=int,default=1024)
    a=ap.parse_args()

    _stop_requested.clear()

    roots=[Path(r).expanduser().resolve() for r in a.root]

    try:
        m,prep=load_clip(a.device)
    except Exception as e:
        print(f"Error loading CLIP model: {e}", flush=True)
        return 1

    imgs=list_images(roots)
    total=len(imgs)
    print(f"TOTAL IMAGES {total}", flush=True)

    if is_stop_requested():
        print("STOPPED DURING FILE LISTING", flush=True)
        return 0

    out=Path(a.out).expanduser().resolve(); g=out/"global"; o=out/"objects"

    try:
        if a.mode in ("global","both"):
            print("STARTING GLOBAL INDEX", flush=True)
            global_index(imgs,g,m,prep,a.device,a.batch_size)

        if a.mode in ("object","both") and not is_stop_requested():
            print("STARTING OBJECT INDEX", flush=True)
            obj_index(imgs,o,m,prep,a.device,a.batch_size,a.det_conf,a.det_iou,a.det_imgsz)

    except KeyboardInterrupt:
        print("INTERRUPTED BY USER", flush=True)
        request_stop()
        return 1
    except SystemExit:
        # Cho self-check di qua: in message ro rang la xong
        raise
    except Exception as e:
        print(f"FATAL ERROR: {e}", flush=True)
        return 1

    if is_stop_requested():
        print("INDEXING STOPPED", flush=True)
    else:
        print("DONE ALL", flush=True)

    return 0


if __name__=="__main__":
    sys.exit(main())
