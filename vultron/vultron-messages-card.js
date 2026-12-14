// SPDX-License-Identifier: GPL-3.0-or-later
class VultronMessagesCard extends HTMLElement {
  constructor() {
    super();
    this._cachedStates = null;
  }

  // 1. Zwykły escape - neutralizuje wszystko. Używamy tego do tytułów i nadawców.
  _esc(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  // 2. Zaawansowany, natywny Sanitizer HTML - tylko do treści wiadomości
  _sanitizeHTML(htmlString) {
    if (!htmlString) return "";

    // Lista dozwolonych tagów (z wielkich liter, bo tak przetwarza je DOM)
    const allowedTags = ['P', 'BR', 'STRONG', 'B', 'I', 'EM', 'U', 'A', 'UL', 'OL', 'LI', 'SPAN', 'DIV'];

    // Tworzymy wirtualny dokument w pamięci (bezpieczne parsowanie)
    const parser = new DOMParser();

    // Funkcja rekurencyjnie czyszcząca węzły
    const cleanNode = (node) => {
      // Jeśli to zwykły tekst - przepuszczamy
      if (node.nodeType === Node.TEXT_NODE) {
        return document.createTextNode(node.textContent);
      }
      // Ignorujemy komentarze i inne dziwne twory
      if (node.nodeType !== Node.ELEMENT_NODE) {
        return document.createDocumentFragment();
      }

      const tagName = node.tagName.toUpperCase();

      // Jeśli tag NIE JEST na naszej białej liście, ignorujemy go, ale wyciągamy z niego sam tekst
      if (!allowedTags.includes(tagName)) {
        const frag = document.createDocumentFragment();
        for (const child of node.childNodes) {
          frag.appendChild(cleanNode(child));
        }
        return frag;
      }

      // Jeśli tag jest dozwolony - TWORZYMY GO CAŁKOWICIE OD NOWA
      // Dzięki temu pozbywamy się wszystkich złośliwych atrybutów (np. onload, onclick, style)
      const el = document.createElement(tagName.toLowerCase());

      // SPECJALNA OBSŁUGA LINKÓW (<a>)
      if (tagName === 'A') {
        const href = node.getAttribute('href');
        // Pozwalamy tylko na bezpieczne linki (żadnego javascript: itp.)
        if (href && (href.startsWith('http://') || href.startsWith('https://'))) {
          el.setAttribute('href', href);
          el.setAttribute('target', '_blank'); // Wymusza otwarcie w nowej karcie
          el.setAttribute('rel', 'noopener noreferrer'); // Standard bezpieczeństwa
          el.style.color = 'var(--primary-color)'; // Ładne kolorowanie linków pod motyw HA
          el.style.textDecoration = 'underline';
        } else {
          // Jeśli link był zły, zamieniamy go w zwykły span
          return document.createTextNode(node.textContent);
        }
      }

      // Kopiujemy dzieci węzła
      for (const child of node.childNodes) {
        el.appendChild(cleanNode(child));
      }

      return el;
    };

    // Budujemy czysty wynik
    const wrapper = document.createElement('div');
    // Zamiana klasycznych enterów na <br> w razie gdyby vulcan wysłał plain-text
    const preProcessedHtml = htmlString.replace(/\n/g, '<br>');
    const doc2 = parser.parseFromString(preProcessedHtml, 'text/html');

    for (const child of doc2.body.childNodes) {
      wrapper.appendChild(cleanNode(child));
    }

    return wrapper.innerHTML;
  }

  _normalizeDateToISO(dateStr) {
    if (!dateStr || typeof dateStr !== 'string') return '—';
    if (/^\d{4}-\d{2}-\d{2}$/.test(dateStr)) return dateStr;
    if (/^\d{4}-\d{2}-\d{2}[\s+T]\d{1,2}:\d{2}/.test(dateStr)) return dateStr.split(/[\sT]/)[0];

    const parts = dateStr.split('.').map(p => p.trim());
    if (parts.length === 2 || parts.length === 3) {
      const day   = parts[0].padStart(2, '0');
      const month = parts[1].padStart(2, '0');
      let year    = parts[2] || new Date().getFullYear().toString();
      if (year.length === 2) year = (parseInt(year, 10) < 70 ? '20' : '19') + year;
      if (year.length === 4 && !isNaN(parseInt(day)) && !isNaN(parseInt(month))) {
        return `${year}-${month}-${day}`;
      }
    }
    return dateStr;
  }

  // Treść przeczytanych wiadomości i status przeczytania przez Vultrona:
  // żądanie do input_text.vultron_zadanie, odpowiedź w sensorze. Status
  // zmienia się tylko w Home Assistant, nigdy w eduVULCAN.
  _nonce() {
    return Array.from({ length: 8 }, () => Math.floor(Math.random() * 16).toString(16)).join('');
  }

  _sendRequest(value) {
    return Promise.resolve(this._hass.callService('input_text', 'set_value', {
      entity_id: 'input_text.vultron_zadanie', value,
    }));
  }

  _requestBody(id, gdansk = false) {
    const body = this.querySelector('#m-body');
    if (this._pending) clearTimeout(this._pending.timer);
    this._pending = null;
    if (!this._hass.states['input_text.vultron_zadanie']) {
      body.innerText = 'Treść przeczytanych wiadomości wymaga pomocnika input_text.vultron_zadanie (README → Wiadomości).';
      return;
    }
    const nonce = this._nonce();
    body.innerText = 'Wczytywanie treści…';
    const timer = setTimeout(() => {
      if (this._pending?.nonce !== nonce) return;
      this._pending = null;
      body.innerText = 'Vultron nie odpowiada. Spróbuj za chwilę.';
    }, 5000);
    this._pending = { id, nonce, timer, gdansk };
    this._sendRequest(`otworz:${id}:${nonce}`).catch(() => {
      if (this._pending?.nonce !== nonce) return;
      clearTimeout(timer);
      this._pending = null;
      body.innerText = 'Nie udało się wysłać żądania do Home Assistanta.';
    });
  }

  _checkResponse(hass) {
    const p = this._pending;
    if (!p) return;
    const entity = p.gdansk ? 'sensor.vultron_gdansk_wiadomosc_otwarta' : 'sensor.vultron_wiadomosc_otwarta';
    const a = hass.states[entity]?.attributes;
    if (!a || a.nonce !== p.nonce || (p.gdansk && a.id !== p.id)) return;
    clearTimeout(p.timer);
    this._pending = null;
    const body = this.querySelector('#m-body');
    if (p.gdansk) {
      body.textContent = a.tresc || (a.blad ? 'Treść tej wiadomości nie jest już dostępna w pamięci Vultrona.' : '(brak treści)');
    } else if (a.tresc) body.innerHTML = this._sanitizeHTML(a.tresc);
    else body.innerText = a.blad ? 'Nie ma tej wiadomości w bazie Vultrona.' : '(brak treści)';
  }

  _showStatusButton(msg, isUnread) {
    const btn = this.querySelector('#btn-status');
    if (!msg.id) {
      btn.style.display = 'none';
      return;
    }
    btn.style.display = '';
    btn.innerText = isUnread ? 'Oznacz jako przeczytaną' : 'Oznacz jako nieprzeczytaną';
    btn.onclick = () => {
      if (!this._hass.states['input_text.vultron_zadanie']) {
        this.querySelector('#m-body').innerText = 'Zmiana statusu wymaga pomocnika input_text.vultron_zadanie (README → Wiadomości).';
        return;
      }
      this._sendRequest(`status:${msg.id}:${isUnread ? 1 : 0}:${this._nonce()}`).catch(() => {});
      this.querySelector('#modal-overlay').style.display = 'none';
    };
  }

  set hass(hass) {
    if (!this.content) {
      this.innerHTML = `
        <ha-card>
          <style>
            .msg-item {
              padding: 12px 14px;
              border-radius: 8px;
              cursor: pointer;
              background: var(--card-background-color);
              transition: background 0.2s;
              margin-bottom: 8px;
              border: 1px solid var(--divider-color);
              user-select: none;
              display: flex;
              justify-content: space-between;
              align-items: flex-start;
            }
            .msg-item:hover {
              background: var(--secondary-background-color);
            }
            .msg-unread {
              border: 2px solid var(--error-color) !important;
              box-shadow: 0 2px 5px rgba(0,0,0,0.1);
            }
            .msg-chevron {
              color: var(--divider-color);
              margin-top: 6px;
              flex-shrink: 0;
            }
            #modal-overlay {
              display: none;
              position: fixed;
              top: 0; left: 0; width: 100%; height: 100%;
              background: rgba(0,0,0,0.7);
              z-index: 10000;
              align-items: center;
              justify-content: center;
              backdrop-filter: blur(3px);
              user-select: none;
            }
            #modal-content {
              background: var(--ha-card-background, var(--card-background-color));
              width: 90%;
              max-width: 600px;
              max-height: 85%;
              border-radius: 12px;
              padding: 20px;
              overflow-y: auto;
              box-shadow: 0 10px 25px rgba(0,0,0,0.5);
              border: 1px solid var(--divider-color);
              user-select: text !important;
            }
            #modal-close {
              float: right;
              cursor: pointer;
              padding: 5px;
              color: var(--secondary-text-color);
            }
            .msg-modal-header { border-bottom: 1px solid var(--divider-color); margin-bottom: 15px; padding-bottom: 10px; }
            .msg-modal-body {
              line-height: 1.6;
              font-size: 15px;
              color: var(--primary-text-color);
            }
            .msg-modal-body p { margin-top: 0; margin-bottom: 10px; }
            .msg-modal-meta { font-size: 12px; color: var(--secondary-text-color); margin-bottom: 5px; }
            .msg-modal-subject { font-size: 16px; font-weight: bold; margin-bottom: 10px; color: var(--primary-color); }
          </style>

          <div id="container" style="padding: 16px;">
            <div id="header" style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; border-bottom: 2px solid var(--primary-color); padding-bottom: 8px;">
              <div id="title" style="font-size: 1.1em; font-weight: 500; color: var(--primary-text-color);">Wiadomości</div>
              <div id="stats" style="font-size: 0.85em; font-weight: bold; color: var(--primary-color);"></div>
            </div>
            <div id="messages-list"></div>
          </div>

          <div id="modal-overlay">
            <div id="modal-content">
              <div id="modal-close"><ha-icon icon="mdi:close"></ha-icon></div>
              <div class="msg-modal-header">
                <div id="m-meta" class="msg-modal-meta"></div>
                <div id="m-sender" style="font-weight: bold; font-size: 15px; color: var(--primary-text-color);"></div>
                <div id="m-subject" class="msg-modal-subject"></div>
              </div>
              <div id="m-body" class="msg-modal-body"></div>
              <div style="margin-top: 20px; text-align: center;">
                <ha-button appearance="plain" id="btn-status" style="display: none;"></ha-button>
                  <ha-button appearance="plain" id="btn-inbox" style="display: none;">Otwórz skrzynkę GPE</ha-button>
                <ha-button id="btn-close">Zamknij</ha-button>
              </div>
            </div>
          </div>
        </ha-card>
      `;
      this.content = this.querySelector('#messages-list');
      this.stats = this.querySelector('#stats');
      this.titleEl = this.querySelector('#title');

      const overlay = this.querySelector('#modal-overlay');
      overlay.addEventListener('click', (e) => {
        if (
          e.target === overlay ||
          e.target.closest('#modal-close') ||
          e.target.closest('#btn-close')
        ) {
          if (this._pending) clearTimeout(this._pending.timer);
          this._pending = null;
          overlay.style.display = 'none';
        }
      });
    }

    this._hass = hass;
    this._checkResponse(hass);

    const stateObj = hass.states[this.config.entity];
    if (!stateObj) return;

    // GPE splits large mailboxes across sensors to fit HA's attribute limit.
    // Include page states in the cache so a read-status change also refreshes.
    const pageIds = stateObj.attributes.page_entities || [];
    const states = [stateObj, ...pageIds.map(id => hass.states[id]).filter(Boolean)];
    if (this._cachedStates?.length === states.length &&
        states.every((state, index) => state === this._cachedStates[index])) return;
    this._cachedStates = states;

    const rawMessages = states.flatMap(state => state.attributes.wiadomosci || []);
    this.stats.innerText = stateObj.attributes.stats || "";
    this.titleEl.innerText = stateObj.attributes.friendly_name || "Wiadomości";

    // Normalizujemy wartość przeczytana: obsługuje boolean false, string "false", 0, "0"
    const isUnreadMsg = (msg) => {
      const v = msg.przeczytana;
      return v === false || v === 0 || v === 'false' || v === '0';
    };

    // Sortujemy: nieprzeczytane na górze, potem po dacie malejąco
    let sortedMessages = [...rawMessages].sort((a, b) => {
      const aUnread = isUnreadMsg(a) ? 1 : 0;
      const bUnread = isUnreadMsg(b) ? 1 : 0;
      if (bUnread !== aUnread) return bUnread - aUnread;
      const dateA = this._normalizeDateToISO(a.data);
      const dateB = this._normalizeDateToISO(b.data);
      return dateB.localeCompare(dateA);
    });

    if (this.config.limit && this.config.limit > 0) sortedMessages = sortedMessages.slice(0, this.config.limit);

    if (sortedMessages.length === 0) {
      this.content.innerHTML = `<div style="text-align: center; padding: 20px; opacity: 0.5;">Brak wiadomości</div>`;
      return;
    }

    this.content.innerHTML = '';
    sortedMessages.forEach((msg) => {
      const isUnread = isUnreadMsg(msg);
      const displayDate = this._normalizeDateToISO(msg.data);

      const item = document.createElement('div');
      item.className = `msg-item${isUnread ? ' msg-unread' : ''}`;

      item.innerHTML = `
        <div style="flex: 1; position: relative; padding-right: 80px;">
          <div style="position: absolute; top: 10px; right: 12px;">
            <span style="font-weight: 600; color: var(--primary-color); background: var(--secondary-background-color); padding: 3px 8px; border-radius: 6px; font-size: 0.81em; white-space: nowrap;">
              ${this._esc(displayDate)}
            </span>
          </div>
          ${isUnread ? `<ha-icon icon="mdi:circle" style="position: absolute; top: 32px; right: 14px; --mdc-icon-size: 10px; color: var(--error-color);"></ha-icon>` : ''}
          <div style="font-weight: ${isUnread ? 'bold' : 'normal'}; font-size: 1.05em; color: var(--primary-text-color); margin-bottom: 4px; padding-top: 2px;">
            ${this._esc(msg.nadawca || '?')}
          </div>
          <div style="font-size: 0.93em; color: var(--primary-text-color); opacity: 0.92; line-height: 1.38;">
            ${this._esc(msg.temat || '(brak tematu)')}
          </div>
        </div>
        <ha-icon icon="mdi:chevron-right" class="msg-chevron"></ha-icon>
      `;

      item.onclick = () => {
        // Providers exposing headers only can link to their web inbox.
        // Keep the existing body preview for eduVULCAN messages.
        if (!msg.tresc && !msg.body_id && msg.url) {
          try {
            const url = new URL(msg.url);
            if (url.protocol === 'https:' && !url.username && !url.password) {
              window.open(url.href, '_blank', 'noopener,noreferrer');
              return;
            }
          } catch {
            // Invalid URLs fall back to the local metadata preview.
          }
        }
        // Tytuł i nadawca to zwykły tekst (innerText) = pełne bezpieczeństwo
        this.querySelector('#m-meta').innerText = displayDate;
        this.querySelector('#m-sender').innerText = msg.nadawca || '—';
        this.querySelector('#m-subject').innerText = msg.temat || '(brak tematu)';

        // Treść przepuszczamy przez nasz nowy, bezpieczny system!
        // Bez treści: przeczytana = archiwalna (backend nie wysyła treści
        // przeczytanych); nieprzeczytana = treść usunięta przez limit 16 KB HA.
        // Bez treści w sensorze (przeczytana albo skrócona przez limit 16 KB HA):
        // pobranie na żądanie z bazy Vultrona, gdy wiadomość ma id (eduVULCAN).
        // Odpowiedź na żądanie z poprzednio otwartej wiadomości już nie pasuje.
        if (this._pending) clearTimeout(this._pending.timer);
        this._pending = null;
        const body = this.querySelector('#m-body');
        body.style.whiteSpace = msg.body_id ? 'pre-wrap' : '';
        const inbox = this.querySelector('#btn-inbox');
        inbox.style.display = msg.body_id ? '' : 'none';
        inbox.onclick = msg.body_id ? () => window.open(
          'https://uonetplus-wiadomosciplus.edu.gdansk.pl/gdansk/App/odebrane', '_blank', 'noopener,noreferrer'
        ) : null;
        if (msg.tresc) {
          body.innerHTML = this._sanitizeHTML(msg.tresc);
        } else if (msg.body_id) {
          this._requestBody(msg.body_id, true);
        } else if (msg.id) {
          this._requestBody(msg.id);
        } else {
          this.querySelector('#m-body').innerHTML = msg.przeczytana
            ? "Treść wiadomości archiwalnej dostępna w aplikacji EduVulcan."
            : "Treść nie zmieściła się w Home Assistant – przeczytaj ją w aplikacji EduVulcan.";
        }
        this._showStatusButton(msg, isUnread);

        this.querySelector('#modal-overlay').style.display = 'flex';
      };

      this.content.appendChild(item);
    });
  }

  setConfig(config) { if (!config.entity) throw new Error('Entity missing'); this.config = config; }
  getCardSize() { return 4; }
}

customElements.define('vultron-messages-card', VultronMessagesCard);
