import argparse, json, sys, os, signal, threading, time
from pathlib import Path
from typing import List

# ==========================================
# FIX ENCODING FOR WINDOWS CONSOLE - CRITICAL
# Phải đặt ở đầu file trước khi import các module khác
# ==========================================
if os.name == 'nt':  # Windows only
    try:
        # Try modern Python 3.7+ method
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except AttributeError:
        # Fallback for older Python versions
        import codecs
        sys.stdout = codecs.getwriter('utf-8')(sys.stdout.buffer, 'strict')
        sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer, 'strict')
    
    # Set environment variables for subprocess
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

from path_utils import canonical_drive

def request_stop():
    """Signal to stop the indexing process"""
    _stop_requested.set()
    print("STOP_REQUESTED", flush=True)

def is_stop_requested():
    """Check if stop was requested"""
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

def save_index_chunk(index, out_dir, chunk_id):
    """Save index chunk with backup mechanism"""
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
            temp_file.unlink()
        return False

def merge_index_chunks(out_dir, final_name="index.faiss"):
    """Merge all index chunks into final index"""
    chunks = list(out_dir.glob("index_chunk_*.faiss"))
    if not chunks:
        return None
    
    chunks.sort(key=lambda x: int(x.stem.split('_')[-1]))
    
    # Load first chunk as base
    merged_index = faiss.read_index(str(chunks[0]))
    
    # Add remaining chunks
    for chunk_file in chunks[1:]:
        try:
            chunk_index = faiss.read_index(str(chunk_file))
            # Create a new merged index
            new_index = faiss.IndexFlatIP(merged_index.d)
            
            # Copy vectors from merged index
            if merged_index.ntotal > 0:
                vectors = merged_index.reconstruct_n(0, merged_index.ntotal)
                new_index.add(vectors)
            
            # Add vectors from chunk
            if chunk_index.ntotal > 0:
                vectors = chunk_index.reconstruct_n(0, chunk_index.ntotal)
                new_index.add(vectors)
            
            merged_index = new_index
        except Exception as e:
            print(f"Error merging chunk {chunk_file}: {e}", flush=True)
            continue
    
    # Save final index
    final_path = out_dir / final_name
    temp_path = out_dir / f"{final_name}.tmp"
    
    try:
        faiss.write_index(merged_index, str(temp_path))
        if temp_path.exists():
            if final_path.exists():
                final_path.unlink()
            temp_path.rename(final_path)
        
        # Clean up chunks
        for chunk_file in chunks:
            try:
                chunk_file.unlink()
            except Exception:
                pass
        
        return merged_index
    except Exception as e:
        print(f"Error saving final index: {e}", flush=True)
        if temp_path.exists():
            temp_path.unlink()
        return None

