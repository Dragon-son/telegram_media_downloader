/* Emby package-owned editor: displays and edits real package default parameters. */
(() => {
  'use strict';
  const host = window.OrganizerPackageEditorPlugins;
  if (!host) throw new Error('Package editor registry must be available before package assets load');

  function renderEditor({ container, packageInfo, settings, ui, onSave, onChange, error }) {
    const saved = settings && settings.options && typeof settings.options === 'object'
      && !Array.isArray(settings.options) ? settings.options : {};
    const defaults = packageInfo && packageInfo.default_options && typeof packageInfo.default_options === 'object'
      && !Array.isArray(packageInfo.default_options) ? packageInfo.default_options : saved;
    const initial = settings && settings.options ? saved : defaults;
    let baseline = JSON.stringify(initial);
    const section = ui.el('section', 'editor-section emby-package-editor');
    section.append(ui.el('h3', '', 'Emby 包默认参数'));
    section.append(ui.el('p', 'field-help', '以下 JSON 是当前已加载插件包的实际默认参数或已保存覆盖值；修改只更新此包设置，不会改写整理脚本或已排队任务。'));
    if (error) section.append(ui.el('p', 'form-error', error));
    const details = ui.el('details', 'package-defaults');
    details.append(ui.el('summary', '', '查看插件包默认参数'));
    details.append(ui.el('pre', 'detail-data', JSON.stringify(defaults, null, 2)));
    const label = ui.el('label', 'field-label', '包设置 options（JSON 对象）');
    const input = ui.el('textarea', 'code-editor package-options-editor');
    input.setAttribute('spellcheck', 'false'); input.setAttribute('autocapitalize', 'off'); input.setAttribute('wrap', 'off');
    input.value = JSON.stringify(initial, null, 2);
    label.append(input);
    const status = ui.el('p', 'form-error'); status.hidden = true; status.setAttribute('role', 'alert');
    const controls = ui.el('div', 'editor-actions actions');
    const save = ui.button('保存包设置', 'save', async node => {
      status.hidden = true;
      let options;
      try { options = ui.parseObject(input.value, '包设置'); }
      catch (failure) { status.textContent = failure.message; status.hidden = false; return; }
      node.disabled = true; node.setAttribute('aria-busy', 'true');
      try {
        const result = await onSave(options);
        baseline = JSON.stringify(result.options);
        input.value = JSON.stringify(result.options, null, 2);
        status.className = 'field-help'; status.textContent = `已读回插件包设置修订 ${result.revision}。`; status.hidden = false;
      } catch (failure) {
        status.className = 'form-error'; status.textContent = failure.message || String(failure); status.hidden = false;
      } finally { node.disabled = false; node.removeAttribute('aria-busy'); onChange(); }
    }, 'button primary');
    controls.append(save);
    input.addEventListener('input', () => { status.hidden = true; onChange(); });
    container.replaceChildren(section);
    section.append(details, label, status, controls);
    return {
      isDirty() {
        try { return JSON.stringify(ui.parseObject(input.value, '包设置')) !== baseline; }
        catch (_) { return input.value !== JSON.stringify(JSON.parse(baseline), null, 2); }
      },
      setDisabled(disabled) { input.disabled = disabled; save.disabled = disabled; },
      setError(message) { status.className = 'form-error'; status.textContent = message || ''; status.hidden = !message; },
    };
  }

  host.register('emby', Object.freeze({ renderEditor }));
})();
