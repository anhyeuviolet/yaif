import argparse, json, sys, os
import signal
import atexit
from pathlib import Path
import numpy as np, gradio as gr
from PIL import Image, ImageFile, ImageDraw
Image.MAX_IMAGE_PIXELS=None; ImageFile.LOAD_TRUNCATED_IMAGES=True
import torch, open_clip, imagehash
try:
    import faiss
except Exception:
    raise SystemExit("FAISS chưa được cài. Hãy: pip install faiss-cpu")
try:
    from ultralytics import YOLO
except Exception:
    YOLO=None
from PIL import Image as _Image
MAX_SIDE_FOR_EMB=1024; PREVIEW_MAX_SIDE=512

# =========================
# CANONICAL DRIVE NORMALIZER (Unified version)
# =========================
def canonical_drive(path_str: str) -> str:
    """
    Chuẩn hóa drive/share - unified version:
      - 'C:\\folder' -> 'C:'
      - '\\\\server\\share\\dir\\file' -> '\\\\server\\share'
      - '\\\\server\\dir' -> '\\\\server'
      - '/mnt/name/x' -> '/mnt/name'
      - 'smb://server/share/..' -> '\\\\server\\share'
    """
    import re
    s = str(path_str or '').strip()
    if not s:
        return ''
    lower = s.lower()

    # UNC (Windows)
    if s.startswith('\\\\'):
        parts = s.split('\\')
        # ['', '', server, share, ...]
        if len(parts) >= 4 and parts[2] and parts[3]:
            return f"\\\\{parts[2]}\\{parts[3]}"
        if len(parts) >= 3 and parts[2]:
            return f"\\\\{parts[2]}"
        return s

    # smb://server/share/...
    if lower.startswith('smb://'):
        rest = s[6:]
        segs = [p for p in re.split(r'[\\/]+', rest) if p]
        if len(segs) >= 2:
            return f"\\\\{segs[0]}\\{segs[1]}"
        if segs:
            return f"\\\\{segs[0]}"

    # nfs/ftp/sftp -> giống UNC host/share nếu có
    for scheme in ('nfs://', 'ftp://', 'sftp://'):
        if lower.startswith(scheme):
            rest = s[len(scheme):]
            segs = [p for p in re.split(r'[\\/]+', rest) if p]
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
    m = re.match(r'^[A-Za-z]:', s)
    if m:
        return m.group(0).upper()

    # IP/share detection
    ip = re.search(r'(?:\d{1,3}\.){3}\d{1,3}', s)
    if ip:
        after = s[ip.end():]
        segs = [p for p in re.split(r'[\\/]+', after) if p]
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

def get_drive_from_path(path_str):
    """Alias for canonical_drive to maintain compatibility"""
    return canonical_drive(path_str)

def detect_network_path(path_str):
    """Alias for canonical_drive to maintain compatibility"""
    return canonical_drive(path_str)

# =========================
# DRIVE HELPERS
# =========================
def _unc_server_share(drive: str):
    """Trả (server, share or None) nếu drive là UNC; ngược lại (None, None)."""
    if isinstance(drive, str) and drive.startswith('\\\\'):
        parts = drive.split('\\')
        server = parts[2] if len(parts) >= 3 else None
        share  = parts[3] if len(parts) >= 4 and parts[3] else None
        return server, share
    return None, None

def condense_drives(drives_iterable):
    """
    Nén danh sách drive:
      - Loại trùng.
      - Nếu có cả '\\\\server' và '\\\\server\\share' => ẩn '\\\\server'.
      - Non-UNC (C:, /mnt/name, ...) giữ nguyên.
    """
    drives = set([d for d in (drives_iterable or []) if d])
    if not drives:
        return []
    servers = {}
    for d in list(drives):
        srv, shr = _unc_server_share(d)
        if srv:
            servers.setdefault(srv, set()).add(d)
    to_hide = set()
    for srv, items in servers.items():
        # Có bất kỳ share-level thì ẩn bare \\server
        if any(_unc_server_share(x)[1] for x in items):
            for x in items:
                s, sh = _unc_server_share(x)
                if s and sh is None:
                    to_hide.add(x)
    return sorted(list(drives - to_hide))

