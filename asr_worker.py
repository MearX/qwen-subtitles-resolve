#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地识别 worker：由「千问字幕识别」插件用虚拟环境里的 Python 启动。
按段识别（每段处理完立刻输出一行 JSON，供插件界面实时显示），最后把完整结果写到 --out。

stdout 每行一个事件：
  {"event":"loading_model"} / {"event":"model_ready"} /
  {"event":"chunks","total":N,"duration":秒} /
  {"event":"chunk_start","i":1,"total":N,"offset":秒,"dur":秒} /
  {"event":"chunk_done","i":1,"total":N,"offset":秒,"dur":秒,"text":"..."} /
  {"event":"done","out":路径}
"""
import argparse
import json
import sys
import time


def emit(d):
    print(json.dumps(d, ensure_ascii=False), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--model", default="Qwen/Qwen3-ASR-1.7B")
    ap.add_argument("--context", default="")
    ap.add_argument("--language", default="")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    emit({"event": "loading_model"})
    from mlx_qwen3_asr.audio import load_audio_np
    from mlx_qwen3_asr.chunking import split_audio_into_chunks
    from mlx_qwen3_asr.session import Session

    sess = Session(a.model)
    emit({"event": "model_ready"})

    audio = load_audio_np(a.audio)
    sr = 16000
    chunks = split_audio_into_chunks(audio, sr=sr)
    emit({"event": "chunks", "total": len(chunks), "duration": float(len(audio)) / sr})

    texts, segments, chunk_items = [], [], []
    for i, (ca, off) in enumerate(chunks, 1):
        dur = float(len(ca)) / sr
        emit({"event": "chunk_start", "i": i, "total": len(chunks), "offset": float(off), "dur": dur})
        t0 = time.time()
        r = sess.transcribe(ca, context=a.context, language=a.language or None, return_timestamps=True)
        text = getattr(r, "text", "") or ""
        segs = getattr(r, "segments", None) or []
        for sg in segs:
            segments.append({"text": sg["text"], "start": float(sg["start"]) + off,
                             "end": float(sg["end"]) + off})
        texts.append(text)
        chunk_items.append({"text": text, "start": float(off), "end": float(off) + dur})
        emit({"event": "chunk_done", "i": i, "total": len(chunks), "offset": float(off),
              "dur": dur, "text": text, "sec": round(time.time() - t0, 1)})

    with open(a.out, "w", encoding="utf-8") as f:
        json.dump({"text": "".join(texts), "segments": segments, "chunks": chunk_items},
                  f, ensure_ascii=False)
    emit({"event": "done", "out": a.out})


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # 让插件能看到错误原因
        emit({"event": "error", "message": "%s: %s" % (type(ex).__name__, ex)})
        sys.exit(1)
