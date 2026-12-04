/* Emby-owned archive cards and details. All variable text is inserted with textContent. */
(() => {
  'use strict';
  const registry = window.OrganizerArchiveCardPlugins;
  if (!registry) throw new Error('Archive card registry must load before the Emby provider');

  function assertSupportedSchema(item) {
    const data = pluginData(item);
    const version = data.schema_version === undefined ? 1 : data.schema_version;
    if (version !== 1) throw new Error(`Unsupported Emby archive card schema: ${String(version)}`);
  }

  function pluginData(item) {
    return item.plugin_data && typeof item.plugin_data === 'object' && !Array.isArray(item.plugin_data)
      ? item.plugin_data : {};
  }
  function field(item, key) {
    const data = pluginData(item);
    if (data.card && typeof data.card === 'object' && Object.prototype.hasOwnProperty.call(data.card, key)) return data.card[key];
    if (data.compatibility && typeof data.compatibility === 'object' && Object.prototype.hasOwnProperty.call(data.compatibility, key)) return data.compatibility[key];
    return Object.prototype.hasOwnProperty.call(data, key) ? data[key] : item[key];
  }

  function renderReactionRow(item, ui, actions) {
    const row = ui.el('div', 'archive-reaction-row emby-archive-reaction-row');
    const values = ui.el('span', 'archive-reaction-values emby-archive-reaction-values');
    values.setAttribute('aria-live', 'polite');
    const counts = (Array.isArray(field(item, 'reaction_counts')) ? field(item, 'reaction_counts') : [])
      .filter(reaction => reaction && typeof reaction === 'object'
        && Number.isSafeInteger(reaction.count) && reaction.count >= 0)
      .map(reaction => {
        const label = typeof reaction.emoji === 'string' && reaction.emoji
          ? reaction.emoji : (typeof reaction.label === 'string' && reaction.label ? reaction.label : '');
        return label ? `${label} ${reaction.count}` : '';
      }).filter(Boolean);
    const known = Array.isArray(field(item, 'reaction_counts'));
    values.textContent = counts.join(' · ') || (known ? '总反应 0' : '反应未获取');
    const checked = field(item, 'reaction_counts_checked_at');
    if (checked) values.title = `读取时间：${String(checked)}`;
    const refresh = actions.actionButton(item, 'refresh_reactions', '刷新反应并更新 NFO 评分', 'refresh');
    refresh.classList.add('emby-archive-reaction-refresh');
    row.append(values, refresh);
    return row;
  }

  function renderCard(item, { ui, actions }) {
    assertSupportedSchema(item);
    const card = ui.el('article', 'archive-card emby-archive-card');
    card.dataset.archiveProvider = 'emby';
    const title = ui.text(field(item, 'title'), '未命名作品');
    const poster = ui.button('', null, () => actions.openDetail(item), 'poster-button emby-poster-button');
    poster.setAttribute('aria-label', `查看作品：${title}`);
    const fallback = () => {
      const placeholder = ui.el('span', 'poster-placeholder emby-poster-placeholder');
      placeholder.append(ui.icon('image'), ui.el('span', '', '暂无可用封面'));
      poster.replaceChildren(placeholder);
    };
    const url = ui.safePosterURL(field(item, 'poster_url'));
    if (url) {
      const image = ui.el('img');
      image.src = url;
      image.alt = `${title}的封面`;
      image.loading = 'lazy';
      image.decoding = 'async';
      image.addEventListener('error', fallback, { once: true });
      poster.append(image);
    } else fallback();

    const copy = ui.el('div', 'archive-copy emby-archive-copy');
    copy.append(
      ui.el('h3', '', title),
      ui.el('p', 'archive-author emby-archive-author', ui.text(field(item, 'author'), '未报告作者')),
    );
    if (item.rule_id) copy.append(ui.el('p', 'field-help archive-rule', `规则：${ui.text(item.rule_name || item.rule_id)} · v${ui.text(item.plugin_version)}`));
    if (field(item, 'plot')) copy.append(ui.el('p', 'archive-plot emby-archive-plot', field(item, 'plot')));
    copy.append(ui.button('作品详情 →', null, () => actions.openDetail(item), 'text-link'));
    // The provider owns the reaction row placement and presentation; the host
    // supplies only the safe refresh action and deletion control.
    copy.append(renderReactionRow(item, ui, actions), actions.deleteControls(item));
    card.append(poster, copy);
    return card;
  }

  function sourceMessageLink(item, ui) {
    const url = ui.safeTelegramURL(field(item, 'source_message_url'));
    if (!url) return ui.el('span', 'muted', '暂无可用的消息链接');
    const link = ui.el('a', 'text-link', '打开 Telegram 原消息 ↗');
    link.href = url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    return link;
  }

  function renderDetail(item, { ui, actions }) {
    assertSupportedSchema(item);
    const fields = [
      ['作者', field(item, 'author')],
      ['归档目录', item.directory],
      ['首次归档时间', item.archived_at || '未记录'],
      ['归档媒体总大小', item.media_size === null || item.media_size === undefined ? '未知' : `${String(item.media_size)} 字节`],
      ['来源频道/群组', field(item, 'source_chat_title') || item.source_chat_title || item.source_chat_id || '未记录'],
      ['消息链接', sourceMessageLink(item, ui)],
      ['归档 ID', item.archive_id],
    ];
    if (item.rule_id) fields.push(['整理规则', ui.text(item.rule_name || item.rule_id)]);
    if (item.plugin_version !== null && item.plugin_version !== undefined) {
      fields.push(['整理规则版本', `v${item.plugin_version}`]);
    }
    const nodes = [
      ui.definition(fields),
      ui.el('p', 'detail-plot emby-detail-plot', ui.text(field(item, 'plot'), '暂无简介')),
      actions.deleteControls(item),
      ui.el('pre', 'detail-data', JSON.stringify(item, null, 2)),
    ];
    return { kicker: 'Emby 归档', title: ui.text(field(item, 'title')), nodes };
  }

  function searchText(item) {
    return ['title', 'author', 'plot'].map(key => {
      const value = field(item, key);
      return value === undefined || value === null ? '' : String(value);
    }).join(' ');
  }

  registry.register('emby', Object.freeze({ renderCard, renderDetail, searchText }));
})();