def drive_matches(candidate_drive: str, selected_set: set) -> bool:
    """
    So khớp 'mềm':
      - Nếu candidate == chọn -> khớp.
      - UNC: '\\\\server' khớp với bất kỳ '\\\\server\\share' đã chọn.
      - UNC: '\\\\server\\share' khớp nếu đã chọn '\\\\server'.
    """
    cand = canonical_drive(candidate_drive)
    if cand in selected_set:
        return True
    cand_srv, cand_shr = _unc_server_share(cand)
    if cand_srv:
        # nếu candidate là \\server -> khớp nếu có bất kỳ \\server\share trong selected
        if cand_shr is None:
            for sel in selected_set:
                s_srv, s_shr = _unc_server_share(sel)
                if s_srv and s_srv.lower() == cand_srv.lower() and s_shr:  # selected có share của cùng server
                    return True
        else:
            # candidate là \\server\share -> khớp nếu selected có \\server
            for sel in selected_set:
                s_srv, s_shr = _unc_server_share(sel)
                if s_srv and s_srv.lower() == cand_srv.lower() and (s_shr is None):
                    return True
    return False

# Graceful shutdown handler
def signal_handler(signum, frame):
    print(f"\nReceived signal {signum}, shutting down gracefully...")
    sys.exit(0)

def cleanup_handler():
    print("Cleaning up Web UI resources...")

# Register handlers
signal.signal(signal.SIGTERM, signal_handler)
signal.signal(signal.SIGINT, signal_handler)
atexit.register(cleanup_handler)
# =========================
# ẢNH & MODEL
# =========================
def _resize_max_side(im,max_side):
    if max(im.size)>max_side: im.thumbnail((max_side,max_side),_Image.Resampling.LANCZOS)
    return im

def open_image_safely(p,for_preview=False):
    im=_Image.open(p).convert("RGB"); return _resize_max_side(im, PREVIEW_MAX_SIDE if for_preview else MAX_SIDE_FOR_EMB)

def load_model(device="auto"):
    device = ("cuda" if (device=="auto" and torch.cuda.is_available()) else (device or "cpu"))
    m,_,prep=open_clip.create_model_and_transforms("ViT-B-32",pretrained="laion2b_s34b_b79k",device=device); m.eval(); return m,prep

def embed_img(m,prep,img,device):
    with torch.no_grad():
        t=prep(img.convert("RGB")).unsqueeze(0).to(device); f=m.encode_image(t).float(); f=torch.nn.functional.normalize(f,dim=-1)
    return f.cpu().numpy().astype("float32")

def hamming(a,b):
    if not a or not b: return 999
    return bin(int(a,16)^int(b,16)).count("1")

def draw_box_preview(p,box):
    img=open_image_safely(p,True); w,h=_Image.open(p).size; pw,ph=img.size;
    sx=pw/max(w,1); sy=ph/max(h,1); x1,y1,x2,y2=box; bx=[int(x1*sx),int(y1*sy),int(x2*sx),int(y2*sy)]; d=ImageDraw.Draw(img); d.rectangle(bx,outline=(255,64,64),width=3); return img

# =========================
# UI
# =========================
def build_ui(search_fn, modes, available_drives):
    import os, subprocess
    with gr.Blocks(title="Image Finder (YOLO Object Search + Global)") as demo:
        gr.Markdown("# 🔍 Image Finder – Global & Object-level")
        with gr.Row():
            with gr.Column(scale=1):
                img_in=gr.Image(label="Tải ảnh mẫu", type="pil")
                mode=gr.Radio(choices=modes,value=(modes[0] if modes else None),label="Chế độ tìm kiếm")
                
                with gr.Group():
                    gr.Markdown("### 🗂️ Lọc theo phân vùng/ổ đĩa")
                    if available_drives:
                        drive_filter = gr.CheckboxGroup(
                            choices=available_drives,
                            value=available_drives,
                            label="Chọn phân vùng muốn tìm kiếm",
                            info="Danh sách đã nén: ẩn \\\\server nếu đã có \\\\server\\share"
                        )
                    else:
                        drive_filter = gr.CheckboxGroup(choices=[], value=[], label="Không có dữ liệu phân vùng")
                
                topk=gr.Slider(1,64,value=12,step=1,label="Số lượng ảnh trả về (Top-K)")
                dup_chk=gr.Checkbox(value=True,label="Lọc near-duplicate (Global)")
                dup_thr=gr.Slider(0,20,value=5,step=1,label="Hamming ≤ (Global)")
                do_search=gr.Button("Tìm ảnh",variant="primary")
                
            with gr.Column(scale=2):
                gallery=gr.Gallery(label="Kết quả",columns=4,height=560,preview=True)
                with gr.Row():
                    sel=gr.Dropdown(choices=[],label="Path được chọn",interactive=True)
                    copy_btn=gr.Button("Copy Path",variant="secondary")
                    open_btn=gr.Button("Mở thư mục (Explorer)",variant="secondary")
                table=gr.Dataframe(
                    headers=["Path","Score (cosine)","Drive","Extra"],
                    row_count=(0,"dynamic"),
                    wrap=True,
                    interactive=False
                )
                status=gr.Markdown("")
                
        paths_state = gr.State([])
                
        def run(pil_img, selected_mode, selected_drives, k, do_dup, thr):
            imgs, rows, choices, note = search_fn(pil_img, selected_mode, selected_drives, int(k), do_dup, int(thr))
            return imgs, rows, gr.update(choices=choices, value=(choices[0] if choices else None)), note, choices
            
        def on_gallery_select(evt: gr.SelectData, current_paths):
            if evt.index is not None and current_paths and 0 <= evt.index < len(current_paths):
                return gr.update(value=current_paths[evt.index])
            return gr.update()
            
        def copy_path(path_str):
            if not path_str: 
                return "⚠️ Chưa chọn file."
            return f"📋 Path để copy:\n```\n{path_str}\n```"
            
        def open_dir(path_str):
            if not path_str: return "⚠️ Chưa chọn file."
            if os.name!="nt": return "⚠️ Chỉ hỗ trợ Windows."
            p=Path(path_str); 
            if not p.exists(): return f"⚠️ File không tồn tại: {p}"
            try:
                subprocess.Popen(["explorer","/select,",str(p)])
                return f"✅ Đã mở Explorer và chọn file:\n`{p}`"
            except Exception as e:
                return f"❌ Lỗi mở Explorer: {e}"
            
        do_search.click(run, inputs=[img_in, mode, drive_filter, topk, dup_chk, dup_thr],
                        outputs=[gallery, table, sel, status, paths_state])
        gallery.select(on_gallery_select, inputs=[paths_state], outputs=[sel])
        copy_btn.click(copy_path, inputs=[sel], outputs=[status])
        open_btn.click(open_dir, inputs=[sel], outputs=[status])
        
    return demo

