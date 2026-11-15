# Alternative names to "Jarvis" for the wake word and speech-to-text

Research notes, 2026-11-11. No code or settings were changed for this.

## How it works now

- **Wake word:** openWakeWord 0.6.0 on ONNX, with the stock pretrained `hey_jarvis` model
  (`hey_jarvis_v0.1.onnx`, downloaded by `download_models`). It was not custom-trained. The
  model name is a constant, `MODEL = "hey_jarvis"`, in `jarvis/wakeword.py`, not a setting. The
  only setting is `WAKE_THRESHOLD` (default 0.5, on the Panel's Listening page).
- **STT:** faster-whisper `large-v3-turbo` on the RTX 3060 (float16), `beam_size=1`, VAD on,
  and `hotwords="Jarvis"` in `jarvis/stt.py` to push Whisper towards spelling the name right.
- **Vosk** (`vosk-model-small-en-us-0.15`) runs with a fixed grammar while Jarvis talks, to
  catch "stop", "cancel", "Jarvis stop" and the like. Whisper then confirms what it heard.
- **A custom wake word exists** in the gitignored `private/` extras.
- **The name is written into the code in many places**, not only the model: `_WAKE_ONLY`,
  `_ADDRESSED`, `_FILLER` and the other regexes in `jarvis/voice.py` (93 mentions), the Vosk
  stop phrases and alarm decoys, `alarms.py` (21), `learn.py` (19), `routines.py` (12), the
  `llm.py` system prompt ("You are Jarvis..."), and the Spotify speaker name.
- **Mishearings already corrected:** none for the name itself, since `hotwords` handles it. The
  report phrases are matched loosely ("Ghostwake", "Felswake", "False wave", "Mr. Wake"), and the
  private extras have a small table for contact names.

### What the logs show (service journal, 2026-10-20 to 2026-11-11)

- **461 wakes.** 68 had no request after them (about 15%). 63 were only the wake word, mostly
  someone saying it again. 33 were ignored because they happened during an alert, i.e. Jarvis
  heard its own voice saying "Jarvis". 10 were "Hey Jarvis" said over Jarvis to interrupt it.
- **Whisper gets the name right.** Across 691 logged requests it wrote "Jarvis" 180 times,
  "Jervis" once and "Jairus" once. So the current name has essentially no STT problem.
- **11 reports saved from the Panel or by voice** in `data/reports/`: 8 false wakes and 3
  missed. The false wakes had peak scores of 0.53 to 0.99, and 3 of them were at 0.9 or above,
  which no threshold can fix. Transcribing the saved clips (not played) showed these causes: 2
  were TV or video audio (one a product ad, where Whisper heard "Charts..." at the trigger
  point), 2 were conversation in the room, and 3 had no clear speech before the wake. The missed
  wakes peaked at only 0.07 to 0.21, so the model didn't recognise those at all.
- There are also 626 `stop-listen-*.wav` clips. They come from the stop listener, not the wake
  word.

Takeaway: "Hey Jarvis" is already a strong wake phrase. It has 3 syllables, the stock model is
well trained, and Whisper transcribes it reliably. Most of its false wakes come from TV and
speech in the room scoring close to 1.0. A rename only helps if the new phrase is *more* unusual
than "Jarvis" **and** has a model as good as the stock one. Hardly any phrase meets both.

## What makes a good name here

- **A stock openWakeWord model is a big advantage.** Stock models were trained on roughly 30,000
  hours of negative audio, aiming for under 5% false rejects and under 0.5 false accepts per
  hour. A model from the automatic training notebook uses the 2,000-hour feature set and is
  usually weaker until it's tuned. The stock models are `alexa`, `hey_mycroft`, `hey_jarvis` and
  `hey_rhasspy`, plus `timer` and `weather`, which are intent phrases rather than names.
  Community-trained openWakeWord models (the Home Assistant wakewords collection on GitHub,
  `fwartner/home-assistant-wakewords-collection`) include `alfred`, `hey_friday`, `computer`,
  `ok_computer`, `hal`, `winston`, `barclay`, `andromeda` and `jupiter`. They come from the
  quick Colab, and their quality varies and isn't documented.
- **3 or more syllables, with "hey" counted,** and a sound sequence that ordinary speech rarely
  produces.
- **A real, reasonably common name or word,** so Whisper spells it right. Made-up words get
  "corrected" into real ones.
- **Not a phone or speaker assistant** (Alexa, Siri, Hey Google / OK Google, Cortana, Bixby). Any
  phone, Echo, ad or video that says them would wake Jarvis, and saying them to Jarvis would
  wake the owner's phone. "Hey Siri" already turned up once in Jarvis's transcripts.

## Ranked alternatives

Syllables are for the whole phrase, "hey" included. "False-wake risk" covers everyday speech, TV
and roommates, judged against this household's logs (sports and fantasy-draft talk, videos, an
EE student's coursework vocabulary).

| # | Phrase | openWakeWord model | Syl. | Distinctness | False-wake risk | Whisper / Vosk | Butler persona |
|---|--------|--------------------|------|--------------|-----------------|----------------|----------------|
| 1 | **Hey Mycroft** | **Stock** (`hey_mycroft`), no training | 3 | High: /maɪkrɒft/ is rare | Low; mainly Sherlock on TV | Good with `hotwords`; likely slips: "Microsoft", "Minecraft", "my craft" | Very good: Mycroft Holmes, the British civil servant. Mycroft AI (an open-source assistant) is defunct, so no phone clash |
| 2 | **Hey Sebastian** | Custom (it's the notebook's own example phrase) | 4 | High: long, with an unusual "-bastian" | Low, unless someone nearby is called Sebastian | Excellent: a common name | Excellent: the classic butler name |
| 3 | **Hey Archibald** | Custom | 4 | High | Very low | Very good; possibly "Archie bald" | Excellent: old-school British |
| 4 | **Hey Winston** | Community `winston`, or custom | 3 | Medium-high | Low to medium: Churchill on documentaries, people called Winston | Excellent | Very good: British, dignified |
| 5 | **Hey Alfred** | Community `alfred`, or custom | 3 | Medium | Medium: Batman films, people called Alfred | Excellent | Excellent: Bruce Wayne's butler |
| 6 | **Hey Athena** | Custom | 4 | High | Low: mythology documentaries | Very good | Good: wise assistant, though not a butler |
| 7 | **Hey Pennyworth** | Custom | 4 | High | Very low | Fair: may split into "penny worth" or "penny's worth"; needs a regex fix | Excellent: Alfred's surname, a deep cut |
| 8 | **Hey Jeeves** | Custom | 2 | Low: short, and "-eeves" sounds like "sleeves", "Steve's", "leaves" | Medium | Good, but "Steve's" and "G's" are possible | Excellent: the archetypal butler |
| 9 | **Hey Edith** | Custom | 3 | Medium | Medium: "hey, edit..." when talking about code or documents | Risky: "edit" vs "Edith" | Good: Stark's AI glasses |
| 10 | **Hey Orion** | Custom | 4 | Medium-high | Low to medium: space documentaries, the Orion spacecraft in news | Good; possibly "O'Ryan" | Fair: a star, not a person |
| 11 | **Hey Friday** | Community `hey_friday`, or custom | 3 | Low: an everyday word | **High**: "hey, Friday works", "see you Friday", the TV | Excellent | Very good: Stark's second AI |
| 12 | **Hey Nova** | Custom | 3 | Medium | Medium to high: Nova Scotia comes up a lot in Canadian news, plus Chevy Nova, bossa nova | Excellent | Fair |
| 13 | **Hey Rhasspy** | **Stock** (`hey_rhasspy`) | 3 | High | Very low | **Poor**: a made-up word that Whisper turns into "Raspy" or "Rhaspy"; needs regex fixes everywhere | Poor: it's a software project's name |
| 14 | **Hey Atlas** | Custom | 3 | Low to medium | **High**: "at last", "atlas" in maps and anatomy | Good, but "at last" collides | Fair |
| 15 | **Computer** | Community `computer` or `ok_computer` | 3 | Low | **Very high** for an EE student: lectures, calls, labs | Excellent | Poor: Star Trek ship computer, not a butler |

**Considered and not recommended:**
- **Karen:** a common name and a meme, with high false-wake risk. It doesn't fit the persona (Plankton's computer).
- **Hal:** one syllable, and sounds like "how", "hall" and "hell". It's a creepy persona.
- **Vision:** "computer vision" turns up in EE coursework.
- **Ultron:** a villain. Whisper writes "Ultra".
- **Alexa:** stock model, but it collides with Echo devices.
- **Siri, Cortana, Hey Google, Bixby:** phone collisions as above, and none has a stock openWakeWord model except Alexa.

