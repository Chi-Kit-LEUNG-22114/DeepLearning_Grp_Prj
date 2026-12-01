#!/usr/bin/env python3
import argparse,subprocess,sys
from pathlib import Path
SCRIPTS=["01_validate_raw_data.py","02_encode_images.py","03_encode_text.py","04_encode_comments.py","05_build_post_vectors.py","06_pool_brand_weeks.py","07_fit_feature_reducers.py","08_build_weekly_vectors.py","09_build_supervised_dataset.py","10_validate_features.py"]
def main():
 root=Path(__file__).resolve().parent
 p=argparse.ArgumentParser();p.add_argument("--pipeline",default=str(root/"config/pipeline.yaml"));p.add_argument("--sources",default=str(root/"config/sources.yaml"))
 p.add_argument("--input-json",help="Override project.input_json, e.g. ../embedding_json_package/build_embedding_input_dense.json")
 a=p.parse_args()
 pipeline=Path(a.pipeline).resolve();sources=Path(a.sources).resolve()
 input_json=str(Path(a.input_json).resolve()) if a.input_json else None
 for n,s in enumerate(SCRIPTS,1):
   script=root/s
   if s.startswith("01_"):
     cmd=[sys.executable,str(script),"--pipeline",str(pipeline),"--sources",str(sources)]+(["--input-json",input_json] if input_json else [])
   else:
     cmd=[sys.executable,str(script),"--config",str(pipeline)]
   print(f"[{n}/{len(SCRIPTS)}] RUN",*cmd,flush=True);subprocess.run(cmd,check=True,cwd=root)
 print("Done. Joint [y, x] table: output/dataset/brand_week_dataset.parquet (+ dataset_manifest.json)")
if __name__=="__main__":main()
