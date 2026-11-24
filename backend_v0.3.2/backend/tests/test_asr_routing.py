import gc
import json
import sys
from pathlib import Path
from types import SimpleNamespace
import weakref

import numpy as np
import pytest

from app import media_worker


@pytest.fixture
def asr(monkeypatch, tmp_path):
    env = {
        'TIKTRUST_ASR_ROUTING': 'language',
        'TIKTRUST_ASR_EN_MIN_PROB': '0.6',
        'TIKTRUST_ASR_MAX_LOADED': '1',
        'TIKTRUST_WHISPER_MODEL': str(tmp_path / 'general'),
        'TIKTRUST_WHISPER_MODEL_EN': str(tmp_path / 'general'),
        'TIKTRUST_WHISPER_MODEL_AR': str(tmp_path / 'egyptian'),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for name in ('general', 'egyptian'):
        directory = tmp_path / name
        directory.mkdir()
        for filename in ('model.bin', 'tokenizer.json'):
            (directory / filename).touch()
        (directory / 'preprocessor_config.json').write_text('{"feature_size": 128}')

    fake = SimpleNamespace(language='en', probability=0.9, loads=[], calls=[],
                           refs={}, resident_at_load=[], failures=set(), segment_count=1)

    class Model:
        def __init__(self, path, **options):
            gc.collect()
            self.name = Path(path).name
            assert options == {'device': 'cpu', 'compute_type': 'int8', 'local_files_only': True}
            fake.loads.append(self.name)
            fake.resident_at_load.append([name for name, ref in fake.refs.items() if ref()])
            if self.name in fake.failures:
                raise RuntimeError(path)
            fake.refs[self.name] = weakref.ref(self)

        def transcribe(self, waveform, **options):
            fake.calls.append((self.name, options))
            if options['vad_filter']:
                if isinstance(fake.language, Exception):
                    raise fake.language

                def detector_segments():
                    pytest.fail('Detection must leave segments unread')
                    yield

                return detector_segments(), SimpleNamespace(
                    language=fake.language, language_probability=fake.probability)
            segments = (SimpleNamespace(start=i, end=i + 1, text=' test speech ')
                        for i in range(fake.segment_count))
            return segments, SimpleNamespace(language=options.get('language', 'en'))

    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=Model))
    frame = SimpleNamespace(samples=2, to_ndarray=lambda: np.array([0, 1]))
    av = SimpleNamespace(AudioResampler=lambda **_: SimpleNamespace(
        resample=lambda packet: [frame] if packet is not None else []))
    container = SimpleNamespace(streams=SimpleNamespace(audio=[object()]),
                                decode=lambda _: iter([object()]))
    fake.run = lambda: media_worker.speech_text(container, av)
    fake.root = tmp_path
    return fake


def test_routing_off_preserves_legacy_result(asr, monkeypatch):
    monkeypatch.delenv('TIKTRUST_ASR_ROUTING')
    assert asr.run() == {'text': 'test speech', 'language': 'en', 'model': 'general',
                         'segments': [{'start_ms': 0, 'end_ms': 1000, 'text': 'test speech'}],
                         'completeness': 'complete'}
    assert asr.calls == [('general', {'vad_filter': False})]


@pytest.mark.parametrize(('language', 'probability', 'route', 'model', 'hint'), [
    ('en', 0.9, 'en', 'general', 'en'),
    ('en', 0.6, 'en', 'general', 'en'),
    ('en', 0.4, 'ar', 'egyptian', None),
    ('ar', 0.95, 'ar', 'egyptian', 'ar'),
    ('fr', 0.9, 'ar', 'egyptian', 'fr'),
    (None, 0.9, 'ar', 'egyptian', None),
])
def test_detects_without_decoding_and_routes(asr, language, probability, route, model, hint):
    asr.language, asr.probability = language, probability
    assert asr.loads == []
    result = asr.run()
    assert result['detected_language'] == language
    assert result['language_probability'] == probability
    assert result['routed_model'] == route
    assert result['model_dir'] == model
    assert result['routing_fallback'] is None
    assert str(asr.root) not in json.dumps(result)
    expected_options = {'vad_filter': False}
    if hint:
        expected_options['language'] = hint
    assert asr.calls == [('general', {'vad_filter': True}), (model, expected_options)]
    assert asr.loads == (['general'] if model == 'general' else ['general', model])


