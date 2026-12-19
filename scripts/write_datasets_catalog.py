"""Write catalogs/datasets.csv from curated verified rows (HF/GitHub API, 2026-12-16)."""
import csv, pathlib, sys
sys.stdout.reconfigure(encoding="utf-8")
OUT = pathlib.Path(r"D:\Programs\Capy\workspace\savvy\catalogs\datasets.csv")
OUT.parent.mkdir(parents=True, exist_ok=True)

# dataset, source, family, license, downloads, savvy_use, url, notes
ROWS = [
    ("likaixin/ScreenSpot-Pro", "HF", "grounding-eval", "MIT", 31938, "Phase0 grounder eval (pro high-res)", "https://huggingface.co/datasets/likaixin/ScreenSpot-Pro", "Highest-value grounding gate; professional apps"),
    ("OS-Copilot/ScreenSpot-v2", "HF", "grounding-eval", "Apache-2.0", 7301, "Phase0 grounder eval", "https://huggingface.co/datasets/OS-Copilot/ScreenSpot-v2", "UI-TARS reports 94.2 class on V2"),
    ("bevaya/ScreenSpot", "HF", "grounding-eval", "Apache-2.0", 2774, "Phase0 mirror of ScreenSpot", "https://huggingface.co/datasets/bevaya/ScreenSpot", "Use canonical only if mirror verified"),
    ("OS-Copilot/OS-Atlas-data", "HF", "grounding-train", "Apache-2.0", 26584, "Conditional grounder LoRA data (Phase4)", "https://huggingface.co/datasets/OS-Copilot/OS-Atlas-data", "Shared substrate (GUI-Actor-Verifier trains on it)"),
    ("osunlp/UGround-V1-Data", "HF", "grounding-train", "CC-BY-NC-SA-4.0", 6772, "EXCLUDE from commercial training", "https://huggingface.co/datasets/osunlp/UGround-V1-Data", "Non-commercial + share-alike trap"),
    ("zonghanHZH/UGround-V1-8k", "HF", "grounding-train", "Apache-2.0", 8106, "Apache subset alternative for LoRA", "https://huggingface.co/datasets/zonghanHZH/UGround-V1-8k", "Verify provenance vs NC original before use"),
    ("Writer/omniact", "HF", "grounding-train", "MIT", 2083, "Desktop grounding train/eval", "https://huggingface.co/datasets/Writer/omniact", "OmniACT web+desktop instructions"),
    ("InfiX-ai/omniact_grounding_filtered", "HF", "grounding-train", "MIT", 432, "Filtered grounding subset", "https://huggingface.co/datasets/InfiX-ai/omniact_grounding_filtered", ""),
    ("xlangai/osworld_v2_tasks", "HF", "desktop-eval", "Apache-2.0", 164585, "Phase0 OSWorld 2.1 long-horizon eval", "https://huggingface.co/datasets/xlangai/osworld_v2_tasks", "Skydive also measured on OSWorld 2.1"),
    ("xlangai/ubuntu_osworld_file_cache", "HF", "desktop-eval-infra", "Apache-2.0", 800325, "OSWorld VM file cache (infra not training)", "https://huggingface.co/datasets/xlangai/ubuntu_osworld_file_cache", "Modal sandbox prep"),
    ("xlangai/windows_osworld_file_cache", "HF", "desktop-eval-infra", "Apache-2.0", 4187, "Windows VM file cache", "https://huggingface.co/datasets/xlangai/windows_osworld_file_cache", "Savvy Windows-first path"),
    ("MMInstruction/OSWorld-G", "HF", "grounding-train", "check card", 1855, "Grounding synthesis train", "https://huggingface.co/datasets/MMInstruction/OSWorld-G", "UI decomposition/synthesis (NeurIPS25)"),
    ("xlang-ai/OSWorld", "GitHub", "desktop-eval", "Apache-2.0", 3309, "OSWorld harness + tasks (3309 stars)", "https://github.com/xlang-ai/OSWorld", "Ground-truth getters pattern for Savvy verifiers"),
    ("leosltl/Android-Control", "HF", "phone-train", "Apache-2.0", 1494, "Phone trajectory training (conditional LoRA)", "https://huggingface.co/datasets/leosltl/Android-Control", "Parsed variants also on HF (ckg/*)"),
    ("leosltl/Android-in-the-Wild", "HF", "phone-train", "CC-BY-4.0", 8240, "Large real phone interaction corpus", "https://huggingface.co/datasets/leosltl/Android-in-the-Wild", "AITW human demonstrations"),
    ("OpenGVLab/GUI-Odyssey", "HF", "phone-train", "CC-BY-4.0", 33367, "Cross-app phone trajectories", "https://huggingface.co/datasets/OpenGVLab/GUI-Odyssey", "Cross-app generalization focus"),
    ("google-research/android_world", "GitHub", "phone-eval", "Apache-2.0", 1049, "AndroidWorld env+benchmark (1049 stars)", "https://github.com/google-research/android_world", "Phase0 phone suite; UI-TARS AndroidWorld 64.2 ref"),
    ("SeerRay-Lab/Android-World-Eval", "HF", "phone-eval", "MIT", 533, "AndroidWorld eval artifacts", "https://huggingface.co/datasets/SeerRay-Lab/Android-World-Eval", ""),
    ("tmpstorage/androidworld-cleaned-v2", "HF", "phone-eval", "check card", 7663, "Cleaned AndroidWorld tasks mirror", "https://huggingface.co/datasets/tmpstorage/androidworld-cleaned-v2", "Verify against upstream"),
    ("ServiceNow/WorkArena-Instances", "HF", "enterprise-eval", "check card", 45297, "Phase0 WorkArena enterprise eval", "https://huggingface.co/datasets/ServiceNow/WorkArena-Instances", "ServiceNow knowledge-work tasks"),
    ("osunlp/Mind2Web", "HF", "web-train", "CC-BY-4.0", 12821, "Web trajectory training", "https://huggingface.co/datasets/osunlp/Mind2Web", "Text-only original"),
    ("osunlp/Multimodal-Mind2Web", "HF", "web-train", "openrail (check)", 13550, "Multimodal web training", "https://huggingface.co/datasets/osunlp/Multimodal-Mind2Web", "Screenshot variant"),
    ("web-arena-x/webarena", "GitHub", "web-eval", "Apache-2.0", 1658, "WebArena harness (1658 stars)", "https://github.com/web-arena-x/WebArena", "Self-hosted web envs"),
    ("microsoft/WebTailBench", "HF", "web-eval", "MIT", 440, "WebTailBench process+outcome eval", "https://huggingface.co/datasets/microsoft/WebTailBench", "609 tasks + rubrics; Fara harness"),
    ("markov-ai/computer-use-large", "HF", "trajectory-train", "CC-BY-4.0", 53906, "Video trajectory pretrain candidate", "https://huggingface.co/datasets/markov-ai/computer-use-large", "Robotics/video-classification tags; audit schema first"),
    ("anaisleila/computer-use-data-psai", "HF", "trajectory-train", "check card", 20830, "RL trajectory candidate", "https://huggingface.co/datasets/anaisleila/computer-use-data-psai", "License check card before use"),
    ("gui-wm/agentnet-success-v1", "HF", "decider-bootstrap", "Apache-2.0", 1261, "Decider step_done positives (seed labels)", "https://huggingface.co/datasets/gui-wm/agentnet-success-v1", "Success trajectories"),
    ("gui-wm/agentnet-partial-and-fail-v1", "HF", "decider-bootstrap", "Apache-2.0", 660, "Decider step_done/risk negatives (seed labels)", "https://huggingface.co/datasets/gui-wm/agentnet-partial-and-fail-v1", "Failures are the valuable half for decider"),
    ("microsoft/CUAVerifierBench", "HF", "verifier-eval", "MIT", 914, "Verifier-vs-human agreement eval", "https://huggingface.co/datasets/microsoft/CUAVerifierBench", "260 trajectories human-labelled (Fara)"),
    ("GUIAgent/Magic-RICH", "HF", "grounding-train", "Apache-2.0", 181, "GUI-Owl rich grounding train", "https://huggingface.co/datasets/GUIAgent/Magic-RICH", ""),
    ("UI-MOPD/Uni-GUI-OpenCUA", "HF", "trajectory-train", "Apache-2.0", 17823, "OpenCUA-derived trajectory training", "https://huggingface.co/datasets/UI-MOPD/Uni-GUI-OpenCUA", "OpenCUA annotations lineage"),
    ("cua-lite/OpenCUA", "HF", "trajectory-train", "license:other (check)", 4415, "OpenCUA alt mirror", "https://huggingface.co/datasets/cua-lite/OpenCUA", "Prefer Uni-GUI-OpenCUA (Apache tag)"),
    ("google/speech_commands", "HF", "voice-command", "CC-BY-4.0", 13772, "Wake/speech_for_me decider seed eval", "https://huggingface.co/datasets/google/speech_commands", "35 words; command classification"),
    ("Codec-SUPERB/fluent_speech_commands_synth", "HF", "voice-command", "check card", 736, "Intent commands (action/object/location)", "https://huggingface.co/datasets/Codec-SUPERB/fluent_speech_commands_synth", "Synthetic TTS variants"),
    ("openslr/librispeech_asr", "HF", "voice-eval", "CC-BY-4.0", 209251, "STT WER benchmark (local stack)", "https://huggingface.co/datasets/openslr/librispeech_asr", "ASR standard; CPU-feasible subset"),
    ("facebook/multilingual_librispeech", "HF", "voice-eval", "CC-BY-4.0", 58979, "Multilingual STT eval", "https://huggingface.co/datasets/facebook/multilingual_librispeech", ""),
    ("HKUDS/PhoneGo (evaluation/)", "GitHub", "phone-eval-seed", "MIT", 1543, "Phone task eval seeds + screen macros (in-repo)", "https://github.com/HKUDS/PhoneGo", "Sparse-audited clone: evaluation/ + app maps"),
    ("HKUDS/CLI-Anything harnesses", "GitHub", "cli-skill-seed", "Apache-2.0", 73970, "Generated CLI test suites as skill conformance seeds", "https://github.com/HKUDS/CLI-Anything", "2461 tests badge; SKILL.md per harness"),
]

with OUT.open("w", newline="", encoding="utf-8") as fh:
    w = csv.writer(fh)
    w.writerow(["dataset", "source", "family", "license", "downloads_or_stars", "savvy_use", "access_url", "notes"])
    w.writerows(ROWS)
rows = list(csv.reader(OUT.open(encoding="utf-8")))
assert all(len(r) == 8 for r in rows), "malformed csv"
print(f"wrote {OUT} data rows={len(rows)-1}")
