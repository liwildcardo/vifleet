/**
 * Tab-close lifecycle.
 *
 * `beforeunload` makes the browser show its native confirm dialog when the
 * tab is about to close (wording is browser-controlled). `pagehide` fires on
 * a real unload and sends the goodbye beacon, which starts the server-side
 * grace countdown toward exit + BPi restore. Active simulations defer that
 * automatic cleanup so downloads continue until the user stops them. A
 * (re)loaded page announces itself with `apiHello`, cancelling the countdown —
 * an F5 refresh must never kill the tool.
 */

import { apiGoodbye, apiHello } from './api';

/**
 * The goodbye beacon triggers automatic exit + BPi restore when no simulation
 * is active, so it must only go out when the browser has actually shown (or
 * would show) its confirm dialog.
 * Browsers suppress `beforeunload` dialogs without user activation — e.g. a
 * tab opened and closed without touching the page — and without that
 * confirmation the tool must keep running (spec: never restore unconfirmed).
 */
function userConfirmedClose(): boolean {
  const ua = (navigator as { userActivation?: { hasBeenActive?: boolean } }).userActivation;
  return ua?.hasBeenActive !== false; // unknown API => assume the dialog showed
}

export function registerLifecycle(): void {
  window.addEventListener('beforeunload', (e) => {
    e.preventDefault();
    e.returnValue = '';
  });
  window.addEventListener('pagehide', () => {
    if (userConfirmedClose()) apiGoodbye();
  });
  void apiHello();
}
