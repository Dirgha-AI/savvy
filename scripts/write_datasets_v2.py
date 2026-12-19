"""Write catalogs/datasets-v2.csv: expanded GUI/CUA training corpora.
Licences are RECORDED, not used to exclude (founder direction 2026-12-16:
max accuracy first; enterprise track filters later via license_class).
"""
import csv, pathlib, sys
sys.stdout.reconfigure(encoding="utf-8")
OUT = pathlib.Path(r"D:\Programs\Capy\workspace\savvy\catalogs\datasets-v2.csv")
OUT.parent.mkdir(parents=True, exist_ok=True)
# dataset, source, family, license, license_class, downloads_2026_12_16, savvy_use
R = [
 ("AutoGUI/AutoGUI-v1-702k","HF","gui-agent-trajectories","CC-BY-4.0","commercial-ok",681,"Grounder/planner SFT; 702k GUI steps across OSes"),
 ("HongxinLi/AutoGUI-v1-zip","HF","gui-agent-trajectories","CC (check card)","check",218,"Raw AutoGUI archive"),
 ("MagmaAI/Magma-820K","HF","gui-agent-trajectories","MIT","commercial-ok",48,"Multimodal agent SFT incl. GUI grounding"),
 ("OpenGVLab/GUI-Odyssey","HF","gui-agent-trajectories","CC-BY-4.0","commercial-ok",33367,"Cross-app phone trajectories"),
 ("ONE-Lab/GUI-World","HF","gui-agent-trajectories","check card","check",28987,"GUI world-model data"),
 ("vyokky/GUI-360","HF","gui-agent-trajectories","MIT","commercial-ok",25533,"GUI-360 dataset (OpenReview JLEneHy8qC)"),
 ("UI-MOPD/Uni-GUI-Desktop-1","HF","gui-agent-trajectories","Apache-2.0","commercial-ok",41924,"Desktop GUI SFT"),
 ("UI-MOPD/Uni-GUI-Desktop-2","HF","gui-agent-trajectories","Apache-2.0","commercial-ok",28554,"Desktop GUI SFT (second release)"),
 ("UI-MOPD/Uni-GUI-OpenCUA","HF","gui-agent-trajectories","Apache-2.0","commercial-ok",17823,"OpenCUA-derived trajectories"),
 ("Aria-UI/Aria-UI_Data","HF","gui-grounding","Apache-2.0","commercial-ok",2820,"Grounding SFT (Aria-UI paper)"),
 ("Aria-UI/Aria-UI_Context-aware_Data","HF","gui-grounding","Apache-2.0","commercial-ok",430,"Context-aware grounding"),
 ("Yuxiang007/AMEX","HF","gui-grounding","CC-BY-4.0","commercial-ok",3340,"Android multi-annotation grounding (30 likes)"),
 ("zonghanHZH/AMEX-8k","HF","gui-grounding","Apache-2.0","commercial-ok",8521,"AMEX Apache subset"),
 ("xlangai/AgentNet","HF","gui-agent-trajectories","MIT","commercial-ok",26598,"Human GUI trajectories (OpenCUA collection)"),
 ("xlangai/AgentNetBench","HF","gui-agent-eval","check card","check",715,"AgentNet benchmark"),
 ("markov-ai/computer-use-large","HF","computer-use-video","CC-BY-4.0","commercial-ok",53906,"Computer-use trajectory video/data"),
 ("markov-ai/computer-use","HF","computer-use-video","CC-BY-NC-4.0","research-only",1148,"NC variant"),
 ("anaisleila/computer-use-data-psai","HF","computer-use-data","MIT","commercial-ok",20830,"Computer-use data"),
 ("beacon-gui/BEACON-Dataset","HF","gui-agent-trajectories","CC-BY-NC-4.0","research-only",22861,"GUI agent data (NC)"),
 ("ShaofantuoshuzhengzhiSha/GUIGuard-Bench","HF","gui-safety-eval","CC-BY-NC-4.0","research-only",16832,"GUI safety benchmark"),
 ("9211sun/GUI-Xplore","HF","gui-agent-trajectories","CC-BY-4.0","commercial-ok",15631,"GUI exploration data"),
 ("Voxel51/FiftyOne-GUI-Grounding-Train","HF","gui-grounding","Apache-2.0","commercial-ok",1574,"Grounding train set"),
 ("Voxel51/FiftyOne-GUI-Grounding-Train-with-Synthetic","HF","gui-grounding","Apache-2.0","commercial-ok",3343,"Grounding + synthetic"),
 ("Miaosen/Grounding-Anything-GUI","HF","gui-grounding","Apache-2.0","commercial-ok",92,"General GUI grounding"),
 ("osunlp/UGround-V1-Data","HF","gui-grounding","CC-BY-NC-SA-4.0","research-only",6772,"UGround data (NC-SA; research only)"),
 ("OS-Copilot/OS-Atlas-data","HF","gui-grounding","Apache-2.0","commercial-ok",26584,"OS-Atlas 13M grounding pretrain"),
 ("likaixin/ScreenSpot-Pro","HF","gui-grounding-eval","MIT","commercial-ok",31938,"Professional high-res grounding eval"),
 ("OS-Copilot/ScreenSpot-v2","HF","gui-grounding-eval","Apache-2.0","commercial-ok",7301,"Grounding eval"),
 ("leosltl/Android-Control","HF","phone-agent-trajectories","Apache-2.0","commercial-ok",1494,"AndroidControl"),
 ("leosltl/Android-in-the-Wild","HF","phone-agent-trajectories","CC-BY-4.0","commercial-ok",8240,"AITW human demonstrations"),
 ("microsoft/WebTailBench","HF","web-agent-eval","MIT","commercial-ok",440,"Web tasks + rubrics"),
 ("ServiceNow/WorkArena-Instances","HF","enterprise-agent-eval","check card","check",45297,"ServiceNow tasks"),
 ("https://huggingface.co/datasets/ServiceNow/VideoCUA","HF","computer-use-video","check card","check","","CUA-Suite human video demos"),
 ("xlangai/osworld_v2_tasks","HF","desktop-agent-eval","Apache-2.0","commercial-ok",164585,"OSWorld 2.1 tasks"),
 ("JY-Young/RiOSWorld","HF","cua-risk-eval","Apache-2.0","commercial-ok",1223,"492 risky CUA tasks + trajectories"),
 ("https://github.com/tml-epfl/os-harm","GitHub","cua-safety-eval","Apache-2.0 (repo); eval-only request","eval-only","","150 safety tasks + human annotations; DO NOT TRAIN"),
 ("https://github.com/ryoungj/toolemu","GitHub","agent-risk-toolkit","Apache-2.0","commercial-ok","","36 toolkits/311 tools/144 cases"),
 ("https://github.com/ethz-spylab/agentdojo","GitHub","prompt-injection-eval","MIT","commercial-ok","","Injection attacks/defenses"),
 ("https://github.com/Khang-9966/Computer-Browser-Phone-Use-Agent-Datasets","GitHub","dataset-index","none","check",143,"Master index of CUA datasets"),
]
with OUT.open("w",newline="",encoding="utf-8") as fh:
    w=csv.writer(fh)
    w.writerow(["dataset","source","family","license","license_class","downloads_or_stars_2026_12_16","savvy_use"])
    w.writerows(R)
rows=list(csv.reader(OUT.open(encoding="utf-8")))
assert all(len(r)==7 for r in rows)
print(f"wrote {OUT} rows={len(rows)-1}")