## Top 3: what switching would take

These apply to all three:
- **Model name.** Add a setting such as `WAKE_MODEL` in `jarvis/config.py` and `jarvis/settings.py`, and use it in place of the `MODEL` constant in `jarvis/wakeword.py`. For a custom model, `Model(wakeword_models=["models/<name>.onnx"])` works, and the prediction key is the file's stem.
- **Hard-coded name.** Change the name in `voice.py`: `_WAKE_ONLY`, `_ADDRESSED`, `_FILLER`, `_CANCEL_END`, `_TASK`, `_TEXT_WHO`, the Vosk stop phrases ("jarvis stop", ...), `_ALARM_DECOYS`, and the own-name echo check (`"jarvis" in _word_list(reply)`). Also change it in `alarms.py`, `routines.py`, `learn.py`, the "listening for 'Hey Jarvis'" log line, and `hotwords` in `stt.py`.
- **Persona name, if it changes too.** The `llm.py` system prompt, the Spotify speaker name and the README. Changing only the wake phrase and keeping "Jarvis" as the persona is also possible.
- **Keep the own-voice guard.** The new name should be one the replies never say, which is the reason for the 33 ignored wakes during alerts.
- **Restart and re-tune.** Restart the service, then tune `WAKE_THRESHOLD` with `python -m jarvis.wakeword` and the Panel's false-wake and missed-wake reports.

