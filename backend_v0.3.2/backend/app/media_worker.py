"""Decode media from memory. No raw media is written to disk."""
from io import BytesIO
from itertools import chain, islice
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from PIL import Image

from .asr_routing import routed_transcription, routing_settings

MODELS_DIR = Path(os.environ.get('TIKTRUST_MODELS_DIR', Path(__file__).resolve().parents[4] / 'models'))


def ocr(data):
    with Image.open(BytesIO(data)) as image:
        if image.format not in ('PNG', 'JPEG') or not 0 < image.width * image.height <= 8_000_000:
            raise ValueError('Unsupported image')
        image.verify()
    return subprocess.check_output(
        ['tesseract', 'stdin', 'stdout', '-l', 'ara+eng'], input=data,
        stderr=subprocess.DEVNULL, timeout=15).decode().strip()


def frame_text(container, duration, av):
    video = container.streams.video[0]
    if not 0 < video.width * video.height <= 8_000_000:
        raise ValueError('Unsupported video size')
    seen = set()
    frames = []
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
        text = ocr(data)
        if text and all(entry['text'] != text for entry in frames):
            frames.append({'timestamp_ms': round(frame.time * 1000), 'text': text[:4000]})
    return {'text': '\n'.join(entry['text'] for entry in frames),
            'model': 'tesseract:ara+eng', 'frames': frames}


def speech_text(container, av):
    import numpy as np

    routing = routing_settings(MODELS_DIR)
    if routing is None:
        from faster_whisper import WhisperModel

        model = Path(os.environ['TIKTRUST_WHISPER_MODEL'])
        if not model.is_dir() or not (model / 'tokenizer.json').is_file():
            raise ValueError('Local model missing')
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
    routing_metadata = {}
    if routing is None:
        whisper = WhisperModel(str(model), device='cpu', compute_type='int8', local_files_only=True)
        model = model.name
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
        text = ocr(data)
        return {'text': text[:20000], 'model': 'tesseract:ara+eng',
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
