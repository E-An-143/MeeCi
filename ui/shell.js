/* MdxDict shell: search, suggestions, history, favorites. */
(function () {
  'use strict';

  var state = {
    dicts: [],
    activeId: null,
    tab: 'history',
    curWord: null,
    curDict: null,
    suggestItems: [],
    suggestIdx: -1,
    multi: false,
    selected: {},
    currentItems: null,
  };

  var $ = function (id) { return document.getElementById(id); };
  var view = $('view');
  var emptyState = $('emptyState');

  /* ---------------- utilities ---------------- */

  function esc(s) {
    return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
  }

  /* Some dictionaries (e.g. Cambridge CALD) use internal prefixes like
     &000_ for thesaurus/category entries; hide them when displaying,
     while lookups still use the full headword. */
  function prettyWord(w) {
    return String(w).replace(/^[&@]\d+_/, '');
  }

  function toast(msg) {
    var t = $('toast');
    t.textContent = msg;
    t.classList.remove('hidden');
    requestAnimationFrame(function () { t.classList.add('show'); });
    clearTimeout(toast._tm);
    toast._tm = setTimeout(function () {
      t.classList.remove('show');
      setTimeout(function () { t.classList.add('hidden'); }, 250);
    }, 1800);
  }

  function getJSON(url) {
    return fetch(url).then(function (r) { return r.json(); });
  }

  function postJSON(url) {
    return fetch(url, { method: 'POST' }).then(function (r) { return r.json(); });
  }

  /* ---------------- dictionary list ---------------- */

  function renderDicts() {
    var list = $('dictList');
    list.innerHTML = '';
    if (state.dicts.length) {
      $('dictCount').textContent = '觅词已掌握了' + state.dicts.length + '部词典';
      $('dictCount').classList.remove('hidden');
      $('menuActions').classList.remove('centered');
    } else {
      $('dictCount').textContent = '';
      $('dictCount').classList.add('hidden');
      $('menuActions').classList.add('centered');
    }
    if (!state.dicts.length) {
      list.innerHTML = '<div class="item-empty">未加载任何词典<br>点击下方「导入词典」添加</div>';
      $('dictTitle').textContent = '无词典';
      return;
    }
    state.dicts.forEach(function (d) {
      var el = document.createElement('div');
      el.className = 'dict-item' + (d.active ? ' active' : '');
      // only the mounted (active) dictionary shows its entry count
      var sub = '';
      if (d.active) {
        sub = '<div class="di-sub">' + d.entries.toLocaleString() + ' 词条' +
              (d.resources ? ' · 资源 ' + d.resources.toLocaleString() : '') +
              '</div>';
      }
      el.innerHTML =
        '<span class="di-main">' +
          '<div class="di-title">' + esc(d.title) + '</div>' + sub +
        '</span>' +
        '<button class="di-del" title="移除词典">🗑</button>';
      el.querySelector('.di-del').onclick = function (e) {
        e.stopPropagation();
        openRemoveDialog(d);
      };
      el.onclick = function () { switchDict(d.id); };
      list.appendChild(el);
    });
    var active = state.dicts.find(function (d) { return d.id === state.activeId; });
    if (active) {
      $('dictTitle').textContent = active.title;
    }
  }

  function switchDict(id, after) {
    if (id === state.activeId) {
      hideDictMenu();
      return;
    }
    postJSON('/api/dicts/switch?name=' + encodeURIComponent(id)).then(function (r) {
      if (r.ok) {
        state.activeId = id;
        hideDictMenu();
        resetAll();
        // the host loads the dictionary (with a popup if it is not
        // loaded yet) and calls loadDicts() when done
        if (after) after();
      } else {
        toast('词典不存在或已被移除');
      }
    }).catch(function () {
      toast('词典不存在或已被移除');
    });
  }

  /* Clear the search box, suggestions, current word and the entry view. */
  function resetAll() {
    $('searchInput').value = '';
    hideSuggest();
    hideResults();
    state.curWord = null;
    state.curDict = null;
    state.suggestItems = [];
    state.suggestIdx = -1;
    view.src = 'about:blank';
    view.classList.add('hidden');
    emptyState.classList.remove('hidden');
    $('favBtn').textContent = '☆';
    $('favBtn').classList.remove('active');
  }

  function setEmpty(mode) {
    if (mode === 'none') {
      emptyState.innerHTML =
        '<div class="empty-icon">📖</div>' +
        '<p>尚未加载词典<br><span class="dim">点击右上角「导入词典」添加</span></p>';
    } else {
      emptyState.innerHTML =
        '<div class="empty-icon">🔍</div>' +
        '<p>支持前缀联想、子串与通配符搜索<br><br>' +
        '<span class="dim">前缀联想：正常输入单词拼写即可查询。</span><br><br>' +
        '<span class="dim">子串搜索：输入单词中的一段字母，即可找到包含它的单词。例如输入「pple」，可找到 apple、pineapple。</span><br><br>' +
        '<span class="dim">通配符搜索：「*」代表任意数量的字母，「?」代表一个字母。例如输入「ap*le」可找到 apostle、apple，<br>' +
        '&nbsp;&nbsp;&nbsp;输入「a?ple」可找到 ample、apple。<br>' +
        '&nbsp;&nbsp;&nbsp;两者可以组合使用，例如输入「a?p*e」可找到 alpenrose、apple。</span></p>';
    }
  }

  /* Show a centred message in the content area, clearing any definition
     that is currently displayed. */
  function showMessage(msg, icon) {
    hideResults();
    view.classList.add('hidden');
    emptyState.classList.remove('hidden');
    emptyState.innerHTML =
      (icon ? '<div class="empty-icon">' + icon + '</div>' : '') +
      '<p>' + msg + '</p>';
  }

  function loadDicts() {
    return getJSON('/api/dicts').then(function (r) {
      state.dicts = r.items || [];
      var active = state.dicts.find(function (d) { return d.active; });
      if (active) {
        state.activeId = active.id;
        $('dictTitle').textContent = active.title;
        setEmpty();
      } else {
        state.activeId = null;
        $('dictTitle').textContent = '无词典';
        setEmpty('none');
      }
      renderDicts();
      refreshList();
    });
  }

  /* ---------------- lookup ---------------- */

  function lookup(word) {
    word = (word || '').trim();
    if (!word) {
      // empty query: go back to the intro screen
      hideSuggest();
      hideResults();
      view.classList.add('hidden');
      setEmpty();
      emptyState.classList.remove('hidden');
      return;
    }
    if (!state.dicts.length) {
      showMessage('请先导入词典再查询', '📖');
      return;
    }
    hideSuggest();
    openWord(word);
  }

  function openWord(word) {
    getJSON('/api/check?word=' + encodeURIComponent(word)).then(function (r) {
      if (r.found) {
        state.curWord = word;
        state.curDict = state.activeId;
        updateFavBtn();
        view.src = '/entry/' + encodeURIComponent(word);
      } else {
        // no exact headword: the query may still match many entries
        // (substring / wildcard) - show the full results view
        showResults(word);
      }
    });
  }

  /* Called by the entry page after in-page link navigation. */
  function onIframeNavigated(word) {
    state.curWord = word;
    state.curDict = state.activeId;
    $('searchInput').value = prettyWord(word);
    updateFavBtn();
  }

  function onViewLoaded() {
    view.classList.remove('hidden');
    emptyState.classList.add('hidden');
    hideResults();
    try {
      view.contentWindow.scrollTo(0, 0);
    } catch (e) {}
    refreshList();
  }

  /* ---------------- full results view ---------------- */

  /* Shows every headword matching the query (substring/wildcard),
     ranked, so even obscure words can be found and opened. */
  function showResults(q) {
    q = (q || '').trim();
    if (!q) return;
    hideSuggest();
    $('searchInput').value = q;
    state.curWord = null;
    state.curDict = null;
    $('favBtn').textContent = '☆';
    $('favBtn').classList.remove('active');
    view.classList.add('hidden');
    emptyState.classList.add('hidden');
    $('resultsView').classList.remove('hidden');
    $('resultsTitle').textContent = '「' + q + '」的搜索结果';
    $('resultsList').innerHTML = '<div class="r-empty">搜索中…</div>';
    getJSON('/api/search?q=' + encodeURIComponent(q)).then(function (r) {
      var items = (r.items || []).filter(function (w) {
        return !/^[&@]\d+_/.test(w);
      });
      var total = r.total || 0;
      var note = '（共 ' + total + ' 个匹配' +
        (total > items.length
          ? '，仅显示前 ' + items.length + ' 个，可输入更具体的字母缩小范围'
          : '') + '）';
      $('resultsTitle').innerHTML = esc(q) + ' 的搜索结果<span class="dim">' + note + '</span>';
      if (!items.length) {
        $('resultsList').innerHTML =
          '<div class="r-empty">没有匹配的词条，请检查拼写或换个词典试试</div>';
        return;
      }
      var frag = document.createDocumentFragment();
      items.forEach(function (w) {
        var el = document.createElement('div');
        el.className = 'r-item';
        el.textContent = w;
        el.onclick = function () { lookup(w); };
        frag.appendChild(el);
      });
      $('resultsList').innerHTML = '';
      $('resultsList').appendChild(frag);
    });
  }

  function hideResults() {
    $('resultsView').classList.add('hidden');
    $('resultsList').innerHTML = '';
  }

  /* ---------------- help (in-app user guide) ---------------- */

  function showHelp() {
    hideSuggest();
    hideResults();
    state.curWord = null;
    state.curDict = null;
    $('favBtn').textContent = '☆';
    $('favBtn').classList.remove('active');
    view.src = '/help';
  }

  /* Called by the help page's 返回 button. */
  function closeHelp() {
    view.src = 'about:blank';
    view.classList.add('hidden');
    hideResults();
    setEmpty();
    emptyState.classList.remove('hidden');
  }

  /* ---------------- suggestions ---------------- */

  var suggestTimer = null;

  function doSuggest() {
    var q = $('searchInput').value.trim();
    if (!q) { hideSuggest(); return; }
    getJSON('/api/suggest?q=' + encodeURIComponent(q)).then(function (r) {
      var items = r.items || [];
      state.suggestItems = items;
      state.suggestIdx = -1;
      renderSuggest(items, q);
    });
  }

  function renderSuggest(items, q) {
    var box = $('suggestBox');
    if (!items.length) {
      box.innerHTML = '<div class="suggest-empty">无匹配词条</div>';
      box.classList.remove('hidden');
      return;
    }
    box.innerHTML = '';
    items.forEach(function (w, i) {
      var el = document.createElement('div');
      el.className = 'suggest-item';
      el.dataset.idx = i;
      var hl = esc(w);
      try {
        hl = esc(w).replace(new RegExp('(' + esc(q).replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')', 'i'),
                            '<b>$1</b>');
      } catch (e) {}
      el.innerHTML = '<span>' + hl + '</span>' +
        '<span class="si-dict">' + esc($('dictTitle').textContent) + '</span>';
      el.onclick = function () { lookup(w); };
      el.onmousemove = function () { state.suggestIdx = i; markSuggest(); };
      box.appendChild(el);
    });
    if (items.length >= 50) {
      var more = document.createElement('div');
      more.className = 'suggest-item suggest-more';
      more.textContent = '查看全部结果 →';
      more.onclick = function () { showResults(q); };
      box.appendChild(more);
    }
    box.classList.remove('hidden');
  }

  function markSuggest() {
    var box = $('suggestBox');
    Array.prototype.forEach.call(box.children, function (el, i) {
      el.classList.toggle('hover', i === state.suggestIdx);
    });
  }

  function hideSuggest() { $('suggestBox').classList.add('hidden'); }

  /* ---------------- history / favorites ---------------- */

  function refreshList() {
    updateTabCounts();
    var kind = state.tab === 'fav' ? 'fav' : 'history';
    var url = kind === 'fav' ? '/api/fav' : '/api/history';
    getJSON(url).then(function (r) {
      renderList(r.items || []);
    });
  }

  function visibleCount(items) {
    return (items || []).filter(function (it) {
      return !/^[&@]\d+_/.test(it.word);
    }).length;
  }

  function updateTabCounts() {
    getJSON('/api/history').then(function (r) {
      $('historyCount').textContent = visibleCount(r.items);
    });
    getJSON('/api/fav').then(function (r) {
      $('favCount').textContent = visibleCount(r.items);
    });
  }

  function renderList(items) {
    var ul = $('itemList');
    // internal thesaurus/category entries (&000_...) are transit stations;
    // never show them in history or favorites
    items = items.filter(function (it) {
      return !/^[&@]\d+_/.test(it.word);
    });
    state.currentItems = items;
    if (!items.length) {
      ul.innerHTML = '<li class="item-empty">' +
        (state.tab === 'fav' ? '还没有收藏的词条' : '暂无查询历史') + '</li>';
      updateToolbarState();
      if (state.multi) exitMulti();
      return;
    }
    updateToolbarState();
    ul.innerHTML = '';
    items.forEach(function (it) {
      var li = document.createElement('li');
      var key = it.dict + '\u0001' + it.word;
      var checked = !!state.selected[key];
      li.className = 'item';
      li.innerHTML =
        (state.multi ? '<input type="checkbox" class="it-check"' +
          (checked ? ' checked' : '') + '>' : '') +
        '<span class="it-word">' + esc(prettyWord(it.word)) + '</span>' +
        (state.multi ? '' : '<button class="it-del" title="删除">×</button>');
      var del = li.querySelector('.it-del');
      if (del) {
        del.onclick = function (e) {
          e.stopPropagation();
          var url = state.tab === 'fav'
            ? '/api/fav/remove?word=' + encodeURIComponent(it.word) +
              '&dict=' + encodeURIComponent(it.dict)
            : '/api/history/remove?word=' + encodeURIComponent(it.word) +
              '&dict=' + encodeURIComponent(it.dict);
          postJSON(url).then(refreshList);
        };
      }
      li.onclick = function () {
        if (state.multi) {
          if (state.selected[key]) {
            delete state.selected[key];
          } else {
            state.selected[key] = true;
          }
          renderList(state.currentItems);
          return;
        }
        // fill the word into the search box and look it up in the
        // currently active dictionary (not tied to the original one)
        $('searchInput').value = it.word;
        lookup(it.word);
      };
      ul.appendChild(li);
    });
  }

  /* ---------------- multi-select ---------------- */

  function exitMulti() {
    state.multi = false;
    state.selected = {};
    $('multiBtn').classList.remove('active');
    $('clearBtn').textContent = '清空';
    $('exportBtn').textContent = '导出';
    if (state.currentItems) renderList(state.currentItems);
  }

  function toggleMulti() {
    state.multi = !state.multi;
    state.selected = {};
    $('multiBtn').classList.toggle('active', state.multi);
    $('clearBtn').textContent = state.multi ? '删除所选' : '清空';
    $('exportBtn').textContent = state.multi ? '导出所选' : '导出';
    if (state.currentItems) renderList(state.currentItems);
  }

  function batchRemove(items) {
    return fetch('/api/remove-batch?kind=' + (state.tab === 'fav' ? 'fav' : 'history'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ items: items })
    }).then(function (r) { return r.json(); });
  }

  function deleteSelected() {
    var keys = Object.keys(state.selected);
    if (!keys.length) return;
    if (!confirm('确定删除选中的 ' + keys.length + ' 个词条？')) return;
    var items = keys.map(function (k) {
      var i = k.indexOf('\u0001');
      return { dict: k.slice(0, i), word: k.slice(i + 1) };
    });
    batchRemove(items).then(function (r) {
      if (r.ok) {
        state.selected = {};
        refreshList();
      }
    });
  }

  /* ---------------- drag to select (multi mode) ---------------- */

  var drag = null;
  var suppressClick = false;

  function syncItemsDOM() {
    var list = $('itemList');
    var items = state.currentItems || [];
    for (var i = 0; i < list.children.length && i < items.length; i++) {
      var li = list.children[i];
      var key = items[i].dict + '\u0001' + items[i].word;
      var cb = li.querySelector('.it-check');
      if (cb) cb.checked = !!state.selected[key];
    }
  }

  function dragTo(idx) {
    var lo = Math.min(drag.startIdx, idx);
    var hi = Math.max(drag.startIdx, idx);
    var sel = {};
    for (var k in drag.orig) sel[k] = drag.orig[k];
    var items = state.currentItems || [];
    for (var i = lo; i <= hi && i < items.length; i++) {
      var key = items[i].dict + '\u0001' + items[i].word;
      if (drag.mode === 'select') sel[key] = true;
      else delete sel[key];
    }
    state.selected = sel;
    syncItemsDOM();
  }

  /* ---------------- favorites button ---------------- */

  function updateFavBtn() {
    var btn = $('favBtn');
    if (!state.curWord) { btn.classList.remove('active'); return; }
    getJSON('/api/fav').then(function (r) {
      var favs = r.items || [];
      var hit = favs.some(function (f) {
        return f.word === state.curWord && f.dict === state.curDict;
      });
      btn.textContent = hit ? '★' : '☆';
      btn.classList.toggle('active', hit);
    });
  }

  function toggleFav() {
    if (!state.curWord) return;
    var btn = $('favBtn');
    var isFav = btn.classList.contains('active');
    var url = isFav
      ? '/api/fav/remove?word=' + encodeURIComponent(state.curWord)
      : '/api/fav/add?word=' + encodeURIComponent(state.curWord);
    postJSON(url).then(function () {
      updateFavBtn();
      if (state.tab === 'fav') refreshList();
    });
  }

  /* ---------------- remove dictionary ---------------- */

  var pendingRemove = null;

  function openRemoveDialog(d) {
    pendingRemove = d;
    $('confirmText').innerHTML =
      '确定要删除「<b>' + esc(d.title) + '</b>」吗？<br>' +
      '<span class="dim">这是 App 保存的词典副本，<br>' +
      '删除它不会影响词典源文件。</span>';
    $('confirmModal').classList.remove('hidden');
  }

  function closeRemoveDialog() {
    $('confirmModal').classList.add('hidden');
    pendingRemove = null;
  }

  function removeDict(id) {
    closeRemoveDialog();
    postJSON('/api/dicts/remove?name=' + encodeURIComponent(id))
      .then(function (r) {
        if (r.ok) {
          if (state.activeId === id) {
            state.curWord = null;
            view.src = 'about:blank';
            view.classList.add('hidden');
            emptyState.classList.remove('hidden');
          }
          loadDicts();
        }
      })
      .catch(function () {});
  }

  /* ---------------- export ---------------- */

  function exportList(kind, label) {
    var a = document.createElement('a');
    a.href = '/api/export?kind=' + kind;
    a.download = label + '.csv';
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function exportSelected() {
    var keys = Object.keys(state.selected);
    if (!keys.length) return;
    var items = keys.map(function (k) {
      var i = k.indexOf('\u0001');
      return { dict: k.slice(0, i), word: k.slice(i + 1) };
    });
    var a = document.createElement('a');
    a.href = '/api/export-selected?kind=' + (state.tab === 'fav' ? 'favorites' : 'history') +
             '&items=' + encodeURIComponent(JSON.stringify(items));
    a.download = '导出所选.csv';
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  /* ---------------- menus ---------------- */

  /* While the dictionary menu is open, the toolbar buttons (multi /
     export / clear / favorite) are disabled so nothing can be changed
     while the user is picking a dictionary. */
  function updateToolbarState() {
    var menuOpen = !$('dictMenu').classList.contains('hidden');
    var hasItems = !!(state.currentItems && state.currentItems.length);
    $('exportBtn').disabled = menuOpen || !hasItems;
    $('clearBtn').disabled = menuOpen || !hasItems;
    $('multiBtn').disabled = menuOpen || !hasItems;
    $('favBtn').disabled = menuOpen;
  }

  function hideDictMenu() {
    $('dictMenu').classList.add('hidden');
    updateToolbarState();
  }

  /* ---------------- wire up ---------------- */

  /* one of these is picked at random every time the app opens */
  var PLACEHOLDERS = [
    '我能帮到你什么？',
    '今天想认识哪个词？',
    '试试 l*ve！',
    '还记得那个词的拼写吗？一部分字母也行！',
    '今天也要背单词噢！',
    '其实输入quit并不会退出！',
    '多多使用通配符查询吧！',
  ];

  /* ctrl + wheel zoom, clamped by the host (90% - 120%) */
  function zoomBy(d) {
    fetch('/api/zoom?d=' + (d > 0 ? 1 : -1), { method: 'POST' })
      .catch(function () {});
  }

  function init() {
    document.addEventListener('wheel', function (e) {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        zoomBy(e.deltaY < 0 ? 1 : -1);
      }
    }, { passive: false });

    $('searchInput').placeholder =
      PLACEHOLDERS[Math.floor(Math.random() * PLACEHOLDERS.length)];

    loadDicts().then(function () { refreshList(); });

    $('searchBtn').onclick = function () { lookup($('searchInput').value); };
    $('searchInput').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') {
        if (state.suggestItems.length && state.suggestIdx >= 0) {
          lookup(state.suggestItems[state.suggestIdx]);
        } else {
          lookup(this.value);
        }
      } else if (e.key === 'ArrowDown') {
        e.preventDefault();
        if (state.suggestItems.length) {
          state.suggestIdx = Math.min(state.suggestIdx + 1, state.suggestItems.length - 1);
          markSuggest();
        }
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        if (state.suggestItems.length) {
          state.suggestIdx = Math.max(state.suggestIdx - 1, 0);
          markSuggest();
        }
      } else if (e.key === 'Escape') {
        hideSuggest();
        this.blur();
      }
    });
    $('searchInput').addEventListener('input', function () {
      clearTimeout(suggestTimer);
      suggestTimer = setTimeout(doSuggest, 140);
    });
    document.addEventListener('click', function (e) {
      if (!e.target.closest('.dict-wrap')) hideDictMenu();
      if (e.target === $('confirmModal')) closeRemoveDialog();
    });

    /* clicks inside the entry iframe live in another document and never
       bubble here; close the dict menu when the user clicks the entry
       view as well */
    view.addEventListener('load', function () {
      try {
        var vdoc = view.contentWindow && view.contentWindow.document;
        if (vdoc) vdoc.addEventListener('click', hideDictMenu);
      } catch (e) {}
    });

    $('confirmCancel').onclick = closeRemoveDialog;
    $('confirmDelete').onclick = function () {
      if (pendingRemove) removeDict(pendingRemove.id);
    };

    $('dictBtn').onclick = function (e) {
      e.stopPropagation();
      $('dictMenu').classList.toggle('hidden');
      updateToolbarState();
    };
    $('importBtn').onclick = function () {
      postJSON('/api/dicts/pick').catch(function () {});
    };

    $('favBtn').onclick = toggleFav;
    $('multiBtn').onclick = toggleMulti;
    $('helpBtn').onclick = showHelp;

    $('resultsClose').onclick = function () {
      hideResults();
      setEmpty();
      emptyState.classList.remove('hidden');
    };

    /* drag-select in multi mode */
    var listEl = $('itemList');
    listEl.addEventListener('mousedown', function (e) {
      if (!state.multi || e.button !== 0) return;
      var item = e.target.closest ? e.target.closest('.item') : null;
      if (!item) return;
      var idx = Array.prototype.indexOf.call(listEl.children, item);
      if (idx < 0 || !state.currentItems || idx >= state.currentItems.length) return;
      var it = state.currentItems[idx];
      var key = it.dict + '\u0001' + it.word;
      drag = {
        startIdx: idx,
        mode: state.selected[key] ? 'deselect' : 'select',
        orig: {},
        moved: false,
        startX: e.clientX,
        startY: e.clientY,
        lastIdx: idx,
      };
      for (var k in state.selected) drag.orig[k] = state.selected[k];
    });

    document.addEventListener('mousemove', function (e) {
      if (!drag) return;
      if (!drag.moved &&
          Math.abs(e.clientX - drag.startX) + Math.abs(e.clientY - drag.startY) > 4) {
        drag.moved = true;
      }
      if (!drag.moved) return;
      var el = document.elementFromPoint(e.clientX, e.clientY);
      var item = el && el.closest ? el.closest('.item') : null;
      if (item && listEl.contains(item)) {
        var idx = Array.prototype.indexOf.call(listEl.children, item);
        if (idx >= 0) drag.lastIdx = idx;
      }
      dragTo(drag.lastIdx);
    });

    document.addEventListener('mouseup', function (e) {
      if (!drag) return;
      if (drag.moved && e.button === 0) {
        suppressClick = true;
        setTimeout(function () { suppressClick = false; }, 80);
      }
      drag = null;
    });

    document.addEventListener('click', function (e) {
      if (suppressClick) {
        suppressClick = false;
        e.stopPropagation();
        e.preventDefault();
      }
    }, true);

    $('tabHistory').onclick = function () { setTab('history'); };
    $('tabFav').onclick = function () { setTab('fav'); };
    function setTab(kind) {
      state.tab = kind;
      $('tabHistory').classList.toggle('active', kind === 'history');
      $('tabFav').classList.toggle('active', kind === 'fav');
      if (state.multi) exitMulti();
      refreshList();
    }

    $('exportBtn').onclick = function () {
      if (state.multi) {
        exportSelected();
        return;
      }
      exportList(state.tab === 'fav' ? 'favorites' : 'history',
                 state.tab === 'fav' ? '收藏' : '查询历史');
    };
    $('clearBtn').onclick = function () {
      if (state.multi) {
        deleteSelected();
        return;
      }
      var url = state.tab === 'fav' ? '/api/fav/clear' : '/api/history/clear';
      if (!confirm(state.tab === 'fav' ? '清空全部收藏？' : '清空全部查询历史？')) return;
      postJSON(url).then(function () {
        refreshList();
      });
    };

    view.addEventListener('load', onViewLoaded);
  }

  document.addEventListener('DOMContentLoaded', init);

  /* expose for host-side automation (runJavaScript) */
  window.lookup = lookup;
  window.loadDicts = loadDicts;
  window.refreshList = refreshList;
  window.switchDict = switchDict;
  window.zoomBy = zoomBy;
  window.onIframeNavigated = onIframeNavigated;
  window.closeHelp = closeHelp;
  window.state = state;
})();
