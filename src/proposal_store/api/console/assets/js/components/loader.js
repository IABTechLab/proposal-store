/** What a page shows while its data loads. index.html holds the same markup, for before the scripts arrive. */

const LOADER = `<div class="loader" role="status"><span class="spinner" aria-hidden="true"></span>Loading…</div>`;

let shown = null;

/** Draws one page into #main. A new page starts with the loader, in an element of its own, so a slow page the
    person has left cannot draw over the one they are on. The same page again stays up, with only the bar on top. */
export async function draw(view, failed){
  let main = document.querySelector("#main");
  if (location.hash !== shown || !main.firstChild) {
    const next = main.cloneNode(false);
    next.innerHTML = LOADER; main.replaceWith(next); main = next;
    shown = location.hash;
  }
  main.setAttribute("aria-busy", "true");
  try { await view(main); return main.isConnected; }
  catch (e) { if (main.isConnected) main.innerHTML = failed(e); return false; }
  finally { main.removeAttribute("aria-busy"); }
}