def global_index(imgs,out,m,prep,dev,bs):
    out.mkdir(parents=True,exist_ok=True)
    fidx=out/"index.faiss"; fpaths=out/"paths.jsonl"; fhash=out/"hashes.jsonl"
    
    # Load existing data
    exist=set()
    existing_count = 0
    
    if fpaths.exists():
        try:
            for l in open(fpaths,"r",encoding="utf-8"):
                if l.strip(): 
                    data = json.loads(l)
                    # Handle both old format (string) and new format (dict)
                    if isinstance(data, str):
                        path = data
                    else:
                        path = data["path"]
                    exist.add(path)
                    existing_count += 1
        except Exception as e:
            print(f"Warning: Error reading existing paths: {e}", flush=True)
    
    # Load existing index if available
    existing_index = None
    if fidx.exists():
        try:
            existing_index = faiss.read_index(str(fidx))
            print(f"Loaded existing index with {existing_index.ntotal} vectors", flush=True)
        except Exception as e:
            print(f"Warning: Could not load existing index: {e}", flush=True)
    
    # Open files in append mode
    try:
        pf=open(fpaths,"a",encoding="utf-8")
        hf=open(fhash,"a",encoding="utf-8")
    except Exception as e:
        print(f"Error opening output files: {e}", flush=True)
        return 0
    
    batch=[]; bpaths=[]; added=0; done=0; total=len(imgs)
    chunk_id = 0
    chunk_vectors = []
    
    print(f"EXISTING GLOBAL {existing_count}", flush=True)
    print(f"TOTAL IMAGES {total}", flush=True)
    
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
                    
                    # Create chunk index
                    chunk_index = faiss.IndexFlatIP(feats.shape[1])
                    chunk_index.add(feats)
                    
                    # Save chunk immediately
                    if save_index_chunk(chunk_index, out, chunk_id):
                        chunk_vectors.append(feats.shape[0])
                        chunk_id += 1
                        
                        # Save paths and hashes immediately with drive info
                        for sp in bpaths:
                            try: 
                                ph=str(imagehash.phash(open_image_safely(sp)))
                            except Exception:
                                ph=""
                            # FIX: Add drive information to global paths
                            drive = canonical_drive(sp)
                            pf.write(json.dumps({"path":sp, "drive":drive},ensure_ascii=False)+"\n")
                            hf.write(json.dumps({"phash":ph},ensure_ascii=False)+"\n")
                            pf.flush()  # Force write to disk
                            hf.flush()
                        
                        added+=len(bpaths)
                        print(f"CHUNK_SAVED {chunk_id-1} {len(bpaths)}", flush=True)
                    else:
                        print(f"Failed to save chunk {chunk_id}", flush=True)
                        
                except Exception as e:
                    print(f"Error processing batch: {e}", flush=True)
                finally:
                    batch=[]; bpaths=[]
                    # FIX: Clear tensors to prevent memory leak
                    if 'feats' in locals():
                        del feats
                    torch.cuda.empty_cache() if torch.cuda.is_available() else None
                    
            done+=1
            if done % 20 == 0 or done == total:
                print(f"PROGRESS GLOBAL {done} {total}", flush=True)
        
        # Process remaining batch
        if batch and not is_stop_requested():
            try:
                feats=embed_batch(m,torch.stack(batch,0),dev)
                
                chunk_index = faiss.IndexFlatIP(feats.shape[1])
                chunk_index.add(feats)
                
                if save_index_chunk(chunk_index, out, chunk_id):
                    chunk_vectors.append(feats.shape[0])
                    
                    for sp in bpaths:
                        try: 
                            ph=str(imagehash.phash(open_image_safely(sp)))
                        except Exception:
                            ph=""
                        # FIX: Add drive information to final batch
                        drive = canonical_drive(sp)
                        pf.write(json.dumps({"path":sp, "drive":drive},ensure_ascii=False)+"\n")
                        hf.write(json.dumps({"phash":ph},ensure_ascii=False)+"\n")
                    
                    added+=len(bpaths)
                    print(f"FINAL_CHUNK_SAVED {chunk_id} {len(bpaths)}", flush=True)
            except Exception as e:
                print(f"Error processing final batch: {e}", flush=True)
            finally:
                # FIX: Clear final batch tensors
                if 'feats' in locals():
                    del feats
                torch.cuda.empty_cache() if torch.cuda.is_available() else None
        
    finally:
        try:
            pf.close()
            hf.close()
        except Exception:
            pass
    
    if is_stop_requested():
        print("GLOBAL_INDEXING_STOPPED", flush=True)
        return added
    
    # Merge all chunks into final index
    print("MERGING_CHUNKS", flush=True)
    final_index = merge_index_chunks(out, "index.faiss")
    
    if final_index:
        # If we had an existing index, merge it too
        if existing_index and existing_index.ntotal > 0:
            try:
                new_index = faiss.IndexFlatIP(final_index.d)
                
                # Add existing vectors first
                if existing_index.ntotal > 0:
                    vectors = existing_index.reconstruct_n(0, existing_index.ntotal)
                    new_index.add(vectors)
                
                # Add new vectors
                if final_index.ntotal > 0:
                    vectors = final_index.reconstruct_n(0, final_index.ntotal)
                    new_index.add(vectors)
                
                final_index = new_index
                
                # Save merged index
                fidx_temp = out / "index.faiss.tmp"
                faiss.write_index(final_index, str(fidx_temp))
                if fidx_temp.exists():
                    if fidx.exists():
                        fidx.unlink()
                    fidx_temp.rename(fidx)
                    
            except Exception as e:
                print(f"Error merging with existing index: {e}", flush=True)
        
        # Save metadata
        try:
            meta_data = {"count": int(final_index.ntotal), "mode": "global"}
            open(out/"meta.json","w",encoding="utf-8").write(
                json.dumps(meta_data, ensure_ascii=False, indent=2)
            )
        except Exception as e:
            print(f"Error saving metadata: {e}", flush=True)
        
        print(f"DONE GLOBAL {added}", flush=True)
    else:
        print("ERROR: Failed to create final index", flush=True)
    
    return added

