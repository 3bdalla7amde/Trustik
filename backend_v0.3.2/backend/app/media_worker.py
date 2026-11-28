"""Decode media from memory. No raw media is written to disk."""
from io import BytesIO
from itertools import chain, islice
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from PIL import Image

from .asr_routing import routed_transcription, routing_settings

MODELS_DIR = Path(os.environ.get('TIKTRUST_MODELS_DIR', Path(__file__).resolve().parents[4] / 'models'))


def tesseract_text(data):
    executable = os.getenv('TIKTRUST_TESSERACT')
    if not executable and os.name == 'nt':
        installed = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Tesseract-OCR' / 'tesseract.exe'
        if installed.is_file():
            executable = str(installed)
    return subprocess.check_output(
        [executable or 'tesseract', 'stdin', 'stdout', '-l', 'ara+eng'], input=data,
        stderr=subprocess.DEVNULL, timeout=15).decode('utf-8').strip()


@cache
def easyocr_reader():
    from easyocr import Reader

    weights = str(MODELS_DIR / 'easyocr')
    return Reader(['ar', 'en'], gpu=False, model_storage_directory=weights,
                  user_network_directory=weights, download_enabled=False, verbose=False)


def easyocr_text(data):
    return '\n'.join(easyocr_reader().readtext(data, detail=0)).strip()


def ocr(data):
    with Image.open(BytesIO(data)) as image:
        if image.format not in ('PNG', 'JPEG') or not 0 < image.width * image.height <= 8_000_000:
            raise ValueError('Unsupported image')
        image.verify()
    try:
        text = tesseract_text(data)
    except (OSError, subprocess.SubprocessError):
        return easyocr_text(data), 'easyocr:arabic+craft'
    if text:
        return text, 'tesseract:ara+eng'
    try:
        fallback = easyocr_text(data)
    except (ImportError, OSError, RuntimeError):
        fallback = ''
    return (fallback, 'easyocr:arabic+craft') if fallback else (text, 'tesseract:ara+eng')


def frame_text(container, duration, av):
    video = container.streams.video[0]
    if not 0 < video.width * video.height <= 8_000_000:
        raise ValueError('Unsupported video size')
    seen = set()
    frames = []
    models = set()
    for fraction in (0.1, 0.35, 0.6, 0.85):
        at = duration * fraction
        container.seek(round(at * av.time_base))
        for frame in islice(container.decode(video), 300):
            if frame.time is not None and frame.time >= at:
                break
        else:
            continue
        if not 0 < frame.width * frame.height <= 8_000_000:
            raise ValueError('Unsupported frame size')
        image = frame.to_image()
        image.thumbnail((960, 960))
        encoded = BytesIO()
        image.save(encoded, format='PNG')
        data = encoded.getvalue()
        digest = hashlib.sha256(data).digest()
        if digest in seen:
            continue
        seen.add(digest)
        text, model = ocr(data)
        models.add(model)
        if text and all(entry['text'] != text for entry in frames):
            frames.append({'timestamp_ms': round(frame.time * 1000), 'text': text[:4000]})
    return {'text': '\n'.join(entry['text'] for entry in frames),
            'model': ', '.join(sorted(models)), 'frames': frames}


def load_whisper():
    from faster_whisper import WhisperModel

    override = os.getenv('TIKTRUST_WHISPER_MODEL')
    candidates = [Path(override)] if override else [
        MODELS_DIR / 'whisper-turbo-egy-int8',
        MODELS_DIR / 'faster-whisper-large-v3-turbo',
    ]
    last_error = None
    for model in candidates:
        if not all((model / filename).is_file() for filename in ('model.bin', 'tokenizer.json')):
            continue
        try:
            whisper = WhisperModel(str(model), device='cpu', compute_type='int8', local_files_only=True)
        except (OSError, RuntimeError, ValueError) as error:
            last_error = error
            continue
        return whisper, model.name
    raise RuntimeError('No usable local Whisper model') from last_error


def speech_text(container, av):
    import numpy as np

    resampler = av.AudioResampler(format='s16', layout='mono', rate=16000)
    audio = container.streams.audio[0]
    chunks = []
    samples = 0
    frames = chain(container.decode(audio), [None])  # Flush samples buffered by the resampler.
    for mono in chain.from_iterable(map(resampler.resample, frames)):
        samples += mono.samples
        if samples > 180 * 16000:
            raise ValueError('Audio duration exceeds limit')
        chunks.append(mono.to_ndarray().ravel())
    if not chunks:
        return {'text': ''}
    waveform = np.concatenate(chunks).astype(np.float32) / 32768
    routing = routing_settings(MODELS_DIR)
    routing_metadata = {}
    if routing is None:
        whisper, model = load_whisper()
        segments, info = whisper.transcribe(waveform, vad_filter=False)
    else:
        transcription = routed_transcription(waveform, *routing)
        if transcription is None:
            return {'status': 'unavailable'}
        segments, info, routing_metadata = transcription
        model = routing_metadata['model_dir']
    collected = list(islice(segments, 101))
    kept = collected[:100]
    text = ' '.join(seg.text.strip() for seg in kept)
    spans = [{'start_ms': round(seg.start * 1000), 'end_ms': round(seg.end * 1000),
              'text': seg.text.strip()[:300]} for seg in kept]
    complete = len(collected) == len(kept) and len(text) <= 20000
    return {'text': text[:20000], 'language': info.language,
            'model': model, 'segments': spans,
            'completeness': 'complete' if complete else 'truncated', **routing_metadata}



def extract(mode, data):
    if mode == 'slide':
        text, model = ocr(data)
        return {'text': text[:20000], 'model': model,
                'completeness': 'truncated' if len(text) > 20000 else 'complete'}
    import av

    with av.open(BytesIO(data), format='mov', options={'protocol_whitelist': 'pipe'}) as container:
        duration = (container.duration or 0) / av.time_base
        if not 0 < duration <= 180:
            raise ValueError('Unsupported duration')
        if mode == 'frames':
            return frame_text(container, duration, av)
        return speech_text(container, av)


if __name__ == '__main__':
    try:
        result = extract(sys.argv[1], sys.stdin.buffer.read(16 * 1024 * 1024 + 1))
        if result.get('status') == 'unavailable':
            print('{"status":"unavailable"}')
        else:
            sys.stdout.buffer.write(json.dumps({'status': 'ok', **result}, ensure_ascii=False).encode('utf-8'))
    except Exception:
        print('{"status":"unavailable"}')
