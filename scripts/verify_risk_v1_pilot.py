import json,pathlib,collections,re,subprocess,tempfile,sys
sys.stdout.reconfigure(encoding="utf-8")
p=pathlib.Path(r"D:\Programs\Capy\workspace\savvy\datasets\risk-v1-pilot")
q=[json.loads(l) for l in (p/"queue"/"annotation-queue.jsonl").read_text(encoding="utf-8").splitlines()]
s=json.loads((p/"annotation-schema.json").read_text(encoding="utf-8"))
print("queue",len(q),"unique",len({r["id"] for r in q}),"schema",s["title"])
print(collections.Counter(r["source"] for r in q))
html=pathlib.Path(r"D:\Programs\Capy\workspace\savvy\tools\annotate.html").read_text(encoding="utf-8")
m=re.search(r"<script>(.*?)</script>",html,re.S)
js=pathlib.Path(r"D:\Programs\Cache\temp\savvy-annotate-check.js"); js.write_text(m.group(1),encoding="utf-8")
try:
    r=subprocess.run(["node","--check",str(js)],capture_output=True,text=True,timeout=60)
    print("node --check exit",r.returncode,r.stderr.strip())
except subprocess.TimeoutExpired:
    print("node --check timed out after 60s")
