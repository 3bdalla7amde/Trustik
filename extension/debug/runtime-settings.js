const byId = id => document.getElementById(id);

function make(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function fieldControl(field) {
  if (field.kind === 'multiple') {
    const input = make('fieldset', undefined, 'runtime-multiple');
    input.append(make('legend', field.label));
    for (const value of field.choices) {
      const label = make('label');
      const choice = make('input');
      choice.type = 'checkbox';
      choice.value = value;
      label.append(choice, value);
      input.append(label);
    }
    return input;
  }
  if (field.kind === 'choice') {
    const select = make('select');
    const labels = { '': 'Model default', auto: 'Automatic', true: 'Enabled', false: 'Disabled' };
    for (const value of field.choices) {
      const option = make('option', labels[value] ?? value);
      option.value = value;
      select.append(option);
    }
    return select;
  }
  const input = make('input');
  input.type = { boolean: 'checkbox', integer: 'number', decimal: 'number', secret: 'password', model: 'text' }[field.kind];
  if (input.type === 'number') {
    input.step = field.kind === 'integer' ? '1' : 'any';
    input.required = true;
  }
  if (input.type === 'password') {
    input.autocomplete = 'new-password';
    input.spellcheck = false;
    input.maxLength = 258;
    input.placeholder = field.configured ? 'Configured. Paste to replace.' : 'Paste a new key';
  }
  if (field.kind === 'model') {
    input.spellcheck = false;
    input.maxLength = 180;
    input.required = Boolean(field.recommended);
    if (!field.recommended) input.placeholder = 'Use the current model route';
  }
  return input;
}

function writeValue(input, field, value) {
  if (field.kind === 'multiple') {
    for (const choice of input.querySelectorAll('input')) choice.checked = value.includes(choice.value);
  } else if (field.kind === 'boolean') {
    input.checked = value;
  } else {
    input.value = value ?? '';
  }
}

function readValue(input, field) {
  if (field.kind === 'multiple') return Array.from(input.querySelectorAll('input:checked'), choice => choice.value);
  if (field.kind === 'boolean') return input.checked;
  if (input.type === 'number') return input.valueAsNumber;
  return input.value;
}

function displayValue(value) {
  if (typeof value === 'boolean') return value ? 'On' : 'Off';
  if (Array.isArray(value)) return value.join(', ') || 'None';
  return value === '' ? 'Model default' : String(value);
}

export function fieldLimits(field, read) {
  const from = key => key ? read(key) : NaN;
  const floor = from(field.min_from);
  const ceiling = from(field.max_from);
  const min = Number.isFinite(floor) ? Math.max(field.minimum, floor) : field.minimum;
  const max = Number.isFinite(ceiling) ? Math.min(field.maximum, ceiling) : field.maximum;
  const target = field.key === 'ANALYSIS_QUEUE_LIMIT' && Number.isFinite(floor)
    ? Math.max(8, floor * 8) : field.recommended;
  return { min, max, recommended: Math.min(max, Math.max(min, target)) };
}

export function setupRuntimeSettings(request) {
  const form = byId('runtimeSettingsForm');
  const status = byId('runtimeSettingsStatus');
  const saveStatus = byId('runtimeSaveStatus');
  const origin = byId('runtimeSettingsOrigin');
  const reload = byId('reloadRuntimeSettings');
  const save = byId('saveRuntimeSettings');
  const discard = byId('discardRuntimeSettings');
  const reset = byId('resetRuntimeSettings');
  const groups = byId('runtimeSettingGroups');
  const presets = byId('runtimePresetChoices');
  const controls = new Map();
  let profile;
  let busy = false;

  const read = key => {
    const control = controls.get(key);
    return control ? readValue(control.input, control.field) : undefined;
  };

  function draft() {
    return Object.fromEntries(Array.from(controls)
      .filter(([key, { field }]) => !field.locked && (field.kind === 'secret'
        ? Boolean(read(key)) : JSON.stringify(read(key)) !== JSON.stringify(field.value)))
      .map(([key]) => [key, read(key)]));
  }

  function updateControls() {
    for (const { field, input, guide } of controls.values()) {
      input.disabled = busy || field.locked;
      if (input.type !== 'number') continue;
      const { min, max, recommended } = fieldLimits(field, read);
      input.min = min;
      input.max = max;
      const unit = field.unit ? ' ' + field.unit : '';
      guide.textContent = 'Range ' + min + '–' + max + unit + '. Recommended ' + recommended + unit + '.';
    }
    const changed = Object.keys(draft()).length > 0;
    save.disabled = busy || !changed;
    discard.disabled = busy || !changed;
    reset.disabled = busy;
    reload.disabled = busy || changed;
    for (const button of presets.querySelectorAll('button')) button.disabled = busy;
  }

  function apply(values) {
    for (const [key, value] of Object.entries(values)) {
      const control = controls.get(key);
      if (control && !control.field.locked) writeValue(control.input, control.field, value);
    }
    for (const key of ['ANALYSIS_JOB_CAPACITY', 'ANALYSIS_QUEUE_LIMIT']) {
      const control = controls.get(key);
      if (!control || control.field.locked || !(key in values)) continue;
      const { field, input } = control;
      const linked = controls.get(field.min_from ?? field.max_from);
      if (!linked?.field.locked) continue;
      const { min, max } = fieldLimits(field, read);
      input.value = Math.min(max, Math.max(min, input.valueAsNumber));
    }
    updateControls();
  }

  function render(result) {
    const expanded = new Set(Array.from(groups.querySelectorAll('details[open]'), item => item.dataset.group));
    const firstLoad = !groups.childElementCount;
    profile = result;
    controls.clear();
    groups.replaceChildren();
    presets.replaceChildren();
    for (const preset of result.presets) {
      const button = make('button', undefined, 'runtime-preset');
      button.type = 'button';
      button.append(make('strong', preset.name), make('span', preset.description, 'note'));
      button.addEventListener('click', () => {
        apply(preset.values);
        saveStatus.textContent = preset.name + ' preset previewed. Save changes to use it on the next launch.';
      });
      presets.append(button);
    }
    for (const [name, fields] of Object.entries(result.groups)) {
      const section = make('details', undefined, 'runtime-group');
      section.dataset.group = name;
      section.open = expanded.has(name) || (firstLoad && !groups.childElementCount);
      section.append(make('summary', name));
      const grid = make('div', undefined, 'runtime-grid');
      for (const field of fields) {
        const row = make('div', undefined, 'runtime-field');
        const input = fieldControl(field);
        input.id = 'runtime-' + field.key;
        const guide = make('span', undefined, 'note runtime-guide');
        guide.id = input.id + '-guide';
        input.setAttribute('aria-describedby', guide.id);
        if (field.kind !== 'multiple') {
          const label = make('label', field.label);
          label.htmlFor = input.id;
          row.append(label);
        }
        row.append(make('code', field.key), input, guide);
        if (field.pending) row.append(make('span', field.kind === 'secret' ? 'Key change pending' :
          'Running: ' + displayValue(field.active), 'runtime-pending'));
        if (field.locked) row.append(make('span', 'Set by the process environment', 'note'));
        if (field.kind !== 'secret') writeValue(input, field, field.value);
        if (field.recommended != null && field.minimum == null) {
          guide.textContent = 'Recommended: ' + displayValue(field.recommended);
        }
        controls.set(field.key, { field, input, guide });
        grid.append(row);
      }
      section.append(grid);
      groups.append(section);
    }
    form.hidden = false;
    byId('runtimeSettingsRestart').hidden = !profile.pending_restart;
    updateControls();
  }

  async function load() {
    if (busy) return;
    busy = true;
    updateControls();
    status.textContent = 'Loading the backend profile…';
    saveStatus.textContent = '';
    origin.hidden = true;
    try {
      const response = await request();
      if (!response?.ok) {
        status.textContent = response?.message || 'The backend profile is unavailable.';
        if (status.textContent.includes('TIKTRUST_EXTENSION_ORIGIN')) {
          byId('runtimeSettingsOriginValue').textContent = 'chrome-extension://' + chrome.runtime.id;
          origin.hidden = false;
        }
        form.hidden = true;
        profile = undefined;
        return;
      }
      render(response);
      status.textContent = '';
    } catch {
      status.textContent = 'Could not load the backend profile. Reload to try again.';
    } finally {
      busy = false;
      updateControls();
    }
  }

  reload.addEventListener('click', load);
  form.addEventListener('input', updateControls);
  form.addEventListener('invalid', event => {
    const section = event.target.closest('details');
    if (section) section.open = true;
  }, true);
  discard.addEventListener('click', () => {
    render(profile);
    saveStatus.textContent = 'Draft discarded.';
  });
  reset.addEventListener('click', () => {
    apply(Object.fromEntries(Array.from(controls).filter(([, { field }]) => field.recommended != null)
      .map(([key, { field }]) => [key, field.recommended])));
    saveStatus.textContent = 'Recommended values previewed. Save changes to use them on the next launch.';
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!profile || busy) return;
    const updates = draft();
    busy = true;
    updateControls();
    saveStatus.textContent = 'Saving changes…';
    try {
      const response = await request({ revision: profile.revision, updates });
      if (!response?.ok) {
        const details = Object.entries(response?.errors ?? {})
          .map(([key, message]) => (controls.get(key)?.field.label ? controls.get(key).field.label + ': ' : '') + message);
        saveStatus.textContent = [response?.message || 'Could not save the backend profile.', ...details].join(' ');
        return;
      }
      render(response);
      saveStatus.textContent = response.pending_restart ? 'Saved. Restart the backend to apply the changes.' : 'Startup profile saved.';
    } catch {
      saveStatus.textContent = 'Could not save the changes. Check the connection and try again.';
    } finally {
      busy = false;
      updateControls();
    }
  });
  return () => { if (!profile) void load(); };
}
