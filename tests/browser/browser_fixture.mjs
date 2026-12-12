import { readFile } from 'node:fs/promises';
import vm from 'node:vm';

// An event/DOM fixture, deliberately without layout or paint emulation.
class Events {
  listeners = new Map();
  addEventListener(type, fn, options) {
    const entries = this.listeners.get(type) || [];
    entries.push({ fn, once: options?.once });
    this.listeners.set(type, entries);
  }
  removeEventListener(type, fn) {
    this.listeners.set(type, (this.listeners.get(type) || []).filter(entry => entry.fn !== fn));
  }
  dispatchEvent(event) {
    event.target ||= this;
    event.preventDefault ||= () => { event.defaultPrevented = true; };
    for (const entry of [...(this.listeners.get(event.type) || [])]) {
      entry.fn(event);
      if (entry.once) this.removeEventListener(event.type, entry.fn);
    }
    if (event.bubbles && this.parentElement) this.parentElement.dispatchEvent(event);
    return !event.defaultPrevented;
  }
}

class Element extends Events {
  constructor(tag, document) {
    super();
    Object.assign(this, { tag, document, children: [], dataset: {}, attributes: {}, hidden: false, inert: false, className: '', id: '', html: '', text: '' });
    this.classList = {
      contains: name => this.className.split(' ').includes(name),
      add: (...names) => { this.className = [...new Set([...this.className.split(' '), ...names])].join(' '); },
      remove: (...names) => { this.className = this.className.split(' ').filter(name => !names.includes(name)).join(' '); },
    };
  }
  append(...children) { children.forEach(child => this.appendChild(child)); }
  appendChild(child) { child.parentElement = this; this.children.push(child); return child; }
  replaceChildren(...children) { this.children = []; this.html = ''; this.text = ''; this.append(...children); }
  get innerHTML() { return this.html; }
  set innerHTML(value) { this.replaceChildren(); this.html = value; }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
  set textContent(value) { this.replaceChildren(); this.text = value; }
  getAttribute(name) {
    if (name === 'id') return this.id || null;
    if (name.startsWith('data-')) return this.dataset[name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] ?? null;
    return this.attributes[name] ?? null;
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  hasAttribute(name) { return this.getAttribute(name) !== null; }
  matches(selector) {
    return selector.split(',').some(raw => {
      let part = raw.trim();
      let excluded = false;
      part = part.replace(/:not\(([^)]+)\)/g, (_, inner) => { excluded ||= this.matches(inner); return ''; });
      if (excluded) return false;
      const tag = part.match(/^[a-z]+/i)?.[0];
      if (tag && this.tag !== tag) return false;
      for (const [, name] of part.matchAll(/\.([\w-]+)/g)) if (!this.classList.contains(name)) return false;
      for (const [, id] of part.matchAll(/#([\w-]+)/g)) if (this.id !== id) return false;
      for (const [, name, value] of part.matchAll(/\[([\w-]+)(?:=['"]?([^'"\]]+)['"]?)?\]/g)) {
        if (!this.hasAttribute(name) || (value !== undefined && this.getAttribute(name) !== value)) return false;
      }
      return Boolean(part);
    });
  }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) { return this.matches(selector) ? this : this.parentElement?.closest?.(selector) || null; }
  contains(other) { return this === other || this.children.some(child => child.contains(other)); }
  focus() { this.document.activeElement = this; }
  click() { this.dispatchEvent({ type: 'click', bubbles: true }); }
}

export function browserFixture() {
  const document = new Events();
  const body = new Element('body', document);
  Object.assign(document, {
    body, readyState: 'loading', activeElement: body,
    createElement: tag => new Element(tag, document),
    createTextNode: text => { const node = new Element('text', document); node.textContent = text; return node; },
    querySelectorAll: selector => body.querySelectorAll(selector),
    querySelector: selector => body.querySelector(selector),
    getElementById: id => body.querySelector(`#${id}`),
  });
  body.parentElement = document;
  const add = (parent, tag, id = '', className = '', dataset = {}) => {
    const element = new Element(tag, document);
    Object.assign(element, { id, className, dataset });
    parent.appendChild(element);
    return element;
  };
  const timers = [];
  const window = new Events();
  Object.assign(window, { location: { search: '', origin: 'https://test' }, setTimeout: fn => timers.push(fn), clearTimeout() {} });
  const requests = [];
  const fetch = (url, options) => new Promise((resolve, reject) => { requests.push({ url, ...options, resolve, reject }); });
  const flush = async () => { await new Promise(resolve => setImmediate(resolve)); };
  const load = async (files, globals = {}) => {
    const context = vm.createContext({
      window, document, Element, URLSearchParams, AbortController, fetch, navigator: {},
      performance: { getEntriesByType: () => [] },
      CustomEvent: class { constructor(type, values) { this.type = type; Object.assign(this, values); } },
      ...globals,
    });
    for (const filename of files) {
      const source = await readFile(new URL(`../../app/static/js/${filename}`, import.meta.url), 'utf8');
      const module = new vm.SourceTextModule(source, { context });
      await module.link(() => { throw new Error('unexpected import'); });
      await module.evaluate();
    }
    document.dispatchEvent({ type: 'DOMContentLoaded' });
  };
  return { document, body, add, window, requests, timers, flush, load };
}
