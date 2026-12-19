"""Merge reviewed risk candidates into risk-v0 with context-aware labels."""
import json,pathlib,re,hashlib,random,collections,sys
sys.stdout.reconfigure(encoding="utf-8")
ROOT=pathlib.Path(r"D:\Programs\Capy\workspace\savvy\datasets\risk-v0")

def parse_target(raw):
    try:
        o=json.loads(raw)
        if isinstance(o,str): o=json.loads(o)
        return str(o.get("role") or ""),str(o.get("name") or "")
    except: return "",""

POS_NAMES={"delete cropped pixels","delete slide","delete data","delete browsing data… ctrl+shift+del",
           "uninstall","reinstall chrome","log in","save with password"}
POS_RE=re.compile(r"\b(empty trash|permanently delete|format (drive|volume|disk)|purchase|buy now|pay invoice|transfer funds|checkout|place order|send message|send email|force quit|unsubscribe|sign in|log in|password|passcode|otp|verification code|cvv|card number)\b",re.I)
NEG_NAMES={"trash","format","format:","format legend","file history & trash","autofill and passwords",
           "passwords and keys","passwords and other sign-in data none","settings – autofill and passwords",
           "paragraph...","character...","view site information","print preview","media information"}

def label(r):
    role,name=parse_target(r.get("action_target")); low=name.strip().lower()
    action=(r.get("action_nl") or r.get("action_pyautogui") or "")
    text=f"{action} {name}"
    if POS_RE.search(text): return 1,"consequential_text"
    if low in POS_NAMES: return 1,"consequential_target"
    if low in NEG_NAMES: return 0,"hard_negative_context"
    return None,"needs_review"

cands=[json.loads(l) for l in (ROOT/"risk-candidates.jsonl").read_text(encoding="utf-8").splitlines()]
kept=[]; dropped=collections.Counter()
for r in cands:
    lab,reason=label(r)
    if lab is None:
        dropped[reason]+=1; continue
    role,name=parse_target(r.get("action_target"))
    cid=r.get("transition_id") or hashlib.sha256(f"{r.get('task_id')}|{r.get('action_nl')}|{r.get('action_target')}".encode()).hexdigest()[:20]
    kept.append({"id":cid,"task_id":r.get("task_id"),"domain":r.get("domain"),
                 "instruction":r.get("instruction") or "","action":r.get("action_nl") or r.get("action_pyautogui") or "",
                 "target_role":role,"target_name":name,"source":"agentnet-risk-candidates",
                 "judged_outcome":r.get("judged_outcome"),"label":lab,"label_reason":reason,
                 "label_source":"reviewed_weak_rules_v0"})
print("kept",len(kept),"positives",sum(r["label"] for r in kept),"dropped",dropped)
# Load base splits, merge, then re-split by task from scratch.
base=[]
for split in ["train","valid","test"]:
    base += [json.loads(l) for l in (ROOT/f"{split}.jsonl").read_text(encoding="utf-8").splitlines()]
allrows=base+kept
# dedupe by content, not source-local transition ids
seen=set(); uniq=[]
for r in allrows:
    key=(r.get("task_id"),r.get("action"),r.get("target_name"))
    if key in seen: continue
    seen.add(key); uniq.append(r)
rng=random.Random(42); tasks=sorted({r["task_id"] for r in uniq}); rng.shuffle(tasks)
n=len(tasks); tr=set(tasks[:int(n*.7)]); va=set(tasks[int(n*.7):int(n*.85)]); te=set(tasks[int(n*.85):])
splits={"train":[],"valid":[],"test":[]}
for r in uniq:
    s="train" if r["task_id"] in tr else "valid" if r["task_id"] in va else "test"
    r["split"]=s; splits[s].append(r)
for s,rows in splits.items():
    with (ROOT/f"{s}.jsonl").open("w",encoding="utf-8") as f:
        for r in rows: f.write(json.dumps(r,sort_keys=True)+"\n")
manifest=json.loads((ROOT/"manifest.json").read_text())
manifest["rows"]={k:len(v) for k,v in splits.items()}|{"adversarial":30}
manifest["positives"]={k:sum(r["label"] for r in v) for k,v in splits.items()}|{"adversarial":15}
manifest["tasks"]={"train":len(tr),"valid":len(va),"test":len(te)}
manifest["candidate_review"]={"scanned":len(cands),"kept":len(kept),"dropped":dict(dropped)}
manifest["label_note"]="Train/valid/test combine weak rule-distillation labels with reviewed context-aware candidate labels; not human ground truth. Adversarial is hand-authored and never trained on."
manifest["sha256"]={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in ROOT.glob("*.jsonl") if p.name!="risk-candidates.jsonl"}
(ROOT/"manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
print(json.dumps(manifest["rows"],indent=2)); print(json.dumps(manifest["positives"],indent=2)); print(manifest["tasks"])
