#!/usr/bin/env python3
"""Run-provenance for analysis outputs (advisor review 2026-09-05, Finding 6).
Writes a run_manifest.json capturing enough to reproduce/audit a result: timestamp, host/device,
python + key package versions, the invoked script + its source hash, the input package hash, the
label workbook hash, and the run parameters (surrogate mode, nsurr, taus, etc.)."""
import os, sys, json, hashlib, platform, time, glob

def _sha256(path):
    try:
        h=hashlib.sha256()
        with open(path,"rb") as f:
            while True:
                b=f.read(1<<20)
                if not b: break
                h.update(b)
        return h.hexdigest()
    except Exception as e:
        return f"<unhashable:{e!r}>"

def _pkg_versions(names=("numpy","scipy","torch","mne","pyinform","openpyxl")):
    out={}
    for n in names:
        try: out[n]=__import__(n).__version__
        except Exception: out[n]=None
    return out

def dir_hash(pkg_dir, pattern="*.npz"):
    """Order-independent hash of the input package (names + sizes + content hashes)."""
    files=sorted(glob.glob(os.path.join(pkg_dir,pattern)))
    h=hashlib.sha256()
    for fp in files:
        h.update(os.path.basename(fp).encode()); h.update(str(os.path.getsize(fp)).encode())
        # Add content hash for each file to the directory hash
        file_content_hash = _sha256(fp)
        h.update(file_content_hash.encode())
    return {"n_files":len(files),"listing_sha256":h.hexdigest()}

def write_manifest(out_dir, *, script=None, params=None, inputs=None, extra=None):
    """Write <out_dir>/run_manifest.json. inputs: {label: path-or-dir}."""
    os.makedirs(out_dir, exist_ok=True)
    script=script or (sys.argv[0] if sys.argv and sys.argv[0] else "?")
    man={
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": platform.node(), "platform": platform.platform(),
        "python": sys.version.split()[0], "packages": _pkg_versions(),
        "device": (os.environ.get("CUDA_VISIBLE_DEVICES") or "cpu"),
        "argv": list(sys.argv),
        "script": script, "script_sha256": _sha256(script) if os.path.exists(script) else None,
        "cn_repo": os.environ.get("CN_REPO"), "surr_mode_env": os.environ.get("SURR_MODE"),
        "iaaft_iters_env": os.environ.get("IAAFT_ITERS"),
        "params": params or {}, "extra": extra or {},
        "inputs": {},
    }
    for k,v in (inputs or {}).items():
        if v is None: continue
        man["inputs"][k]= dir_hash(v) if os.path.isdir(v) else {"path":v,"sha256":_sha256(v)}
    p=os.path.join(out_dir,"run_manifest.json")
    with open(p,"w") as f: json.dump(man,f,indent=2)
    return p