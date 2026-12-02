// Live SVG preview for "Image to SVG (Unlimited-SVG)".
//
// The node streams decoded text over the websocket as `unlimited_svg.stream` events
// (see unlimited_svg/live_preview.py). This extension closes still-open tags, crops the gray
// DeepEncoder letterbox like the final output, and draws the partial SVG inside the node.
// SVGs are shown through an <img> element, so scripts or external references in model output
// never run or load.

const { app } = window.comfyAPI.app;
const { api } = window.comfyAPI.api;

const NODE_TYPE = "UnlimitedSVGGenerate";
const EVENT = "unlimited_svg.stream";
const SETTING_ID = "UnlimitedSVG.LivePreview";
const PREVIEW_MIN_HEIGHT = 200;
const SVG_NS = "http://www.w3.org/2000/svg";
const TAG_RE = /<!--[^]*?-->|<!\[CDATA\[[^]*?\]\]>|<(\/?)([A-Za-z][\w:.-]*)(?:[^<>"']|"[^"]*"|'[^']*')*?>/g;

// Per node (execution id): { text, padBox, tokens, broken, view }
const streams = new Map();

function previewEnabled() {
    const value = app.extensionManager?.setting?.get?.(SETTING_ID) ?? app.ui?.settings?.getSettingValue?.(SETTING_ID);
    return value !== false;
}

// Cut the text to a parseable SVG: from `<svg` to the last complete tag, plus closing tags for
// every element still open. Mirrors svg_utils._repair_svg_xml closely enough for a preview.
export function closePartialSvg(text) {
    const start = text.search(/<svg\b/i);
    if (start < 0) return null;
    const fragment = text.slice(start);
    const stack = [];
    let end = 0;
    TAG_RE.lastIndex = 0;
    for (let m = TAG_RE.exec(fragment); m !== null; m = TAG_RE.exec(fragment)) {
        if (fragment.slice(end, m.index).includes("<")) break;
        const [markup, closing, name] = m;
        end = TAG_RE.lastIndex;
        if (!name) continue;
        if (closing) {
            const at = stack.lastIndexOf(name);
            if (at >= 0) stack.length = at;
        } else if (!markup.endsWith("/>")) {
            stack.push(name);
        }
        if (!stack.length) break;
    }
    if (!end) return null;
    let closed = fragment.slice(0, end);
    for (let i = stack.length - 1; i >= 0; i--) closed += `</${stack[i]}>`;
    return closed;
}

function withNamespaces(svgText) {
    const open = svgText.match(/<svg\b(?:[^<>"']|"[^"]*"|'[^']*')*>/i);
    if (!open) return svgText;
    let tag = open[0];
    if (!/\sxmlns\s*=/.test(tag)) tag = tag.replace(/^<svg\b/i, `<svg xmlns="${SVG_NS}"`);
    if (/\bxlink:/.test(svgText) && !/\sxmlns:xlink\s*=/.test(tag)) {
        tag = tag.replace(/^<svg\b/i, '<svg xmlns:xlink="http://www.w3.org/1999/xlink"');
    }
    return tag + svgText.slice(open.index + open[0].length);
}

function parseLength(value, fallback) {
    const n = parseFloat(value ?? "");
    return Number.isFinite(n) ? n : fallback;
}

// Fit the viewBox to the source image using the same geometry as the final node output.
export function cropLetterbox(svgText, padBox) {
    const doc = new DOMParser().parseFromString(withNamespaces(svgText), "image/svg+xml");
    if (doc.getElementsByTagName("parsererror").length) return null;
    const root = doc.documentElement;
    const canvas = padBox?.canvas_size ?? 2048;
    const vb = (root.getAttribute("viewBox") ?? "").trim().split(/[\s,]+/).map(Number);
    const [vx, vy, vw, vh] = vb.length === 4 && vb.every(Number.isFinite) && vb[2] > 0 && vb[3] > 0
        ? vb
        : [0, 0, parseLength(root.getAttribute("width"), canvas), parseLength(root.getAttribute("height"), canvas)];

    if (padBox) {
        const sx = vw / canvas;
        const sy = vh / canvas;
        root.setAttribute("viewBox", `${vx + padBox.x * sx} ${vy + padBox.y * sy} ${padBox.width * sx} ${padBox.height * sy}`);
        root.setAttribute("width", String(padBox.orig_width));
        root.setAttribute("height", String(padBox.orig_height));
    }
    return new XMLSerializer().serializeToString(doc);
}

function findNode(executionId) {
    // Execution ids look like "12" or, inside subgraphs, "5:12".
    const parts = String(executionId).split(":");
    let graph = app.rootGraph ?? app.graph;
    let node = null;
    for (const part of parts) {
        node = graph?.getNodeById?.(Number(part)) ?? graph?.getNodeById?.(part) ?? null;
        if (!node) return null;
        graph = node.subgraph ?? graph;
    }
    return node;
}

function ensureView(node) {
    if (node.__unlimitedSvgLive) return node.__unlimitedSvgLive;

    const container = document.createElement("div");
    container.style.cssText =
        "position:relative;width:100%;height:100%;display:none;border-radius:6px;overflow:hidden;"
        + "background:#fff;box-sizing:border-box;";
    const img = document.createElement("img");
    img.alt = "Live SVG preview";
    img.draggable = false;
    img.style.cssText = "width:100%;height:100%;object-fit:contain;display:block;";
    const status = document.createElement("div");
    status.style.cssText =
        "position:absolute;left:6px;bottom:6px;padding:2px 6px;border-radius:4px;font:11px sans-serif;"
        + "color:#fff;background:rgba(0,0,0,0.6);pointer-events:none;";
    container.append(img, status);

    const view = { container, img, status, url: null, visible: false, pending: null, frame: 0 };
    view.widget = node.addDOMWidget("live_svg_preview", "live_svg_preview", container, {
        serialize: false,
        hideOnZoom: false,
        getMinHeight: () => (view.visible ? PREVIEW_MIN_HEIGHT : 0),
        getMaxHeight: () => (view.visible ? undefined : 0),
    });
    const previousRemoved = node.onRemoved;
    node.onRemoved = function (...args) {
        clearView(view);
        for (const [id, state] of streams) if (state.view === view) streams.delete(id);
        delete node.__unlimitedSvgLive;
        return previousRemoved?.apply(this, args);
    };
    node.__unlimitedSvgLive = view;
    return view;
}

function show(node, view) {
    if (view.visible) return;
    view.visible = true;
    view.container.style.display = "block";
    const size = node.computeSize();
    node.setSize([Math.max(node.size[0], size[0]), Math.max(node.size[1], size[1])]);
    node.setDirtyCanvas?.(true, true);
    app.graph?.setDirtyCanvas?.(true, true);
}

function draw(view, svgText) {
    const url = URL.createObjectURL(new Blob([svgText], { type: "image/svg+xml" }));
    const old = view.url;
    view.url = url;
    view.img.src = url;
    if (old) URL.revokeObjectURL(old);
}

function clearView(view) {
    if (view.frame) cancelAnimationFrame(view.frame);
    view.frame = 0;
    view.pending = null;
    view.img.removeAttribute("src");
    if (view.url) URL.revokeObjectURL(view.url);
    view.url = null;
}

// Coalesce redraws to one per animation frame.
function scheduleDraw(view, makeSvg) {
    view.pending = makeSvg;
    if (view.frame) return;
    view.frame = requestAnimationFrame(() => {
        view.frame = 0;
        const make = view.pending;
        view.pending = null;
        const svg = make?.();
        if (svg) draw(view, svg);
    });
}

function onStream(event) {
    const msg = event.detail;
    if (!msg || !previewEnabled()) return;
    const id = String(msg.display_node ?? msg.node);
    const node = findNode(id) ?? findNode(msg.node);
    if (!node) return;
    const view = ensureView(node);

    if (msg.kind === "start") {
        clearView(view);
        streams.set(id, { text: msg.prefix ?? "", run: msg.run, padBox: msg.pad_box, tokens: 0, broken: false, view });
        show(node, view);
        view.status.textContent = "Waiting for the first tokens…";
        return;
    }
    let state = streams.get(id);
    if (!state) {
        state = { text: "", padBox: null, tokens: 0, broken: true, view };
        streams.set(id, state);
    }
    if (state.run && state.run !== msg.run) return;
    if (msg.kind === "take") {
        state.text = msg.prefix;
        state.broken = false;
    } else if (msg.kind === "delta") {
        if (state.broken || msg.offset !== [...state.text].length) {
            state.broken = true; // joined mid-run (e.g. page reload); wait for the final SVG
            return;
        }
        state.text += msg.text;
        state.tokens = msg.tokens;
        show(node, view);
        view.status.textContent = `${state.tokens.toLocaleString()} tokens · ${msg.tokens_per_second ?? 0} tok/s`;
        const { text, padBox } = state;
        scheduleDraw(view, () => {
            const closed = closePartialSvg(text);
            return closed ? cropLetterbox(closed, padBox) : null;
        });
    } else if (msg.kind === "done") {
        streams.delete(id);
        show(node, view);
        if (msg.svg) {
            scheduleDraw(view, () => withNamespaces(msg.svg));
            view.status.textContent = `${msg.tokens.toLocaleString()} tokens · ${msg.stopped_reason}`;
        } else {
            clearView(view);
            view.status.textContent = msg.stopped_reason === "cancelled" ? "Stopped" : "No SVG · " + (msg.stopped_reason || "finished");
        }
    }
}

app.registerExtension({
    name: "UnlimitedSVG.LivePreview",
    settings: [
        {
            id: SETTING_ID,
            name: "Show the SVG live while Image to SVG generates",
            category: ["Unlimited-SVG", "Live preview", "Enabled"],
            type: "boolean",
            defaultValue: true,
        },
    ],
    setup() {
        api.addEventListener(EVENT, onStream);
    },
    nodeCreated(node) {
        if (node.comfyClass === NODE_TYPE) ensureView(node);
    },
});