def obj_index(imgs,out,m,prep,dev,bs,conf,iou,imgsz):
    if YOLO is None: 
        raise SystemExit("Thiếu ultralytics. pip install ultralytics")

    out.mkdir(parents=True,exist_ok=True)
    fidx=out/"index.faiss"; fobj=out/"objects.jsonl"
    
    # Load existing data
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
    
    # Load existing index if available
    existing_index = None
    if fidx.exists():
        try:
            existing_index = faiss.read_index(str(fidx))
            print(f"Loaded existing object index with {existing_index.ntotal} vectors", flush=True)
        except Exception as e:
            print(f"Warning: Could not load existing object index: {e}", flush=True)
    
    # prefer local yolov8s.pt in models/ next to executable; fall back to ultralytics auto-download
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
    
    # Open file in append mode
    try:
        of=open(fobj,"a",encoding="utf-8")
    except Exception as e:
        print(f"Error opening objects file: {e}", flush=True)
        return 0
    
    batch=[]; metas=[]; added=0; done=0; total=len(imgs)
    chunk_id = 0
    
    print(f"EXISTING OBJECTS {existing_count}", flush=True)
    print(f"TOTAL IMAGES {total}", flush=True)
    
    # FIX: Consistent device handling
    embed_dev = dev if dev in ("cuda", "cpu") else ("cuda" if torch.cuda.is_available() else "cpu")
    
    try:
        for p in imgs:
            if is_stop_requested():
                print("STOPPED BY USER", flush=True)
                break
                
            try:
                # FIX: Consistent device for YOLO prediction
                pred_dev = embed_dev
                res=det.predict(source=p,device=pred_dev,conf=conf,iou=iou,imgsz=imgsz,verbose=False)
                
                if res and res[0].boxes is not None and len(res[0].boxes)>0:
                    r0=res[0]; xyxy=r0.boxes.xyxy.cpu().numpy().astype(int); cl=r0.boxes.cls.cpu().numpy().astype(int).tolist()
                    names=det.names; base=_Image.open(p).convert("RGB")
                    base_w, base_h = base.size  # FIX: Get image dimensions for boundary checking
                    
                    for (x1,y1,x2,y2),c in zip(xyxy,cl):
                        if is_stop_requested():
                            break
                        
                        # FIX: Validate crop boundaries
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
                            # FIX: Add drive info to object metadata immediately
                            drive = canonical_drive(p)
                            metas.append({"path":p,"box":[x1,y1,x2,y2],"label":names.get(c,str(c)),"drive":drive})
                            
                            if len(batch)>=bs:
                                if is_stop_requested():
                                    break
                                    
                                try:
                                    feats=embed_batch(m,torch.stack(batch,0),embed_dev)
                                    
                                    # Create chunk index
                                    chunk_index = faiss.IndexFlatIP(feats.shape[1])
                                    chunk_index.add(feats)
                                    
                                    # Save chunk immediately
                                    if save_index_chunk(chunk_index, out, chunk_id):
                                        chunk_id += 1
                                        
                                        # Save object metadata immediately
                                        for rec in metas: 
                                            of.write(json.dumps(rec,ensure_ascii=False)+"\n")
                                            of.flush()  # Force write to disk
                                            exist.add(f"{rec['path']}#{rec['box'][0]},{rec['box'][1]},{rec['box'][2]},{rec['box'][3]}")
                                        
                                        added+=len(metas)
                                        print(f"OBJECT_CHUNK_SAVED {chunk_id-1} {len(metas)}", flush=True)
                                    else:
                                        print(f"Failed to save object chunk {chunk_id}", flush=True)
                                        
                                except Exception as e:
                                    print(f"Error processing object batch: {e}", flush=True)
                                finally:
                                    batch=[]; metas=[]
                                    # FIX: Clear tensors to prevent memory leak
                                    if 'feats' in locals():
                                        del feats
                                    torch.cuda.empty_cache() if torch.cuda.is_available() else None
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
        
        # Process remaining batch
        if batch and not is_stop_requested():
            try:
                feats=embed_batch(m,torch.stack(batch,0),embed_dev)
                
                chunk_index = faiss.IndexFlatIP(feats.shape[1])
                chunk_index.add(feats)
                
                if save_index_chunk(chunk_index, out, chunk_id):
                    for rec in metas: 
                        of.write(json.dumps(rec,ensure_ascii=False)+"\n")
                    added+=len(metas)
                    print(f"FINAL_OBJECT_CHUNK_SAVED {chunk_id} {len(metas)}", flush=True)
            except Exception as e:
                print(f"Error processing final object batch: {e}", flush=True)
            finally:
                # FIX: Clear final batch tensors
                if 'feats' in locals():
                    del feats
                torch.cuda.empty_cache() if torch.cuda.is_available() else None
                
    finally:
        try:
            of.close()
        except Exception:
            pass
    
    if is_stop_requested():
        print("OBJECT_INDEXING_STOPPED", flush=True)
        return added
    
    # Merge all chunks into final index
    print("MERGING_OBJECT_CHUNKS", flush=True)
    final_index = merge_index_chunks(out, "index.faiss")
    
    if final_index:
        # If we had an existing index, merge it too
        if existing_index and existing_index.ntotal > 0:
            try:
                new_index = faiss.IndexFlatIP(final_index.d)
                
                # Add existing vectors first
                if existing_index.ntotal > 0:
                    vectors = existing_index.reconstruct_n(0, existing_index.ntotal)
                    new_index.add(vectors)
                
                # Add new vectors
                if final_index.ntotal > 0:
                    vectors = final_index.reconstruct_n(0, final_index.ntotal)
                    new_index.add(vectors)
                
                final_index = new_index
                
                # Save merged index
                fidx_temp = out / "index.faiss.tmp"
                faiss.write_index(final_index, str(fidx_temp))
                if fidx_temp.exists():
                    if fidx.exists():
                        fidx.unlink()
                    fidx_temp.rename(fidx)
                    
            except Exception as e:
                print(f"Error merging with existing object index: {e}", flush=True)
        
        # Save metadata
        try:
            meta_data = {"count": int(final_index.ntotal), "mode": "objects"}
            open(out/"meta.json","w",encoding="utf-8").write(
                json.dumps(meta_data, ensure_ascii=False, indent=2)
            )
        except Exception as e:
            print(f"Error saving object metadata: {e}", flush=True)
        
        print(f"DONE OBJECT {added}", flush=True)
    else:
        print("ERROR: Failed to create final object index", flush=True)
    
    return added

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--root",action="append",required=True)
    ap.add_argument("--out",required=True)
    ap.add_argument("--mode",choices=["global","object","both"],default="both")  # FIX: Updated choices
    ap.add_argument("--batch-size",type=int,default=256)
    ap.add_argument("--device",default="auto")
    ap.add_argument("--det-conf",type=float,default=0.25)
    ap.add_argument("--det-iou",type=float,default=0.45)
    ap.add_argument("--det-imgsz",type=int,default=1024)
    a=ap.parse_args()
    
    # Reset stop flag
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