# =========================
# MAIN
# =========================
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--index",required=True)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--topk",type=int,default=12)
    ap.add_argument("--server-port",type=int,default=7860)
    args=ap.parse_args()
    
    base=Path(args.index).expanduser().resolve(); g=base/"global"; o=base/"objects"
    g_index=None; g_paths=[]; g_hash=[]; g_drives=[]
    
    if (g/"index.faiss").exists():
        g_index=faiss.read_index(str(g/"index.faiss"))
        if (g/"paths.jsonl").exists(): 
            for l in open(g/"paths.jsonl","r",encoding="utf-8"):
                if l.strip():
                    data = json.loads(l)
                    # Handle both old format (string) and new format (dict)
                    if isinstance(data, str):
                        path = data
                        drive = canonical_drive(path)
                    else:
                        path = data["path"]
                        # Use drive from data if available, otherwise compute from path
                        drive = canonical_drive(data.get("drive", path))
                    g_paths.append(path)
                    g_drives.append(drive)
        if (g/"hashes.jsonl").exists(): 
            g_hash=[json.loads(l)["phash"] for l in open(g/"hashes.jsonl","r",encoding="utf-8") if l.strip()]
    
    o_index=None; o_meta=[]; o_drives=[]
    if (o/"index.faiss").exists():
        o_index=faiss.read_index(str(o/"index.faiss"))
        if (o/"objects.jsonl").exists(): 
            for l in open(o/"objects.jsonl","r",encoding="utf-8"):
                if l.strip():
                    data = json.loads(l)
                    # Ensure drive info is present and canonical
                    drive = canonical_drive(data.get("drive", data["path"]))
                    data["drive"] = drive
                    o_meta.append(data)
                    o_drives.append(drive)
    
    modes = []
    if g_index is not None: modes.append("Global (whole image)")
    if o_index is not None: modes.append("Object-level (YOLO)")
    if not modes:
        raise SystemExit("Không tìm thấy index. Hãy chạy indexer.py trước.")
    
    # Nén danh sách drive cho menu
    all_drives = set(g_drives) | set(o_drives)
    available_drives = condense_drives(all_drives)
    print(f"Available drives/partitions (condensed): {available_drives}")
    
    m,prep=load_model(args.device); det_model=YOLO("yolov8s.pt") if YOLO else None

    def search(query_img, selected_mode, selected_drives, k, enable_dup, thr):
        if query_img is None: 
            return [], [], [], "⚠️ Chưa có ảnh query."
        if not selected_drives:
            return [], [], [], "⚠️ Chưa chọn phân vùng nào để tìm kiếm."
        
        # Tập chọn sau khi nén (để phòng user bỏ/đánh dấu lại)
        selected_set = set(condense_drives(selected_drives))
        rows=[]; choices=[]; gallery=[]
        
        if selected_mode and selected_mode.startswith("Global"):
            if g_index is None: 
                return [], [], [], "⚠️ Chưa có global index."
            
            q=embed_img(m,prep,query_img,args.device)
            D,I=g_index.search(q,max(k*3,50)); I=I[0].tolist(); D=D[0].tolist()
            qh=str(imagehash.phash(query_img.convert("RGB"))); keep=[]
            
            for idx,sc in zip(I,D):
                if 0<=idx<len(g_paths):
                    path = g_paths[idx]
                    drive_raw = g_drives[idx] if idx < len(g_drives) else canonical_drive(path)
                    
                    # so khớp mềm \\server <-> \\server\\share
                    if not drive_matches(drive_raw, selected_set):
                        continue
                    
                    h=g_hash[idx] if idx<len(g_hash) else ""
                    dup=(bin(int(qh,16)^int(h or "0",16)).count("1")<=thr) if enable_dup else False
                    # hiển thị drive đã canonical (không đổi nhãn menu)
                    disp_drive = canonical_drive(drive_raw)
                    keep.append((idx,float(sc),dup,path,disp_drive))
            
            keep.sort(key=lambda x:x[1],reverse=True)
            keep=keep[:k]
            
            for idx,sc,dup,path,drive in keep:
                try: img=open_image_safely(path,True)
                except: continue
                caption=f"{path}\nscore={sc:.4f}"+("  [DUP]" if dup else "")+f"\n[{drive}]"
                gallery.append((img,caption))
                rows.append([path,round(sc,6),drive,""])
                choices.append(path)
            
            return gallery,rows,choices,f"✅ {len(gallery)} ảnh từ {len(selected_set)} phân vùng"
            
        if selected_mode and selected_mode.startswith("Object"):
            if o_index is None or det_model is None: 
                return [], [], [], "⚠️ Chưa có object index hoặc YOLO."
            
            # Ensure consistent device handling
            pred_dev = args.device if args.device in ("cuda", "cpu") else ("cuda" if torch.cuda.is_available() else "cpu")
            res = det_model.predict(source=query_img, device=pred_dev, conf=0.25, iou=0.45, imgsz=1024, verbose=False)
            
            if not res or len(res)==0 or res[0].boxes is None or len(res[0].boxes)==0:
                q=embed_img(m,prep,query_img,args.device)
            else:
                xyxy=res[0].boxes.xyxy.cpu().numpy().astype(int)
                area=((xyxy[:,2]-xyxy[:,0])*(xyxy[:,3]-xyxy[:,1])).tolist()
                j=int(np.argmax(area)); x1,y1,x2,y2=xyxy[j].tolist()
                
                # Validate crop boundaries
                img_w, img_h = query_img.size
                x1, y1, x2, y2 = max(0, x1), max(0, y1), min(img_w, x2), min(img_h, y2)
                
                if x2 > x1 and y2 > y1:
                    crop=query_img.crop((int(x1),int(y1),int(x2),int(y2))).convert("RGB")
                    q=embed_img(m,prep,crop,args.device)
                else:
                    # Fallback to full image if crop is invalid
                    q=embed_img(m,prep,query_img,args.device)
            
            D,I=o_index.search(q,max(k*3,50)); I=I[0].tolist(); D=D[0].tolist()
            keep=[]
            
            for idx,sc in zip(I,D):
                if 0<=idx<len(o_meta):
                    rec = o_meta[idx]
                    drive_raw = rec.get("drive", canonical_drive(rec["path"]))
                    if not drive_matches(drive_raw, selected_set):
                        continue
                    keep.append((idx,float(sc),rec,canonical_drive(drive_raw)))
            
            keep.sort(key=lambda x:x[1],reverse=True)
            keep=keep[:k]
            
            for idx,sc,rec,drive in keep:
                path=rec["path"]; box=rec["box"]; label=rec.get("label","")
                try:
                    img=open_image_safely(path,True)
                    w,h=_Image.open(path).size; pw,ph=img.size; sx=pw/max(1,w); sy=ph/max(1,h)
                    d=ImageDraw.Draw(img); bx=[int(box[0]*sx),int(box[1]*sy),int(box[2]*sx),int(box[3]*sy)]
                    d.rectangle(bx,outline=(255,64,64),width=3)
                except: 
                    pass
                caption=f"{path}\nscore={sc:.4f}  [{label}]  box={box}\n[{drive}]"
                gallery.append((img,caption))
                rows.append([path,round(sc,6),drive,f"{label} | box={box}"])
                choices.append(path)
            
            return gallery,rows,choices,f"✅ {len(gallery)} object từ {len(selected_set)} phân vùng"
            
        return [],[],[],"⚠️ Chế độ tìm kiếm không hợp lệ."
        
    demo=build_ui(search, modes, available_drives)
    demo.launch(server_port=args.server_port, share=False)
    
if __name__=="__main__": 
    main()