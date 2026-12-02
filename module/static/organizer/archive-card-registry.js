/* First-party package UI registries. User-editable Python rules never execute in the browser. */
(() => {
  'use strict';
  const validId = value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(value);
  function createRegistry(globalName, validate) {
    const providers = new Map();
    const register = (pluginId, implementation) => {
      if (!validId(pluginId)) throw new TypeError('Invalid package ID');
      if (!validate(implementation)) throw new TypeError('Invalid package UI implementation');
      if (providers.has(pluginId)) throw new Error(`Package UI already registered: ${pluginId}`);
      providers.set(pluginId, Object.freeze({ ...implementation }));
    };
    const registry = Object.freeze({ get: pluginId => providers.get(pluginId) || null, register });
    Object.defineProperty(window, globalName, { value: registry, enumerable: false, configurable: false, writable: false });
  }
  createRegistry('OrganizerArchiveCardPlugins', renderer => renderer
    && typeof renderer.renderCard === 'function' && typeof renderer.renderDetail === 'function'
    && (renderer.searchText === undefined || typeof renderer.searchText === 'function'));
  createRegistry('OrganizerPackageEditorPlugins', editor => editor && typeof editor.renderEditor === 'function');
})();
