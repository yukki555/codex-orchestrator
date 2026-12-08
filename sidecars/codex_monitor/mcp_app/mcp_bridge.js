"use strict";

(() => {
  const { App, applyDocumentTheme, applyHostStyleVariables } = window.CodexMonitorMcpSdk;
  const app = new App({ name: "Codex Monitor", version: "4.5.0" }, {}, { autoResize: false });
  const tokens = {
    "--color-background-primary": "--background",
    "--color-background-secondary": "--card",
    "--color-text-primary": "--foreground",
    "--color-text-secondary": "--muted-foreground",
    "--color-border-primary": "--border",
    "--color-ring-primary": "--primary",
    "--color-text-danger": "--error",
    "--font-sans": "--font-family",
  };
  let theme;
  let cssVariables;

  function applyHostContext(ctx) {
    if (!ctx) return;
    if (ctx.theme) {
      theme = ctx.theme;
      applyDocumentTheme(theme);
    }
    const variables = ctx.styles?.variables;
    if (variables) {
      applyHostStyleVariables(variables);
      cssVariables = { ...cssVariables };
      for (const [name, token] of Object.entries(tokens)) {
        if (typeof variables[name] === "string") cssVariables[token] = variables[name];
      }
    }
    window.CodexMonitorHost?.applyTheme({ theme, cssVariables });
  }

  app.ontoolinput = () => {};
  app.ontoolresult = () => {};
  app.onhostcontextchanged = applyHostContext;
  const ready = Promise.resolve().then(() => app.connect()).then(() => {
    applyHostContext(app.getHostContext());
  });

  const maxCalls = 3;
  let activeCalls = 0;
  const queue = [];
  const abortError = () => Object.assign(new Error("Aborted"), { name: "AbortError" });

  function acquire(signal) {
    if (signal?.aborted) return Promise.reject(abortError());
    if (activeCalls < maxCalls) {
      activeCalls += 1;
      return Promise.resolve();
    }
    return new Promise((resolve, reject) => {
      function cancel() {
        queue.splice(queue.indexOf(start), 1);
        reject(abortError());
      }
      function start() {
        signal?.removeEventListener("abort", cancel);
        resolve();
      }
      queue.push(start);
      signal?.addEventListener("abort", cancel, { once: true });
    });
  }

  function release() {
    const next = queue.shift();
    if (next) next();
    else activeCalls -= 1;
  }

  function abortable(promise, signal) {
    if (!signal) return promise;
    return new Promise((resolve, reject) => {
      const cancel = () => reject(abortError());
      if (signal.aborted) cancel();
      else signal.addEventListener("abort", cancel, { once: true });
      promise.then(
        (value) => {
          signal.removeEventListener("abort", cancel);
          resolve(value);
        },
        (error) => {
          signal.removeEventListener("abort", cancel);
          reject(error);
        },
      );
    });
  }

  function serializeQuery(query) {
    if (!(query instanceof URLSearchParams)) return query;
    return Object.fromEntries(Array.from(new Set(query.keys()), (key) => {
      const values = query.getAll(key);
      return [key, values.length === 1 ? values[0] : values];
    }));
  }

  window.CodexMonitorTransport = {
    surface: "global",
    defaultScope: "all",
    hideCurrentScope: true,
    ready,
    getInitialTheme: () => ({ theme, cssVariables }),
    async request({ method = "GET", path, query = null, headers = {}, body, signal }) {
      const payload = { method, path, headers };
      if (query !== null) payload.query = serializeQuery(query);
      if (body !== undefined) payload.body = body;

      await acquire(signal);
      // A host that cannot cancel may still count an aborted RPC until it settles.
      const pending = abortable(ready, signal).then(() => {
        if (signal?.aborted) throw abortError();
        return app.callServerTool({ name: "monitor_api", arguments: payload }, { signal });
      }).finally(release);
      const result = await abortable(pending, signal);
      const response = result.structuredContent;
      if (result.isError || !response) throw new Error("Codex Monitor API request failed");
      const { status, headers: responseHeaders, body: responseBody } = response;
      return {
        ok: status >= 200 && status < 300,
        status,
        headers: { get: (name) => responseHeaders[name.toLowerCase()] ?? null },
        async json() { return responseBody; },
      };
    },
  };
})();
