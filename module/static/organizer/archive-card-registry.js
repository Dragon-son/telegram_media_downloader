/* Trusted first-party archive renderer registry. User-editable Python rules never execute in the browser. */
(() => {
  'use strict';
  const providers = new Map();
  const validId = value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(value);
  const register = (pluginId, renderer) => {
    if (!validId(pluginId)) throw new TypeError('Invalid archive provider ID');
    if (!renderer || typeof renderer.renderCard !== 'function' || typeof renderer.renderDetail !== 'function') {
      throw new TypeError('Archive provider must implement renderCard and renderDetail');
    }
    if (providers.has(pluginId)) throw new Error(`Archive renderer already registered: ${pluginId}`);
    providers.set(pluginId, Object.freeze({ renderCard: renderer.renderCard, renderDetail: renderer.renderDetail }));
  };
  const registry = Object.freeze({ get: pluginId => providers.get(pluginId) || null, register });
  Object.defineProperty(window, 'OrganizerArchiveCardPlugins', {
    value: registry, enumerable: false, configurable: false, writable: false,
  });
})();
