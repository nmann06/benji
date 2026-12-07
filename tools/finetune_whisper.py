"""LoRA fine-tune of Whisper on the owner's corrected clips, then a CTranslate2 model for
faster-whisper. Benji never runs this: run it by hand once the Improve page shows a few hundred
clips in data/stt-dataset/ (benji/panel/corrections.py puts them there).

Needs its own venv: torch and peft are big, and Benji's .venv has neither.
    python3 -m venv ~/benji/.venv-finetune
    ~/benji/.venv-finetune/bin/pip install torch --index-url https://download.pytorch.org/whl/cu124
    ~/benji/.venv-finetune/bin/pip install transformers peft ctranslate2 numpy

Stop Benji while it trains: its Whisper holds about 2 GB of the 6 GB GPU.
    systemctl --user stop benji
    ~/benji/.venv-finetune/bin/python ~/benji/tools/finetune_whisper.py
    systemctl --user start benji
large-v3-turbo in fp16, LoRA on the attention's q and v projections (encoder and decoder), one
clip at a time with gradient checkpointing: about 4 GB. --dry-run checks the data without torch.

What it does:
  1. holds out a tenth of the clips (at least one) and measures the base model's word error
     rate (WER) on them;
  2. trains LoRA adapters on the rest;
  3. measures WER on the held-out clips again, printing each before and after;
  4. merges the adapters into the model and saves it (models/whisper-ft/hf);
  5. converts that to CTranslate2 float16 (models/whisper-ft/ct2), as
     ct2-transformers-converter --model models/whisper-ft/hf --output_dir models/whisper-ft/ct2
         --quantization float16 --copy_files tokenizer.json preprocessor_config.json
     would. faster-whisper needs both copied files (preprocessor_config.json says 128 mel bins).
To use it, set Whisper model on the Settings page to /home/nate/benji/models/whisper-ft/ct2
(WHISPER_MODEL takes a path) and restart Benji. Keep it only if held-out WER fell and everyday
requests still come through as well; set it back to large-v3-turbo otherwise.
"""

import argparse
import json
import random
import re
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATASET = ROOT / "data" / "stt-dataset"
OUT = ROOT / "models" / "whisper-ft"
BASE = "openai/whisper-large-v3-turbo"  # the weights Benji's faster-whisper model was made from
SAMPLE_RATE = 16000


def load(dataset):
    """[(path, text)] from dataset/metadata.jsonl, for the clips that are there."""
    rows = []
    for line in (dataset / "metadata.jsonl").read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        path = dataset / row.get("file_name", "")
        if row.get("text") and path.is_file():
            rows.append((path, row["text"]))
    return rows


def split(rows, held_out=0.1, seed=0):
    """(train, test): a tenth held out, at least one, the same every run."""
    rows = sorted(rows)
    random.Random(seed).shuffle(rows)
    n = max(1, round(len(rows) * held_out)) if len(rows) > 1 else 0
    return rows[n:], rows[:n]


def words(text):
    return re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split()


def wer(pairs):
    """Word error rate over [(reference, hypothesis)]: edits / reference words."""
    edits = total = 0
    for ref, hyp in pairs:
        r, h = words(ref), words(hyp)
        row = list(range(len(h) + 1))
        for i, rw in enumerate(r, 1):
            prev, row[0] = row[0], i
            for j, hw in enumerate(h, 1):
                prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (rw != hw))
        edits += row[-1]
        total += len(r)
    return edits / max(total, 1)


def audio(path):
    import numpy as np
    with wave.open(str(path), "rb") as w:
        if w.getframerate() != SAMPLE_RATE or w.getnchannels() != 1:
            raise ValueError(f"{path} isn't 16 kHz mono")
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768


def transcribe(model, processor, rows, device):
    import torch
    said = []
    model.eval()
    for path, _ in rows:
        features = processor.feature_extractor(audio(path), sampling_rate=SAMPLE_RATE,
                                               return_tensors="pt").input_features
        features = features.to(device, torch.float16)
        with torch.no_grad(), torch.autocast("cuda", dtype=torch.float16):
            ids = model.generate(input_features=features, language="en", task="transcribe",
                                 max_new_tokens=128)
        said.append(processor.batch_decode(ids, skip_special_tokens=True)[0].strip())
    return said


