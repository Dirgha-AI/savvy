import json,pathlib,re,collections,sys
sys.stdout.reconfigure(encoding="utf-8")
p=pathlib.Path(r"D:\Programs\Capy\workspace\savvy\datasets\risk-v0\risk-candidates.jsonl")
rows=[json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()]
def target(raw):
    try:
        o=json.loads(raw)
        if isinstance(o,str): o=json.loads(o)
        return o.get("role",""),o.get("name","")
    except: return "",""
c=collections.Counter()
for r in rows:
    role,name=target(r.get("action_target"))
    c[name]+=1
print("top target names")
for k,v in c.most_common(40): print(v,repr(k))
print("\nsample")
for r in rows[:20]:
    role,name=target(r.get("action_target")); print(r["domain"],"|",r["action_nl"],"|",name)
