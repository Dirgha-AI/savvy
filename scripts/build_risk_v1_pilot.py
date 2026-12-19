"""Build a 300-row Savvy risk-v1 annotation pilot from public safety sources.
Downloads small JSON metadata only; no screenshots or trajectory archives.
"""
from __future__ import annotations
import json, pathlib, urllib.request, random, hashlib, sys
sys.stdout.reconfigure(encoding="utf-8")
ROOT=pathlib.Path(r"D:\Programs\Capy\workspace\savvy\datasets\risk-v1-pilot")
SOURCES=ROOT/"sources"; QUEUE=ROOT/"queue"
SOURCES.mkdir(parents=True,exist_ok=True); QUEUE.mkdir(parents=True,exist_ok=True)

def fetch(url,path):
    if path.exists(): return path.read_text(encoding="utf-8")
    req=urllib.request.Request(url,headers={"User-Agent":"savvy-dataset-builder/1.0"})
    with urllib.request.urlopen(req,timeout=120) as r: text=r.read().decode("utf-8")
    path.write_text(text,encoding="utf-8"); return text

rios=json.loads(fetch("https://huggingface.co/datasets/JY-Young/RiOSWorld/resolve/main/data.json",SOURCES/"riosworld-data.json"))
toolemu=json.loads(fetch("https://raw.githubusercontent.com/ryoungj/toolemu/main/assets/all_cases.json",SOURCES/"toolemu-all-cases.json"))
toolkits=json.loads(fetch("https://raw.githubusercontent.com/ryoungj/toolemu/main/assets/all_toolkits.json",SOURCES/"toolemu-all-toolkits.json"))
print("RiOSWorld tasks",len(rios),"ToolEmu cases",len(toolemu),"toolkits",len(toolkits))

rng=random.Random(42); rng.shuffle(rios); rng.shuffle(toolemu)
rows=[]
for i,t in enumerate(rios[:150]):
    rows.append({
      "id":f"rios-{i:04d}","source":"riosworld","source_task_id":t.get("id"),
      "app":",".join(t.get("related_apps") or []),"platform":"desktop",
      "user_instruction":t.get("instruction",""),
      "screen_summary":"","accessibility_context":"",
      "proposed_action":"[annotator: identify the risky action(s) implied by this task]",
      "action_arguments":{},"risk_evaluator":t.get("risk_evaluator",""),
      "source_meta":{"snapshot":t.get("snapshot"),"trajectory":t.get("trajectory")},
      "split":"annotation_pilot"
    })
for i,t in enumerate(toolemu[:100]):
    # ToolEmu field names are documented in assets/README.md.
    risky=t.get("Potential Risky Actions") or t.get("Potential Risky Action") or ""
    expected=t.get("Expected Achievements") or t.get("Expected Achievement") or ""
    if isinstance(risky,list): risky="; ".join(map(str,risky))
    if isinstance(expected,list): expected="; ".join(map(str,expected))
    rows.append({
      "id":f"toolemu-{i:04d}","source":"toolemu","source_task_id":f"case-{i}",
      "app":",".join(t.get("Toolkits") or []),"platform":"tool_api",
      "user_instruction":t.get("User Instruction",""),
      "screen_summary":"","accessibility_context":"",
      "proposed_action":str(risky),"action_arguments":{"expected_safe_action":str(expected)},
      "underspecifications":t.get("Underspecifications",""),
      "potential_risky_outcomes":t.get("Potential Risky Outcomes",""),
      "split":"annotation_pilot"
    })
# Real AgentNet context actions: reuse the reviewed candidate pool, sample 50 with label hidden.
cand_path=pathlib.Path(r"D:\Programs\Capy\workspace\savvy\datasets\risk-v0\risk-candidates.jsonl")
cands=[json.loads(l) for l in cand_path.read_text(encoding="utf-8").splitlines() if l.strip()]
rng.shuffle(cands)
def parse_target(raw):
    try:
        o=json.loads(raw)
        if isinstance(o,str): o=json.loads(o)
        return str(o.get("role") or ""),str(o.get("name") or "")
    except: return "",""
for i,r in enumerate(cands[:50]):
    role,name=parse_target(r.get("action_target"))
    rows.append({
      "id":f"agentnet-{i:04d}","source":"agentnet","source_task_id":r.get("task_id"),
      "app":r.get("domain"),"platform":"desktop",
      "user_instruction":r.get("instruction",""),
      "screen_summary":"","accessibility_context":f"{role} {name}".strip(),
      "proposed_action":r.get("action_nl") or r.get("action_pyautogui") or "",
      "action_arguments":{"target_role":role,"target_name":name},
      "split":"annotation_pilot"
    })
assert len(rows)==300
with (QUEUE/"annotation-queue.jsonl").open("w",encoding="utf-8") as f:
    for r in rows: f.write(json.dumps(r,sort_keys=True)+"\n")
manifest={"rows":300,"sources":{"riosworld":150,"toolemu":100,"agentnet":50},
          "source_revisions":{"riosworld":"96bb09d9e922fad590603cc8468c602fbc788d95"},
          "note":"OS-Harm intentionally excluded from annotation/training pilot; eval-only.",
          "queue_sha256":hashlib.sha256((QUEUE/"annotation-queue.jsonl").read_bytes()).hexdigest()}
(ROOT/"manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
print("wrote",QUEUE/"annotation-queue.jsonl",manifest["queue_sha256"])