def train(args, rows):
    import torch
    from peft import LoraConfig, get_peft_model
    from transformers import WhisperForConditionalGeneration, WhisperProcessor

    device = "cuda"
    processor = WhisperProcessor.from_pretrained(args.base)
    processor.tokenizer.set_prefix_tokens(language="english", task="transcribe",
                                          predict_timestamps=False)
    model = WhisperForConditionalGeneration.from_pretrained(args.base, dtype=torch.float16)
    model.config.use_cache = False
    model.to(device)
    train_rows, test_rows = split(rows)
    print(f"{len(train_rows)} clips to train on, {len(test_rows)} held out")

    before = transcribe(model, processor, test_rows, device)
    print(f"held-out WER before: {wer([(t, s) for (_, t), s in zip(test_rows, before)]):.1%}")

    model.gradient_checkpointing_enable()
    # The encoder's input (mel features) has no grad, so checkpointing would drop the LoRA
    # gradients there: make its first layer's output need one.
    model.model.encoder.conv1.register_forward_hook(lambda m, i, out: out.requires_grad_(True))
    model = get_peft_model(model, LoraConfig(r=args.rank, lora_alpha=args.rank * 2,
                                             lora_dropout=0.05,
                                             target_modules=["q_proj", "v_proj"]))
    for p in model.parameters():
        if p.requires_grad:
            p.data = p.data.float()  # fp32 adapters; the frozen model stays fp16
    model.print_trainable_parameters()

    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.01)
    scaler = torch.amp.GradScaler("cuda")
    start = model.config.decoder_start_token_id
    steps = 0
    for epoch in range(args.epochs):
        model.train()
        random.Random(epoch).shuffle(train_rows)
        total = 0.0
        for n, (path, text) in enumerate(train_rows, 1):
            features = processor.feature_extractor(audio(path), sampling_rate=SAMPLE_RATE,
                                                   return_tensors="pt").input_features
            features = features.to(device, torch.float16)
            labels = processor.tokenizer(text, return_tensors="pt").input_ids
            if labels[0, 0] == start:  # the model puts the start token back itself
                labels = labels[:, 1:]
            with torch.autocast("cuda", dtype=torch.float16):
                loss = model(input_features=features, labels=labels.to(device)).loss
            scaler.scale(loss / args.accumulate).backward()
            total += loss.item()
            if n % args.accumulate == 0 or n == len(train_rows):
                scaler.unscale_(optimizer)
                torch.nn.utils.clip_grad_norm_(params, 1.0)
                scaler.step(optimizer)
                scaler.update()
                optimizer.zero_grad(set_to_none=True)
                steps += 1
        print(f"epoch {epoch + 1}: loss {total / max(len(train_rows), 1):.3f}, "
              f"{torch.cuda.max_memory_allocated() / 2**30:.1f} GB at most")

    model.config.use_cache = True
    after = transcribe(model, processor, test_rows, device)
    for (_, text), b, a in zip(test_rows, before, after):
        print(f"  said {text!r}\n    before {b!r}\n    after  {a!r}")
    print(f"held-out WER after: {wer([(t, s) for (_, t), s in zip(test_rows, after)]):.1%}")

    merged = model.merge_and_unload().half()
    hf = args.out / "hf"
    merged.save_pretrained(hf, safe_serialization=True)
    processor.save_pretrained(hf)
    print(f"saved {hf}")
    return hf


def convert(hf, out):
    """hf (a Transformers Whisper) as a CTranslate2 float16 model in out, for faster-whisper."""
    from ctranslate2.converters import TransformersConverter
    TransformersConverter(str(hf), copy_files=["tokenizer.json", "preprocessor_config.json"]
                          ).convert(str(out), quantization="float16", force=True)
    print(f"converted: set Whisper model to {out} on the Settings page and restart Benji")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--base", default=BASE)
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--rank", type=int, default=16)
    parser.add_argument("--accumulate", type=int, default=8, help="clips per optimizer step")
    parser.add_argument("--dry-run", action="store_true", help="check the data and stop")
    args = parser.parse_args(argv)

    rows = load(args.dataset)
    seconds = sum(len(audio(p)) for p, _ in rows) / SAMPLE_RATE if rows else 0
    train_rows, test_rows = split(rows)
    print(f"{len(rows)} clips ({seconds / 60:.1f} min): {len(train_rows)} to train on, "
          f"{len(test_rows)} held out")
    if args.dry_run:
        return 0
    if len(rows) < 20:
        print("Too few clips to learn anything yet; a few hundred is worth a try.")
        return 1
    convert(train(args, rows), args.out / "ct2")
    return 0


if __name__ == "__main__":
    sys.exit(main())