### 1. Hey Mycroft (no training)

- **Model:** `hey_mycroft` is a stock openWakeWord model, and `download_models(["hey_mycroft"])` fetches it the same way as `hey_jarvis`. Swapping the model is a one-line change, or one setting once `WAKE_MODEL` exists. It's the only option on this list with a model of the same quality as the current one.
- **STT:** `hotwords="Mycroft"`. Allow for the likely slips in the regexes, e.g. `my ?croft|mike ?croft|microsoft|minecraft`. "Minecraft" and "Microsoft" are real words, so match them only at the start of an utterance or in place of the name, never anywhere in a request. Do the same for the Vosk stop grammar ("mycroft stop").
- **Test first.** It can be run side by side before committing: load both models in `Model(...)` and log the `hey_mycroft` scores for a few days while "Hey Jarvis" still does the waking.

### 2. Hey Sebastian (custom training)

- **Training:** openWakeWord's `notebooks/automatic_model_training.ipynb`, which runs on Linux only. Piper (`piper-sample-generator`, `en_US-libritts_r-medium`) generates synthetic clips of the phrase. These are mixed with MIT room impulse responses, AudioSet and FMA background audio, and trained against precomputed negative features: the ACAV100M 2,000-hour file is **17.3 GB**, and the false-positive validation set is 185 MB.
- **Settings:** in `examples/custom_model.yml`, set `target_phrase: ["hey sebastian"]`. The config recommends at least 20,000 positive samples, often 100,000+, so use far more than the notebook's 1,000-sample demo. Put sound-alikes in `custom_negative_phrases`, e.g. "hey, Sabastian", "hey, bastion", "Sebastian Vettel".
- **Where to run it:** it can run locally on hyde's RTX 3060 (stop Jarvis first, since Whisper holds GPU memory) or on a free Colab T4. Generating clips takes about 10 minutes per thousand on a T4, and training takes about an hour or more.
- **Validation:** check it against the notebook's validation set and against this room's audio (the saved reports in `data/reports/`) before switching.
- **Voice check:** optionally add an openWakeWord *custom verifier* trained on a few clips of the owner's voice, to cut false wakes from TV and roommates.
- **STT:** `hotwords="Sebastian"`. Whisper spells it reliably, so only the regexes need the new name, plus maybe "Sabastian".

### 3. Hey Archibald (custom training)

- **Training:** the same pipeline as Sebastian, with `target_phrase: ["hey archibald"]` and negatives like "hey, Archie", "Archie bald" and "archive".
- **STT:** `hotwords="Archibald"`. Match `archi ?bald|archie ?bald` in the regexes. It's very rare in everyday speech, so it should have the lowest false-wake rate of the three.

**Fallbacks if training is unwanted:** **Hey Winston** or **Hey Alfred** have community models, which you'd drop into `models/` and point `WAKE_MODEL` at. Test them for a week against the reports before trusting them, since their training quality is unknown. If false wakes are the real complaint, the alternative to renaming is to keep `hey_jarvis` and add a custom verifier model for the owner's voice. That targets the TV and roommate wakes directly, and none of the code that uses the name has to change.
