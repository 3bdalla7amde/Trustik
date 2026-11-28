"""Language routing for local, CPU-only Whisper models."""
from collections import OrderedDict
import json
import logging
import os
from pathlib import Path
import re
from threading import Lock

logger = logging.getLogger(__name__)
_models = OrderedDict()
_model_lock = Lock()
_invalid_config = 'preprocessor_config_invalid'


def routing_settings(models_dir):
    mode = os.getenv('TIKTRUST_ASR_ROUTING', 'off')
    if mode == 'off':
        return None

    key = 'TIKTRUST_ASR_ROUTING'
    try:
        if mode != 'language':
            raise ValueError
        key = 'TIKTRUST_ASR_EN_MIN_PROB'
        threshold = float(os.getenv(key, '0.6'))
        if not 0 <= threshold <= 1:
            raise ValueError
        key = 'TIKTRUST_ASR_MAX_LOADED'
        limit = int(os.getenv(key, '1'))
        if limit < 1:
            raise ValueError

        paths = {}
        general = os.getenv('TIKTRUST_WHISPER_MODEL')
        for route, default in (('en', 'faster-whisper-large-v3-turbo'),
                               ('ar', 'whisper-turbo-egy-int8')):
            key = f'TIKTRUST_WHISPER_MODEL_{route.upper()}'
            value = os.getenv(key, general or str(models_dir / default))
            if not value.strip():
                raise ValueError
            paths[route] = Path(value).resolve()
    except (OSError, RuntimeError, ValueError):
        logger.warning('Invalid %s; ASR routing disabled', key)
        return None

    return paths, threshold, limit


def load_model(path, limit):
    with _model_lock:
        while len(_models) > limit:
            _models.popitem(last=False)
        if path in _models:
            _models.move_to_end(path)
            return _models[path]

        try:
            if not all((path / name).is_file() for name in ('model.bin', 'tokenizer.json')):
                return None
            from faster_whisper import WhisperModel

            invalid_config = False
            try:
                config = json.loads((path / 'preprocessor_config.json').read_text(encoding='utf-8'))
                invalid_config = not isinstance(config, dict) or 'feature_size' not in config
            except (OSError, ValueError):
                invalid_config = True
            if invalid_config:
                logger.warning('%s for local ASR model %s', _invalid_config, path.name)

            if len(_models) == limit:
                _models.popitem(last=False)
            model = WhisperModel(str(path), device='cpu', compute_type='int8', local_files_only=True)
        except Exception:
            logger.warning('Unable to load local ASR model %s', path.name)
            return None

        entry = model, invalid_config
        _models[path] = entry
        return entry


def detect(model, waveform):
    # Whisper decodes segments lazily. Only the eager language info is used here.
    _, info = model.transcribe(waveform, vad_filter=True)
    language = getattr(info, 'language', None)
    if not isinstance(language, str) or not re.fullmatch(r'[a-z]{2,3}', language):
        language = None
    probability = getattr(info, 'language_probability', None)
    if not isinstance(probability, (int, float)) or not 0 <= probability <= 1:
        probability = None
    return language, probability


def routed_transcription(waveform, paths, threshold, limit):
    flags = []
    language = probability = fallback = None
    detector_path = paths['en']
    detector = load_model(detector_path, limit)
    failed_paths = set()
    if detector is None:
        failed_paths.add(detector_path)
        fallback = 'en_model_unavailable'
        flags.append('detection_failed')
    else:
        if detector[1]:
            flags.append(_invalid_config)
        try:
            language, probability = detect(detector[0], waveform)
        except Exception:
            flags.append('detection_failed')
        del detector  # The cache must own the only model reference before an eviction.

    confident = probability is not None and probability >= threshold
    route = 'en' if language == 'en' and confident else 'ar'
    loaded = load_model(paths[route], limit) if paths[route] not in failed_paths else None
    if loaded is None:
        fallback = fallback or f'{route}_model_unavailable'
        failed_paths.add(paths[route])
        route = 'ar' if route == 'en' else 'en'
        if paths[route] in failed_paths:
            return None
        loaded = load_model(paths[route], limit)
        if loaded is None:
            return None

    model, invalid_config = loaded
    if invalid_config and _invalid_config not in flags:
        flags.append(_invalid_config)
    options = {'language': language} if confident and language else {}
    segments, info = model.transcribe(waveform, vad_filter=False, **options)
    return segments, info, {
        'detected_language': language,
        'language_probability': probability,
        'routed_model': route,
        'model_dir': paths[route].name,
        'routing_fallback': fallback,
        'quality_flags': flags,
    }