def test_detection_exception_routes_to_ar(asr):
    asr.language = RuntimeError('impossible')
    result = asr.run()
    assert result['routed_model'] == 'ar'
    assert result['detected_language'] is None
    assert result['language_probability'] is None
    assert 'detection_failed' in result['quality_flags']


@pytest.mark.parametrize('failure', ['missing', 'constructor'])
def test_en_load_failure_falls_back(asr, failure):
    if failure == 'missing':
        (asr.root / 'general' / 'model.bin').unlink()
    else:
        asr.failures.add('general')
    result = asr.run()
    assert result['model_dir'] == 'egyptian'
    assert result['routed_model'] == 'ar'
    assert result['routing_fallback'] == 'en_model_unavailable'
    assert asr.calls == [('egyptian', {'vad_filter': False})]


def test_ar_load_failure_falls_back_to_en(asr):
    asr.language = 'ar'
    asr.failures.add('egyptian')
    result = asr.run()
    assert result['routed_model'] == 'en'
    assert result['routing_fallback'] == 'ar_model_unavailable'
    assert result['text'] == 'test speech'


def test_no_model_returns_existing_unavailable_state(asr):
    asr.failures.update(('general', 'egyptian'))
    assert asr.run() == {'status': 'unavailable'}


@pytest.mark.parametrize('limit', [1, 2])
def test_model_limit_evicts_before_loading(asr, monkeypatch, limit):
    monkeypatch.setenv('TIKTRUST_ASR_MAX_LOADED', str(limit))
    asr.language = 'ar'
    asr.run()
    assert asr.resident_at_load == [[], ['general'] if limit == 2 else []]
    assert bool(asr.refs['general']()) is (limit == 2)
    asr.run()
    assert asr.loads == ['general', 'egyptian'] * (2 if limit == 1 else 1)


def test_role_paths_default_to_the_same_model(asr, monkeypatch):
    monkeypatch.delenv('TIKTRUST_WHISPER_MODEL_EN')
    monkeypatch.delenv('TIKTRUST_WHISPER_MODEL_AR')
    asr.language = 'ar'
    result = asr.run()
    assert result['routed_model'] == 'ar'
    assert result['model_dir'] == 'general'
    assert asr.loads == ['general']


@pytest.mark.parametrize(('key', 'value'), [
    ('TIKTRUST_ASR_ROUTING', 'typo'),
    ('TIKTRUST_ASR_EN_MIN_PROB', 'nan'),
    ('TIKTRUST_ASR_EN_MIN_PROB', '1.1'),
    ('TIKTRUST_ASR_MAX_LOADED', '0'),
    ('TIKTRUST_ASR_MAX_LOADED', '1.5'),
    ('TIKTRUST_WHISPER_MODEL_EN', ' '),
])
def test_invalid_settings_warn_and_disable_routing(asr, monkeypatch, caplog, key, value):
    monkeypatch.setenv(key, value)
    assert 'routed_model' not in asr.run()
    assert key in caplog.text


@pytest.mark.parametrize('contents', [None, 'invalid', '{}'])
def test_preprocessor_config_warns_with_flag_and_runs(asr, caplog, contents):
    path = asr.root / 'general' / 'preprocessor_config.json'
    if contents is None:
        path.unlink()
    else:
        path.write_text(contents)
    result = asr.run()
    assert result['text'] == 'test speech'
    assert result['quality_flags'] == ['preprocessor_config_invalid']
    assert 'preprocessor_config_invalid' in caplog.text


def test_routing_preserves_segment_limit_completeness(asr):
    asr.segment_count = 101
    result = asr.run()
    assert result['routed_model'] == 'en'
    assert len(result['segments']) == 100
    assert result['completeness'] == 'truncated'
