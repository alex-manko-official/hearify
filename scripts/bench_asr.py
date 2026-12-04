"""Бенчмарк ASR: RTF, время загрузки, RSS/VRAM.

python scripts/bench_asr.py tests/fixtures/sample_ru.oga
python scripts/bench_asr.py --model large-v3-turbo --device cuda --compute-type float16
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.asr.audio import probe_duration


def rss_mb() -> float:
    try:
        import psutil  # type: ignore

        return psutil.Process(os.getpid()).memory_info().rss / 1024 / 1024
    except ImportError:
        return 0.0


def vram_mb() -> float:
    try:
        import torch  # type: ignore

        return torch.cuda.memory_allocated() / 1024 / 1024
    except Exception:
        return 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("audio", nargs="?", default=str(ROOT / "tests" / "fixtures" / "sample_ru.mp3"))
    ap.add_argument("--model", default="small")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--compute-type", default="int8")
    ap.add_argument("--language", default=None)
    ap.add_argument("--beam", type=int, default=1)
    ap.add_argument("--repeat", type=int, default=1)
    args = ap.parse_args()

    from faster_whisper import WhisperModel

    path = Path(args.audio)
    if not path.exists():
        print(f"нет файла: {path}")
        return 2

    duration = probe_duration(path)
    print(f"файл: {path.name}, длительность: {duration:.1f} с")
    print(f"конфиг: model={args.model} device={args.device} compute={args.compute_type}")
    print(f"RSS до загрузки: {rss_mb():.0f} MB")

    t0 = time.monotonic()
    model = WhisperModel(
        args.model,
        device=args.device,
        compute_type=args.compute_type,
        download_root=str(ROOT / "models"),
    )
    load_s = time.monotonic() - t0
    print(f"загрузка модели: {load_s:.1f} с, RSS: {rss_mb():.0f} MB")

    for i in range(args.repeat):
        t0 = time.monotonic()
        segments, info = model.transcribe(
            str(path),
            beam_size=args.beam,
            language=args.language,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,
        )
        segs = list(segments)
        elapsed = time.monotonic() - t0
        text = " ".join(s.text.strip() for s in segs)
        rtf = elapsed / duration if duration else 0.0
        print(f"\n--- прогон {i + 1} ---")
        print(f"язык: {info.language} ({info.language_probability:.2f})")
        print(
            f"время: {elapsed:.2f} с, RTF: {rtf:.3f} (x{1 / rtf:.0f} быстрее реального времени)"
            if rtf
            else ""
        )
        print(f"сегментов: {len(segs)}, символов: {len(text)}")
        print(f"RSS: {rss_mb():.0f} MB, VRAM: {vram_mb():.0f} MB")
        print("\nТЕКСТ:")
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
